"""Vérification d'un flux RSS ajouté depuis la page, avant que la radio ne le télécharge chaque jour."""
import ipaddress
import socket
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

MAX_BYTES = 3_000_000
TIMEOUT = 15


def check_address(url: str) -> None:
    """Uniquement le web public : la page ne doit pas servir à atteindre le réseau local."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("L'adresse doit commencer par http:// ou https://")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ValueError("Site introuvable")
    if not all(ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos):
        raise ValueError("Les adresses du réseau local sont refusées")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        check_address(newurl)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def _download(url: str) -> bytes:
    opener = urllib.request.build_opener(_CheckedRedirect)
    request = urllib.request.Request(url, headers={"User-Agent": "radio-generator/1.0"})
    with opener.open(request, timeout=TIMEOUT) as response:
        return response.read(MAX_BYTES)


def _local_name(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def check_feed(url: str) -> str:
    """Retourne le titre du flux (éventuellement vide). ValueError si l'adresse ne convient pas."""
    check_address(url)
    try:
        content = _download(url)
    except (OSError, ValueError) as e:
        raise ValueError(f"Flux inaccessible : {e}")
    try:
        root = ET.fromstring(content)
    except (ET.ParseError, LookupError, ValueError):
        root = None
    if root is None or _local_name(root) not in ("rss", "feed", "RDF"):
        raise ValueError("Cette adresse n'est pas un flux RSS")
    if not any(_local_name(e) in ("item", "entry") for e in root.iter()):
        raise ValueError("Ce flux ne contient aucun article")
    channel = next((e for e in root if _local_name(e) == "channel"), root)
    return next((e.text or "" for e in channel if _local_name(e) == "title"), "").strip()
