import tempfile
import unittest
from pathlib import Path

from progress import step_of
from station import Config, Generators


def lines(*messages):
    return "".join(f"2026-12-17 10:00:00,000 [INFO] {m}\n" for m in messages)


class ProgressTest(unittest.TestCase):
    def test_podcast_follows_its_log(self):
        log, previous = [], -1
        for message, label in (("Langue sélectionnée : FR", "Choix du sujet"), ("\n🎯 Topic: le bio\n", "Préparation"),
                               ("📋 Génération du plan...", "Plan et documentation"),
                               ("✍️ Section 1/5 : a", "Rédaction, partie 1/5"),
                               ("✍️ Section 5/5 : e", "Rédaction, partie 5/5"),
                               ("🎙️ Génération de l'intro...", "Introduction"), ("🔚 Fin", "Conclusion"),
                               ("🗑️ Redites", "Suppression des redites"), ("🔎 Faits", "Vérification des faits"),
                               ("🎙️ Génération de l'audio...", "Voix")):
            log.append(message)
            start, end, _, found = step_of("podcast", lines(*log))
            self.assertEqual(found, label)
            self.assertTrue(previous < start < end <= 100, label)
            previous = start

    def test_long_podcast_follows_its_log(self):
        log, previous = [], -1
        for message, label in (("Langue sélectionnée : FR", "Choix du sujet"), ("\n🎯 Topic: le bio\n", "Préparation"),
                               ("🔎 Recherche sur les sujets liés...", "Recherche élargie"),
                               ("📋 Génération du plan...", "Plan"),
                               ("🗂️ Plan détaillé 1/5 : a", "Plan détaillé, partie 1/5"),
                               ("🗂️ Plan détaillé 5/5 : e", "Plan détaillé, partie 5/5"),
                               ("✍️ Section 1/25 : a", "Rédaction, sous-partie 1/25"),
                               ("✍️ Section 25/25 : y", "Rédaction, sous-partie 25/25"),
                               ("🎙️ Génération de l'intro...", "Introduction"), ("🔚 Fin", "Conclusion"),
                               ("🔎 Vérification des faits...", "Vérification des faits"),
                               ("🎙️ Génération de l'audio...", "Voix")):
            log.append(message)
            start, end, _, found = step_of("podcast-long", lines(*log))
            self.assertEqual(found, label)
            self.assertTrue(previous < start < end <= 100, label)
            previous = start

    def test_news_counts_articles(self):
        post = "HTTP Request: POST http://pc/api/chat"
        log = ["Filtre publicitaire : x"]
        self.assertEqual(step_of("news", lines(*log))[3], "Lecture des flux")
        log += ["Articles sélectionnés : 2", post, "Rubrique SANTE : a"]
        self.assertEqual(step_of("news", lines(*log))[::3], (30, "Classement des actualités"))
        log += [post, "Rubrique SOCIETE : b", post]
        self.assertEqual(step_of("news", lines(*log))[::3], (41, "Rédaction des dépêches"))
        log += [post]
        self.assertEqual(step_of("news", lines(*log))[::3], (48, "Voix"))

    def test_generator_reads_the_current_log(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            generators = Generators(Config(music_dir=d, data_dir=d, radio_generator=d, podcast_generator=d, feeds={}))
            self.assertIsNone(generators.progress())
            (d / "run.sh").write_text("echo '2026 [INFO] 📋 plan'\n", encoding="utf-8")
            generators._run(d, [], "podcast")
            self.assertEqual(generators.progress(), {"percent": 2, "step": "Plan et documentation"})
            generators.reset()
            self.assertIsNone(generators.progress())
