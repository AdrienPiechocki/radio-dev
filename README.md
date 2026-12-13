# radio-dev

Radio personnelle : ta musique, entrecoupée de flashs info, de météo et de podcasts écrits par une IA locale.

Il utilise deux autres projets, à placer à côté de celui-ci :
[radio-generator](https://github.com/AdrienPiechocki/radio-generator) et
[podcast-generator](https://github.com/AdrienPiechocki/podcast-generator).

```
radio-web/
├── radio-dev/          # ce dépôt
├── radio-generator/
└── podcast-generator/
```

## Fonctionnement

- Rien n'est généré tant que tu n'écoutes pas.
- À l'écoute, la musique démarre tout de suite et la génération se fait en arrière-plan, une à la fois.
- Un flash info (météo puis actualités) est régénéré quand le précédent a plus d'une heure. Un flash périmé n'est jamais diffusé.
- Un podcast passe tous les quelques morceaux, et le suivant est préparé dès que le précédent a été écouté.
- Les boutons « Flash info » et « Nouveau podcast » demandent un segment sans attendre.

## Prérequis

- Linux, Python 3.11+, `ffmpeg`
- [Ollama](https://ollama.com) en marche, avec `ollama pull gemma3n`
- Une connexion internet (actualités, météo, recherche et voix `edge-tts`)

## Lancement

```bash
./run.sh            # puis http://127.0.0.1:8090
```

Réglages dans `config.toml` : dossier de musique, flux RSS, fréquences, port.

## Accès par Tailscale

Le serveur n'écoute que sur `127.0.0.1`. Pour y accéder depuis tes appareils, en HTTPS et sans rien exposer sur internet :

```bash
sudo tailscale serve --bg 8090
tailscale serve status      # affiche l'adresse https://<machine>.<tailnet>.ts.net
```

Ne pas utiliser `tailscale funnel`, qui rendrait la radio publique.

## Démarrage automatique

```bash
mkdir -p ~/.config/systemd/user
cp radio.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now radio
loginctl enable-linger      # pour qu'elle tourne sans session ouverte
```

Journaux : `journalctl --user -u radio -f`, et `data/logs/` pour chaque génération.

## Tests

```bash
./run.sh            # une fois, pour créer .venv
.venv/bin/python -m unittest discover tests
```
