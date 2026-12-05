# HomeOS — data_broker

Le **collecteur de données** d'une installation domotique auto-hébergée. Un seul
processus Python qui interroge en continu les capteurs et les services d'un logement —
capteurs Zigbee, météo, consommation électrique, réseau local, DNS, NAS — et écrit tout
dans une base SQLite unique, que les dashboards se contentent ensuite de lire.

Il expose aussi un **mini-dashboard de supervision** : une page qui répond à la seule
question qui compte pour un collecteur — *est-ce que chaque source alimente encore la
base, et depuis quand ?*

Conçu pour tourner en continu sur un Raspberry Pi 3, base sur microSD.

> **Statut** : projet personnel, publié tel quel. Il fonctionne sur mon installation ;
> l'adapter à la vôtre demande de décrire vos pièces et vos capteurs dans `config.py`.

---

## Sommaire

- [Architecture](#architecture)
- [Ce qui est collecté](#ce-qui-est-collecté)
- [La base de données](#la-base-de-données)
- [Le mini-dashboard](#le-mini-dashboard)
- [Installation](#installation)
- [Configuration](#configuration)
- [Lancement](#lancement)
- [Docker](#docker)
- [Intégration continue](#intégration-continue)
- [Structure du code](#structure-du-code)
- [Performances sur Raspberry Pi](#performances-sur-raspberry-pi)
- [Tests](#tests)
- [Vie privée et publication](#vie-privée-et-publication)
- [Limites connues](#limites-connues)

---

## Architecture

HomeOS sépare la **collecte** de l'**affichage**. Trois services indépendants se
partagent une seule base SQLite :

```
   Capteurs Zigbee (MQTT) ─┐
   API Enedis             ─┤
   API OpenMeteo          ─┼──►  data_broker  ──►  data/cache.db
   API NextDNS            ─┤     (le seul à              │
   nmap / NAS Synology    ─┘      sortir du LAN)         │
                              ← ce dépôt                 │
                                        ┌────────────────┴──────────────┐
                                        ▼                               ▼
                                 main_dashboard              extended_dashboard
                                 (temps réel)                (analyse historique)
```

Deux conséquences à retenir :

- **`data_broker` est le seul détenteur des identifiants** des sources externes (jeton
  Enedis, clé NextDNS, compte du NAS). Les dashboards n'en ont aucun : ils lisent une
  base locale. C'est ce qui rend leur publication et leur exposition beaucoup moins
  risquées.
- **`data_broker` est le seul écrivain de la base.** Les dashboards la montent en
  lecture ; lui seul crée le schéma, écrit les mesures et purge l'historique.

Les trois services doivent pointer sur le **même fichier** `cache.db`, et partager le
même `ROOMS` / `ZIGBEE_DEVICES` — c'est `data_broker` qui nomme les séries écrites.

---

## Ce qui est collecté

| Source | Via | Cadence | Écrit dans |
|--------|-----|---------|------------|
| **Zigbee2MQTT** | MQTT `zigbee2mqtt/#` | à chaque message | `sensor.*`, `plant.*`, `window.*` |
| **Météo** | [OpenMeteo](https://open-meteo.com) (sans clé) | 10 min | `weather.snapshot`, `weather_*` |
| **Consommation électrique** | [conso.boris.sh](https://conso.boris.sh) (Enedis) | 1×/jour à 08h42 | `enedis_daily` |
| **Appareils du LAN** | `nmap -sn` | 60 s (cache 120 s) | `network.devices` |
| **DNS** | [NextDNS](https://nextdns.io) API | 60 s, et 10 min par appareil | `network.dns.*` |
| **NAS** | API DSM Synology (File Station) | 1 h | `nas.volumes`, `nas.system` |

Trois types de capteurs Zigbee sont reconnus :

| Type | Modèle | Champs lus |
|------|--------|------------|
| `snzb02p` | Sonoff SNZB-02P | `temperature`, `humidity` |
| `sgs01z` | Vish-tec SGS01Z | `soil_moisture` (humidité du sol des plantes) |
| `snzb04` | Sonoff SNZB-04 | `contact` (fenêtre : `true` = fermée) |

Les messages MQTT *retained* sont **ignorés** : republiés par Zigbee2MQTT au démarrage,
ils peuvent dater d'une session précédente, et seraient horodatés à `now()` — donc pris
pour des relevés frais.

Un appareil qui publie sur MQTT sans être décrit dans `ZIGBEE_DEVICES` est mémorisé mais
pas persisté ; `sensor_store.unmapped_devices()` permet de le retrouver pour le
configurer.

---

## La base de données

Un chemin relatif dans `DATABASE` est résolu **depuis la racine du projet**, pas depuis
le répertoire courant : l'application peut être lancée de n'importe où (systemd,
gunicorn, pytest).

Deux tables principales :

| table | rôle |
|-------|------|
| `cache` | dernière valeur connue par clé — `(key, value, unit, source, updated_at)` |
| `history` | séries temporelles — `(name, ts, source, value, unit)`, clé primaire `(name, ts)` |

`value` est stocké en TEXT (les séries n'accueillent pas que des nombres :
`weather_sky`, `window_*_contact`…), et JSON dans `cache`.

### Écriture *on change*, avec battement de cœur

Écrire un point par message produirait des dizaines de milliers de lignes par jour pour
une valeur qui bouge de 0,1 °C. Deux mécanismes limitent le volume :

- **`log()` / `log_many()`** (météo, réseau, DNS) n'écrivent que si
  `(source, valeur, unité, bucket)` a changé, où `bucket` avance toutes les 30 min.
  Une valeur stable produit donc quand même un point par demi-heure, ce qui garde les
  graphes continus.
- **Fenêtre glissante** (capteurs MQTT, `sensor_store._buf_step`) : trois relevés
  identiques d'affilée ne créent pas trois points — le troisième **déplace** le
  timestamp du deuxième. Un capteur stable occupe deux lignes, pas mille, et le graphe
  montre toujours un segment jusqu'au dernier relevé.

### Purge

Au démarrage puis toutes les 24 h, les lignes de plus de **90 jours** sont supprimées.
Deux séries y échappent : `enedis_daily` et `weather_temperature_daily_mean` — un point
par jour, volume négligeable, et les retélécharger coûterait des appels API.

C'est `data_broker` qui porte cette maintenance, puisqu'il est le seul écrivain.

---

## Le mini-dashboard

Une seule page, sur le port `DATA_BROKER_PORT` (8060 par défaut).

- **Six cartes de statut**, une par source : pastille verte / orange / rouge, état
  (`À JOUR`, `PÉRIMÉ`, `AUCUNE DONNÉE`, `NON CONFIGURÉ`) et date du dernier relevé.
  Chaque seuil de fraîcheur est propre à la cadence de sa source — 5 min pour les
  capteurs Zigbee, 26 h pour Enedis.
  L'ancienneté ne suffit pas à juger une source : ses données ne sont réécrites
  qu'en cas de succès, si bien qu'une collecte ratée les laisse *fraîches* en base.
  NextDNS publie donc en plus, à chaque cycle, un verdict (`network.dns.health`)
  qui donne `DÉGRADÉ` — la collecte a échoué, les valeurs affichées datent d'avant —
  ou `ÉCHEC`, avec la cause en clair.
- **Un bouton « forcer le rafraîchissement »** par source (sauf MQTT, piloté par le
  broker), pour tester une configuration sans attendre le prochain cycle.
- **L'état de la base** : taille du fichier, nombre de lignes, et le détail série par
  série (nombre de points, ancienneté du dernier).

En haut à droite, deux boutons mènent aux dashboards voisins. Leur URL est construite
**côté navigateur** à partir du hostname courant : le même service est joint par
plusieurs adresses sur le LAN, une URL absolue en dur renverrait vers la mauvaise. La
navigation se fait dans le même onglet, et chaque dashboard porte le bouton réciproque —
sur une tablette murale, les onglets ne s'empilent pas.

---

## Installation

Prérequis : Python 3.10+ (testé sur 3.10 et 3.12) et `nmap` pour le scan LAN.

```bash
sudo apt install nmap

git clone <url-du-dépôt> data_broker
cd data_broker

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp config.example.py config.py
$EDITOR config.py          # décrire vos pièces, vos capteurs et vos sources

python app.py              # http://<hôte>:8060
```

Quatre dépendances : `dash`, `gunicorn`, `requests`, `paho-mqtt`.

Le scan `nmap -sn` envoie des pings ICMP, ce qui demande normalement les privilèges
root. Deux options sans lancer le service en root :

```bash
sudo setcap cap_net_raw+ep $(which nmap)
```

ou, à défaut, laisser `NETWORK_SUBNET` configuré : nmap se rabat sur un scan TCP, moins
complet mais fonctionnel.

---

## Configuration

Tout est dans `config.py`, copié depuis `config.example.py`. **`config.py` n'est jamais
versionné** (voir [Vie privée](#vie-privée-et-publication)).

| Clé | Rôle |
|-----|------|
| `HOME_NAME` | nom affiché dans la barre du haut |
| `DATABASE` | chemin de la base SQLite (relatif = depuis la racine du projet) |
| `DASH_HOST`, `DASH_DEBUG` | interface d'écoute, mode debug Dash |
| `DATA_BROKER_PORT`, `MAIN_DASHBOARD_PORT`, `EXTENDED_DASHBOARD_PORT` | ports des trois services |
| `*_URL` | à renseigner seulement si un service tourne sur un autre hôte |
| `GEO_LATITUDE`, `GEO_LONGITUDE`, `GEO_TIMEZONE` | localisation, pour OpenMeteo |
| `INTERVAL_WEATHER_MS`, `INTERVAL_STATUS_MS` | cadence météo, rafraîchissement de la page |
| `MQTT_*` | broker Mosquitto / Zigbee2MQTT |
| `ENEDIS_TOKEN`, `ENEDIS_PRM` | jeton conso.boris.sh et point de livraison |
| `NETWORK_SUBNET` | plage scannée par `nmap -sn` |
| `NEXTDNS_API_KEY`, `NEXTDNS_PROFILE_ID` | compte NextDNS |
| `SYNOLOGY_NAS_*` | NAS Synology (compte non-admin suffisant) |
| `ROOMS` | pièces et capteurs |
| `ZIGBEE_DEVICES` | `friendly_name` Zigbee2MQTT → pièce / plante / fenêtre |

Ce fichier est **partagé par les trois services** : chacun y lit son propre port.
`data_broker` écoute sur `DATA_BROKER_PORT`.

**Laisser une clé vide désactive proprement sa source** : elle s'affiche
`NON CONFIGURÉ` dans le mini-dashboard et aucun appel n'est émis. C'est vrai pour
Enedis, NextDNS et le NAS — on peut donc démarrer avec le seul MQTT et ajouter les
sources une par une.

### Décrire ses capteurs

`ZIGBEE_DEVICES` fait le lien entre le `friendly_name` publié par Zigbee2MQTT et le rôle
de l'appareil :

```python
ZIGBEE_DEVICES = {
    "TH1_bureau":         {"type": "snzb02p", "room":   "bureau"},
    "MOIST1_ficus":       {"type": "sgs01z",  "plant":  "ficus"},
    "OPN1_bureau":        {"type": "snzb04",  "window": "bureau-fenetre-1"},
}
```

Pour trouver un `friendly_name` : l'interface Zigbee2MQTT, MQTT Explorer sur le topic
`zigbee2mqtt/<nom>`, ou la section « découverte » de l'onglet Capteurs des dashboards,
qui liste les appareils vus mais non encore mappés.

`ROOMS` décrit les pièces et les capteurs affichés par les dashboards ; son format
complet est documenté dans `config.example.py`. Un identifiant de pièce commençant par
`ext-` désigne un emplacement extérieur.

### Le compte du NAS Synology

Un compte **non-admin** suffit, avec la seule permission applicative *File Station*.
Les endpoints `SYNO.Core.Storage.*` (santé SMART, température des disques) exigent le
groupe `administrators` et renvoient 402 sinon — c'est un choix assumé : pas de SMART,
mais aucun compte administrateur en clair dans un fichier de configuration.

---

## Lancement

```bash
gunicorn app:server -b 0.0.0.0:8060 -w 1 --threads 4 --timeout 300   # production
python app.py                                                        # développement
HOMEOS_LOG_LEVEL=DEBUG python app.py                                 # logs verbeux
```

### « This is a development server »

`python app.py` appelle `app.run()`, c'est-à-dire le serveur de développement de
Werkzeug — mono-thread, sans limite de taille de requête, non prévu pour tourner en
continu. D'où l'avertissement au démarrage :

```
[INFO] werkzeug — WARNING: This is a development server. Do not use it in a
production deployment. Use a production WSGI server instead.
```

**La correction est de servir l'objet WSGI `app:server` avec gunicorn**, ce que fait
déjà l'image Docker. En installation directe, le plus simple est une unité systemd :

```ini
# /etc/systemd/system/homeos-data-broker.service
[Unit]
Description=HomeOS data_broker
After=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/data_broker
ExecStart=/home/pi/data_broker/.venv/bin/gunicorn app:server \
          -b 0.0.0.0:8060 -w 1 --threads 4 --timeout 300
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now homeos-data-broker
```

**Un seul worker (`-w 1`), obligatoirement.** Ce processus détient le thread MQTT, les
boucles de collecte, le planificateur Enedis et l'unique connexion en écriture à SQLite.
Un second worker dupliquerait tout le trafic sortant et ferait écrire deux processus
dans la même base. La concurrence nécessaire vient de `--threads 4` : le worker `sync`
par défaut ne traite qu'une requête à la fois, et le mini-dashboard interroge le serveur
toutes les 5 secondes.

`DASH_DEBUG = True` est à réserver au développement : il active le rechargement
automatique, qui **relance les collecteurs à chaque modification de fichier**.

---

## Docker

Une image multi-arch (`linux/amd64`, `linux/arm64`) est publiée automatiquement sur
GitHub Container Registry à chaque push — voir [Intégration continue](#intégration-continue) :

```bash
docker run -d --name homeos-data-broker \
  -p 8060:8060 \
  -v $(pwd)/config.py:/app/config.py:ro \
  -v /chemin/partagé/homeos-data:/app/data \
  --cap-add NET_RAW \
  ghcr.io/<utilisateur>/<dépôt>:latest
```

Ou construite localement :

```bash
docker build -t homeos-data-broker .
```

`config.py` et le contenu de `data/` sont exclus de l'image par
[`.dockerignore`](.dockerignore) : ils se montent au lancement.

**`--cap-add NET_RAW`** est nécessaire au scan `nmap -sn` (pings ICMP). L'image pose
déjà `cap_net_raw+ep` sur le binaire, mais la capacité doit aussi être accordée au
conteneur. Sans elle, le scan LAN retourne une liste vide ; le reste fonctionne.

**Le volume `/app/data` doit être le MÊME répertoire hôte** que celui monté dans
`main_dashboard` et `extended_dashboard` — c'est le seul moyen de partager `cache.db`.
Avec le `DATABASE = "data/cache.db"` par défaut, le fichier vit dans le volume monté ;
si vous changez `DATABASE`, veillez à ce que le chemin y reste, sinon la base est perdue
à chaque recréation du conteneur.

**Droits sur le volume.** Le conteneur tourne en `appuser` (uid 1000) : le répertoire
hôte doit lui être accessible en écriture. Sinon, soit on aligne le propriétaire
(`chown 1000:1000 /chemin/partagé/homeos-data`), soit on lance avec
`--user "$(id -u):$(id -g)"`. À défaut, le service démarre mais n'écrit rien, avec un
`DataCache: schéma non créé` dans les logs.

---

## Intégration continue

[`.github/workflows/docker.yml`](.github/workflows/docker.yml) construit et publie
l'image. **Aucun secret à configurer** : `GITHUB_TOKEN` suffit pour `ghcr.io`.

| Événement | Effet |
|-----------|-------|
| push sur `main`/`master` | publie `:latest` et `:<sha court>` |
| tag `v1.2.3` | publie `:1.2.3`, `:1.2`, `:1` et `:latest` |
| pull request | construit les deux architectures et teste, **sans publier** |
| `workflow_dispatch` | comme un push |

Deux jobs, le second dépendant du premier :

1. **`pytest`** — la suite complète. `config.py` est recréé depuis le modèle, puisqu'il
   n'est pas versionné.
2. **`build & push`** — QEMU + Buildx, puis dans l'ordre :
   - build `amd64` chargé localement, pour pouvoir **lancer** l'image ;
   - **test de démarrage** : gunicorn doit répondre 200 ; la page doit contenir le titre
     `HomeOS Data Broker v…` (preuve que `config.py` a été lu) ; les deux boutons de
     navigation doivent être présents dans `/_dash-layout` ; `cache.db` doit avoir été
     créée (sans base inscriptible, le collecteur tournerait à vide en silence) ; et les
     logs ne doivent **pas** contenir l'avertissement `development server`, qui
     signalerait une image servie par Werkzeug ;
   - **contrôle de fuite** : `config.py` absent de l'image et `/app/data` vide ;
   - build multi-arch final et publication.

Le test de démarrage utilise `config.example.py`, dont les identifiants sont vides :
aucune source externe n'est contactée, et le sous-réseau est ramené à `127.0.0.1/32`
pour que nmap n'aille pas explorer le réseau du runner.

Le cache Buildx (`type=gha`) est partagé entre les deux builds : la variante `amd64`
n'est pas reconstruite pour la publication.

Le premier push crée un paquet **privé**. Le rendre public se fait une fois, dans
*Settings → Packages* du dépôt.

Pour un Raspberry Pi en OS 32 bits (Raspberry Pi OS armhf), ajouter `linux/arm/v7` à la
variable `PLATFORMS` en tête de workflow — au prix d'un build QEMU supplémentaire.

---

## Structure du code

```
app.py                        entrée Dash + WSGI (app:server), démarrage des collecteurs
config.example.py             modèle de configuration à copier
modules/
  data_cache.py               accès SQLite — cache, history, purge, statistiques
  sensor_store.py             état des capteurs Zigbee + persistance des messages MQTT
  mqtt_client.py              subscriber Paho, reconnexion automatique
  collector_loop.py           boucles de fond météo / réseau / NAS
  weather_service.py          client OpenMeteo
  enedis_service.py           client conso.boris.sh + planificateur quotidien
  nextdns_client.py           client API NextDNS (global et par appareil)
  network_scanner.py          découverte LAN via nmap -sn
  synology_client.py          client API DSM Synology
  data_logger.py              façade historique vers data_cache
  format_utils.py             formatage d'affichage (octets, anciennetés)
  broker_layout.py            layout du mini-dashboard
  broker_callbacks.py         callbacks du mini-dashboard
  theme.py                    thème : réexporte la charte + constantes propres
  homeos_theme.py             charte graphique homeOS (copie gérée par sync.py)
assets/00-homeos-*.css        charte graphique homeOS (jetons + socle), polices dans fonts/
assets/cyberpunk.css          composants propres (chargé après la charte)
homeos-theme.lock.json        version et empreintes de la copie de la charte
.github/workflows/docker.yml  CI : tests, build multi-arch, publication sur ghcr.io
tests/                        pytest
```

Trois principes utiles à connaître avant de modifier :

**Rien ne bloque au démarrage.** Chaque collecteur vit dans un thread daemon et
journalise ses échecs sans les propager : un NAS éteint, un broker MQTT injoignable ou
une API en panne dégradent une carte de statut, jamais le service. `synology_client` et
`network_scanner` vont plus loin et renvoient immédiatement leur cache, en déclenchant
le rafraîchissement en arrière-plan — un callback Dash ne doit jamais attendre un
`login` + `list_share` + `logout` (jusqu'à 35 s de timeouts cumulés).

**Toutes les écritures passent par `data_cache`.** C'est le seul module qui connaît
SQLite, et il détient une connexion unique protégée par un verrou, réutilisée par tous
les threads (`check_same_thread=False`). Ouvrir une connexion par requête coûtait cher
sur microSD.

**Les créations de schéma sont tolérantes à l'échec.** Les dashboards embarquent une
copie de `data_cache.py` et peuvent monter la base en lecture seule : les
`CREATE … IF NOT EXISTS` échouent alors, sans que ce soit une erreur. Planter à l'import
rendrait le dashboard inutilisable.

---

## Performances sur Raspberry Pi

La cible est un RPi 3 (4 cœurs 1,2 GHz, 1 Go de RAM, base sur microSD). Mesures faites
sur PC de développement avec la base réelle — 51 Mo, 231 000 lignes d'historique,
54 séries. Un RPi 3 est plusieurs fois plus lent ; les rapports, eux, restent valables,
et l'écart se creuse sur microSD où chaque accès aléatoire et chaque commit coûtent bien
davantage.

| | avant | après |
|---|---|---|
| Callback de statut (toutes les 5 s) | 56 ms | **5,6 ms** |
| ↳ dont `get_stats()` | 72 ms | **1,5 ms** |
| Cycle réseau, 40 séries écrites | 6,1 ms | **2,5 ms** |
| Message capteur (température + humidité) | 0,33 ms | **0,26 ms** |
| Horloge de la topbar | 86 400 requêtes/jour/onglet | **0** |

Ce qui a compté, par ordre d'importance :

1. **Ne pas recompter la base toutes les 5 secondes.** `get_stats()` faisait un
   `SELECT name, COUNT(*), MIN(ts), MAX(ts) FROM history GROUP BY name`, soit un
   balayage complet de l'index à chaque rafraîchissement. Il est désormais coupé en
   deux : les bornes temporelles — la seule chose dont dépendent les badges
   `À JOUR / PÉRIMÉ` — sont obtenues par recherches d'index, et les compteurs de lignes,
   qui exigent réellement de tout parcourir, sont mémoïsés 60 s. Ils dérivent de
   quelques lignes par minute : les recalculer douze fois par minute ne servait à rien.

2. **Énumérer les séries par bonds plutôt que par balayage.** SQLite ne sait pas faire
   de *skip scan* pour un `SELECT DISTINCT name` : il parcourt les 231 000 entrées de
   l'index (22 ms) alors que 54 recherches suffisent. Une CTE récursive
   (`MIN(name) WHERE name > précédent`) le fait en **0,09 ms**, et l'écart grandit avec
   la base. Les bornes de chaque série suivent le même principe :
   `ORDER BY ts DESC LIMIT 1`, deux descentes dans l'index, sans lire la table.

3. **Une transaction par événement, pas par valeur.** Un SNZB-02P publie température et
   humidité dans le même message : cela déclenchait quatre transactions SQLite
   (deux `write`, deux `log_raw`). `record_measurements()` n'en fait qu'une — et les
   deux mesures partagent alors exactement le même horodatage. Même logique pour le
   cycle réseau : `log_many()` remplace jusqu'à 40 appels individuels par une
   transaction unique.

4. **Ne pas demander au serveur l'heure qu'il est.** L'horloge de la barre du haut était
   un callback serveur déclenché à 1 Hz — 86 400 requêtes POST par jour et par onglet
   ouvert, pour une information que le navigateur possède déjà. Elle est devenue un
   callback *clientside* : coût serveur nul. Sur une tablette murale allumée en
   permanence, c'était le poste de dépense le plus inutile du service.

5. ~~**Réutiliser les connexions TLS.**~~ *Optimisation retirée.* Une
   `requests.Session` persistante devait épargner au client NextDNS une poignée de
   main TLS par appel — le poste de CPU le plus lourd sur un RPi 3. Mais
   `api.nextdns.io` ferme la connexion après chaque réponse sans l'annoncer :
   urllib3 remettait au pool une socket morte, et la requête suivante échouait sur
   `('Connection aborted.', OSError(5, 'Input/output error'))`. Un appel sur deux
   perdu, pour une économie qui n'avait de toute façon pas lieu. Le pool est
   désormais vidé après chaque appel (cf. `modules/nextdns_client.py`).

6. **Ralentir ce qui n'a pas besoin d'être rapide.** Les métriques NextDNS par appareil
   (2 appels HTTPS × 12 appareils) étaient relevées toutes les 60 s, alors qu'elles
   portent sur une fenêtre glissante de 24 h : par construction, elles ne peuvent pas
   bouger de plus de 1/1440ᵉ entre deux passes. Cadence portée à 10 min, soit **85 % de
   requêtes en moins** sans perte d'information.

7. **Index couvrant `(name, ts, value)`**, en plus de `(name, ts)`. Les lectures des
   dashboards sont toutes de la forme « valeurs d'une série sur une fenêtre de temps » ;
   sans lui, SQLite va chercher `value` ligne par ligne dans la table, autant d'accès
   aléatoires — ce qui domine le coût sur microSD. Coût : ~25 % de taille de base en
   plus. Pour revenir en arrière : `DROP INDEX idx_history_name_ts_value;`

Le levier restant est en amont du code : certains capteurs écrivent beaucoup plus que
d'autres (79 000 points en 30 jours pour une hygrométrie, contre 2 000 pour une autre
pièce). Un seuil de variation minimale avant enregistrement réduirait le volume d'un
ordre de grandeur — et allégerait du même coup les trois services.

---

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

197 tests, sans réseau ni base réelle : les clients HTTP sont mockés, et les tests de
persistance tournent sur une `DataCache` temporaire (`tmp_path`).

---

## Vie privée et publication

Ce dépôt décrit un logement réel, et **`data_broker` est le service le plus sensible des
trois** : c'est le seul à détenir des secrets en clair. Ce qui ne doit jamais être
commité est listé dans [`.gitignore`](.gitignore) :

- **`config.py`** — jeton Enedis, clé d'API NextDNS, mot de passe du compte DSM,
  coordonnées GPS du logement, nom des pièces et `friendly_name` des appareils Zigbee.
  Partir de `config.example.py`, qui ne contient que des exemples génériques.
- **`data/`** — `cache.db`, soit tout l'historique du logement : températures pièce par
  pièce, consommation électrique, appareils vus sur le LAN. Le motif est présent sous
  les deux formes (`data` et `data/`) car dans un déploiement où `data` est un lien
  symbolique vers un répertoire partagé, git committerait le lien — donc un chemin
  absolu contenant le nom d'utilisateur.

Aucune donnée personnelle n'est codée en dur dans le code versionné : tout vient de
`config.py`. La CI le vérifie sur l'image publiée à chaque build.

Si vous avez déjà commité `config.py`, le retirer du dernier commit **ne suffit pas** :
il reste dans l'historique, et les jetons doivent être considérés comme compromis.
Révoquez-les (NextDNS : *Account → API* ; Enedis : régénérer le jeton sur
conso.boris.sh ; NAS : changer le mot de passe du compte DSM) avant de publier.

---

## Limites connues

- **Pas de santé SMART du NAS** — le compte non-admin utilisé n'a pas accès aux
  endpoints `SYNO.Core.Storage.*`. Il faudrait un compte administrateur dédié.
- **Duplication entre services** — `data_cache.py` est recopié dans les trois services
  HomeOS. Il gagnerait à devenir un paquet partagé ; en l'état, toute modification doit
  être répercutée à la main. (Le style, lui, vient de la charte homeOS commune,
  `SmartHome/[prod] homeos_theme`, propagée par son `sync.py`.)
- **Statistiques par série mémoïsées 60 s** — le nombre de lignes affiché dans le
  mini-dashboard peut avoir jusqu'à une minute de retard. Les états de fraîcheur, eux,
  sont toujours calculés en direct.
- **Le scan nmap dépend des privilèges** — sans `cap_net_raw` (ou `--cap-add NET_RAW`),
  la découverte LAN est incomplète ou vide, sans que ce soit signalé autrement que par
  un compteur d'appareils à zéro.
- **Un seul broker MQTT**, sans TLS ni authentification mutuelle : le service est prévu
  pour un LAN de confiance.
