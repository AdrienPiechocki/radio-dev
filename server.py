"""Serveur web de la radio. Écoute en local par défaut : l'accès distant passe par Tailscale."""
import logging
import os
import signal
import sys
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from waitress import serve

from station import Config, Generators, Library, Station

ROOT = Path(__file__).resolve().parent
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def create_app(station: Station) -> Flask:
    app = Flask(__name__, static_folder=None)
    config = station.config

    @app.before_request
    def guard():
        # Refuse les noms d'hôte inattendus (rebinding DNS)
        host = request.host.rsplit(":", 1)[0]
        if not (host in LOCAL_HOSTS or host in config.allowed_hosts or host.endswith(".ts.net")):
            abort(403)
        # Un autre site ne peut pas ajouter cet en-tête : protège contre le CSRF
        if request.method == "POST" and request.headers.get("X-Radio") != "1":
            abort(403)

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    def index():
        return send_from_directory(ROOT / "web", "index.html")

    @app.get("/icon.svg")
    def icon():
        return send_from_directory(ROOT / "web", "icon.svg")

    @app.get("/manifest.json")
    def manifest():
        return send_from_directory(ROOT / "web", "manifest.json", mimetype="application/manifest+json")

    @app.post("/api/current")
    def current():
        return jsonify(station.current(request.args.get("after", type=int)))

    @app.get("/api/tracks")
    def tracks():
        return jsonify(station.library.catalog())

    @app.post("/api/music/next")
    def next_track():
        return jsonify(station.next_track())

    @app.post("/api/music/previous")
    def previous_track():
        return jsonify(station.previous_track())

    @app.post("/api/music/play/<track_id>")
    def play_track(track_id):
        item = station.play_track(track_id)
        if item is None:
            abort(404)
        return jsonify(item)

    @app.get("/api/lyrics/<track_id>")
    def lyrics(track_id):
        found = station.lyrics(track_id)
        if found is None:
            abort(404)
        return jsonify(found)

    @app.post("/api/flash")
    def flash():
        item = station.replay_flash()
        if item is None:
            abort(404)
        return jsonify(item)

    @app.get("/api/feeds")
    def feeds():
        return jsonify(station.feeds())

    @app.post("/api/feeds")
    def select_feeds():
        body = request.get_json(silent=True)
        names = body.get("selected") if isinstance(body, dict) else None
        if not isinstance(names, list) or not station.select_feeds(names):
            abort(400)
        return jsonify(station.feeds())

    @app.post("/api/feeds/add")
    def add_feed():
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        try:
            station.add_feed(str(body.get("url", "")), str(body.get("name", "")))
        except ValueError as e:
            return jsonify(error=str(e)), 400
        return jsonify(station.feeds())

    @app.post("/api/feeds/remove")
    def remove_feed():
        body = request.get_json(silent=True)
        station.remove_feed(str(body.get("name", "")) if isinstance(body, dict) else "")
        return jsonify(station.feeds())

    @app.get("/api/themes")
    def themes():
        return jsonify(station.generators.themes())

    @app.post("/api/podcast")
    def podcast():
        item = station.play_podcast()
        if item is None:
            abort(404)
        return jsonify(item)

    @app.get("/api/pronunciations")
    def pronunciations():
        return jsonify(words=station.pronunciations())

    # POST : la protection contre le CSRF ne vérifie l'en-tête que pour cette méthode
    @app.post("/api/pronunciations")
    def set_pronunciations():
        body = request.get_json(silent=True)
        try:
            return jsonify(words=station.set_pronunciations(body.get("words") if isinstance(body, dict) else None))
        except ValueError:
            abort(400)

    @app.get("/api/podcast/sources")
    def podcast_sources():
        return jsonify(sources=station.podcast_sources())

    @app.post("/api/podcast/heard/<segment_id>")
    def podcast_heard(segment_id):
        station.podcast_heard(segment_id)
        return jsonify(ok=True)

    @app.post("/api/cancel/<kind>")
    def cancel(kind):
        try:
            return jsonify(cancelled=station.cancel(kind))
        except ValueError:
            abort(404)

    @app.post("/api/request/<kind>")
    def ask(kind):
        try:
            body = request.get_json(silent=True)
            body = body if isinstance(body, dict) else {}
            return jsonify(result=station.request(kind, body.get("subject", ""), body.get("theme", ""),
                                                  body.get("again") is True, body.get("long") is True,
                                                  body.get("plan"), body.get("subparts")))
        except ValueError:
            abort(404)

    @app.get("/api/status")
    def status():
        return jsonify(station.status())

    @app.get("/download/<kind>")
    def download(kind):
        found = station.download(kind, subtitled=request.args.get("format") == "mp4")
        if found is None:
            abort(404)
        path, name = found
        return send_file(path, as_attachment=True, download_name=name)

    @app.get("/media/segment/<segment_id>/<name>")
    def segment(segment_id, name):
        if not name.endswith((".mp3", ".vtt")):
            abort(404)
        # send_from_directory refuse toute sortie du dossier
        return send_from_directory(station.segment_dir, f"{segment_id}/{name}", conditional=True)

    @app.get("/media/music/<track_id>")
    def music(track_id):
        path = station.music_file(track_id)
        if path is None:
            abort(404)
        return send_file(path, conditional=True, mimetype="audio/mp4" if path.suffix == ".mp4" else None)

    @app.get("/media/cover/<track_id>")
    def cover(track_id):
        path = station.library.cover(track_id)
        if path is None:
            abort(404)
        return send_file(path, conditional=True)

    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)
    log = logging.getLogger("radio")
    config = Config.load(Path(os.getenv("RADIO_CONFIG", ROOT / "config.toml")))

    for project in (config.radio_generator, config.podcast_generator):
        if not (project / "run.sh").is_file():
            sys.exit(f"Générateur introuvable : {project}")

    library = Library(config.music_dir, config.data_dir / "covers")
    if not library.tracks:
        log.warning(f"Aucune musique dans {config.music_dir}")
    generators = Generators(config)
    station = Station(config, library, generators)
    station.start_worker()

    def stop(*_):
        generators.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    listen = " ".join(f"{address}:{config.port}" for address in config.listen)
    log.info(f"Radio sur {listen} ({len(library.tracks)} morceaux)")
    serve(create_app(station), listen=listen, threads=8)


if __name__ == "__main__":
    main()
