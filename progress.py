"""Avancement d'une génération, déduit du journal du générateur en cours.

Chaque étape reconnue occupe une plage de la barre, proportionnée aux durées relevées sur le Pi.
Entre deux messages (la voix n'en écrit aucun), la barre avance avec le temps sans sortir de sa plage.
Chaque étape : (début, fin, durée habituelle en secondes, nom affiché)."""
import re

# Les messages du podcast changent avec la langue, pas leur pictogramme
PODCAST_MARK = re.compile(r"\] (?:\n)?(🎯|📋|🗂️|✍️|🎙️|🔚|🗑️|🔎)([^\n]*)")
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


def _long_podcast(log: str) -> tuple:
    """Le format long cherche avant de planifier, détaille chaque partie, et dure des heures."""
    step, writing, checked = (0, 1, 30, "Choix du sujet"), False, False
    for mark, text in PODCAST_MARK.findall(log):
        found = re.search(r"(\d+)/(\d+)", text)
        number, total = (int(found[1]), int(found[2])) if found else (1, 1)
        if mark == "🎯":
            step = (1, 2, 5, "Préparation")
        elif mark == "📋":
            step = (5, 7, 90, "Plan")
        elif mark == "🗂️" and found:
            step = (7 + 15 * (number - 1) // total, 7 + 15 * number // total, 270,
                    f"Plan détaillé, partie {number}/{total}")
        elif mark == "✍️" and found:
            writing = True
            step = (22 + 33 * (number - 1) // total, 22 + 33 * number // total, 90,
                    f"Rédaction, sous-partie {number}/{total}")
        elif mark == "🎙️":
            step = (93, 97, 300, "Voix") if checked else (55, 57, 60, "Introduction")
        elif mark == "🔚":
            step = (57, 58, 60, "Conclusion")
        elif mark == "🔎":   # la recherche élargie au début, la vérification à la fin
            checked = writing
            step = (58, 93, 2700, "Vérification des faits") if writing else (2, 5, 60, "Recherche élargie")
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
               "weather-mix": (96, 99, 10, "Mixage"), "podcast-mix": (97, 99, 15, "Mixage"),
               "respeak": (1, 96, 25, "Voix")}


def step_of(stage: str, log: str) -> tuple:
    if stage == "news":
        return _news(log)
    if stage == "podcast":
        return _podcast(log)
    if stage == "podcast-long":
        return _long_podcast(log)
    return FIXED_STEPS[stage]
