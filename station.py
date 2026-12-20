"""Programmation de la radio : que jouer ensuite, et quand générer."""
import hashlib
import json
import logging
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import threading
import time
import tomllib
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from mutagen import MutagenError
from mutagen.id3 import ID3, SYLT, TIT2, TPE1, USLT, ID3NoHeaderError

import lyrics
from feeds import check_feed
from progress import step_of

log = logging.getLogger("radio")

MUSIC_EXTENSIONS = {".mp3", ".ogg", ".opus", ".flac", ".m4a"}
MAX_ADDED_FEEDS = 20
MAX_LEXICON_WORDS = 500
MAX_LEXICON_CHARS = 80
HISTORY_TRACKS = 100   # morceaux que « précédent » peut remonter
KINDS = ("news", "podcast", "respeak")   # « respeak » : refaire seulement l'audio du dernier podcast
ARTISTS = {"news": "News IA", "podcast": "Chronique IA"}
COVER = Path(__file__).resolve().parent / "web" / "cover.png"


# Sous-parties de chaque partie d'un podcast au format long
DEFAULT_SUBPARTS, MAX_SUBPARTS = 4, 10


# ---------------------------
# Configuration
# ---------------------------
@dataclass
class Config:
    music_dir: Path
    data_dir: Path
    radio_generator: Path
    podcast_generator: Path
    feeds: dict[str, str]           # nom affiché -> adresse du flux RSS
    articles: int = 8
    lang: str = "fr"
    ollama_host: str = ""           # vide : Ollama de cette machine
    loudness: float = -16.0         # niveau cible des paroles, en LUFS (plus bas = plus faible)
    generation_timeout: int = 1800
    long_generation_timeout: int = 21600   # un podcast au format long prend plusieurs heures
    online_lyrics: bool = True     # chercher les paroles des morceaux sur lrclib.net
    port: int = 8090
    allowed_hosts: tuple[str, ...] = ()
    listen: tuple[str, ...] = ("127.0.0.1",)

    @classmethod
    def load(cls, path: Path) -> "Config":
        with open(path, "rb") as f:
            data = tomllib.load(f)
        # Réglages propres à cette machine, hors de git
        local = path.with_name(f"{path.stem}.local.toml")
        if local.is_file():
            with open(local, "rb") as f:
                data.update(tomllib.load(f))
        base = path.resolve().parent
        for key in ("music_dir", "data_dir", "radio_generator", "podcast_generator"):
            value = Path(data[key]).expanduser()
            data[key] = value if value.is_absolute() else (base / value).resolve()
        data["allowed_hosts"] = tuple(data.get("allowed_hosts", ()))
        data["listen"] = tuple(data.get("listen", ("127.0.0.1",)))
        return cls(**data)


def audio_duration(path: Path) -> float:
    """Durée en secondes ; 0 si le fichier est illisible."""
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return float(probe.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.warning(f"Durée illisible pour {path.name} : {e}")
        return 0.0


def join_audio(files: list[Path], target: Path) -> Path | None:
    """Met les fichiers bout à bout, une seule fois : le résultat reste à côté d'eux."""
    if target.is_file():
        return target
    # Fichier temporaire : deux téléchargements simultanés ne se gênent pas
    tmp = target.with_name(f"{uuid.uuid4().hex}.tmp.mp3")
    inputs = [arg for f in files for arg in ("-i", str(f))]
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *inputs,
             "-filter_complex", f"concat=n={len(files)}:v=0:a=1", "-ar", "44100", "-b:a", "128k", str(tmp)],
            timeout=300, check=True,
        )
        os.replace(tmp, target)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning(f"Assemblage impossible : {e}")
        tmp.unlink(missing_ok=True)
        return None
    return target


def seekable(source: Path, cache_dir: Path, key: str) -> Path:
    """Copie MP4 d'un MP3, au son identique : dans un MP3 à débit variable, le navigateur se place à
    plusieurs secondes près, et les paroles ne correspondent plus. En cas d'échec, le fichier d'origine."""
    if source.suffix.lower() != ".mp3":
        return source
    stat = source.stat()
    # Un morceau remplacé donne un autre nom, même si sa date est plus ancienne
    target = cache_dir / f"{key}-{stat.st_mtime_ns}-{stat.st_size}.mp4"
    if target.is_file():
        return target
    tmp = cache_dir / f"{uuid.uuid4().hex}.tmp.mp4"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        for old in cache_dir.glob(f"{key}-*.mp4"):
            old.unlink(missing_ok=True)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
             "-map", "0:a:0", "-c", "copy", "-movflags", "+faststart", str(tmp)],
            timeout=120, check=True,
        )
        os.replace(tmp, target)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning(f"Copie pour le déplacement impossible ({source.name}) : {e}")
        tmp.unlink(missing_ok=True)
        return source
    return target


def read_vtt(path: Path) -> list[tuple[float, str]]:
    """Sous-titres : (début en secondes, texte). Liste vide si le fichier est illisible."""
    try:
        blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning(f"Sous-titres illisibles ({path.name}) : {e}")
        return []
    cues = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines()]
        for i, line in enumerate(lines):
            match = re.match(r"(?:(\d+):)?(\d+):(\d+)[.,](\d+)\s*-->", line)
            if match:
                hours, minutes, seconds, fraction = match.groups()
                start = int(hours or 0) * 3600 + int(minutes) * 60 + float(f"{seconds}.{fraction}")
                cues.append((start, " ".join(lines[i + 1:])))
                break
    return cues


def lrc_time(seconds: float) -> str:
    minutes, centiseconds = divmod(round(seconds * 100), 6000)
    return f"[{minutes:02d}:{centiseconds // 100:02d}.{centiseconds % 100:02d}]"


def tag_audio(audio: Path, target: Path, cues: list[tuple[float, str]], title: str, artist: str) -> Path | None:
    """Copie le MP3 avec ses sous-titres dans les étiquettes ID3, pour les lecteurs qui les affichent."""
    if target.is_file():
        return target
    tmp = target.with_name(f"{uuid.uuid4().hex}.tmp.mp3")
    try:
        shutil.copy(audio, tmp)
        try:
            tags = ID3(tmp)
        except ID3NoHeaderError:
            tags = ID3()
        tags.add(TIT2(encoding=3, text=title))
        tags.add(TPE1(encoding=3, text=artist))
        # Au format LRC : beaucoup de lecteurs ne suivent les paroles que sous cette forme
        tags.add(USLT(encoding=1, lang="fra", desc="", text="\n".join(f"{lrc_time(t)}{text}" for t, text in cues)))
        # La forme synchronisée de la norme, en millisecondes
        tags.add(SYLT(encoding=1, lang="fra", format=2, type=1, desc="",
                      text=[(text, round(t * 1000)) for t, text in cues]))
        tags.save(tmp, v2_version=3)
        os.replace(tmp, target)
    except (OSError, MutagenError) as e:
        log.warning(f"Sous-titres non intégrés : {e}")
        tmp.unlink(missing_ok=True)
        return None
    return target


def srt_time(seconds: float) -> str:
    minutes, milliseconds = divmod(round(seconds * 1000), 60000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{milliseconds // 1000:02d},{milliseconds % 1000:03d}"


def mux_subtitles(audio: Path, target: Path, cues: list[tuple[float, str]], end: float,
                  title: str, artist: str) -> Path | None:
    """Le même son dans une vidéo MP4 à image fixe, avec une vraie piste de sous-titres : les lecteurs
    vidéo l'affichent, ce qu'ils ne font pas avec les paroles d'un MP3."""
    if target.is_file():
        return target
    token = uuid.uuid4().hex
    tmp, srt = target.with_name(f"{token}.tmp.mp4"), target.with_name(f"{token}.tmp.srt")
    # Chaque phrase reste affichée jusqu'à la suivante
    ends = [start for start, _ in cues[1:]] + [max(end, cues[-1][0] + 5)]
    try:
        srt.write_text("\n".join(f"{i}\n{srt_time(start)} --> {srt_time(stop)}\n{text}\n"
                                 for i, ((start, text), stop) in enumerate(zip(cues, ends), 1)), encoding="utf-8")
        # Une vraie piste vidéo, à 2 images par seconde : certains lecteurs n'affichent rien sans elle.
        # La durée est imposée, sinon l'image en boucle ne s'arrête pas.
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
             "-loop", "1", "-framerate", "2", "-i", str(COVER), "-i", str(audio), "-i", str(srt),
             "-map", "0:v", "-map", "1:a", "-map", "2", "-t", f"{end:.3f}",
             "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-pix_fmt", "yuv420p",
             "-c:a", "copy", "-c:s", "mov_text", "-metadata:s:s:0", "language=fra", "-disposition:s:0", "default",
             "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-movflags", "+faststart", str(tmp)],
            timeout=600, check=True,
        )
        os.replace(tmp, target)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning(f"Fichier sous-titré impossible : {e}")
        tmp.unlink(missing_ok=True)
        return None
    finally:
        srt.unlink(missing_ok=True)
    return target


# ---------------------------
# Musique
# ---------------------------
class Library:
    """Les morceaux du dossier musique, tirés dans un ordre aléatoire sans répétition."""

    def __init__(self, music_dir: Path, cover_dir: Path):
        self.music_dir = music_dir
        self.cover_dir = cover_dir
        self.tracks: dict[str, Path] = {}
        self._queue: list[str] = []
        self._durations: dict[str, float] = {}
        self._tags: dict[str, dict] = {}
        self.scan()

    def scan(self) -> None:
        files = (p for p in self.music_dir.rglob("*") if p.suffix.lower() in MUSIC_EXTENSIONS and p.is_file())
        self.tracks = {
            hashlib.sha1(str(p.relative_to(self.music_dir)).encode()).hexdigest()[:16]: p
            for p in files
        }

    def pick(self) -> str | None:
        if not self._queue:
            self.scan()  # prend en compte les morceaux ajoutés depuis
            self._queue = list(self.tracks)
            random.shuffle(self._queue)
        while self._queue:
            track_id = self._queue.pop()
            if track_id in self.tracks and self.tracks[track_id].is_file():
                return track_id
        return None

    def duration(self, track_id: str) -> float:
        if track_id not in self._durations:
            self._durations[track_id] = audio_duration(self.tracks[track_id])
        return self._durations[track_id]

    def catalog(self) -> list[dict]:
        """Tous les morceaux, pour les choisir sur la page. Lent la première fois : un ffprobe par fichier."""
        self.scan()
        ids = list(self.tracks)
        with ThreadPoolExecutor(max_workers=4) as pool:
            tracks = [{"id": i, **tags} for i, tags in zip(ids, pool.map(self.tags, ids))]
        return sorted(tracks, key=lambda t: (t["artist"].lower(), t["album"].lower(), t["title"].lower()))

    def tags(self, track_id: str) -> dict:
        if track_id not in self._tags:
            self._tags[track_id] = self._read_tags(self.tracks[track_id])
        return self._tags[track_id]

    def _read_tags(self, path: Path) -> dict:
        tags = {}
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format_tags:stream_tags", "-of", "json", str(path)],
                capture_output=True, timeout=15, check=True,
            )
            data = json.loads(probe.stdout)
            for source in [*data.get("streams", []), data.get("format", {})]:
                tags.update({k.lower(): v for k, v in source.get("tags", {}).items()})
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            log.warning(f"Tags illisibles pour {path.name} : {e}")
        return {
            "title": tags.get("title") or path.stem,
            "artist": tags.get("artist", ""),
            "album": tags.get("album", ""),
        }

    def cover(self, track_id: str) -> Path | None:
        """Extrait la pochette intégrée au fichier, si elle existe."""
        if track_id not in self.tracks:
            return None
        target = self.cover_dir / f"{track_id}.jpg"
        if not target.exists():
            self.cover_dir.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "quiet", "-y",
                 "-i", str(self.tracks[track_id]), "-an", "-map", "0:v:0", "-frames:v", "1", str(target)],
                timeout=30,
            )
            if result.returncode != 0:
                target.unlink(missing_ok=True)
                return None
        return target


# ---------------------------
# Génération
# ---------------------------
def clean_lexicon(words) -> dict[str, str]:
    """Le lexique de prononciation {mot: graphie à dire} : des textes courts, sans doublon de casse. ValueError sinon."""
    if not isinstance(words, dict):
        raise ValueError("lexique invalide")
    cleaned: dict[str, str] = {}
    for word, said in words.items():
        if not isinstance(word, str) or not isinstance(said, str):
            raise ValueError("lexique invalide")
        word, said = word.strip(), said.strip()
        if not word or not said:
            continue
        if len(word) > MAX_LEXICON_CHARS or len(said) > MAX_LEXICON_CHARS or re.search(r"[\x00-\x1f]", word + said):
            raise ValueError("mot trop long ou illisible")
        cleaned[word] = said
    if len(cleaned) > MAX_LEXICON_WORDS:
        raise ValueError("trop de mots")
    return cleaned


class Cancelled(Exception):
    """Génération annulée par l'utilisateur (ce n'est pas un échec)."""


# Code de sortie de podcast-generator quand les moteurs de recherche refusent l'adresse du serveur
SEARCH_SUSPENDED_CODE = 75
ALERT_LIFETIME = 3600       # secondes pendant lesquelles un avertissement est proposé aux visiteurs


class SearchSuspended(RuntimeError):
    """Podcast annulé par le générateur : sans moteur de recherche, il serait écrit sans sources."""


class Generators:
    """Lance radio-generator et podcast-generator et range leurs fichiers."""

    def __init__(self, config: Config):
        self.config = config
        self.log_dir = config.data_dir / "logs"
        self._process: subprocess.Popen | None = None
        self._cancelled = threading.Event()
        self._stage: str | None = None      # étape en cours, pour la barre de progression
        self._step: tuple = (None, 0.0)     # dernière plage atteinte, et depuis quand

    def progress(self) -> dict | None:
        """Pourcentage et nom de l'étape en cours, ou rien avant le lancement du générateur."""
        stage = self._stage
        if stage is None:
            return None
        log_text = ""
        if stage in ("news", "podcast", "podcast-long"):
            try:
                log_text = (self.log_dir / f"{stage.removesuffix('-long')}.log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        start, end, usual, label = step_of(stage, log_text)
        if self._step[0] != start:
            self._step = (start, time.monotonic())
        done = min(0.95, (time.monotonic() - self._step[1]) / usual)
        return {"percent": int(start + (end - start) * done), "step": label}

    def check_feed(self, url: str) -> str:
        return check_feed(url)

    # --- lexique de prononciation : celui enregistré ici remplace celui du fichier de langue du générateur ---
    @property
    def lexicon_file(self) -> Path:
        return self.config.data_dir / "pronunciations.json"

    def _lexicon_args(self) -> list[str]:
        return ["--lexicon", str(self.lexicon_file.resolve())] if self.lexicon_file.is_file() else []

    def pronunciations(self) -> dict[str, str]:
        base = self.config.podcast_generator / "lang" / f"{self.config.lang}.json"
        for path, key in ((self.lexicon_file, None), (base, "pronunciations")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return clean_lexicon(data[key] if key else data)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return {}

    def save_pronunciations(self, words) -> dict[str, str]:
        cleaned = clean_lexicon(words)
        self.lexicon_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.lexicon_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.lexicon_file)
        return cleaned

    def available(self) -> bool:
        """Ollama répond-il ? Sa machine peut être éteinte."""
        host = self.config.ollama_host or os.getenv("OLLAMA_HOST") or "127.0.0.1:11434"
        url = host if "://" in host else f"http://{host}"
        try:
            with urllib.request.urlopen(f"{url.rstrip('/')}/api/version", timeout=3):
                pass
            return True
        except (OSError, ValueError):
            return False

    def stop(self) -> None:
        process = self._process
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)

    def reset(self) -> None:
        """Avant une nouvelle génération : oublie une annulation précédente."""
        self._cancelled.clear()
        self._stage, self._step = None, (None, 0.0)

    def cancel(self) -> None:
        """Annule la génération en cours : arrête ses processus, _run lève Cancelled."""
        self._cancelled.set()
        self.stop()

    def _run(self, project: Path, args: list[str], log_name: str, env: dict | None = None,
             long: bool = False) -> None:
        timeout = self.config.long_generation_timeout if long else self.config.generation_timeout
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self.log_dir / f"{log_name}.log"
        if self.config.ollama_host:
            env = {"OLLAMA_HOST": self.config.ollama_host, **(env or {})}
        if self._cancelled.is_set():
            raise Cancelled()
        with open(log_file, "wb") as out:
            self._stage = f"{log_name}-long" if long else log_name      # le journal précédent vient d'être vidé
            # Priorité basse et groupe de processus dédié pour pouvoir tout arrêter
            self._process = subprocess.Popen(
                ["nice", "-n", "10", "bash", str(project / "run.sh"), *args],
                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env={**os.environ, **(env or {})}, start_new_session=True,
            )
            try:
                code = self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(self._process.pid, signal.SIGKILL)
                self._process.wait()
                raise RuntimeError(f"Génération trop longue, arrêtée (voir {log_file})")
        if self._cancelled.is_set():
            raise Cancelled()
        if code == SEARCH_SUSPENDED_CODE:
            raise SearchSuspended("Podcast annulé : les moteurs de recherche refusent l'adresse du serveur "
                                  "pour le moment. Réessayez dans quelques heures.")
        if code != 0:
            raise RuntimeError(f"Échec de la génération (code {code}, voir {log_file})")

    def _collect(self, project: Path, stem: str, out_dir: Path, label: str) -> dict:
        """Déplace un audio parlé et ses sous-titres, en égalisant le volume."""
        source = project / f"{stem}.wav"
        if not source.exists():
            raise RuntimeError(f"Fichier attendu absent : {source.name}")
        self._stage = f"{stem}-mix"
        audio = out_dir / f"{stem}.mp3"
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
             "-af", f"loudnorm=I={self.config.loudness}:TP=-1.5", "-ar", "44100", "-b:a", "128k", str(audio)],
            timeout=1800,
        )
        if result.returncode != 0:
            shutil.copy(source, audio)
        source.unlink()

        part = {"label": label, "audio": audio.name, "vtt": None, "duration": audio_duration(audio)}
        subtitles = project / f"{stem}.vtt"
        if subtitles.exists():
            shutil.move(subtitles, out_dir / f"{stem}.vtt")
            part["vtt"] = f"{stem}.vtt"
        return part

    def _clear(self, project: Path, *stems: str) -> None:
        """Supprime les anciennes sorties pour ne jamais les prendre pour des nouvelles."""
        for stem in stems:
            for extension in ("wav", "vtt"):
                (project / f"{stem}.{extension}").unlink(missing_ok=True)

    def news(self, out_dir: Path, feeds: list[str], again: bool = False) -> tuple[str, list[dict]]:
        project = self.config.radio_generator
        self._clear(project, "news", "weather")

        # Le modèle reste chargé entre le flash et la météo
        env = {"RADIO_KEEP_ALIVE": "5m"}
        if again:
            env["RADIO_REPEAT_TODAY"] = "1"   # un flash refait garde les titres du jour
        self._run(project, ["news", " ".join(feeds), str(max(self.config.articles, len(feeds)))],
                  "news", env=env)
        news = self._collect(project, "news", out_dir, "Flash info")

        parts = []
        try:
            self._run(project, ["meteo"], "meteo")
            parts.append(self._collect(project, "weather", out_dir, "Bulletin météo"))
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            log.warning(f"Météo indisponible : {e}")
        parts.append(news)
        return "Flash info", parts

    def themes(self) -> list[str]:
        """Les thèmes du fichier de langue de podcast-generator."""
        path = self.config.podcast_generator / "lang" / f"{self.config.lang}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))["topics"]
        except (OSError, ValueError, KeyError) as e:
            log.warning(f"Liste des thèmes illisible : {e}")
            return []

    def podcast(self, out_dir: Path, subject: str = "", theme: str = "",
                long: bool = False, plan: list[tuple[str, str, str]] = (),
                subparts: int = DEFAULT_SUBPARTS) -> tuple[str, list[dict]]:
        project = self.config.podcast_generator
        self._clear(project, "podcast")
        (project / "podcast_text.txt").unlink(missing_ok=True)
        (project / "podcast_sources.txt").unlink(missing_ok=True)

        # Un sujet précis sert tel quel de titre ; sinon le générateur en trouve un, dans le thème choisi ou au hasard
        choice = [subject] if subject else ["--theme", theme] if theme else []
        if long:
            choice = ["--format", "long", "--subparts", str(subparts), *choice]
        if plan:
            # Le fichier attendu par --plan : « question | mots-clés | explication » par ligne
            self.log_dir.mkdir(parents=True, exist_ok=True)
            plan_file = self.log_dir / "plan.txt"
            plan_file.write_text("".join(" | ".join(part) + "\n" for part in plan), encoding="utf-8")
            choice = ["--plan", str(plan_file.resolve()), *choice]
        self._run(project, ["--lang", self.config.lang, "--debug", *self._lexicon_args(), *choice], "podcast", long=long)
        lines = (project / "podcast_text.txt").read_text(encoding="utf-8").splitlines()
        title = lines[1].removeprefix("TOPIC: ").strip() if len(lines) > 1 else "Podcast"
        main = self._collect(project, "podcast", out_dir, "Podcast")
        shutil.move(project / "podcast_text.txt", out_dir / "podcast.txt")
        sources = project / "podcast_sources.txt"
        if sources.exists():
            shutil.move(sources, out_dir / "sources.txt")

        return title, [main]

    def respeak(self, out_dir: Path, text_file: Path) -> tuple[str, list[dict]]:
        """Refait seulement l'audio et les sous-titres d'un podcast déjà écrit, avec le lexique actuel."""
        project = self.config.podcast_generator
        self._clear(project, "podcast")
        self._run(project, ["--debug", *self._lexicon_args(), "--speak", str(text_file.resolve())], "respeak")
        lines = text_file.read_text(encoding="utf-8").splitlines()
        title = lines[1].removeprefix("TOPIC: ").strip() if len(lines) > 1 else "Podcast"
        main = self._collect(project, "podcast", out_dir, "Podcast")
        shutil.copy(text_file, out_dir / "podcast.txt")
        sources = text_file.with_name("sources.txt")
        if sources.is_file():
            shutil.copy(sources, out_dir / "sources.txt")
        return title, [main]


# Une page dans podcast_sources.txt : son titre, puis son adresse
SOURCE_ENTRY = re.compile(r"^Titre: (.*)\nSource: (https?://\S+)$", re.MULTILINE)


def clean_subject(subject: str) -> str:
    """Une seule ligne, courte, qui ne peut pas passer pour une option de ligne de commande."""
    return " ".join(str(subject).split()).lstrip("- ")[:150]


MAX_PLAN_PARTS = 8


def clean_subparts(value) -> int:
    """Nombre de sous-parties demandé, ramené entre 1 et le maximum ; 3 si la valeur n'est pas un entier."""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_SUBPARTS
    return min(max(value, 1), MAX_SUBPARTS)


def clean_plan(plan) -> list[tuple[str, str, str]]:
    """(question, mots-clés, explication) des parties remplies, chaque champ sur une ligne et sans
    les séparateurs du fichier de plan. Une partie sans question est ignorée."""
    parts = []
    for part in plan if isinstance(plan, list) else []:
        if not isinstance(part, dict):
            continue
        question, keywords, goal = (" ".join(str(part.get(key, "")).replace("|", " ").split())[:limit]
                                    for key, limit in (("question", 300), ("keywords", 200), ("goal", 400)))
        # Saisis avec des virgules, ils partent en mots séparés par des espaces, comme la recherche les attend
        keywords = " ".join(keywords.replace(",", " ").split())
        question = question.lstrip("# ")   # « # » ouvrirait un commentaire
        if question:
            parts.append((question, keywords, goal))
    return parts[:MAX_PLAN_PARTS]


# ---------------------------
# Station
# ---------------------------
class Station:
    """La musique en cours, l'historique, et ce qui se génère. La position de lecture appartient au lecteur.
    La suite ne contient que de la musique : flash et podcast s'écoutent à la demande."""

    def __init__(self, config: Config, library, generators, clock=time.time):
        self.config = config
        self.library = library
        self.generators = generators
        self.clock = clock
        self.segment_dir = config.data_dir / "segments"
        self.state_file = config.data_dir / "state.json"
        self.segment_dir.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()
        self.jobs: queue.PriorityQueue[tuple[int, str]] = queue.PriorityQueue()
        self.pending: set[str] = set()      # en file ou en cours
        self.running: str | None = None
        self.errors: dict[str, str] = {}
        self.alert: dict | None = None      # dernier avertissement à afficher en fenêtre : {id, kind, message, time}
        self.subject = ""                   # sujet précis du podcast en préparation
        self.theme = ""                     # ou thème choisi dans la liste
        self.long = False                   # au format long
        self.plan = []                      # parties choisies pour le format long
        self.subparts = DEFAULT_SUBPARTS    # sous-parties par partie, au format long
        self.again = False                  # le flash en préparation refait celui du jour
        self.online = True                  # Ollama joignable
        self.state = self._load_state()

    # --- persistance ---
    def _load_state(self) -> dict:
        state = {"segments": [], "current": None, "seq": 0, "feeds_off": [], "feeds_added": {},
                 "history": [], "ahead": []}
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
            state.update({k: v for k, v in saved.items() if k in state})
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, AttributeError) as e:
            log.warning(f"État illisible, on repart de zéro : {e}")
        state["segments"] = [s for s in state["segments"] if (self.segment_dir / s["id"]).is_dir()]
        # Restes d'une génération interrompue
        known = {s["id"] for s in state["segments"]}
        for path in self.segment_dir.iterdir():
            if path.is_dir() and path.name not in known:
                shutil.rmtree(path, ignore_errors=True)
        return state

    def _save_state(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_file)

    # --- segments ---
    def _segment(self, segment_id: str) -> dict | None:
        return next((s for s in self.state["segments"] if s["id"] == segment_id), None)

    def _todays_flash(self) -> dict | None:
        today = datetime.fromtimestamp(self.clock()).date()
        return next((s for s in reversed(self.state["segments"])
                     if s["kind"] == "news" and datetime.fromtimestamp(s["created"]).date() == today), None)

    def _segment_item(self, segment: dict) -> dict:
        base = f"/media/segment/{segment['id']}"
        parts = []
        for p in segment["parts"]:
            if not p.get("duration"):
                p["duration"] = audio_duration(self.segment_dir / segment["id"] / p["audio"])
            parts.append({"label": p["label"], "duration": p["duration"], "audio": f"{base}/{p['audio']}",
                          "vtt": f"{base}/{p['vtt']}" if p["vtt"] else None})
        return {"type": segment["kind"], "id": segment["id"], "title": segment["title"],
                "artist": ARTISTS[segment["kind"]], "album": "", "cover": None, "parts": parts}

    def _track_item(self, track_id: str) -> dict | None:
        """Le morceau prêt à être lu, ou rien s'il a disparu ou est illisible."""
        if track_id not in self.library.tracks:
            return None
        duration = self.library.duration(track_id)
        if duration <= 0:
            return None
        return {"type": "music", "id": track_id, **self.library.tags(track_id),
                "cover": f"/media/cover/{track_id}",
                "parts": [{"label": "Musique", "duration": duration,
                           "audio": f"/media/music/{track_id}", "vtt": None}]}

    def lyrics(self, track_id: str) -> dict | None:
        """Paroles d'un morceau ({} s'il n'y en a pas), ou rien si le morceau n'existe pas."""
        path = self.library.tracks.get(track_id)
        if path is None or not path.is_file():
            return None
        tags = self.library.tags(track_id)
        return lyrics.find(path, self.config.data_dir / "lyrics" / f"{track_id}.json", tags["title"], tags["artist"], tags["album"],
                           self.library.duration(track_id), self.config.online_lyrics)

    def music_file(self, track_id: str) -> Path | None:
        """Le fichier à envoyer au lecteur, ou rien si le morceau n'existe pas."""
        path = self.library.tracks.get(track_id)
        if path is None or not path.is_file():
            return None
        return seekable(path, self.config.data_dir / "seekable", track_id)

    def _next_item(self) -> dict | None:
        # Après un retour en arrière, on retrouve d'abord les morceaux qui suivaient
        while self.state["ahead"]:
            item = self._track_item(self.state["ahead"].pop())
            if item:
                return item
        for _ in range(20):  # écarte les fichiers illisibles
            track_id = self.library.pick()
            if track_id is None:
                return None
            item = self._track_item(track_id)
            if item:
                return item
        return None

    # --- musique ---
    def _set_current(self, item: dict, remember: bool = True) -> dict:
        if remember and self.state["current"]:
            self.state["history"] = [*self.state["history"], self.state["current"]["id"]][-HISTORY_TRACKS:]
        self.state["seq"] += 1
        self.state["current"] = {**item, "seq": self.state["seq"]}
        self._save_state()
        return self.state["current"]

    def next_track(self) -> dict:
        with self.lock:
            item = self._next_item()
            return self._set_current(item) if item else {"type": "wait"}

    def previous_track(self) -> dict:
        with self.lock:
            while self.state["history"]:
                item = self._track_item(self.state["history"].pop())
                if item:
                    if self.state["current"]:
                        self.state["ahead"].append(self.state["current"]["id"])
                    return self._set_current(item, remember=False)
            # Rien avant : on reprend le morceau au début
            current = self.state["current"]
            item = current and self._track_item(current["id"])
            return self._set_current(item, remember=False) if item else self.next_track()

    def play_track(self, track_id: str) -> dict | None:
        with self.lock:
            item = self._track_item(track_id)
            if item is None:
                return None
            self.state["ahead"] = []
            return self._set_current(item)

    def current(self, after: int | None = None) -> dict:
        """Le morceau en cours. 'after' : numéro de celui que l'auditeur vient de finir."""
        with self.lock:
            current = self.state["current"]
            if current and after != current["seq"] and current["id"] in self.library.tracks:
                return current
            return self.next_track()

    def replay_flash(self) -> dict | None:
        """Le flash du jour."""
        with self.lock:
            flash = self._todays_flash()
            return self._segment_item(flash) if flash else None

    # --- podcast : écouté à la demande ---
    def _latest_podcast(self) -> dict | None:
        return next((s for s in reversed(self.state["segments"]) if s["kind"] == "podcast"), None)

    def play_podcast(self) -> dict | None:
        with self.lock:
            podcast = self._latest_podcast()
            return self._segment_item(podcast) if podcast else None

    def _podcast_text(self) -> Path | None:
        """Le texte du dernier podcast, de quoi refaire son audio."""
        podcast = self._latest_podcast()
        path = self.segment_dir / podcast["id"] / "podcast.txt" if podcast else None
        return path if path and path.is_file() else None

    def pronunciations(self) -> dict[str, str]:
        return self.generators.pronunciations()

    def set_pronunciations(self, words) -> dict[str, str]:
        """Enregistre le lexique ; ValueError s'il est invalide. Il sert aux prochains podcasts et à « refaire l'audio »."""
        return self.generators.save_pronunciations(words)

    def podcast_sources(self) -> list[dict]:
        """Les pages web données au modèle pour le dernier podcast, chacune une fois."""
        with self.lock:
            podcast = self._latest_podcast()
        if podcast is None:
            return []
        try:
            text = (self.segment_dir / podcast["id"] / "sources.txt").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return []
        # Seules les adresses web deviennent des liens
        pages = {url: title.strip() or url for title, url in SOURCE_ENTRY.findall(text)}
        return [{"title": title, "url": url} for url, title in pages.items()]

    def podcast_heard(self, segment_id: str) -> None:
        with self.lock:
            segment = self._segment(segment_id)
            if segment and segment["kind"] == "podcast":
                segment["heard"] = True
                self._save_state()

    # --- téléchargement ---
    def download(self, kind: str, subtitled: bool = False) -> tuple[Path, str] | None:
        """Le flash du jour ou le dernier podcast en un seul fichier, avec le nom à lui donner :
        un MP3, ou avec `subtitled` un MP4 qui porte une piste de sous-titres."""
        with self.lock:
            segment = {"news": self._todays_flash, "podcast": self._latest_podcast}.get(kind, lambda: None)()
        if segment is None:
            return None
        folder = self.segment_dir / segment["id"]
        files = [folder / p["audio"] for p in segment["parts"]]
        if not all(f.is_file() for f in files):
            return None
        audio = files[0] if len(files) == 1 else join_audio(files, folder / "complet.mp3")
        if audio is None:
            return None
        # Les sous-titres de chaque partie, décalés de la durée des précédentes
        cues, offset = [], 0.0
        for part in segment["parts"]:
            if part["vtt"]:
                cues += [(offset + start, text) for start, text in read_vtt(folder / part["vtt"])]
            offset += part["duration"]
        extension = "mp3"
        if subtitled:
            if not cues:
                return None
            audio = mux_subtitles(audio, folder / "soustitre.mp4", cues, offset, segment["title"], ARTISTS[kind])
            if audio is None:
                return None
            extension = "mp4"
        elif cues:
            tagged = tag_audio(audio, folder / "telechargement.mp3", cues, segment["title"], ARTISTS[kind])
            audio = tagged or audio
        title = f"{datetime.fromtimestamp(segment['created']):%Y-%m-%d}"
        if kind == "podcast":
            title += " " + re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", segment["title"]).strip()
        prefix = "Flash info" if kind == "news" else "Podcast"
        return audio, f"{prefix} {title}.{extension}"

    # --- sources du flash : celles de la configuration, puis celles ajoutées sur la page ---
    def _all_feeds(self) -> dict[str, str]:
        return {**self.state["feeds_added"], **self.config.feeds}

    def feeds(self) -> list[dict]:
        with self.lock:
            off = set(self.state["feeds_off"])
            names = [*self.config.feeds, *(n for n in self.state["feeds_added"] if n not in self.config.feeds)]
            return [{"name": name, "selected": name not in off, "added": name not in self.config.feeds}
                    for name in names]

    def select_feeds(self, names: list) -> bool:
        """Retient les sources cochées. Il en faut au moins une."""
        with self.lock:
            available = [f["name"] for f in self.feeds()]
            if not any(name in names for name in available):
                return False
            # On retient les décochées : un flux ajouté à la configuration est actif d'office
            self.state["feeds_off"] = [name for name in available if name not in names]
            self._save_state()
            return True

    def add_feed(self, url: str, name: str = "") -> None:
        url = url.strip()
        # Le générateur reçoit les adresses séparées par des espaces
        if not url or len(url) > 500 or len(url.split()) != 1:
            raise ValueError("Adresse invalide")
        title = self.generators.check_feed(url)       # hors du verrou : l'appel réseau peut être long
        name = " ".join((name or title or urlsplit(url).hostname or url).split())[:60]
        with self.lock:
            if url in self._all_feeds().values():
                raise ValueError("Ce flux est déjà dans la liste")
            if name in self._all_feeds():
                raise ValueError(f"Le nom « {name} » est déjà pris")
            if len(self.state["feeds_added"]) >= MAX_ADDED_FEEDS:
                raise ValueError(f"Pas plus de {MAX_ADDED_FEEDS} flux ajoutés")
            self.state["feeds_added"][name] = url
            if name in self.state["feeds_off"]:
                self.state["feeds_off"].remove(name)
            self._save_state()

    def remove_feed(self, name: str) -> None:
        """Seuls les flux ajoutés se retirent : ceux de la configuration se décochent."""
        with self.lock:
            if self.state["feeds_added"].pop(name, None) is not None:
                if name not in self.config.feeds and name in self.state["feeds_off"]:
                    self.state["feeds_off"].remove(name)
                self._save_state()

    def _selected_urls(self) -> list[str]:
        with self.lock:
            every = self._all_feeds()
            urls = [every[f["name"]] for f in self.feeds() if f["selected"]]
            # La configuration a pu changer depuis le choix : jamais de flash sans source
            return urls or list(every.values())

    # --- génération : uniquement sur demande ---
    def request(self, kind: str, subject: str = "", theme: str = "", again: bool = False,
                long: bool = False, plan: list | None = None, subparts=DEFAULT_SUBPARTS) -> str:
        if kind not in KINDS:
            raise ValueError(f"Type inconnu : {kind}")
        with self.lock:
            if kind in self.pending:
                return "queued"
            if kind == "news" and self._todays_flash() and not again:
                return "done_today"
            if kind == "respeak":
                # L'audio se refait sans Ollama ; un podcast en préparation remplacera de toute façon l'ancien
                if "podcast" in self.pending:
                    return "busy"
                if self._podcast_text() is None:
                    return "no_podcast"
            elif not self.online:
                return "offline"
            parts = clean_plan(plan) if kind == "podcast" and long else []
            if parts and not clean_subject(subject):
                return "need_subject"       # un plan porte sur un sujet précis
            self.errors.pop(kind, None)
            if kind == "news":
                self.again = self._todays_flash() is not None
            if kind == "podcast":
                self.subject = clean_subject(subject)
                self.theme = theme if theme in self.generators.themes() else ""
                self.long = long
                self.plan = parts
                self.subparts = clean_subparts(subparts)
            self.pending.add(kind)
            self.jobs.put((KINDS.index(kind), kind))
            log.info(f"Génération demandée : {kind}")
            return "queued"

    def cancel(self, kind: str) -> bool:
        """Annule une génération en attente ou en cours. Faux s'il n'y en a pas."""
        if kind not in KINDS:
            raise ValueError(f"Type inconnu : {kind}")
        with self.lock:
            if kind not in self.pending:
                return False
            self.pending.discard(kind)   # une demande en attente sera ignorée par run_job
            if self.running == kind:
                self.generators.cancel()
            log.info(f"Génération annulée : {kind}")
            return True

    def refresh_online(self) -> bool:
        """Vérifie qu'Ollama répond. Hors du verrou : l'appel peut durer quelques secondes."""
        online = self.generators.available()
        with self.lock:
            if online != self.online:
                log.info("Ollama joignable" if online else "Ollama injoignable : pas de génération")
            self.online = online
        return online

    def status(self) -> dict:
        with self.lock:
            latest = self._latest_podcast()
            preparing = "podcast" in self.pending
            return {
                "online": self.online,
                "running": self.running,
                "progress": self.generators.progress() if self.running else None,
                "queued": sorted(self.pending - {self.running}),
                "errors": dict(self.errors),
                # Un avertissement ancien n'a plus de sens pour un visiteur qui arrive
                "alert": self.alert if self.alert and self.clock() - self.alert["time"] < ALERT_LIFETIME else None,
                "flash": self._todays_flash() is not None,
                "podcast": {k: latest[k] for k in ("id", "title", "heard")} if latest else None,
                "subject": (self.subject or self.theme) if preparing else "",
            }

    def run_job(self, kind: str) -> None:
        with self.lock:
            if kind not in self.pending:   # annulée pendant l'attente
                return
        if kind != "respeak" and not self.refresh_online():
            # Ce n'est pas un échec : on pourra redemander quand la machine sera allumée
            with self.lock:
                self.pending.discard(kind)
            return
        with self.lock:
            if kind not in self.pending:   # annulée pendant la vérification
                return
            self.running = kind
            self.generators.reset()
        segment_id = f"{datetime.fromtimestamp(self.clock()):%Y%m%d-%H%M%S}-{'podcast' if kind == 'respeak' else kind}-{uuid.uuid4().hex[:6]}"
        out_dir = self.segment_dir / segment_id
        try:
            out_dir.mkdir(parents=True)
            heard = False
            if kind == "news":
                title, parts = self.generators.news(out_dir, self._selected_urls(), self.again)
            elif kind == "respeak":
                with self.lock:
                    source, latest = self._podcast_text(), self._latest_podcast()
                    heard = bool(latest and latest["heard"])
                if source is None:
                    raise RuntimeError("Aucun podcast dont refaire l'audio")
                title, parts = self.generators.respeak(out_dir, source)
            else:
                title, parts = self.generators.podcast(out_dir, self.subject, self.theme, self.long, self.plan, self.subparts)
            with self.lock:
                # Un seul flash et un seul podcast gardés : le nouveau efface le précédent
                stored = "podcast" if kind == "respeak" else kind   # l'audio refait remplace le podcast
                keep = []
                for old in self.state["segments"]:
                    if old["kind"] == stored:
                        shutil.rmtree(self.segment_dir / old["id"], ignore_errors=True)
                    else:
                        keep.append(old)
                keep.append({"id": segment_id, "kind": stored, "title": title, "parts": parts,
                             "created": self.clock(), "heard": heard})
                self.state["segments"] = keep
                self.errors.pop(kind, None)
                self._save_state()
            log.info(f"Prêt : {title}")
        except Cancelled:
            shutil.rmtree(out_dir, ignore_errors=True)
        except SearchSuspended as e:
            log.warning(f"Génération « {kind} » annulée : {e}")
            shutil.rmtree(out_dir, ignore_errors=True)
            with self.lock:
                self.errors[kind] = str(e)
                # Chaque visiteur du site voit la fenêtre une fois : l'identifiant (l'heure en millisecondes)
                # change à chaque annulation, même après un redémarrage du service
                self.alert = {"id": int(self.clock() * 1000), "kind": kind, "message": str(e), "time": self.clock()}
        except Exception as e:
            log.exception(f"Génération « {kind} » en échec")
            shutil.rmtree(out_dir, ignore_errors=True)
            with self.lock:
                self.errors[kind] = str(e)
        finally:
            with self.lock:
                self.running = None
                self.pending.discard(kind)

    def start_worker(self) -> None:
        self.refresh_online()

        def monitor():
            while True:
                time.sleep(15)
                self.refresh_online()

        threading.Thread(target=monitor, name="ollama", daemon=True).start()

        def loop():
            while True:
                self.run_job(self.jobs.get()[1])  # une seule génération à la fois

        threading.Thread(target=loop, name="generation", daemon=True).start()
