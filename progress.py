"""Avancement d'une génération, déduit du journal du générateur en cours.

Chaque étape reconnue occupe une plage de la barre, proportionnée aux durées relevées sur le Pi.
Entre deux messages (la voix n'en écrit aucun), la barre avance avec le temps sans sortir de sa plage.
Chaque étape : (début, fin, durée habituelle en secondes, nom affiché)."""
import re

# Les messages du podcast changent avec la langue, pas leur pictogramme
PODCAST_MARK = re.compile(r"\] (?:\n)?(🎯|📋|✍️|🎙️|🔚|🗑️|🔎)([^\n]*)")
PODCAST_STEPS = {"🎯": (1, 2, 5, "Préparation"), "📋": (2, 32, 270, "Plan et documentation"),
                 "🔚": (56, 58, 16, "Conclusion"), "🗑️": (58, 59, 13, "Suppression des redites"),
                 "🔎": (59, 91, 270, "Vérification des faits")}


def _podcast(log: str) -> tuple:
    step, checked = (0, 1, 30, "Choix du sujet"), False
    for mark, text in PODCAST_MARK.findall(log):
        if mark == "✍️":
            found = re.search(r"(\d+)/(\d+)", text)
            if found:
                number, total = int(found[1]), int(found[2])
                step = (32 + 22 * (number - 1) // total, 32 + 22 * number // total, 36,
                        f"Rédaction, partie {number}/{total}")
        elif mark == "🎙️":   # l'introduction, puis la voix après la vérification
            step = (92, 97, 55, "Voix") if checked else (54, 56, 18, "Introduction")
        else:
            step, checked = PODCAST_STEPS[mark], checked or mark == "🔎"
    return step


def _news(log: str) -> tuple:
    selected = re.search(r"Articles sélectionnés : (\d+)", log)
    if not selected:
        return 0, 25, 30, "Lecture des flux"
    total = max(1, int(selected[1]))
    sorted_count = log.count("[INFO] Rubrique ")
    if sorted_count < total:
        return 25 + 10 * sorted_count // total, 35, 12, "Classement des actualités"
    # Les appels au modèle qui suivent le dernier classement : un par dépêche rédigée
    written = log.rsplit("[INFO] Rubrique ", 1)[1].count("HTTP Request: POST")
    if written < total:
        return 35 + 13 * written // total, 48, 15, "Rédaction des dépêches"
    return 48, 70, 40, "Voix"


FIXED_STEPS = {"news-mix": (70, 74, 10, "Mixage"), "meteo": (74, 96, 55, "Bulletin météo"),
               "weather-mix": (96, 99, 10, "Mixage"), "podcast-mix": (97, 99, 15, "Mixage")}


def step_of(stage: str, log: str) -> tuple:
    if stage == "news":
        return _news(log)
    if stage == "podcast":
        return _podcast(log)
    return FIXED_STEPS[stage]
