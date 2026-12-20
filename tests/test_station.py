"""Tests de la station, sans Ollama ni réseau : python -m unittest discover tests"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

from mutagen.id3 import ID3

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import feeds  # noqa: E402
from server import create_app  # noqa: E402
from station import (Cancelled, Config, Generators, SearchSuspended, Station, clean_lexicon, read_vtt, seekable,  # noqa: E402
                     tag_audio)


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

    def reset(self):
        pass

    def progress(self):
        return {"percent": 40, "step": "Voix"}

    def cancel(self):
        self.cancelled = True

    def _make(self, out_dir, name):
        if self.fail:
            raise RuntimeError("Ollama indisponible")
        (out_dir / f"{name}.mp3").write_bytes(b"0123456789")
        return name, [{"label": name, "audio": f"{name}.mp3", "vtt": None, "duration": 100.0}]

    def news(self, out_dir, feeds, again=False):
        self.feeds, self.again = feeds, again
        return self._make(out_dir, "news")

    def check_feed(self, url):
        if "pas-un-flux" in url:
            raise ValueError("Cette adresse n'est pas un flux RSS")
        return "Mon blog"

    def themes(self):
        return ["Les Vikings", "Les déserts"]

    def podcast(self, out_dir, subject="", theme="", long=False, plan=(), subparts=4):
        self.choice, self.long, self.plan, self.subparts = (subject, theme), long, plan, subparts
        return self._make(out_dir, "podcast")

    lexicon = {"GitHub": "guiteub"}

    def pronunciations(self):
        return dict(self.lexicon)

    def save_pronunciations(self, words):
        self.lexicon = clean_lexicon(words)
        return self.lexicon

    def respeak(self, out_dir, text_file):
        self.respoken = text_file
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
        return self.station.current(item["seq"])

    def test_the_track_waits_for_the_listener(self):
        first = self.station.current()
        self.now += 3600
        self.assertEqual(self.station.current(), first)

    def test_a_finished_track_is_followed_by_another(self):
        first = self.station.current()
        second = self.listen(first)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.station.current(first["seq"]), second)    # demande en retard : rien ne saute

    def test_previous_and_next_follow_the_history(self):
        first = self.station.current()
        self.assertEqual(self.station.previous_track()["id"], first["id"])     # rien avant : au début
        second = self.station.next_track()
        third = self.station.next_track()
        self.assertEqual(self.station.previous_track()["id"], second["id"])
        self.assertEqual(self.station.previous_track()["id"], first["id"])
        self.assertEqual(self.station.next_track()["id"], second["id"])
        self.assertEqual(self.listen(self.station.current())["id"], third["id"])   # la suite s'enchaîne aussi
        self.assertNotIn(self.station.next_track()["id"], (first["id"], second["id"], third["id"]))

    def test_choose_a_track(self):
        first = self.station.current()
        second = self.station.next_track()
        client = create_app(self.station).test_client()
        ok = {"X-Radio": "1"}
        chosen = client.post(f"/api/music/play/{first['id']}", headers=ok).get_json()
        self.assertEqual(chosen["id"], first["id"])
        self.assertEqual(self.station.current()["seq"], chosen["seq"])          # c'est bien le morceau en cours
        self.assertEqual(client.post("/api/music/previous", headers=ok).get_json()["id"], second["id"])
        self.assertEqual(client.post("/api/music/play/inconnu", headers=ok).status_code, 404)
        self.assertEqual(client.post("/api/music/next").status_code, 403)
        self.assertEqual(len(client.get("/api/tracks").get_json()), 2)

    def test_nothing_is_generated_automatically(self):
        item = self.station.current()
        for _ in range(10):
            item = self.listen(item)
        self.station.status()
        self.assertTrue(self.station.jobs.empty())

    def test_one_flash_per_day_played_on_demand(self):
        item = self.station.current()
        self.assertIsNone(self.station.replay_flash())
        self.assertEqual(self.station.request("news"), "queued")
        self.work()
        for _ in range(5):                                       # jamais à l'antenne
            item = self.listen(item)
            self.assertEqual(item["type"], "music")
        flash = self.station.replay_flash()
        self.assertEqual(flash["type"], "news")
        self.assertEqual(self.station.replay_flash()["id"], flash["id"])
        self.now += 3600
        self.assertEqual(self.station.request("news"), "done_today")
        self.now += 86400
        self.assertIsNone(self.station.replay_flash())
        self.assertEqual(self.station.request("news"), "queued")
        self.work()
        self.assertEqual(len(list(self.station.segment_dir.glob("*-news-*"))), 1)

    def test_regenerate_the_flash(self):
        client = create_app(self.station).test_client()
        ask = lambda: client.post("/api/request/news", headers={"X-Radio": "1"}, json={"again": True}).get_json()
        self.station.request("news")
        self.work()
        self.assertFalse(self.generators.again)
        flashes = [self.station.replay_flash()]
        for _ in range(2):
            self.now += 60
            self.assertEqual(ask(), {"result": "queued"})
            self.work()
            self.assertTrue(self.generators.again)
            flashes.append(self.station.replay_flash())
        self.assertEqual(len({f["id"] for f in flashes}), 3)
        # Seul le dernier flash reste sur le disque
        self.assertEqual([p.name for p in self.station.segment_dir.iterdir()], [flashes[-1]["id"]])
        self.generators.fail = True
        ask()
        self.work()
        self.assertEqual(self.station.replay_flash()["id"], flashes[-1]["id"])

    def test_cancel_queued_generation(self):
        self.station.request("podcast")
        self.assertTrue(self.station.cancel("podcast"))
        self.assertFalse(self.station.cancel("podcast"))
        self.work()
        self.assertIsNone(self.station.status()["podcast"])
        self.assertEqual(self.station.status()["errors"], {})
        self.assertEqual(self.station.request("podcast"), "queued")
        self.work()
        self.assertIsNotNone(self.station.status()["podcast"])

    def test_cancel_running_generation_is_not_an_error(self):
        def interrupted(out_dir, subject="", theme="", long=False, plan=(), subparts=5):
            self.station.cancel("podcast")
            raise Cancelled()
        self.generators.podcast = interrupted
        self.station.request("podcast")
        self.work()
        self.assertTrue(self.generators.cancelled)
        status = self.station.status()
        self.assertEqual((status["errors"], status["running"], status["queued"]), ({}, None, []))

    def suspended(self, out_dir, subject="", theme="", long=False, plan=(), subparts=5):
        raise SearchSuspended("Podcast annulé : les moteurs de recherche refusent l'adresse.")

    def test_suspended_search_cancels_the_podcast_and_raises_an_alert(self):
        self.generators.podcast = self.suspended
        self.station.request("podcast")
        self.work()
        status = self.station.status()
        self.assertIn("moteurs de recherche", status["errors"]["podcast"])
        self.assertEqual((status["alert"]["kind"], status["alert"]["message"]),
                         ("podcast", status["errors"]["podcast"]))
        self.assertEqual((status["running"], status["queued"]), (None, []))
        self.assertEqual(list(self.station.segment_dir.iterdir()), [])

    def test_a_new_suspension_has_a_new_alert_id_and_old_ones_expire(self):
        self.generators.podcast = self.suspended
        self.station.request("podcast")
        self.work()
        first = self.station.status()["alert"]["id"]
        self.now += 60
        self.station.request("podcast")
        self.work()
        self.assertNotEqual(self.station.status()["alert"]["id"], first)
        self.now += 7200
        self.assertIsNone(self.station.status()["alert"])

    def test_other_failures_raise_no_alert(self):
        self.generators.fail = True
        self.station.request("podcast")
        self.work()
        status = self.station.status()
        self.assertIn("podcast", status["errors"])
        self.assertIsNone(status["alert"])

    def test_generator_exit_code_75_means_search_suspended(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            generators = Generators(Config(music_dir=d, data_dir=d, radio_generator=d, podcast_generator=d, feeds={}))
            (d / "run.sh").write_text("exit 75\n", encoding="utf-8")
            with self.assertRaises(SearchSuspended):
                generators._run(d, [], "podcast")
            (d / "run.sh").write_text("exit 1\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as failure:
                generators._run(d, [], "podcast")
            self.assertNotIsInstance(failure.exception, SearchSuspended)

    def test_failed_flash_does_not_use_the_daily_quota(self):
        self.generators.fail = True
        self.station.request("news")
        self.work()
        self.assertIn("news", self.station.status()["errors"])
        self.assertEqual(self.station.request("news"), "queued")
        self.assertEqual(list(self.station.segment_dir.iterdir()), [])

    def test_download_the_mp3(self):
        client = create_app(self.station).test_client()
        for kind in ("news", "podcast", "x"):
            self.assertEqual(client.get(f"/download/{kind}").status_code, 404, kind)
        self.station.request("news")
        self.station.request("podcast")
        self.work()
        for kind, name in (("news", "Flash info 2027-01-15.mp3"), ("podcast", "Podcast 2027-01-15 podcast.mp3")):
            response = client.get(f"/download/{kind}")
            self.assertEqual((response.status_code, response.data), (200, b"0123456789"))
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertIn(name, response.headers["Content-Disposition"])
            response.close()

    def test_weather_and_news_are_joined_once(self):
        self.station.request("news")
        self.work()
        segment = self.station.state["segments"][0]
        folder = self.station.segment_dir / segment["id"]
        (folder / "weather.mp3").write_bytes(b"meteo")
        segment["parts"].insert(0, {"label": "Météo", "audio": "weather.mp3", "vtt": None, "duration": 10.0})
        ffmpeg = lambda command, **_: Path(command[-1]).write_bytes(b"complet")
        with mock.patch("subprocess.run", side_effect=ffmpeg) as run:
            for _ in range(2):
                path, _name = self.station.download("news")
                self.assertEqual(path.read_bytes(), b"complet")
        self.assertEqual(run.call_count, 1)

    def test_podcast_never_airs_by_itself(self):
        item = self.station.current()
        self.station.request("podcast")
        self.work()
        for _ in range(8):
            item = self.listen(item)
            self.assertEqual(item["type"], "music")

    def test_new_podcast_replaces_the_previous_one(self):
        self.assertIsNone(self.station.play_podcast())
        self.assertEqual(self.station.request("podcast"), "queued")
        self.assertEqual(self.station.request("podcast"), "queued")    # déjà en préparation
        self.assertEqual(self.station.jobs.qsize(), 1)
        self.work()
        first = self.station.play_podcast()
        self.assertEqual(first["type"], "podcast")
        self.assertFalse(self.station.status()["podcast"]["heard"])    # lancé n'est pas écouté
        self.station.podcast_heard(first["id"])
        self.assertEqual(self.station.play_podcast()["id"], first["id"])   # réécoutable
        self.assertEqual(self.station.request("podcast"), "queued")
        self.work()
        second = self.station.play_podcast()
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.station.request("podcast"), "queued")    # même sans avoir écouté
        self.work()
        self.assertNotEqual(self.station.play_podcast()["id"], second["id"])
        self.assertEqual(len(list(self.station.segment_dir.glob("*-podcast-*"))), 1)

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

    def test_long_format_is_asked_each_time(self):
        client = create_app(self.station).test_client()
        for body, expected in (({"long": True}, True), ({}, False), ({"long": "oui"}, False)):
            client.post("/api/request/podcast", headers={"X-Radio": "1"}, json=body)
            self.work()
            self.assertIs(self.generators.long, expected)

    def test_plan_reaches_the_long_podcast(self):
        client = create_app(self.station).test_client()
        ask = lambda body: client.post("/api/request/podcast", headers={"X-Radio": "1"}, json=body).get_json()["result"]
        plan = [{"question": "# Un | deux\ntrois ?", "goal": "but"}, {"question": "  ", "goal": "ignorée"}, "x"]
        self.assertEqual(ask({"long": True, "plan": plan}), "need_subject")
        self.assertEqual(ask({"long": True, "plan": plan, "subject": "Wayland"}), "queued")
        self.work()
        self.assertEqual(self.generators.plan, [("Un deux trois ?", "", "but")])
        # Les mots-clés saisis avec des virgules partent séparés par des espaces
        ask({"long": True, "subject": "Wayland", "plan": [{"question": "Q ?", "keywords": "Thomas d'Aquin, Trinité,, relations ,"}]})
        self.work()
        self.assertEqual(self.generators.plan, [("Q ?", "Thomas d'Aquin Trinité relations", "")])
        # Sans la case, le plan ne compte pas
        self.assertEqual(ask({"plan": plan}), "queued")
        self.work()
        self.assertEqual(self.generators.plan, [])

    def test_subparts_are_bounded(self):
        client = create_app(self.station).test_client()
        for sent, expected in ((3, 3), (0, 1), (99, 10), ("trois", 4), (True, 4), (None, 4), (2.5, 4)):
            client.post("/api/request/podcast", headers={"X-Radio": "1"}, json={"long": True, "subparts": sent})
            self.work()
            self.assertEqual(self.generators.subparts, expected, sent)

    def test_download_carries_the_subtitles(self):
        folder = self.config.data_dir
        (folder / "a.vtt").write_text("WEBVTT\n\n1\n00:00:00.100 --> 00:00:04.000\nBonjour.\n\n"
                                      "2\n00:01:05.500 --> 00:01:09.000\nÉté.\n", encoding="utf-8")
        cues = read_vtt(folder / "a.vtt")
        self.assertEqual(cues, [(0.1, "Bonjour."), (65.5, "Été.")])
        audio = folder / "a.mp3"
        audio.write_bytes(b"son")
        tagged = tag_audio(audio, folder / "b.mp3", cues, "Titre", "Chronique IA")
        tags = ID3(tagged)
        self.assertEqual(tags.getall("USLT")[0].text, "[00:00.10]Bonjour.\n[01:05.50]Été.")
        self.assertEqual(tags.getall("SYLT")[0].text, [("Bonjour.", 100), ("Été.", 65500)])
        self.assertTrue(tagged.read_bytes().endswith(b"son"))
        self.assertEqual(audio.read_bytes(), b"son")   # le fichier écouté sur la page ne change pas

    def test_download_with_a_subtitle_track(self):
        self.station.request("podcast")
        self.work()
        segment = self.station._latest_podcast()
        folder = self.station.segment_dir / segment["id"]
        (folder / "p.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nBonjour.\n", encoding="utf-8")
        segment["parts"][0]["vtt"] = "p.vtt"

        def ffmpeg(command, **_):
            self.assertIn("00:00:01,000 -->", Path(next(a for a in command if a.endswith(".srt"))).read_text())
            Path(command[-1]).write_bytes(b"mp4")

        with mock.patch("station.subprocess.run", side_effect=ffmpeg):
            path, name = self.station.download("podcast", subtitled=True)
        self.assertTrue(name.endswith(".mp4"))
        self.assertEqual(path.read_bytes(), b"mp4")
        self.assertEqual(sorted(folder.glob("*.tmp.*")), [])

    def test_podcast_sources_reach_the_page(self):
        client = create_app(self.station).test_client()
        self.assertEqual(client.get("/api/podcast/sources").get_json()["sources"], [])
        self.station.request("podcast")
        self.work()
        segment = self.station._latest_podcast()
        (self.station.segment_dir / segment["id"] / "sources.txt").write_text(
            "=== Partie 1 ===\nTitre: Une page\nSource: https://exemple.fr/a\nTexte.\n\n"
            "=== Partie 2 ===\nTitre: Une page\nSource: https://exemple.fr/a\nTexte.\n\n"
            "Titre: Piège\nSource: javascript:alert(1)\n", encoding="utf-8")
        self.assertEqual(client.get("/api/podcast/sources").get_json()["sources"],
                         [{"title": "Une page", "url": "https://exemple.fr/a"}])

    def _podcast_with_text(self):
        self.station.request("podcast")
        self.work()
        folder = self.station.segment_dir / self.station._latest_podcast()["id"]
        (folder / "podcast.txt").write_text("LANG: FR\nTOPIC: Un sujet\n\nLe texte.", encoding="utf-8")
        return folder

    def test_respeak_needs_a_podcast(self):
        self.assertEqual(self.station.request("respeak"), "no_podcast")
        self.station.request("podcast")
        self.work()
        self.assertEqual(self.station.request("respeak"), "no_podcast")    # sans le texte, rien à dire

    def test_respeak_redoes_the_audio_only(self):
        folder = self._podcast_with_text()
        old = self.station._latest_podcast()
        self.station.podcast_heard(old["id"])
        self.station.online = False            # Ollama éteint : l'audio se refait quand même
        self.assertEqual(self.station.request("respeak"), "queued")
        self.assertEqual(self.station.request("respeak"), "queued")
        self.assertEqual(self.station.jobs.qsize(), 1)
        self.work()
        new = self.station._latest_podcast()
        self.assertNotEqual(new["id"], old["id"])              # un autre dossier : le navigateur recharge l'audio
        self.assertEqual(new["kind"], "podcast")
        self.assertEqual(new["title"], old["title"])
        self.assertTrue(new["heard"])                          # déjà écouté, il le reste
        self.assertEqual(self.generators.respoken, folder / "podcast.txt")
        self.assertEqual(len(list(self.station.segment_dir.glob("*-podcast-*"))), 1)
        self.assertFalse(folder.exists())

    def test_respeak_waits_for_a_new_podcast(self):
        self._podcast_with_text()
        self.station.request("podcast")
        self.assertEqual(self.station.request("respeak"), "busy")

    def test_failed_respeak_keeps_the_podcast(self):
        folder = self._podcast_with_text()
        old = self.station._latest_podcast()["id"]
        self.generators.fail = True
        self.station.request("respeak")
        self.work()
        self.assertEqual(self.station._latest_podcast()["id"], old)
        self.assertTrue((folder / "podcast.mp3").is_file())
        self.assertIn("respeak", self.station.status()["errors"])

    def test_pronunciations_api(self):
        client = create_app(self.station).test_client()
        self.assertEqual(client.get("/api/pronunciations").get_json(), {"words": {"GitHub": "guiteub"}})
        headers = {"X-Radio": "1"}
        saved = client.post("/api/pronunciations", json={"words": {" cyber* ": " sibère- ", "vide": ""}}, headers=headers)
        self.assertEqual(saved.get_json(), {"words": {"cyber*": "sibère-"}})
        self.assertEqual(client.get("/api/pronunciations").get_json(), {"words": {"cyber*": "sibère-"}})
        self.assertEqual(client.post("/api/pronunciations", json={"words": ["x"]}, headers=headers).status_code, 400)
        self.assertEqual(client.post("/api/pronunciations", json={"words": {"a": 1}}, headers=headers).status_code, 400)
        self.assertEqual(client.post("/api/pronunciations", json={"words": {"a": "b" * 200}}, headers=headers).status_code, 400)
        self.assertEqual(client.post("/api/pronunciations", json={"words": {}}).status_code, 403)   # sans l'en-tête
        self.assertEqual(client.get("/api/pronunciations").get_json(), {"words": {"cyber*": "sibère-"}})

    def test_respeak_runs_the_generator_on_the_saved_text(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            project, out, old = d / "project", d / "out", d / "old"
            for path in (project, out, old):
                path.mkdir()
            (project / "run.sh").write_text('cd "$(dirname "$0")"; echo "$@" > args.txt; printf x > podcast.wav; printf "WEBVTT\\n" > podcast.vtt\n', encoding="utf-8")
            (old / "podcast.txt").write_text("LANG: FR\nTOPIC: Un sujet\n\nLe texte.", encoding="utf-8")
            (old / "sources.txt").write_text("Titre: Une page\nSource: https://exemple.fr/a", encoding="utf-8")
            generators = Generators(Config(music_dir=d, data_dir=d / "data", radio_generator=d, podcast_generator=project,
                                           feeds={}, lang="fr"))
            generators.save_pronunciations({"GitHub": "guiteub"})
            title, parts = generators.respeak(out, old / "podcast.txt")
            args = (project / "args.txt").read_text(encoding="utf-8").split()
            self.assertIn("--speak", args)
            self.assertEqual(args[args.index("--speak") + 1], str(old / "podcast.txt"))
            self.assertEqual(args[args.index("--lexicon") + 1], str((d / "data" / "pronunciations.json").resolve()))
            self.assertNotIn("--lang", args)         # la langue vient du texte lui-même
            self.assertEqual((title, parts[0]["vtt"]), ("Un sujet", "podcast.vtt"))
            self.assertEqual((out / "podcast.txt").read_text(encoding="utf-8"), (old / "podcast.txt").read_text(encoding="utf-8"))
            self.assertTrue((out / "sources.txt").is_file())
            self.assertFalse((project / "podcast.wav").exists())     # rangé, pas laissé dans le projet

    def test_the_saved_lexicon_replaces_the_language_file_one(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "lang").mkdir()
            (d / "lang" / "fr.json").write_text('{"pronunciations": {"GitHub": "guiteub"}}', encoding="utf-8")
            generators = Generators(Config(music_dir=d, data_dir=d / "data", radio_generator=d, podcast_generator=d,
                                           feeds={}, lang="fr"))
            self.assertEqual(generators.pronunciations(), {"GitHub": "guiteub"})
            self.assertEqual(generators._lexicon_args(), [])
            generators.save_pronunciations({"cyber*": "sibère-"})
            self.assertEqual(generators.pronunciations(), {"cyber*": "sibère-"})
            self.assertEqual(generators._lexicon_args(), ["--lexicon", str((d / "data" / "pronunciations.json").resolve())])
            generators.save_pronunciations({})        # tout retirer est permis
            self.assertEqual(generators.pronunciations(), {})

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
        self.assertEqual(self.station.current()["type"], "music")
        self.assertTrue(self.station.jobs.empty())

    def test_current_track_survives_restart(self):
        first = self.station.current()
        self.now += 5
        self.station = self.make()
        self.station.library.tracks[first["id"]] = Path(__file__)
        self.assertEqual(self.station.current()["seq"], first["seq"])

    def test_without_music(self):
        self.station = self.make(empty=True)
        self.assertEqual(self.station.current(), {"type": "wait"})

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
        self.assertEqual(client.post("/api/current").status_code, 403)
        self.assertEqual(client.get("/", base_url="http://evil.example").status_code, 403)
        url = client.post("/api/flash", headers=ok).get_json()["parts"][0]["audio"]
        partial = client.get(url, headers={"Range": "bytes=2-4"})
        self.assertEqual((partial.status_code, partial.data), (206, b"234"))
        for path in ("/media/segment/../state.json", "/media/segment/%2e%2e/state.json",
                     "/media/music/..%2f..%2fetc%2fpasswd"):
            self.assertEqual(client.get(path).status_code, 404, path)
        self.assertEqual(client.post("/api/request/x", headers=ok).status_code, 404)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg absent")
    def test_mp3_is_served_as_seekable_mp4(self):
        with tempfile.TemporaryDirectory() as folder:
            source, cache = Path(folder, "a.mp3"), Path(folder, "cache")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1", "-q:a", "4", str(source)],
                           check=True)
            first = seekable(source, cache, "id")
            self.assertEqual(first.suffix, ".mp4")
            self.assertEqual(seekable(source, cache, "id"), first)
            os.utime(source, (0, 0))                    # remplacé par un fichier plus ancien
            second = seekable(source, cache, "id")
            self.assertEqual(list(cache.iterdir()), [second])
            source.write_bytes(b"pas un mp3")
            self.assertEqual(seekable(source, cache, "id"), source)


if __name__ == "__main__":
    unittest.main()
