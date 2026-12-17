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

    def test_match_prefers_the_timing_most_versions_share(self):
        def version(shift):
            return {**HIT, "syncedLyrics": "\n".join(f"[00:{10 * i + shift:05.2f}] ligne {i}" for i in range(5))}
        late, first, second = version(1.1), version(0.0), version(0.2)
        self.assertIs(lyrics.best_match([late, first, second], "City for Escape", "Ted Poley", 140), first)

    def test_cache_and_local_file(self):
        with tempfile.TemporaryDirectory() as folder:
            track, cache = Path(folder, "a.mp3"), Path(folder, "cache", "a.json")
            args = (track, cache, "City for Escape", "Ted Poley", 140, True)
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
            self.assertEqual(lyrics.find(Path(folder, "a.mp3"), Path(folder, "a.json"), "t", "a", 1, False), {})
            search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
