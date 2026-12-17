"""Paroles des morceaux : un fichier .lrc à côté du morceau, sinon LRCLIB (https://lrclib.net)."""
import json
import logging
import os
import re
import statistics
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("radio")

API = "https://lrclib.net/api/search"
TOLERANCE = 3                   # secondes : au-delà, c'est un autre montage et les paroles seraient décalées
AGREEMENT = 0.5                 # secondes : écart en deçà duquel deux versions ont le même calage
RETRY_AFTER = 30 * 24 * 3600    # « pas de paroles » est redemandé au bout d'un mois
STAMP = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse_lrc(text: str) -> dict:
    """{"synced": [[secondes, ligne]]} ; sans horodatage, {"plain": texte}."""
    synced, plain = [], []
    for line in text.splitlines():
        stamps = []
        line = line.strip()
        while match := STAMP.match(line):
            stamps.append(int(match[1]) * 60 + float(match[2]))
            line = line[match.end():].strip()
        synced += [[t, line] for t in stamps]
        if not stamps and not re.fullmatch(r"\[[a-z]+:.*\]", line):    # [ar:…] : en-têtes LRC
            plain.append(line)
    if synced:
        return {"synced": sorted(synced, key=lambda cue: cue[0])}
    text = "\n".join(plain).strip()
    return {"plain": text} if text else {}


def words(text: str) -> list[str]:
    """Les mots, sans casse ni ponctuation : « City …for » et « City ...for » sont identiques."""
    return re.findall(r"\w+", unicodedata.normalize("NFKC", text or "").casefold())


def line_times(hit: dict) -> dict:
    """Début de chaque ligne d'une version synchronisée, à sa première apparition."""
    times = {}
    for start, line in parse_lrc(hit.get("syncedLyrics") or "").get("synced", []):
        if text := " ".join(words(line)):
            times.setdefault(text, start)
    return times


def agree(a: dict, b: dict) -> bool:
    """Les lignes communes à deux versions tombent-elles au même moment ?"""
    gaps = [a[line] - b[line] for line in a.keys() & b.keys()]
    return len(gaps) >= 5 and abs(statistics.median(gaps)) <= AGREEMENT


def best_match(hits: list[dict], title: str, artist: str, duration: float) -> dict | None:
    """La version au même titre, du même artiste et de même durée ; synchronisée de préférence, et au calage
    partagé par le plus de versions : n'importe qui peut en déposer une mal calée."""
    good = [h for h in hits
            if (h.get("syncedLyrics") or h.get("plainLyrics"))
            and words(h.get("trackName")) == words(title)
            and (not artist or set(words(artist)) & set(words(h.get("artistName"))))
            and abs((h.get("duration") or 0) - duration) <= TOLERANCE]
    times = [line_times(h) for h in good]
    support = [sum(agree(a, b) for b in times) for a in times]
    best = min(range(len(good)), default=None,
               key=lambda i: (not good[i].get("syncedLyrics"), -support[i], abs(good[i]["duration"] - duration)))
    return None if best is None else good[best]


def search(title: str, artist: str) -> list[dict]:
    query = {"track_name": title, **({"artist_name": artist} if artist else {})}
    request = urllib.request.Request(f"{API}?{urllib.parse.urlencode(query)}", headers={"User-Agent": "radio-dev"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def find(track: Path, cache: Path, title: str, artist: str, duration: float, online: bool) -> dict:
    """Les paroles du morceau, ou {} s'il n'y en a pas."""
    try:
        return parse_lrc(track.with_suffix(".lrc").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log.warning(f"Paroles illisibles pour {track.name} : {e}")
    try:
        found = json.loads(cache.read_text(encoding="utf-8"))
        if found or time.time() - cache.stat().st_mtime < RETRY_AFTER:
            return found
    except (OSError, ValueError):
        pass
    if not online:
        return {}
    try:
        hit = best_match(search(title, artist), title, artist, duration)
    except (OSError, ValueError) as e:
        log.warning(f"Paroles non trouvées pour {track.name} : {e}")
        return {}   # pas de mise en cache : on réessaiera à la prochaine écoute
    found = parse_lrc(hit.get("syncedLyrics") or hit.get("plainLyrics")) if hit else {}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError as e:
        log.warning(f"Paroles non gardées : {e}")
    return found
