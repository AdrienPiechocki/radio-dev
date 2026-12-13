"""Tests de la programmation, sans Ollama ni réseau : python -m unittest discover tests"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import create_app  # noqa: E402
from station import Config, Station  # noqa: E402


class FakeLibrary:
    def __init__(self, empty=False):
        self.empty, self.n, self.tracks = empty, 0, {}

    def pick(self):
        if self.empty:
            return None
        self.n += 1
        return f"track{self.n}"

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
        return name, [{"label": name, "audio": f"{name}.mp3", "vtt": None}]

    def news(self, out_dir):
        return self._make(out_dir, "news")

    def podcast(self, out_dir):
        return self._make(out_dir, "podcast")


class StationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1_800_000_000.0
        d = Path(self.tmp.name)
        self.config = Config(music_dir=d, data_dir=d / "data", radio_generator=d, podcast_generator=d, feeds=[],
                             podcast_stock=1)
        self.generators = FakeGenerators()
        self.station = self.make()

    def make(self, **library):
        return Station(self.config, FakeLibrary(**library), self.generators, clock=lambda: self.now)

    def work(self):
        while not self.station.jobs.empty():
            self.station.run_job(self.station.jobs.get()[1])

    def play(self):
        item = self.station.next_item()
        self.station.done(item["id"])
        return item["type"]

    def test_nothing_is_generated_without_listening(self):
        self.station.status()
        self.assertTrue(self.station.jobs.empty())

    def test_listening_triggers_generation_and_music_starts_at_once(self):
        self.assertEqual(self.station.next_item()["type"], "music")
        self.assertEqual(self.station.pending, {"news", "podcast"})

    def test_order_and_no_replay(self):
        self.assertEqual(self.play(), "music")
        self.work()
        self.assertEqual([self.play() for _ in range(3)], ["news", "music", "music"])
        self.assertEqual(self.play(), "podcast")
        self.assertNotIn("podcast", [self.play() for _ in range(2)])

    def test_stale_news_is_never_played(self):
        self.play()
        self.work()
        self.now += 3600
        self.assertEqual(self.station.next_item()["type"], "music")
        self.assertIn("news", self.station.pending)

    def test_fresh_news_is_not_regenerated(self):
        self.play()
        self.work()
        self.play()
        self.now += 600
        self.play()
        self.assertNotIn("news", self.station.pending)

    def test_failure_backs_off_but_button_retries(self):
        self.generators.fail = True
        self.play()
        self.work()
        self.assertIn("news", self.station.status()["errors"])
        self.play()
        self.assertTrue(self.station.jobs.empty())
        self.assertFalse(self.station.request("news")["ready"])
        self.assertEqual(self.station.pending, {"news"})
        self.assertEqual(list(self.station.segment_dir.iterdir()), [])

    def test_requested_podcast_plays_next(self):
        self.station.request("podcast")
        self.work()
        self.assertTrue(self.station.request("podcast")["ready"])
        self.assertEqual(self.station.next_item()["type"], "podcast")

    def test_request_while_playing_that_segment_generates_a_new_one(self):
        self.station.request("news")
        self.work()
        self.station.next_item()
        self.assertFalse(self.station.request("news")["ready"])
        self.work()  # le segment en cours de lecture ne doit pas être supprimé
        self.assertEqual(len(list(self.station.segment_dir.glob("*-news-*"))), 2)

    def test_unfinished_segment_survives_restart(self):
        self.station.request("news")
        self.work()
        first = self.station.next_item()["id"]
        (self.station.segment_dir / "partial").mkdir()
        self.station = self.make()
        self.assertEqual(self.station.next_item()["id"], first)
        self.assertFalse((self.station.segment_dir / "partial").exists())

    def test_news_jumps_ahead_of_a_waiting_podcast(self):
        self.station.request("podcast")
        self.station.request("news")
        self.assertEqual(self.station.jobs.get()[1], "news")

    def test_offline_keeps_music_and_stock(self):
        self.config.podcast_stock = 2
        for _ in range(2):
            self.play()
            self.work()
        self.assertEqual(self.station.status()["stock"], 2)
        self.generators.online = False
        self.station.refresh_online()
        self.now += 7200
        heard = [self.play() for _ in range(12)]
        self.assertEqual((heard.count("podcast"), heard.count("news")), (2, 0))
        self.assertTrue(self.station.jobs.empty())
        self.assertEqual(self.station.request("news"), {"ready": False, "offline": True})
        self.assertEqual(self.station.status()["errors"], {})

    def test_job_queued_before_pc_stops_is_not_an_error(self):
        self.play()
        self.generators.online = False
        self.work()
        self.assertEqual((self.station.status()["errors"], self.station.pending), ({}, set()))
        self.generators.online = True
        self.station.refresh_online()
        self.play()
        self.assertIn("news", self.station.pending)

    def test_local_settings_override(self):
        d = Path(self.tmp.name)
        (d / "c.toml").write_text('music_dir="m"\ndata_dir="d"\nradio_generator="r"\n'
                                  'podcast_generator="p"\nfeeds=[]\nollama_host=""\n')
        (d / "c.local.toml").write_text('ollama_host="http://100.64.0.1:11434"\n')
        self.assertEqual(Config.load(d / "c.toml").ollama_host, "http://100.64.0.1:11434")

    def test_without_music(self):
        self.station = self.make(empty=True)
        self.assertEqual(self.station.next_item()["type"], "wait")
        self.work()
        self.assertEqual([self.play() for _ in range(2)], ["news", "podcast"])
        self.assertEqual(self.station.next_item(), {"type": "wait"})

    def test_http_protections_and_range(self):
        self.station.request("news")
        self.work()
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        self.assertEqual(client.post("/api/next").status_code, 403)
        self.assertEqual(client.get("/", base_url="http://evil.example").status_code, 403)
        self.assertEqual(client.get("/", base_url="https://pc.tail1234.ts.net").status_code, 200)
        url = client.post("/api/next", headers=ok).get_json()["parts"][0]["audio"]
        partial = client.get(url, headers={"Range": "bytes=2-4"})
        self.assertEqual((partial.status_code, partial.data), (206, b"234"))
        for path in ("/media/segment/../state.json", "/media/segment/%2e%2e/state.json",
                     "/media/music/..%2f..%2fetc%2fpasswd"):
            self.assertEqual(client.get(path).status_code, 404, path)
        self.assertEqual(client.post("/api/request/x", headers=ok).status_code, 404)


if __name__ == "__main__":
    unittest.main()
