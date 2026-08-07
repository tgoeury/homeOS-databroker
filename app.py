"""
HomeOS data_broker — app.py
Point d'entrée : collecteur de données (MQTT/Z2M, météo, Enedis, réseau,
NextDNS, NAS Synology) centralisé dans la base SQLite désignée par DATABASE
(config.py), avec un mini-dashboard de supervision.

Lancement  : gunicorn app:server -b 0.0.0.0:8060 -w 1 --threads 4 --timeout 300
             (`python app.py` reste possible mais démarre le serveur de
             DÉVELOPPEMENT werkzeug — cf. README, section « Lancement »)
Accès      : http://<host>:<DATA_BROKER_PORT>  (8060 par défaut)

Un SEUL worker gunicorn : ce processus détient les collecteurs (thread MQTT,
boucles météo/réseau/NAS, planificateur Enedis) et l'unique connexion en
écriture à la base. Deux workers dupliqueraient tout le trafic sortant.
"""

import logging
import os
import threading

from dash import Dash

import config as CFG
from version import APP_VERSION

_LOG_LEVEL = getattr(logging, os.environ.get("HOMEOS_LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)

app = Dash(
    __name__,
    title=f"HomeOS Data Broker v{APP_VERSION} — {CFG.HOME_NAME}",
    update_title=None,
    suppress_callback_exceptions=True,
)

from modules.broker_layout import build_layout
app.layout = build_layout()

from modules.broker_callbacks import register_broker_callbacks
register_broker_callbacks()

from dash import Input, Output  # noqa: E402

# Boutons topbar "◂ EXTENDED DASHBOARD" / "MAIN DASHBOARD ▸" : l'URL est
# construite côté client à partir du hostname utilisé pour accéder au broker —
# nécessaire car le LAN y accède par plusieurs IP. Une *_URL renseignée dans
# config.py prime sur le port.
app.clientside_callback(
    """
    function(cfg) {
        function href(target) {
            if (!target) { return '#'; }
            if (target.url) { return target.url; }
            return window.location.protocol + '//' + window.location.hostname + ':' + target.port + '/';
        }
        if (!cfg) { return ['#', '#']; }
        return [href(cfg.extended), href(cfg.main)];
    }
    """,
    Output("btn-open-extended", "href"),
    Output("btn-open-main", "href"),
    Input("links-cfg", "data"),
)

# Horloge tenue côté client : un callback serveur à 1 Hz coûterait ~86 000
# requêtes POST par jour et par onglet ouvert, pour une information que le
# navigateur possède déjà. Sur un RPi 3 avec une tablette murale allumée en
# permanence, c'est le poste de dépense le plus inutile du service.
app.clientside_callback(
    """
    function(n) {
        return new Date().toLocaleTimeString('fr-FR', {hour12: false});
    }
    """,
    Output("broker-clock", "children"),
    Input("interval-clock", "n_intervals"),
)

server = app.server  # WSGI entry point pour gunicorn (app:server)


def _start_collectors() -> None:
    """Démarre MQTT (persistance immédiate par sensor_store) puis les boucles
    météo/réseau/NAS (collector_loop). Enedis se planifie tout seul à l'import."""
    log = logging.getLogger("startup")

    log.info("Démarrage MQTT…")
    try:
        from modules.mqtt_client import mqtt_client
        from modules.sensor_store import sensor_store
        mqtt_client.register(sensor_store.update)
        mqtt_client.start()
        log.info("MQTT démarré (connexion en arrière-plan)")
    except Exception as exc:
        log.warning("MQTT démarrage échoué : %s", exc)

    # Déclenche EnedisService (planificateur démarré à l'import du module).
    from modules.enedis_service import enedis_service  # noqa: F401

    from modules.collector_loop import start as start_collector_loops
    start_collector_loops()

    _purge_history_loop()


def _purge_history_loop() -> None:
    """Purge la table history (> 90 j, hors séries Enedis) au démarrage puis toutes les 24h.
    data_broker est le seul propriétaire/écrivain de la base DATABASE — c'est donc lui qui
    porte cette maintenance (main_dashboard et extended_dashboard ne font que la lire)."""
    log = logging.getLogger("startup")
    try:
        from modules.data_cache import data_cache
        n = data_cache.purge_history()
        log.info("Purge history : %d ligne(s) supprimée(s)", n)
    except Exception as exc:
        log.warning("Purge history échouée : %s", exc)
    timer = threading.Timer(24 * 3600, _purge_history_loop)
    timer.daemon = True
    timer.start()


threading.Thread(target=_start_collectors, daemon=True, name="collectors").start()


if __name__ == "__main__":
    # Le config.py est partagé par les trois services HomeOS : chacun lit SON port.
    # app.run() = serveur de développement werkzeug (d'où son avertissement au
    # démarrage). En production, servir `app:server` avec gunicorn — cf. README.
    logging.info("HomeOS data_broker démarrage — http://%s:%s",
                 CFG.DASH_HOST, CFG.DATA_BROKER_PORT)
    app.run(
        host=CFG.DASH_HOST,
        port=CFG.DATA_BROKER_PORT,
        debug=CFG.DASH_DEBUG,
    )
