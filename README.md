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

- **Un lecteur et trois onglets** (Musique, Flash info, Podcast) : les boutons de chaque contenu sont dans son onglet.
- **Pas de direct :** la pause est une vraie pause. Tu reprends au même endroit, même après avoir rechargé la page ou écouté le flash.
- Rien n'est calculé ni envoyé quand personne n'écoute.
- **Aucune génération automatique.** Un flash ou un podcast n'est généré que si tu le demandes avec son bouton.
- **Un flash info par jour** (météo puis actualités), lancé par son bouton et réécoutable toute la journée. « Régénérer » le refait avec les actualités du moment.
- Les sources du flash se cochent sur la page, parmi les flux de `config.toml` et ceux que tu ajoutes (adresse publique d'un flux RSS ou Atom). Le choix est retenu par le serveur.
- « ⬇ MP3 » télécharge le flash du jour (météo et actualités en un seul fichier) ou le dernier podcast. Les sous-titres y sont en paroles (étiquettes ID3), pour les lecteurs qui les affichent. « ⬇ MP4 » donne le même son sur une image fixe avec une piste de sous-titres, pour les lecteurs vidéo (mpv, Haruna, VLC).
- Sous le podcast, « Sources » donne les liens des pages web qui ont servi à l'écrire. Le texte est généré par une IA et peut contenir des erreurs.
- ⏮ et ⏭ passent au morceau précédent ou suivant, -15 et +15 se déplacent dedans (on peut aussi cliquer ou glisser sur la barre de progression), et l'onglet Musique lance le morceau de ton choix.
- Les paroles des morceaux s'affichent sous le lecteur quand elles existent. Synchronisées, on voit la ligne précédente, la ligne chantée et la suivante, et un clic sur une ligne s'y rend. Elles viennent d'un fichier `.lrc` du même nom que le morceau, sinon de [LRCLIB](https://lrclib.net) : le titre, l'artiste, l'album et la durée lui sont alors envoyés (`online_lyrics = false` pour l'éviter). Si l'artiste du fichier n'a que le texte, une version synchronisée de même durée et dont le texte se retrouve dans le sien est reprise sous un autre nom. Le résultat est gardé dans les données de la radio.
- Pour que le déplacement dans un morceau tombe juste, les MP3 sont envoyés dans un conteneur MP4 (même son, sans réencodage). Ces copies sont faites à la première écoute et gardées dans les données de la radio.
- Seule la musique s'enchaîne : rien d'autre ne démarre sans que tu le demandes.
- Pour le prochain podcast, tu peux choisir un thème dans la liste (l'IA trouve le sujet) ou taper un sujet précis, qui sert tel quel de titre. Sinon, le thème est tiré au hasard.
- La case « Format long » demande un podcast de plus de 30 minutes, plus fouillé (`--format long` de podcast-generator). Sa génération prend plusieurs heures, pendant lesquelles un flash demandé attend son tour ; elle est arrêtée au bout de `long_generation_timeout` secondes (6 h).
  Le nombre de sous-parties par partie (4 par défaut, 10 au plus) se règle sous la case. Sous la case, « Mon plan » permet de donner toi-même les parties (8 au plus) : une question par partie, avec en option des mots-clés de recherche (séparés par des virgules) et ce qu'elle doit expliquer. Il faut alors un sujet précis. Le plan reste enregistré dans le navigateur.
- **Le podcast ne passe jamais tout seul :** un bouton le lance, puis on revient à la musique. Il reste réécoutable jusqu'au suivant.
- Un seul podcast gardé : on peut en générer un nouveau à tout moment, il remplace le précédent, écouté ou non.

## Raspberry Pi pour la radio, PC pour l'IA

Le Pi héberge le site, la musique et les générateurs (recherche, voix, fichiers audio). Seuls les appels au
modèle partent vers le PC. PC éteint, la radio continue avec la musique et les podcasts en réserve ; il n'y a
pas de nouveaux flashs.

### Sur le PC

Ollama reste inchangé ; Tailscale le rend accessible à tes seuls appareils :

```bash
ollama pull gemma4:latest   # flash info
ollama pull gemma4:26b-a4b-it-qat    # podcasts (16 Go)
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

## Prononciation des podcasts

Les voix lisent les mots étrangers avec des sons français (« GitHub », « cyber »). Dans l'onglet Podcast, le bloc
**🔤 Prononciation** liste le lexique : à gauche le mot écrit, à droite la graphie que la voix doit lire. Une étoile
fait un préfixe (`cyber*` vaut pour cybersécurité, cyberattaques…). Les sous-titres gardent le mot d'origine.

- **Enregistrer** garde le lexique dans `data/pronunciations.json` pour les prochains podcasts. Une fois ce fichier créé,
  c'est lui qui sert, à la place de la clé `pronunciations` du fichier de langue de `podcast-generator` (qui n'était
  que le point de départ) ; l'effacer revient à ce point de départ.
- **Refaire l'audio du podcast** enregistre, puis refait seulement l'audio et les sous-titres du dernier podcast avec
  le lexique : son texte ne change pas, ni ses sources, et il reste « écouté » s'il l'était. Cela prend quelques
  secondes et ne demande pas Ollama (PC éteint possible).
- Le fichier `podcast_prononciations.txt` de chaque épisode (dans `podcast-generator`) liste les mots à vérifier.

## Prérequis

- Linux, Python 3.11+, `ffmpeg`
- [Ollama](https://ollama.com) avec `gemma4:latest` (flash info) et `gemma4:26b-a4b-it-qat` (podcasts), sur cette machine ou une autre (voir ci-dessus)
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

## Adresse personnalisée à travers Traefik

Pour une adresse comme `radio.adrien-dev.fr`, avec un Traefik déjà en place sur le Pi (réseau `proxy`,
certificats par défi DNS) :

1. Dans le DNS, faire pointer le nom vers l'adresse **locale** du Pi (ici `192.168.1.20`), sans proxy Cloudflare.
   Pour que Tailscale y accède aussi hors de la maison, annoncer cette adresse depuis le Pi
   (`sudo tailscale set --advertise-routes=192.168.1.20/32`), puis approuver la route dans la console Tailscale.
   Un client Linux doit en plus l'accepter : `sudo tailscale set --accept-routes`.
2. Dans `config.local.toml`, ajouter la passerelle du réseau `proxy`
   (`docker network inspect proxy --format '{{(index .IPAM.Config 0).Gateway}}'`) et le nom d'hôte :

   ```toml
   listen = ["127.0.0.1", "172.18.0.1"]
   allowed_hosts = ["radio.adrien-dev.fr"]
   ```

3. Si le Pi a un pare-feu `ufw`, autoriser ce réseau à joindre la radio :
   `sudo ufw allow from 172.18.0.0/16 to 172.18.0.1 port 8095 proto tcp`
4. Redémarrer la radio, puis lancer le relais : `docker compose -f deploy/docker-compose.yml up -d`

Seuls le réseau local (`192.168.1.0/24`, à adapter) et les appareils Tailscale sont acceptés.

## Lecture automatique

La page lance la lecture à l'ouverture. Si le navigateur la bloque, un appui n'importe où la démarre. Pour
l'autoriser une fois pour toutes : autoriser le son automatique pour ce site dans le navigateur, ou installer
la page sur l'écran d'accueil.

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
