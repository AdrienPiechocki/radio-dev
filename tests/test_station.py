"""Tests de l'antenne, sans Ollama ni réseau : python -m unittest discover tests"""
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import feeds  # noqa: E402
from server import create_app  # noqa: E402
from station import Config, Station  # noqa: E402


class FakeLibrary:
    """Des morceaux de 200 secondes."""

    def __init__(self, empty=False):
        self.empty, self.n, self.tracks = empty, 0, {}

    def pick(self):
        if self.empty:
            return None
        self.n += 1
        self.tracks[f"track{self.n}"] = Path(__file__)
        return f"track{self.n}"

    def duration(self, track_id):
        return 200.0

    def catalog(self):
        return [{"id": i, **self.tags(i)} for i in self.tracks]

    def tags(self, track_id):
        return {"title": track_id, "artist": "", "album": ""}


class FakeGenerators:
    fail = False
    online = True

    def available(self):
        return self.online

    def _make(self, out_dir, name):
        if self.fail:
            raise RuntimeError("Ollama indisponible")
        (out_dir / f"{name}.mp3").write_bytes(b"0123456789")
        return name, [{"label": name, "audio": f"{name}.mp3", "vtt": None, "duration": 100.0}]

    def news(self, out_dir, feeds):
        self.feeds = feeds
        return self._make(out_dir, "news")

    def check_feed(self, url):
        if "pas-un-flux" in url:
            raise ValueError("Cette adresse n'est pas un flux RSS")
        return "Mon blog"

    def themes(self):
        return ["Les Vikings", "Les déserts"]

    def podcast(self, out_dir, subject="", theme=""):
        self.choice = (subject, theme)
        return self._make(out_dir, "podcast")


class StationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = datetime(2027, 1, 15, 10, 0).timestamp()
        d = Path(self.tmp.name)
        self.config = Config(music_dir=d, data_dir=d / "data", radio_generator=d, podcast_generator=d,
                             feeds={"Monde": "https://a.example/rss", "Sports": "https://b.example/rss"})
        self.generators = FakeGenerators()
        self.station = self.make()

    def make(self, **library):
        return Station(self.config, FakeLibrary(**library), self.generators, clock=lambda: self.now)

    def work(self):
        while not self.station.jobs.empty():
            self.station.run_job(self.station.jobs.get()[1])

    def listen(self, item):
        """Écoute jusqu'au bout et demande la suite."""
        self.now = item_end = self.now + sum(p["duration"] for p in item["parts"]) - item["offset"]
        self.assertGreater(item_end, 0)
        return self.station.live(item["seq"])

    def test_tune_in_lands_in_the_middle_of_a_track(self):
        item = self.station.live()
        self.assertEqual(item["type"], "music")
        self.assertTrue(0 <= item["offset"] <= 160)

    def test_the_antenna_moves_with_the_clock(self):
        first = self.station.live()
        self.now += 10
        again = self.station.live()
        self.assertEqual(again["seq"], first["seq"])
        self.assertAlmostEqual(again["offset"], first["offset"] + 10, places=3)
        self.now += 3600
        later = self.station.live()
        self.assertNotEqual(later["id"], first["id"])

    def test_following_items_start_at_the_beginning(self):
        item = self.listen(self.station.live())
        self.assertEqual(item["offset"], 0)

    def test_previous_and_next_follow_the_history(self):
        first = self.station.live()
        self.assertEqual(self.station.previous_track()["id"], first["id"])     # rien avant : au début
        second = self.station.next_track()
        third = self.station.next_track()
        self.assertEqual(self.station.previous_track()["id"], second["id"])
        self.assertEqual(self.station.previous_track()["id"], first["id"])
        self.assertEqual(self.station.next_track()["id"], second["id"])
        resumed = self.listen(self.station.live())                              # la suite s'enchaîne aussi
        self.assertEqual((resumed["id"], resumed["offset"]), (third["id"], 0))
        self.assertNotIn(self.station.next_track()["id"], (first["id"], second["id"], third["id"]))

    def test_choose_a_track(self):
        first = self.station.live()
        second = self.station.next_track()
        self.now += 30
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        chosen = client.post(f"/api/music/play/{first['id']}", headers=ok).get_json()
        self.assertEqual((chosen["id"], chosen["offset"]), (first["id"], 0))
        self.assertEqual(self.station.live()["seq"], chosen["seq"])             # c'est bien l'antenne
        self.assertEqual(client.post("/api/music/previous", headers=ok).get_json()["id"], second["id"])
        self.assertEqual(client.post("/api/music/play/inconnu", headers=ok).status_code, 404)
        self.assertEqual(client.post("/api/music/next").status_code, 403)
        self.assertEqual(len(client.get("/api/tracks").get_json()), 2)

    def test_nothing_is_generated_automatically(self):
        item = self.station.live()
        for _ in range(10):
            item = self.listen(item)
        self.station.status()
        self.assertTrue(self.station.jobs.empty())

    def test_one_flash_per_day_played_on_demand(self):
        item = self.station.live()
        self.assertIsNone(self.station.replay_flash())
        self.assertEqual(self.station.request("news"), "queued")
        self.work()
        for _ in range(5):                                       # jamais à l'antenne
            item = self.listen(item)
            self.assertEqual(item["type"], "music")
        flash = self.station.replay_flash()
        self.assertEqual((flash["type"], flash["offset"]), ("news", 0))
        self.assertEqual(self.station.replay_flash()["id"], flash["id"])
        self.now += 3600
        self.assertEqual(self.station.request("news"), "done_today")
        self.now += 86400
        self.assertIsNone(self.station.replay_flash())
        self.assertEqual(self.station.request("news"), "queued")
        self.work()
        self.assertEqual(len(list(self.station.segment_dir.glob("*-news-*"))), 1)

    def test_failed_flash_does_not_use_the_daily_quota(self):
        self.generators.fail = True
        self.station.request("news")
        self.work()
        self.assertIn("news", self.station.status()["errors"])
        self.assertEqual(self.station.request("news"), "queued")
        self.assertEqual(list(self.station.segment_dir.iterdir()), [])

    def test_podcast_never_airs_by_itself(self):
        item = self.station.live()
        self.station.request("podcast")
        self.work()
        for _ in range(8):
            item = self.listen(item)
            self.assertEqual(item["type"], "music")

    def test_podcast_on_demand_one_at_a_time(self):
        self.assertIsNone(self.station.play_podcast())
        self.assertEqual(self.station.request("podcast"), "queued")
        self.assertEqual(self.station.request("podcast"), "queued")    # déjà en préparation
        self.assertEqual(self.station.jobs.qsize(), 1)
        self.work()
        self.assertEqual(self.station.request("podcast"), "already_waiting")
        first = self.station.play_podcast()
        self.assertEqual((first["type"], first["offset"]), ("podcast", 0))
        self.assertFalse(self.station.status()["podcast"]["heard"])    # lancé n'est pas écouté
        self.station.podcast_heard(first["id"])
        self.assertEqual(self.station.play_podcast()["id"], first["id"])   # réécoutable
        self.assertEqual(self.station.request("podcast"), "queued")
        self.work()
        self.assertEqual(len(list(self.station.segment_dir.glob("*-podcast-*"))), 1)

    def test_discard_unheard_podcast(self):
        self.station.request("podcast")
        self.work()
        self.station.discard_podcast(self.station.play_podcast()["id"])
        self.assertIsNone(self.station.status()["podcast"])
        self.assertEqual(list(self.station.segment_dir.iterdir()), [])
        self.assertEqual(self.station.request("podcast"), "queued")

    def test_subject_and_theme_reach_the_generator(self):
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        self.assertEqual(client.get("/api/themes").get_json(), ["Les Vikings", "Les déserts"])
        for body, expected, shown in (
            ({"subject": "  --lang  Les câbles\nsous-marins "}, ("lang Les câbles sous-marins", ""), "lang Les câbles sous-marins"),
            ({"theme": "Les Vikings"}, ("", "Les Vikings"), "Les Vikings"),
            ({"theme": "--hors-liste"}, ("", ""), ""),
        ):
            client.post("/api/request/podcast", headers=ok, json=body)
            self.assertEqual(self.station.status()["subject"], shown)
            self.work()
            self.assertEqual(self.generators.choice, expected)
            self.station.discard_podcast(self.station.play_podcast()["id"])

    def test_paused_player_follows_the_antenna(self):
        first = self.station.live()
        total = first["parts"][0]["duration"]
        self.now += total - first["offset"] + 5
        shown = self.station.peek()
        self.assertEqual((shown["type"], round(shown["offset"])), ("music", 5))
        self.assertNotEqual(shown["id"], first["id"])
        self.now += 10
        self.assertEqual(self.station.peek()["seq"], shown["seq"])
        resumed = self.station.live()                       # reprise : même morceau
        self.assertEqual((resumed["seq"], round(resumed["offset"])), (shown["seq"], 15))
        self.assertEqual(self.listen(resumed)["offset"], 0)

    def test_web_app_files(self):
        client = create_app(self.station).test_client()
        for path in ("/manifest.json", "/icon.svg"):
            response = client.get(path, base_url="https://localhost")
            self.assertEqual(response.status_code, 200, path)
            response.close()

    def test_pc_off(self):
        self.generators.online = False
        self.station.refresh_online()
        self.assertEqual(self.station.request("podcast"), "offline")
        self.assertEqual(self.station.live()["type"], "music")
        self.assertTrue(self.station.jobs.empty())

    def test_antenna_survives_restart(self):
        first = self.station.live()
        self.now += 5
        self.station = self.make()
        self.station.library.tracks[first["id"]] = Path(__file__)
        self.assertEqual(self.station.live()["seq"], first["seq"])

    def test_without_music(self):
        self.station = self.make(empty=True)
        self.assertEqual(self.station.live(), {"type": "wait"})

    def test_local_settings_override(self):
        d = Path(self.tmp.name)
        (d / "c.toml").write_text('music_dir="m"\ndata_dir="d"\nradio_generator="r"\n'
                                  'podcast_generator="p"\nollama_host=""\n[feeds]\n')
        (d / "c.local.toml").write_text('ollama_host="http://100.64.0.1:11434"\n')
        self.assertEqual(Config.load(d / "c.toml").ollama_host, "http://100.64.0.1:11434")

    def test_flash_uses_the_selected_feeds(self):
        self.assertTrue(self.station.select_feeds(["Sports", "Inconnu"]))
        self.station.request("news")
        self.work()
        self.assertEqual(self.generators.feeds, ["https://b.example/rss"])
        self.assertEqual([f["selected"] for f in self.make().feeds()], [False, True])   # survit au redémarrage

    def test_feed_selection_api(self):
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        for body in ({"selected": []}, {"selected": ["https://evil.example/rss"]}, {"selected": "Monde"}, []):
            self.assertEqual(client.post("/api/feeds", headers=ok, json=body).status_code, 400, body)
        self.assertEqual(client.post("/api/feeds", json={"selected": ["Monde"]}).status_code, 403)
        self.assertTrue(all(f["selected"] for f in client.get("/api/feeds").get_json()))
        saved = client.post("/api/feeds", headers=ok, json={"selected": ["Monde"]}).get_json()
        self.assertEqual(saved, [{"name": "Monde", "selected": True, "added": False},
                                 {"name": "Sports", "selected": False, "added": False}])

    def test_add_and_remove_a_feed(self):
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        add = lambda **body: client.post("/api/feeds/add", headers=ok, json=body)
        self.assertEqual(add(url="https://c.example/rss").get_json()[-1],
                         {"name": "Mon blog", "selected": True, "added": True})
        for body in ({"url": "https://c.example/rss"}, {"url": "https://d.example/a b"},
                     {"url": "https://pas-un-flux.example"}, {"url": "https://d.example", "name": "Monde"}):
            response = add(**body)
            self.assertEqual(response.status_code, 400, body)
            self.assertTrue(response.get_json()["error"])
        self.station = self.make()                                             # survit au redémarrage
        self.station.request("news")
        self.work()
        self.assertEqual(self.generators.feeds[-1], "https://c.example/rss")
        self.station.remove_feed("Monde")                                      # ceux de la configuration restent
        self.station.remove_feed("Mon blog")
        self.assertEqual([f["name"] for f in self.station.feeds()], ["Monde", "Sports"])

    def test_feed_check(self):
        rss = b"<rss><channel><title> Titre </title><item/></channel></rss>"
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("socket.getaddrinfo", return_value=public), mock.patch("feeds._download", return_value=rss):
            self.assertEqual(feeds.check_feed("https://site.example/rss"), "Titre")
        for content in (b"<html/>", b"pas du xml", b"<rss><channel/></rss>"):
            with mock.patch("socket.getaddrinfo", return_value=public), mock.patch("feeds._download", return_value=content):
                self.assertRaises(ValueError, feeds.check_feed, "https://site.example/rss")
        for url in ("file:///etc/passwd", "http://127.0.0.1:8095/", "http://192.168.1.20/", "http://172.18.0.1/",
                    "http://100.64.0.1:11434/", "http://[::1]/", "http://localhost/"):
            self.assertRaises(ValueError, feeds.check_address, url)

    def test_http_protections_and_range(self):
        self.station.request("news")
        self.work()
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        self.assertEqual(client.post("/api/live").status_code, 403)
        self.assertEqual(client.get("/", base_url="http://evil.example").status_code, 403)
        url = client.post("/api/flash", headers=ok).get_json()["parts"][0]["audio"]
        partial = client.get(url, headers={"Range": "bytes=2-4"})
        self.assertEqual((partial.status_code, partial.data), (206, b"234"))
        for path in ("/media/segment/../state.json", "/media/segment/%2e%2e/state.json",
                     "/media/music/..%2f..%2fetc%2fpasswd"):
            self.assertEqual(client.get(path).status_code, 404, path)
        self.assertEqual(client.post("/api/request/x", headers=ok).status_code, 404)


if __name__ == "__main__":
    unittest.main()
