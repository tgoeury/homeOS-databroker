"""
HomeOS data_broker — config.example.py
══════════════════════════════════════════════════════════════
Fichier modèle — copier en config.py et remplir les valeurs.
    cp config.example.py config.py
config.py est ignoré par git (.gitignore racine, motif "config.py").

Ce collecteur est le SEUL processus qui doit détenir les identifiants des
sources externes (MQTT, Enedis, NextDNS, NAS Synology). Il écrit dans la base
SQLite désignée par DATABASE ci-dessous — main_dashboard et extended_dashboard
ne font que la lire, et doivent pointer sur le même fichier.
══════════════════════════════════════════════════════════════
"""

# ── Identité du logement (affichage du mini-dashboard) ────────
HOME_NAME = "Mon Appartement"

# ── Localisation géographique (météo OpenMeteo) ───────────────
GEO_LATITUDE  = 48.8566
GEO_LONGITUDE = 2.3522
GEO_TIMEZONE  = "Europe/Paris"

# ── Base de données SQLite ─────────────────────────────────────
# Chemin relatif → résolu depuis la racine du projet (pas le répertoire courant).
# Doit désigner le MÊME fichier que celui lu par main_dashboard et
# extended_dashboard (cf. le volume /app/data partagé, voir Dockerfile).
DATABASE = "data/cache.db"

# ── Serveur Dash (mini-dashboard de supervision) ──────────────
DASH_HOST  = "0.0.0.0"
DASH_DEBUG = False

# ── Ports des services HomeOS ─────────────────────────────────
# Ce fichier est partagé par les trois services de l'écosystème : chacun lit SON
# port ici. data_broker écoute donc sur DATA_BROKER_PORT.
# Les boutons topbar "◂ EXTENDED DASHBOARD" et "MAIN DASHBOARD ▸" construisent
# leur URL côté client à partir du hostname utilisé pour accéder au broker.
# Renseigner *_URL pour forcer une adresse complète (service sur un autre hôte).
DATA_BROKER_PORT        = 8060   # port d'écoute de CE service
DATA_BROKER_URL         = ""   # ex. "http://192.168.1.10:8060/" — laisser vide sinon
MAIN_DASHBOARD_PORT     = 8050
MAIN_DASHBOARD_URL      = ""   # ex. "http://192.168.1.10:8050/" — laisser vide sinon
EXTENDED_DASHBOARD_PORT = 8070
EXTENDED_DASHBOARD_URL  = ""   # ex. "http://192.168.1.10:8070/" — laisser vide sinon

# ── Intervalles de rafraîchissement (millisecondes) ───────────
INTERVAL_WEATHER_MS  = 600_000   # 10 min — OpenMeteo
INTERVAL_STATUS_MS   = 5_000     # 5 s — rafraîchissement du mini-dashboard

# ── MQTT / Zigbee2MQTT ─────────────────────────────────────────
MQTT_BROKER_HOST = "localhost"
MQTT_BROKER_PORT = 1883
MQTT_USERNAME    = ""
MQTT_PASSWORD    = ""

# ── Enedis (conso.boris.sh) ────────────────────────────────────
# Laisser vide désactive proprement la source : elle s'affiche « NON CONFIGURÉ »
# dans le mini-dashboard et aucun appel n'est émis. Il en va de même pour
# NextDNS et le NAS ci-dessous.
ENEDIS_TOKEN = ""        # jeton Bearer conso.boris.sh
ENEDIS_PRM   = ""        # Point de Livraison (PDL) — 14 chiffres

# ── Réseau local (scan nmap) ───────────────────────────────────
NETWORK_SUBNET = "192.168.1.0/24"

# ── NextDNS ───────────────────────────────────────────────────
NEXTDNS_API_KEY    = ""  # nextdns.io → Account → API
NEXTDNS_PROFILE_ID = ""

# ── NAS Synology (File Station, compte non-admin) ─────────────
SYNOLOGY_NAS_HOST     = "192.168.1.20"
SYNOLOGY_NAS_PORT     = 5001
SYNOLOGY_NAS_USER     = ""
SYNOLOGY_NAS_PASSWORD = ""
SYNOLOGY_NAS_TTL      = 3600

# ── Pièces et capteurs Zigbee (doit correspondre aux autres apps) ─
# Voir main_dashboard/config.example.py pour le format complet de ROOMS.
ROOMS = [
    ("salon",  "Salon",  "cyan",  []),
    ("bureau", "Bureau", "green", []),
]

# device Zigbee2MQTT → pièce / plante / fenêtre
ZIGBEE_DEVICES = {
    # "friendly_name": {"room": "salon", "type": "snzb02p"},
    # "plante-salon":  {"plant": "plante-salon"},
    # "fenetre-salon": {"window": "salon"},
}
