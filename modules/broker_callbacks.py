"""
HomeOS data_broker — modules/broker_callbacks.py
Callbacks du mini-dashboard de supervision : statut par source + stats DB.
"""

import time
from datetime import date

from dash import Input, Output, callback, html

from modules import collector_loop
from modules.data_cache import data_cache
from modules.enedis_service import enedis_service
from modules.format_utils import fmt_age, fmt_bytes
from modules.mqtt_client import mqtt_client
from modules.nextdns_client import nextdns_client
from modules.synology_client import synology_client
from modules.theme import CP, FONT_MONO

# Ancienneté max acceptée avant "PÉRIMÉ", par source (secondes) — cadences propres
# à chaque collecteur (cf. collector_loop.py), pas la règle 1h de main_dashboard.
# Enedis n'y figure pas : il se juge en jours calendaires, cf. _enedis_state().
_FRESH_THRESHOLD_S = {
    "mqtt":     300,          # capteurs Zigbee : quelques secondes à quelques minutes
    "weather":  900,          # boucle 10 min + marge
    "network":  180,          # boucle 60 s + marge
    "nextdns":  180,          # boucle 60 s + marge
    "synology": 2 * 3600,     # TTL 1 h + marge
}


def _cache_age(key: str) -> float | None:
    entry = data_cache.read(key)
    if not entry:
        return None
    return time.time() - entry["updated_at"]


def _series_newest_ts(stats: dict, prefixes: tuple[str, ...]) -> float | None:
    newest = None
    for s in stats["series"]:
        if s["name"].startswith(prefixes):
            newest = s["newest_ts"] if newest is None else max(newest, s["newest_ts"])
    return newest


def _series_newest_age(stats: dict, prefixes: tuple[str, ...]) -> float | None:
    newest = _series_newest_ts(stats, prefixes)
    return (time.time() - newest) if newest is not None else None


def _tri_state(age: float | None, threshold: float) -> tuple[str, str]:
    """Retourne (label, couleur) pour une ancienneté donnée."""
    if age is None:
        return "AUCUNE DONNÉE", CP["red"]
    if age <= threshold:
        return "À JOUR", CP["green"]
    return "PÉRIMÉ", CP["orange"]


def _enedis_state(newest_ts: float | None) -> tuple[str, str, str]:
    """
    Verdict Enedis, jugé en jours calendaires et non en secondes écoulées.

    Les points enedis_daily sont horodatés à midi local du jour mesuré, et le
    fetch quotidien du matin ne rapporte que des journées closes : la donnée la
    plus récente disponible est donc toujours celle de la veille. Une règle en
    heures faisait basculer le badge en PÉRIMÉ chaque après-midi (veille à midi
    = plus de 26 h) alors que la collecte était parfaitement à jour.

    Veille ou mieux → À JOUR ; au-delà, il manque au moins une journée.
    """
    if newest_ts is None:
        return "AUCUNE DONNÉE", CP["red"], "Aucune donnée"
    last_day = date.fromtimestamp(newest_ts)
    lag = (date.today() - last_day).days
    detail = f"Dernier jour : {last_day:%d/%m}"
    if lag <= 0:
        return "À JOUR", CP["green"], f"{detail} (aujourd'hui)"
    if lag == 1:
        return "À JOUR", CP["green"], f"{detail} (hier)"
    return "PÉRIMÉ", CP["orange"], f"{detail} — il y a {lag} jours"


def _not_configured() -> tuple[str, str, str]:
    return "NON CONFIGURÉ", CP["text_dim"], "—"


def _apply_health(entry: dict | None, age: float | None, max_age: float,
                  label: str, color: str, detail: str) -> tuple[str, str, str]:
    """
    Surcharge (label, couleur, détail) quand la dernière collecte d'une source
    a échoué — cf. la clé `*.health` écrite à chaque cycle par collector_loop.

    Une source ne peut pas être jugée sur la seule ancienneté de ses données :
    celles-ci ne sont réécrites qu'en cas de succès, si bien qu'un échec partiel
    laisse des valeurs fraîches en base et faisait afficher « À JOUR » sur un
    cycle en erreur. `ok=False` donne donc :
      ÉCHEC    (rouge)  — aucune donnée exploitable en base
      DÉGRADÉ  (orange) — la collecte a échoué, les données affichées datent d'avant

    Un verdict lui-même plus vieux que `max_age` est ignoré : plus aucun cycle
    n'a tourné depuis (service redémarré, boucle morte), et c'est alors
    l'ancienneté des données — PÉRIMÉ — qui décrit le mieux la situation.
    """
    if not entry or (time.time() - entry["updated_at"]) > max_age:
        return label, color, detail
    health = entry.get("value")
    if not isinstance(health, dict) or health.get("ok", True):
        return label, color, detail
    reason = health.get("error") or ", ".join(health.get("failed", [])) or "cause inconnue"
    if age is None:
        return "ÉCHEC", CP["red"], f"Erreur : {reason}"
    return "DÉGRADÉ", CP["orange"], f"Erreur : {reason} · données d'il y a {fmt_age(age)}"


_SOURCE_IDS = ["mqtt", "weather", "enedis", "network", "nextdns", "synology"]

# Bouton « forcer le rafraîchissement » → (collecte, source de l'erreur détaillée).
# MQTT n'y figure pas : il est piloté par le broker, il n'y a rien à aller chercher.
# NextDNS a sa propre entrée plutôt que la collecte réseau complète : ses appels
# API sont synchrones (le scan nmap, lui, part dans un thread), le bouton peut
# donc rendre un vrai verdict au lieu d'un « rafraîchissement déclenché ».
_REFRESH_ACTIONS = {
    "weather":  (lambda: collector_loop.collect_weather_once(), lambda: None),
    "enedis":   (lambda: enedis_service.fetch_missing(),        lambda: enedis_service.last_error),
    "network":  (lambda: collector_loop.collect_network_once(), lambda: None),
    "nextdns":  (lambda: collector_loop.collect_nextdns_once(), lambda: nextdns_client.last_error),
    "synology": (lambda: collector_loop.collect_nas_once(),     lambda: None),
}


def _make_refresh_handler(collect, last_error):
    """
    Fabrique le callback d'un bouton de rafraîchissement.

    La collecte renvoie True/False quand elle sait conclure (météo, Enedis,
    NextDNS), et None quand elle est asynchrone (le scan nmap et le fetch NAS
    partent dans un thread) — d'où les trois messages possibles. `last_error`
    fournit le détail de l'échec propre à la source, quand elle en tient un.
    """
    def _handler(_n):
        result = collect()
        if result is None:
            return "Rafraîchissement déclenché"
        if result:
            return "Rafraîchissement OK"
        detail = last_error()
        return f"Échec : {detail}" if detail else "Échec du rafraîchissement"
    return _handler


def register_broker_callbacks() -> None:
    # L'horloge est tenue par un callback CLIENTSIDE (cf. app.py) : elle ne
    # dépend que de l'heure du navigateur, et un aller-retour serveur par
    # seconde n'a pas sa place sur un RPi 3.

    # ── Rafraîchissement manuel ────────────────────────────────────────────────
    # Les cinq boutons ne diffèrent que par la fonction de collecte appelée :
    # les callbacks sont donc générés, plutôt que recopiés cinq fois.
    for source_id, (collect, last_error) in _REFRESH_ACTIONS.items():
        callback(
            Output(f"src-detail-{source_id}", "children", allow_duplicate=True),
            Input(f"src-refresh-{source_id}", "n_clicks"),
            prevent_initial_call=True,
        )(_make_refresh_handler(collect, last_error))

    # ── Statut des sources + stats DB ─────────────────────────────────────────

    @callback(
        [Output(f"src-dot-{sid}", "style") for sid in _SOURCE_IDS] +
        [Output(f"src-state-{sid}", "children") for sid in _SOURCE_IDS] +
        [Output(f"src-detail-{sid}", "children") for sid in _SOURCE_IDS] +
        [
            Output("db-size", "children"),
            Output("db-cache-rows", "children"),
            Output("db-history-rows", "children"),
            Output("db-series-count", "children"),
            Output("db-series-table", "children"),
        ],
        Input("interval-status", "n_intervals"),
    )
    def _update_status(_n):
        stats = data_cache.get_stats()

        # MQTT / Zigbee2MQTT
        mqtt_age = _series_newest_age(stats, ("sensor_", "plant_", "window_"))
        if not mqtt_client.is_connected():
            mqtt_label, mqtt_color, mqtt_detail = "DÉCONNECTÉ", CP["red"], "Broker MQTT injoignable"
        else:
            label, color = _tri_state(mqtt_age, _FRESH_THRESHOLD_S["mqtt"])
            mqtt_label, mqtt_color = f"CONNECTÉ · {label}", color
            mqtt_detail = f"Dernier relevé il y a {fmt_age(mqtt_age)}" if mqtt_age is not None else "Aucun relevé reçu"

        # Météo
        w_age = _cache_age("weather.snapshot")
        w_label, w_color = _tri_state(w_age, _FRESH_THRESHOLD_S["weather"])
        w_detail = f"Dernier fetch il y a {fmt_age(w_age)}" if w_age is not None else "Aucun fetch réussi"

        # Enedis
        e_label, e_color, e_detail = _enedis_state(_series_newest_ts(stats, ("enedis_daily",)))
        if enedis_service.last_error:
            e_detail = f"Erreur : {enedis_service.last_error}"

        # Réseau (nmap)
        n_age = _cache_age("network.devices")
        n_label, n_color = _tri_state(n_age, _FRESH_THRESHOLD_S["network"])
        n_entry = data_cache.read("network.devices")
        n_count = len(n_entry["value"]) if n_entry else 0
        n_detail = f"{n_count} appareil(s) · il y a {fmt_age(n_age)}" if n_age is not None else "Aucun scan"

        # NextDNS
        if not nextdns_client.configured():
            d_label, d_color, d_detail = _not_configured()
        else:
            d_age = _cache_age("network.dns.blocked")
            d_label, d_color = _tri_state(d_age, _FRESH_THRESHOLD_S["nextdns"])
            d_detail = f"Dernier fetch il y a {fmt_age(d_age)}" if d_age is not None else "Aucun fetch"
            # L'ancienneté seule ne suffit pas : une collecte peut échouer sur
            # un endroit précis (les pays de destination, p. ex.) en laissant
            # network.dns.blocked tout frais — le badge affichait alors « À JOUR »
            # alors que le cycle venait de se solder par une erreur.
            d_label, d_color, d_detail = _apply_health(
                data_cache.read("network.dns.health"), d_age,
                _FRESH_THRESHOLD_S["nextdns"], d_label, d_color, d_detail)

        # Synology NAS
        if not synology_client.is_configured():
            s_label, s_color, s_detail = _not_configured()
        else:
            s_age = _cache_age("nas.system")
            s_label, s_color = _tri_state(s_age, _FRESH_THRESHOLD_S["synology"])
            s_detail = f"Dernier fetch il y a {fmt_age(s_age)}" if s_age is not None else "Aucun fetch"

        results = {
            "mqtt":     (mqtt_label, mqtt_color, mqtt_detail),
            "weather":  (w_label, w_color, w_detail),
            "enedis":   (e_label, e_color, e_detail),
            "network":  (n_label, n_color, n_detail),
            "nextdns":  (d_label, d_color, d_detail),
            "synology": (s_label, s_color, s_detail),
        }

        dots    = [{"width": "10px", "height": "10px", "borderRadius": "50%",
                    "background": results[sid][1]} for sid in _SOURCE_IDS]
        states  = [html.Span(results[sid][0], style={"color": results[sid][1]})
                   for sid in _SOURCE_IDS]
        details = [results[sid][2] for sid in _SOURCE_IDS]

        # Stats DB
        series_rows = []
        for s in stats["series"][:30]:
            age = time.time() - s["newest_ts"]
            series_rows.append(html.Div([
                html.Span(s["name"], style={"fontFamily": FONT_MONO, "fontSize": "12px",
                                             "color": CP["cyan"], "flex": "1"}),
                html.Span(str(s["rows"]), style={"fontFamily": FONT_MONO, "fontSize": "12px",
                                                  "color": CP["text_dim"], "minWidth": "70px"}),
                html.Span(fmt_age(age) + " ago", style={"fontFamily": FONT_MONO, "fontSize": "12px",
                                                          "color": CP["text_dim"], "minWidth": "90px",
                                                          "textAlign": "right"}),
            ], style={"display": "flex", "gap": "12px", "padding": "4px 0",
                      "borderBottom": "1px solid rgba(0,229,255,0.06)"}))
        series_table = html.Div(series_rows) if series_rows else html.Div(
            "Aucune série enregistrée pour l'instant.",
            style={"color": CP["text_dim"], "fontFamily": FONT_MONO, "fontSize": "13px"},
        )

        return (
            *dots, *states, *details,
            fmt_bytes(stats["db_size_bytes"]),
            str(stats["cache_rows"]),
            str(stats["history_rows"]),
            str(len(stats["series"])),
            series_table,
        )

