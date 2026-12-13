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
- Un podcast passe tous les quelques morceaux. Pendant l'écoute, jusqu'à trois sont préparés d'avance.
- Les boutons « Flash info » et « Nouveau podcast » demandent un segment sans attendre.

## Raspberry Pi pour la radio, PC pour l'IA

Le Pi héberge le site, la musique et les générateurs (recherche, voix, fichiers audio). Seuls les appels au
modèle partent vers le PC. PC éteint, la radio continue avec la musique et les podcasts en réserve ; il n'y a
pas de nouveaux flashs.

### Sur le PC

Ollama reste inchangé ; Tailscale le rend accessible à tes seuls appareils :

```bash
ollama pull gemma3n
sudo tailscale serve --bg --tcp 11434 tcp://127.0.0.1:11434
tailscale ip -4             # l'adresse à reporter sur le Pi
```

Ollama n'a pas de mot de passe : ne jamais l'exposer avec `tailscale funnel` ni sur internet.

### Sur le Pi (Raspberry Pi OS 64 bits, Tailscale installé)

```bash
sudo apt install -y git ffmpeg python3-venv
mkdir -p ~/Projets/radio-web && cd ~/Projets/radio-web
for dépôt in radio-dev radio-generator podcast-generator; do
    git clone https://github.com/AdrienPiechocki/$dépôt.git
done
cd radio-dev
echo 'ollama_host = "http://IP_DU_PC:11434"' > config.local.toml   # l'IP, pas le nom .ts.net
curl http://IP_DU_PC:11434/api/version                             # doit répondre
./run.sh
```

La musique se place dans `~/Musique` sur le Pi, par exemple depuis le PC :
`rsync -av ~/Musique/ utilisateur@pi:Musique/`

Puis, toujours sur le Pi, suivre les sections « Accès par Tailscale » et « Démarrage automatique ».

## Prérequis

- Linux, Python 3.11+, `ffmpeg`
- [Ollama](https://ollama.com) avec `gemma3n`, sur cette machine ou une autre (voir ci-dessus)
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
