"""
HomeOS — modules/nextdns_client.py
Client NextDNS API : stats DNS 24 h, pays de destination du trafic.
Singleton `nextdns_client` partagé par les callbacks.

Endpoints utilisés (NextDNS REST API v1) :
  GET /profiles/{id}/analytics/status?from=-24h[&device=<id>]
  GET /profiles/{id}/analytics/destinations?type=countries&from=-24h[&device=<id>]
  GET /profiles/{id}/analytics/devices?from=-24h

Granularité : l'API expose les MÊMES métriques globalement et par appareil — le
paramètre `device=<id>` filtre status et destinations. get_devices() énumère les
appareils vus sur la fenêtre (id opaque NextDNS + nom affiché + volume), ce qui
permet à l'onglet Réseau des dashboards de basculer global ⇄ par appareil.

Transport : api.nextdns.io ne supporte PAS la réutilisation de connexion — une
socket rendue au pool est déjà morte et fait échouer la requête suivante. Le
pool est donc vidé après chaque appel (cf. _get), et les appels sont sérialisés
par un verrou, la session étant partagée entre le thread collecteur et les
threads de callbacks Dash.
"""

import logging
import threading
import time

import requests
from requests.adapters import HTTPAdapter, Retry

import config

logger = logging.getLogger(__name__)

# Politique de retransmission montée sur la session (cf. NextDNSClient.__init__).
# Toutes les requêtes de ce client sont des GET, donc idempotentes : urllib3 peut
# les rejouer sans risque, y compris quand l'échec survient APRÈS l'envoi.
_RETRY = Retry(
    total=3,
    backoff_factor=0.5,               # 0 s, 0,5 s, 1 s entre les tentatives
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset({"GET"}),
    raise_on_status=False,            # laisse raise_for_status() décider
)

# (connect, read) plutôt qu'un budget global : la poignée de main doit échouer
# vite si l'API est injoignable, alors que la lecture d'analytics/destinations
# (jusqu'à 200 lignes) mérite plus de marge, poignée de main TLS comprise —
# celle-ci est refaite à chaque appel, faute de connexion réutilisable.
_TIMEOUT = (5, 15)


class NextDNSClient:
    """
    Client léger pour l'API REST NextDNS v1.

    Implémente un cache en mémoire avec TTL de 60 s pour éviter de surcharger
    l'API lors des rafraîchissements fréquents du dashboard.
    Si NEXTDNS_API_KEY ou NEXTDNS_PROFILE_ID sont vides dans config.py,
    toutes les méthodes retournent None / [] sans effectuer de requête.

    Les échecs sont mémorisés PAR ENDPOINT (cf. last_error) : un appelant peut
    ainsi distinguer « l'API n'a rien à me donner » de « l'appel a échoué »,
    distinction que le seul retour None/[] ne permettait pas.
    """
    BASE = "https://api.nextdns.io"
    TTL  = 60  # secondes de cache en mémoire

    def __init__(self):
        self._cache: dict = {}
        # Endpoints actuellement en échec : {path: message}. Une entrée est
        # posée à chaque échec et retirée dès que le même endpoint répond.
        self._errors: dict[str, str] = {}
        # Sérialise les appels : requests.Session (et son pool de connexions)
        # n'est PAS thread-safe, or ce client est appelé à la fois par le thread
        # collector-network et par les threads de callbacks Dash (bouton
        # « forcer le rafraîchissement »). Deux threads empruntant la même
        # connexion du pool produisent exactement le
        # « ('Connection aborted.', OSError(5, 'Input/output error')) » observé.
        # Le verrou protège du même coup _cache et _errors, et fait bénéficier
        # le second appelant du cache TTL plutôt que d'une requête en double.
        self._lock = threading.Lock()
        # La session porte l'adaptateur de retransmission et les réglages
        # communs — mais PAS de connexion réutilisée d'un appel à l'autre :
        # cf. la fermeture du pool dans _get().
        self._session = requests.Session()
        # Filet de sécurité pour les aléas réseau réels (RPi en Wi-Fi, box qui
        # renumérote, 5xx passagers de l'API). Sans adaptateur monté,
        # max_retries vaut 0 et la moindre coupure remonte telle quelle.
        self._session.mount("https://", HTTPAdapter(max_retries=_RETRY))

    def configured(self) -> bool:
        """Retourne True si les clés NextDNS sont renseignées dans config.py."""
        return bool(config.NEXTDNS_API_KEY and config.NEXTDNS_PROFILE_ID)

    @property
    def last_error(self) -> str | None:
        """
        Résumé des endpoints actuellement en échec, ou None si le dernier appel
        de chacun a abouti. Sert au mini-dashboard à ne pas afficher « À JOUR »
        sur une collecte qui a partiellement échoué.
        """
        with self._lock:
            if not self._errors:
                return None
            return " · ".join(f"{path.rsplit('/', 1)[-1]} : {msg}"
                              for path, msg in sorted(self._errors.items()))

    def _get(self, path: str, params: dict | None = None):
        if not self.configured():
            return None
        cache_key = (path, str(sorted((params or {}).items())))
        with self._lock:
            entry = self._cache.get(cache_key)
            if entry and time.time() - entry["ts"] < self.TTL:
                return entry["data"]
            try:
                r = self._session.get(
                    f"{self.BASE}/profiles/{config.NEXTDNS_PROFILE_ID}/{path}",
                    params=params,
                    headers={"X-Api-Key": config.NEXTDNS_API_KEY},
                    timeout=_TIMEOUT,
                )
                r.raise_for_status()
                data = r.json()
            except requests.HTTPError as e:
                self._errors[path] = f"HTTP {e.response.status_code}"
                logger.error("NextDNS HTTP %s %s : %s", e.response.status_code, path, e)
                return None
            except Exception as e:
                self._errors[path] = str(e)
                logger.error("NextDNS %s : %s", path, e)
                return None
            finally:
                # api.nextdns.io ferme la connexion TCP après CHAQUE réponse,
                # sans l'annoncer par un en-tête `Connection: close` (testé :
                # github.com et open-meteo.com, eux, acceptent la réutilisation).
                # urllib3 remet donc dans son pool une socket déjà morte, et la
                # requête SUIVANTE part dedans :
                #   ('Connection aborted.', OSError(5, 'Input/output error'))
                # D'où l'échec d'un appel sur deux — analytics/status passait,
                # analytics/destinations juste derrière échouait. Vider le pool
                # après chaque appel garantit une connexion neuve à chaque fois.
                # Le coût est une poignée de main TLS par appel, mais elle avait
                # déjà lieu : une connexion fermée n'économise rien.
                self._session.close()
            self._cache[cache_key] = {"data": data, "ts": time.time()}
            self._errors.pop(path, None)
            return data

    @staticmethod
    def _scope(params: dict, device: str | None) -> dict:
        """Ajoute le filtre `device` aux paramètres si un appareil est ciblé."""
        return {**params, "device": device} if device else params

    # ── Statistiques, globales ou pour un appareil ────────────────────────────

    def get_status(self, device: str | None = None) -> dict | None:
        """Retourne {total, blocked, rate} pour les dernières 24 h.

        L'API retourne une liste d'objets {"status": str, "queries": int}.
        On somme toutes les entrées pour le total et on isole "blocked".
        device : id NextDNS d'un appareil (cf. get_devices) ; None = tout le profil.
        """
        data = self._get("analytics/status", self._scope({"from": "-24h"}, device))
        if not data:
            return None
        rows    = data.get("data", [])
        total   = sum(r.get("queries", 0) for r in rows)
        blocked = sum(r.get("queries", 0) for r in rows if r.get("status") == "blocked")
        rate    = round(blocked / total * 100, 1) if total > 0 else 0.0
        return {"total": total, "blocked": blocked, "rate": rate}

    # ── Appareils vus par NextDNS ─────────────────────────────────────────────

    def get_devices(self) -> list:
        """
        Retourne [{id, name, queries}, …] triés par volume décroissant : les
        appareils ayant émis des requêtes DNS sur les dernières 24 h.
        `id` est l'identifiant opaque NextDNS à repasser en paramètre `device`.
        Un appareil sans id (trafic non attribué) est ignoré : il n'est pas
        interrogeable individuellement.
        """
        data = self._get("analytics/devices", {"from": "-24h"})
        if not data:
            return []
        return [
            {"id": d.get("id", ""), "name": d.get("name") or d.get("id", ""),
             "queries": d.get("queries", 0)}
            for d in data.get("data", [])
            if d.get("id")
        ]

    # ── Pays de destination du trafic ─────────────────────────────────────────

    def get_traffic_countries(self, device: str | None = None) -> list:
        """
        Retourne [{country: 'US', queries: N}, …] triés par volume décroissant.
        Champ 'code' dans la réponse NextDNS : code ISO-2 du pays de destination.
        device : id NextDNS d'un appareil ; None = tout le profil.
        """
        data = self._get(
            "analytics/destinations",
            self._scope({"from": "-24h", "type": "countries", "limit": 200}, device),
        )
        if not data:
            return []
        return [
            {"country": d.get("code", ""), "queries": d.get("queries", 0)}
            for d in data.get("data", [])
            if d.get("code")
        ]


nextdns_client = NextDNSClient()
