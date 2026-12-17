import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lyrics  # noqa: E402

HIT = {"trackName": "City ...for Escape", "artistName": "Ted Poley, Jun Senoue", "duration": 140.0,
       "syncedLyrics": "[00:01.50] un\n[00:03.00] deux", "plainLyrics": "un\ndeux"}


class LyricsTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(lyrics.parse_lrc("[ar:x]\n[00:02.00][01:00.00]refrain\n[00:01.00]a"),
                         {"synced": [[1.0, "a"], [2.0, "refrain"], [60.0, "refrain"]]})
        self.assertEqual(lyrics.parse_lrc("a\n\nb"), {"plain": "a\n\nb"})
        self.assertEqual(lyrics.parse_lrc(""), {})

    def test_match_needs_title_artist_and_duration(self):
        match = lambda title, artist, duration: lyrics.best_match([HIT], title, artist, duration)
        self.assertIs(match("City …for Escape", "Ted Poley & Jun Senoue", 142), HIT)
        self.assertIsNone(match("City …for Escape", "Ted Poley", 180))
        self.assertIsNone(match("City …for Escape", "Toby Fox", 140))
        self.assertIsNone(match("Day 1", "", 140))

    def test_synced_version_under_another_artist_needs_the_same_text(self):
        short = " ".join(f"mot{i}" for i in range(30))
        plain = {**HIT, "syncedLyrics": None, "plainLyrics": short + " et la suite de la version longue"}
        singer = {**HIT, "artistName": "La Chanteuse", "plainLyrics": short}
        other = {**singer, "plainLyrics": " ".join(f"autre{i}" for i in range(30))}
        with tempfile.TemporaryDirectory() as folder:
            for found, kind in ((singer, "synced"), (other, "plain")):
                with mock.patch.object(lyrics, "search", side_effect=[[plain], [found]]):
                    result = lyrics.find(Path(folder, "a.mp3"), Path(folder, f"{kind}.json"),
                                         "City for Escape", "Ted Poley", "", 140, True)
                self.assertEqual(list(result), [kind])

    def test_exact_record_comes_first(self):
        with mock.patch.object(lyrics, "exact", return_value=HIT), mock.patch.object(lyrics, "search") as search:
            self.assertIs(lyrics.lookup("t", "a", "al", 140), HIT)
            search.assert_not_called()

    def test_cache_and_local_file(self):
        with tempfile.TemporaryDirectory() as folder:
            track, cache = Path(folder, "a.mp3"), Path(folder, "cache", "a.json")
            args = (track, cache, "City for Escape", "Ted Poley", "", 140, True)
            with mock.patch.object(lyrics, "search", side_effect=OSError):
                self.assertEqual(lyrics.find(*args), {})
            self.assertFalse(cache.exists())            # panne réseau : on réessaiera
            with mock.patch.object(lyrics, "search", return_value=[HIT]) as search:
                self.assertEqual(lyrics.find(*args)["synced"][0], [1.5, "un"])
                lyrics.find(*args)
                search.assert_called_once()
            track.with_suffix(".lrc").write_text("à la main", encoding="utf-8")
            self.assertEqual(lyrics.find(*args), {"plain": "à la main"})

    def test_offline_setting(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(lyrics, "search") as search:
            self.assertEqual(lyrics.find(Path(folder, "a.mp3"), Path(folder, "a.json"), "t", "a", "al", 1, False), {})
            search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
