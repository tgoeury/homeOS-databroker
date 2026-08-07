"""
HomeOS data_broker — modules/collector_loop.py
Boucles de fond qui centralisent la collecte périodique dans la base SQLite
désignée par DATABASE (config.py).

Zigbee2MQTT et Enedis se persistent déjà eux-mêmes en continu :
  - sensor_store.update() écrit à chaque message MQTT reçu.
  - EnedisService._schedule_loop() se planifie tout seul (08h42 + retry/h).
Ce module ne fait donc que ce que le dashboard monolithique faisait avant,
côté callbacks Dash (update_meteo / update_reseau) : météo (10 min), réseau
LAN + NextDNS (60 s), NAS Synology (60 s, throttlé en interne par son TTL).
"""

import logging
import threading
import time

import config as CFG
from modules.data_cache import data_cache
from modules.data_logger import data_logger
from modules.network_scanner import get_local_devices
from modules.nextdns_client import nextdns_client
from modules.synology_client import synology_client
from modules.weather_service import weather_service

logger = logging.getLogger("collector_loop")

_NETWORK_INTERVAL_S = 60
_NAS_INTERVAL_S = 60  # synology_client throttle déjà en interne (TTL + cooldown retry)
# Nombre max d'appareils NextDNS suivis individuellement (les plus bavards) :
# borne le nombre d'appels API par cycle. Cf. _collect_nextdns_per_device().
_MAX_DNS_DEVICES = 12
# Cadence propre à la collecte NextDNS PAR APPAREIL, bien plus lente que la
# boucle réseau : 2 appels HTTPS par appareil, soit 24 requêtes par passe. Les
# métriques portent sur une fenêtre glissante de 24 h — les interroger toutes
# les 60 s produisait 37 000 requêtes par jour pour une valeur qui, par
# construction, ne peut pas bouger de plus de 1/1440ᵉ entre deux passes. Sur un
# RPi 3, le coût dominant est la poignée de main TLS, pas la réponse.
_DNS_DEVICE_INTERVAL_S = 600
_last_dns_device_run = 0.0


def _weather_to_dict(data) -> dict:
    """Sérialise un WeatherData en dict JSON-compatible pour le cache persistant.
    Miroir de callbacks._weather_to_dict côté dashboard monolithique."""
    c = data.current
    return {
        "temperature":   c.temperature,
        "feels_like":    c.feels_like,
        "humidity":      c.humidity,
        "weather_code":  c.weather_code,
        "description":   c.description,
        "wind_speed":    c.wind_speed,
        "pressure":      c.pressure,
        "daily": [
            {"date":         d.date,
             "weather_code": d.weather_code,
             "temp_max":     d.temp_max,
             "temp_min":     d.temp_min}
            for d in data.daily
        ],
        "hourly_times": data.hourly_today.times        if data.hourly_today else [],
        "hourly_temps": data.hourly_today.temperatures if data.hourly_today else [],
    }


def collect_weather_once() -> bool:
    """Récupère la météo OpenMeteo et persiste snapshot + historique. Retourne True si succès."""
    data = weather_service.get(force=True)
    if data is None:
        logger.warning("Weather: fetch échoué")
        return False
    w = _weather_to_dict(data)
    data_cache.write("weather.snapshot", w, source="openmeteo")
    data_logger.log_many([
        ("weather_temperature", w["temperature"],  "°C",   "openmeteo"),
        ("weather_humidity",    w["humidity"],     "%",    "openmeteo"),
        ("weather_wind_speed",  w["wind_speed"],   "km/h", "openmeteo"),
        ("weather_pressure",    w["pressure"],     "hPa",  "openmeteo"),
        ("weather_sky",         w["weather_code"], w.get("description", ""), "openmeteo"),
    ])
    return True


def collect_network_once() -> None:
    """Scan LAN (nmap) + stats NextDNS, persistés dans data_cache."""
    # Les points d'historique du cycle sont accumulés puis écrits en une seule
    # transaction (cf. data_cache.log_many) : jusqu'à 42 appels individuels
    # avant, soit autant de BEGIN/COMMIT sur la microSD d'un RPi 3.
    series: list[tuple] = []

    devices = get_local_devices()
    if devices:
        data_cache.write("network.devices", devices, "devices", "nmap")
        series.append(("network_devices_count", len(devices), "devices", "nmap"))

    _collect_nextdns(series)

    data_logger.log_many(series)


def collect_nextdns_once() -> bool | None:
    """
    Collecte NextDNS seule (bouton « forcer le rafraîchissement » du
    mini-dashboard), sans relancer le scan nmap.
    Retourne None si NextDNS n'est pas configuré, sinon True/False selon que le
    cycle a abouti — contrairement à nmap, les appels API sont synchrones, on
    peut donc rendre un verdict au lieu d'un « rafraîchissement déclenché ».
    """
    series: list[tuple] = []
    ok = _collect_nextdns(series)
    data_logger.log_many(series)
    return ok


def _collect_nextdns(series: list[tuple]) -> bool | None:
    """
    Interroge NextDNS et persiste stats globales + pays + déclinaison par
    appareil. Ajoute ses points d'historique à `series` (écrits par l'appelant).

    Écrit aussi `network.dns.health` à CHAQUE passage, succès ou échec :
      {"ok": bool, "failed": [libellés], "error": str | None}
    C'est le seul témoin de la santé de la collecte, car les clés de données ne
    sont écrites qu'en cas de succès — un échec les laissait simplement en
    place, et le mini-dashboard continuait d'afficher « À JOUR » sur des
    valeurs que le cycle n'avait pas réussi à rafraîchir.

    Retourne None si NextDNS n'est pas configuré, sinon la valeur de `ok`.
    """
    if not nextdns_client.configured():
        return None

    failed: list[str] = []

    status = nextdns_client.get_status()
    if status:
        for metric, unit in (("blocked", "requests"), ("rate", "%"), ("total", "requests")):
            data_cache.write(f"network.dns.{metric}", status[metric], unit, "nextdns")
            series.append((f"network_dns_{metric}", status[metric], unit, "nextdns"))
    else:
        failed.append("statistiques DNS")

    countries = nextdns_client.get_traffic_countries()
    if countries:
        data_cache.write("network.dns.countries", countries, "countries", "nextdns")
    else:
        failed.append("pays de destination")

    dev_ok = _collect_nextdns_per_device(series)
    if dev_ok is False:
        failed.append("détail par appareil")

    # `error` fait foi sur `failed` : une liste vide peut être une réponse
    # légitime de l'API (profil sans trafic sur la fenêtre de 24 h), alors
    # qu'une erreur enregistrée par le client est toujours un échec réel.
    error = nextdns_client.last_error
    ok = error is None and status is not None
    data_cache.write("network.dns.health",
                     {"ok": ok, "failed": failed, "error": error},
                     source="nextdns")
    if not ok:
        logger.warning("NextDNS: collecte incomplète — %s", error or ", ".join(failed))
    return ok


def _collect_nextdns_per_device(series: list[tuple]) -> bool | None:
    """
    Décline les mêmes métriques DNS par appareil : l'API NextDNS accepte un
    filtre `device` sur status et destinations.

    Ne fait rien si la dernière passe date de moins de _DNS_DEVICE_INTERVAL_S :
    2 appels HTTPS par appareil, et on borne en plus à _MAX_DNS_DEVICES
    appareils — les plus bavards — pour qu'un profil qui en verrait des
    dizaines ne sature ni la boucle réseau ni le quota d'API.

    Ajoute ses points d'historique à `series` (le lot est écrit par l'appelant),
    et écrit directement :
      cache   network.dns.devices        → [{id, name, queries, total, blocked, rate}]
              network.dns.countries.<id> → pays de destination de l'appareil

    Retourne None si la passe a été sautée (cadence), True si elle a abouti,
    False si au moins un appel a échoué.
    """
    global _last_dns_device_run
    now = time.time()
    if (now - _last_dns_device_run) < _DNS_DEVICE_INTERVAL_S:
        return None
    _last_dns_device_run = now

    devices = nextdns_client.get_devices()
    if not devices:
        # Échec de l'appel, ou profil sans trafic : seul le client sait trancher.
        return nextdns_client.last_error is None

    ok = True
    enriched = []
    for dev in devices[:_MAX_DNS_DEVICES]:
        dev_id = dev["id"]
        status = nextdns_client.get_status(device=dev_id)
        if status:
            for metric, unit in (("total", "requests"), ("blocked", "requests"), ("rate", "%")):
                series.append((f"network_dns_{metric}_dev_{dev_id}",
                               status[metric], unit, "nextdns"))
        else:
            ok = False
        enriched.append({**dev, **(status or {})})

        countries = nextdns_client.get_traffic_countries(device=dev_id)
        if countries:
            data_cache.write(f"network.dns.countries.{dev_id}", countries, "countries", "nextdns")

    data_cache.write("network.dns.devices", enriched, "devices", "nextdns")
    return ok


def collect_nas_once() -> None:
    """Interroge le NAS Synology (throttlé en interne) et persiste volumes/system."""
    if not synology_client.is_configured():
        return
    data = synology_client.fetch()
    if data:
        data_cache.write("nas.volumes", data.get("volumes", []), source="synology")
        data_cache.write("nas.system",  data.get("system", {}),  source="synology")


def _run_loop(collect, interval_s: float, label: str) -> None:
    """
    Boucle de collecte : appelle `collect` puis dort `interval_s`, indéfiniment.
    Toute exception est journalisée et la boucle continue — un collecteur en
    échec (API injoignable, NAS éteint) ne doit pas emporter son thread avec
    lui, sans quoi la source reste morte jusqu'au redémarrage du service.
    """
    while True:
        try:
            collect()
        except Exception:
            logger.exception("%s: collecte échouée", label)
        time.sleep(interval_s)


def start() -> None:
    """Démarre toutes les boucles de collecte en threads daemon."""
    loops = (
        ("weather", collect_weather_once, max(30, CFG.INTERVAL_WEATHER_MS / 1000)),
        ("network", collect_network_once, _NETWORK_INTERVAL_S),
        ("nas",     collect_nas_once,     _NAS_INTERVAL_S),
    )
    for name, collect, interval_s in loops:
        threading.Thread(
            target=_run_loop, args=(collect, interval_s, name.capitalize()),
            daemon=True, name=f"collector-{name}",
        ).start()
    logger.info("collector_loop: boucles météo/réseau/NAS démarrées")
