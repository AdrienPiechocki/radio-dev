"""Paroles des morceaux : un fichier .lrc à côté du morceau, sinon LRCLIB (https://lrclib.net)."""
import difflib
import json
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("radio")

API = "https://lrclib.net/api"
TOLERANCE = 3                   # secondes : au-delà, c'est un autre montage et les paroles seraient décalées
RETRY_AFTER = 30 * 24 * 3600    # « pas de paroles » est redemandé au bout d'un mois
SAME_TEXT = 0.8                 # part des mots à retrouver pour reconnaître les mêmes paroles
MIN_WORDS = 20                  # en dessous, des mots communs ne prouvent rien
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


def best_match(hits: list[dict], title: str, artist: str, duration: float) -> dict | None:
    """La version au même titre, du même artiste et de même durée ; synchronisée de préférence."""
    good = [h for h in hits
            if (h.get("syncedLyrics") or h.get("plainLyrics"))
            and words(h.get("trackName")) == words(title)
            and (not artist or set(words(artist)) & set(words(h.get("artistName"))))
            and abs((h.get("duration") or 0) - duration) <= TOLERANCE]
    return min(good, key=lambda h: (not h.get("syncedLyrics"), abs(h["duration"] - duration)), default=None)


def synced_elsewhere(hits: list[dict], plain: str, title: str, duration: float) -> dict | None:
    """Une version synchronisée sous un autre nom (la chanteuse plutôt que le compositeur), reconnue à son texte."""
    reference = words(plain)

    def same_text(hit):
        # Ses mots se retrouvent dans l'autre texte, dans l'ordre : celui-ci peut donner la chanson entière
        found = words(hit.get("plainLyrics"))
        blocks = difflib.SequenceMatcher(None, reference, found, autojunk=False).get_matching_blocks()
        return len(found) >= MIN_WORDS and sum(b.size for b in blocks) >= SAME_TEXT * len(found)

    same = [h for h in hits if h.get("syncedLyrics") and same_text(h)]
    return best_match(same, title, "", duration)


def fetch(path: str, query: dict):
    url = f"{API}/{path}?{urllib.parse.urlencode(query)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "radio-dev"}), timeout=15) as response:
        return json.load(response)


def exact(title: str, artist: str, album: str, duration: float) -> dict | None:
    """La fiche qui correspond au morceau, album compris : souvent mieux calée que les autres versions."""
    if not (artist and album):
        return None
    try:
        return fetch("get", {"track_name": title, "artist_name": artist, "album_name": album, "duration": round(duration)})
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def search(title: str, artist: str) -> list[dict]:
    return fetch("search", {"track_name": title, **({"artist_name": artist} if artist else {})})


def lookup(title: str, artist: str, album: str, duration: float) -> dict | None:
    hit = exact(title, artist, album, duration)
    if hit and hit.get("syncedLyrics"):
        return hit
    hit = best_match(search(title, artist), title, artist, duration) or hit
    if hit and artist and hit.get("plainLyrics") and not hit.get("syncedLyrics"):
        return synced_elsewhere(search(title, ""), hit["plainLyrics"], title, duration) or hit
    return hit


def find(track: Path, cache: Path, title: str, artist: str, album: str, duration: float, online: bool) -> dict:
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
        hit = lookup(title, artist, album, duration)
    except (OSError, ValueError) as e:
        log.warning(f"Paroles non trouvées pour {track.name} : {e}")
        return {}   # pas de mise en cache : on réessaiera à la prochaine écoute
    found = parse_lrc((hit or {}).get("syncedLyrics") or (hit or {}).get("plainLyrics") or "")
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(found, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache)
    except OSError as e:
        log.warning(f"Paroles non gardées : {e}")
    return found
