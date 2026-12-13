"""Programmation de la radio : que jouer ensuite, et quand générer."""
import hashlib
import json
import logging
import os
import queue
import random
import shutil
import signal
import subprocess
import threading
import time
import tomllib
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("radio")

MUSIC_EXTENSIONS = {".mp3", ".ogg", ".opus", ".flac", ".m4a"}
KINDS = ("news", "podcast")
ARTISTS = {"news": "News IA", "podcast": "Chronique IA"}


# ---------------------------
# Configuration
# ---------------------------
@dataclass
class Config:
    music_dir: Path
    data_dir: Path
    radio_generator: Path
    podcast_generator: Path
    feeds: list[str]
    articles: int = 8
    lang: str = "fr"
    ollama_host: str = ""           # vide : Ollama de cette machine
    podcast_stock: int = 3          # podcasts d'avance, pour quand Ollama est éteint
    news_max_age: int = 3600
    tracks_between_podcasts: int = 3
    retry_after: int = 600
    generation_timeout: int = 1800
    port: int = 8090
    allowed_hosts: tuple[str, ...] = ()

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
        return cls(**data)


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

    def tags(self, track_id: str) -> dict:
        path = self.tracks[track_id]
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
class Generators:
    """Lance radio-generator et podcast-generator et range leurs fichiers."""

    def __init__(self, config: Config):
        self.config = config
        self.log_dir = config.data_dir / "logs"
        self._process: subprocess.Popen | None = None

    def available(self) -> bool:
        """Ollama répond-il ? La machine qui l'héberge peut être éteinte."""
        host = self.config.ollama_host or os.getenv("OLLAMA_HOST") or "127.0.0.1:11434"
        url = host if "://" in host else f"http://{host}"
        try:
            with urllib.request.urlopen(f"{url.rstrip('/')}/api/version", timeout=3):
                return True
        except (OSError, ValueError):
            return False

    def stop(self) -> None:
        process = self._process
        if process and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)

    def _run(self, project: Path, args: list[str], log_name: str, env: dict | None = None) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self.log_dir / f"{log_name}.log"
        if self.config.ollama_host:
            env = {"OLLAMA_HOST": self.config.ollama_host, **(env or {})}
        with open(log_file, "wb") as out:
            # Priorité basse et groupe de processus dédié pour pouvoir tout arrêter
            self._process = subprocess.Popen(
                ["nice", "-n", "10", "bash", str(project / "run.sh"), *args],
                stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env={**os.environ, **(env or {})}, start_new_session=True,
            )
            try:
                code = self._process.wait(timeout=self.config.generation_timeout)
            except subprocess.TimeoutExpired:
                os.killpg(self._process.pid, signal.SIGKILL)
                self._process.wait()
                raise RuntimeError(f"Génération trop longue, arrêtée (voir {log_file})")
        if code != 0:
            raise RuntimeError(f"Échec de la génération (code {code}, voir {log_file})")

    def _collect(self, project: Path, stem: str, out_dir: Path, label: str) -> dict:
        """Déplace un audio parlé et ses sous-titres, en égalisant le volume."""
        source = project / f"{stem}.wav"
        if not source.exists():
            raise RuntimeError(f"Fichier attendu absent : {source.name}")
        audio = out_dir / f"{stem}.mp3"
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-i", str(source),
             "-af", "loudnorm=I=-16:TP=-1.5", "-ar", "44100", "-b:a", "128k", str(audio)],
            timeout=600,
        )
        if result.returncode != 0:
            shutil.copy(source, audio)
        source.unlink()

        part = {"label": label, "audio": audio.name, "vtt": None}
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

    def news(self, out_dir: Path) -> tuple[str, list[dict]]:
        project = self.config.radio_generator
        self._clear(project, "news", "weather")

        # Le modèle reste chargé entre le flash et la météo
        self._run(project, ["news", " ".join(self.config.feeds), str(self.config.articles)],
                  "news", env={"RADIO_KEEP_ALIVE": "5m"})
        news = self._collect(project, "news", out_dir, "Flash info")

        hour = datetime.now().hour
        forecast = "meteo_demain" if hour >= 18 else "meteo_semaine" if hour >= 10 else "meteo"
        parts = []
        try:
            self._run(project, [forecast], "meteo")
            parts.append(self._collect(project, "weather", out_dir, "Bulletin météo"))
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            log.warning(f"Météo indisponible : {e}")
        parts.append(news)
        return "Flash info", parts

    def podcast(self, out_dir: Path) -> tuple[str, list[dict]]:
        project = self.config.podcast_generator
        self._clear(project, "podcast")
        (project / "podcast_text.txt").unlink(missing_ok=True)

        self._run(project, ["--lang", self.config.lang], "podcast")
        lines = (project / "podcast_text.txt").read_text(encoding="utf-8").splitlines()
        title = lines[1].removeprefix("TOPIC: ").strip() if len(lines) > 1 else "Podcast"
        main = self._collect(project, "podcast", out_dir, "Podcast")
        shutil.move(project / "podcast_text.txt", out_dir / "podcast.txt")

        parts = [main]
        try:
            self._clear(self.config.radio_generator, "announce")
            self._run(self.config.radio_generator, ["podcast", title], "announce")
            parts.insert(0, self._collect(self.config.radio_generator, "announce", out_dir, "Annonce"))
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            log.warning(f"Annonce indisponible : {e}")
        return title, parts


# ---------------------------
# Station
# ---------------------------
class Station:
    def __init__(self, config: Config, library, generators, clock=time.time):
        self.config = config
        self.library = library
        self.generators = generators
        self.clock = clock
        self.segment_dir = config.data_dir / "segments"
        self.state_file = config.data_dir / "state.json"
        self.segment_dir.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()
        # Le flash, court, passe devant un podcast qui attend
        self.jobs: queue.PriorityQueue[tuple[int, str]] = queue.PriorityQueue()
        self.pending: set[str] = set()      # en file ou en cours
        self.running: str | None = None
        self.requested: set[str] = set()    # demandés par un bouton
        self.errors: dict[str, tuple[str, float]] = {}
        self.playing: str | None = None
        self.online = True                  # Ollama joignable
        self.state = self._load_state()

    # --- persistance ---
    def _load_state(self) -> dict:
        state = {"segments": [], "last_news_at": 0, "tracks_since_podcast": 0}
        try:
            state.update(json.loads(self.state_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (ValueError, TypeError) as e:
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

    # --- sélection ---
    def _ready(self, kind: str) -> dict | None:
        """Le plus ancien segment de ce type pas encore écouté et encore valable."""
        for segment in self.state["segments"]:
            if segment["kind"] != kind or segment["heard"]:
                continue
            if kind == "news" and self.clock() - segment["created"] >= self.config.news_max_age:
                continue  # un flash périmé n'est jamais diffusé
            return segment
        return None

    def _segment_item(self, segment: dict) -> dict:
        self.playing = segment["id"]
        self.requested.discard(segment["kind"])
        base = f"/media/segment/{segment['id']}"
        return {
            "type": segment["kind"],
            "id": segment["id"],
            "title": segment["title"],
            "artist": ARTISTS[segment["kind"]],
            "album": "",
            "cover": None,
            "parts": [
                {"label": p["label"], "audio": f"{base}/{p['audio']}",
                 "vtt": f"{base}/{p['vtt']}" if p["vtt"] else None}
                for p in segment["parts"]
            ],
        }

    def next_item(self) -> dict:
        """Appelé par le lecteur : c'est ce qui signale que quelqu'un écoute."""
        with self.lock:
            self._trigger_automatic()

            for kind in KINDS:
                if kind in self.requested and (segment := self._ready(kind)):
                    return self._segment_item(segment)
            if segment := self._ready("news"):
                return self._segment_item(segment)
            podcast = self._ready("podcast")
            if podcast and self.state["tracks_since_podcast"] >= self.config.tracks_between_podcasts:
                return self._segment_item(podcast)

            track_id = self.library.pick()
            if track_id is None:
                return self._segment_item(podcast) if podcast else {"type": "wait"}
            self.playing = track_id
            return {
                "type": "music",
                "id": track_id,
                **self.library.tags(track_id),
                "cover": f"/media/cover/{track_id}",
                "parts": [{"label": "Musique", "audio": f"/media/music/{track_id}", "vtt": None}],
            }

    def done(self, item_id: str) -> None:
        """Le lecteur a terminé (ou passé) un élément."""
        with self.lock:
            if item_id != self.playing:
                return
            self.playing = None
            segment = next((s for s in self.state["segments"] if s["id"] == item_id), None)
            if segment is None:
                self.state["tracks_since_podcast"] += 1
            else:
                segment["heard"] = True
                if segment["kind"] == "podcast":
                    self.state["tracks_since_podcast"] = 0
            self._save_state()

    # --- génération ---
    def _enqueue(self, kind: str) -> None:
        if kind not in self.pending:
            self.pending.add(kind)
            self.jobs.put((KINDS.index(kind), kind))
            log.info(f"Génération demandée : {kind}")

    def refresh_online(self) -> bool:
        """Vérifie qu'Ollama répond. Hors du verrou : l'appel peut durer quelques secondes."""
        online = self.generators.available()
        with self.lock:
            if online != self.online:
                log.info("Ollama joignable" if online else "Ollama injoignable : pas de génération")
                if online:
                    self.errors.clear()  # inutile d'attendre avant de réessayer
            self.online = online
        return online

    def _trigger_automatic(self) -> None:
        if not self.online:
            return
        now = self.clock()
        wanted = {
            "news": now - self.state["last_news_at"] >= self.config.news_max_age,
            "podcast": sum(s["kind"] == "podcast" and not s["heard"]
                           for s in self.state["segments"]) < self.config.podcast_stock,
        }
        for kind in KINDS:
            failed = self.errors.get(kind)
            if wanted[kind] and not (failed and now - failed[1] < self.config.retry_after):
                self._enqueue(kind)

    def request(self, kind: str) -> dict:
        """Demande explicite par un bouton. 'ready' : disponible tout de suite."""
        if kind not in KINDS:
            raise ValueError(f"Type inconnu : {kind}")
        with self.lock:
            self.requested.add(kind)
            segment = self._ready(kind)
            if segment and segment["id"] != self.playing:
                return {"ready": True}
            if not self.online:
                self.requested.discard(kind)
                return {"ready": False, "offline": True}
            self.errors.pop(kind, None)
            self._enqueue(kind)
            return {"ready": False}

    def status(self) -> dict:
        with self.lock:
            return {
                "online": self.online,
                "stock": sum(s["kind"] == "podcast" and not s["heard"] for s in self.state["segments"]),
                "running": self.running,
                "queued": sorted(self.pending - {self.running}),
                "errors": {k: v[0] for k, v in self.errors.items()},
                "ready": {k: self._ready(k) is not None for k in KINDS},
                "requested": sorted(self.requested),
            }

    def run_job(self, kind: str) -> None:
        if not self.refresh_online():
            # Ce n'est pas un échec : on réessaiera quand la machine sera allumée
            with self.lock:
                self.pending.discard(kind)
                self.requested.discard(kind)
            return
        with self.lock:
            self.running = kind
        segment_id = f"{datetime.fromtimestamp(self.clock()):%Y%m%d-%H%M%S}-{kind}-{uuid.uuid4().hex[:6]}"
        out_dir = self.segment_dir / segment_id
        try:
            out_dir.mkdir(parents=True)
            generate = self.generators.news if kind == "news" else self.generators.podcast
            title, parts = generate(out_dir)
            with self.lock:
                now = self.clock()
                # Les anciens segments écoutés ou remplacés sont supprimés
                keep = []
                for old in self.state["segments"]:
                    obsolete = old["kind"] == kind and (old["heard"] or kind == "news")
                    if obsolete and old["id"] != self.playing:
                        shutil.rmtree(self.segment_dir / old["id"], ignore_errors=True)
                    else:
                        keep.append(old)
                keep.append({"id": segment_id, "kind": kind, "title": title, "parts": parts,
                             "created": now, "heard": False})
                self.state["segments"] = keep
                if kind == "news":
                    self.state["last_news_at"] = now
                self.errors.pop(kind, None)
                self._save_state()
            log.info(f"Prêt : {title}")
        except Exception as e:
            log.exception(f"Génération « {kind} » en échec")
            shutil.rmtree(out_dir, ignore_errors=True)
            with self.lock:
                self.errors[kind] = (str(e), self.clock())
                self.requested.discard(kind)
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
