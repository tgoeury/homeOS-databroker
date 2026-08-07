"""
HomeOS — modules/data_cache.py
Cache persistant SQLite3 — source unique de vérité pour HomeOS.

Deux tables :
  cache   — dernière valeur connue par clé (key/value/unit/source/updated_at)
  history — séries temporelles (name/ts/source/value/unit) avec write-on-change

Clés cache :
  weather.snapshot           — données météo complètes (sérialisées)
  sensor.<pièce>.<mesure>   — capteurs (temperature, humidity, luminosity)
  network.devices            — liste des appareils LAN [{ip, name}, …]
  network.dns.blocked/rate/total/countries
  network.dns.health         — santé du dernier cycle NextDNS {ok, failed, error},
                               écrite même en cas d'échec : sans elle, une collecte
                               ratée laisse les clés ci-dessus intactes et le
                               mini-dashboard les croit à jour
  log.last.<name>            — dernière signature (source,value,unit,bucket) pour write-on-change
                               le bucket change toutes les LOG_HEARTBEAT_INTERVAL secondes,
                               forçant un enregistrement périodique même si la valeur est stable

Séries history (name) :
  sensor_<room>_temperature / humidity / luminosity
  plant_<id>_soil_moisture
  window_<id>_contact
  weather_temperature / humidity / wind_speed / pressure / sky
  weather_temperature_daily_mean — moyennes journalières extérieures
                                   (backfill OpenMeteo archive, cf.
                                   extended_dashboard/tools/fetch_weather_history.py)
  network_devices_count / dns_blocked / dns_rate
  enedis_daily
"""

import csv
import json
import logging
import sqlite3
import threading
import time
from datetime import date, datetime
from pathlib import Path

import config as CFG

logger = logging.getLogger(__name__)

# Emplacement de la base : CFG.DATABASE (config.py). Un chemin relatif est résolu
# depuis la racine du projet (parent de modules/) et non depuis le répertoire
# courant, afin que gunicorn, systemd ou pytest puissent être lancés de n'importe où.
_DB_PATH = Path(getattr(CFG, "DATABASE", "data/cache.db"))
if not _DB_PATH.is_absolute():
    _DB_PATH = Path(__file__).resolve().parent.parent / _DB_PATH

# Ancienneté maximale autorisée par catégorie de clé (secondes)
LOG_HEARTBEAT_INTERVAL: float = 1800  # 30 min — force un point en DB même si la valeur est stable

# Durée de vie du cache des compteurs de lignes de get_stats() (secondes).
# Seule statistique qui ne peut pas être obtenue par recherche d'index : compter
# les lignes d'une série impose de parcourir toutes ses entrées. Purement
# informatif et dérivant de quelques lignes par minute — inutile de le recalculer
# à chaque tick de 5 s du mini-dashboard.
_COUNTS_TTL_S: float = 60

STALE_THRESHOLDS: dict[str, float] = {
    "weather": 12 * 3600,   # 12 h
    "sensor":   1 * 3600,   #  1 h
    "network":  1 * 3600,   #  1 h
}


class DataCache:
    """
    Cache persistant basé sur SQLite3 — mémoire à court terme du système.

    Stocke des valeurs JSON horodatées sous des clés hiérarchiques
    (ex. "sensor.salon.temperature"). Fournit une méthode d'inspection
    de fraîcheur par catégorie pour alimenter les badges de statut.
    Thread-safe via un verrou interne.
    """

    def __init__(self, path: Path = _DB_PATH):
        self._path = path
        self._lock = threading.Lock()
        self._cx: sqlite3.Connection | None = None
        # Compteurs de lignes de get_stats() : ({série: lignes}, total), cf. _series_counts()
        self._counts_cache: tuple[dict[str, int], int] | None = None
        self._counts_ts: float = 0.0
        self._init_db()
        self._migrate_legacy_csvs()

    def _connect(self) -> sqlite3.Connection:
        # Connexion SQLite persistante, réutilisée pour tous les appels (round 4) :
        # ouvrir une connexion par requête est coûteux sur la microSD d'un RPi 3
        # (~24 ouvertures/5 s rien que pour update_sensors). Tous les accès passent
        # par self._lock, donc une connexion unique partagée est sûre ;
        # check_same_thread=False autorise son usage depuis le thread MQTT et Dash.
        # _connect() est toujours appelé sous self._lock → création paresseuse sûre.
        if self._cx is None:
            self._cx = sqlite3.connect(str(self._path), check_same_thread=False)
            # PRAGMA non fatals : journal_mode=WAL écrit dans l'en-tête du
            # fichier, donc échoue sur une base montée en lecture seule (les
            # dashboards peuvent la monter :ro). Le mode WAL est de toute façon
            # persistant — la base créée par data_broker l'est déjà. Sans ce
            # garde-fou, l'exception du PRAGMA faisait échouer TOUTES les
            # lectures suivantes de la connexion.
            for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL"):
                try:
                    self._cx.execute(pragma)
                except sqlite3.Error as e:
                    logger.warning("DataCache: %s ignoré — %s", pragma, e)
        return self._cx

    def _init_db(self) -> None:
        """
        Crée le schéma si besoin. Tolérant à l'échec : les dashboards (main et
        extended) ne sont que des LECTEURS de la base créée par data_broker, et
        peuvent la monter en lecture seule (docker run -v …/data:/app/data:ro).
        Dans ce cas les CREATE … IF NOT EXISTS échouent, sans que ce soit une
        erreur : le schéma est déjà là. On journalise et on continue — planter à
        l'import rendrait le dashboard inutilisable sur un montage :ro.
        """
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("DataCache: création de %s impossible — %s", self._path.parent, e)
        try:
            self._create_schema()
        except Exception as e:
            logger.warning("DataCache: schéma non créé (base en lecture seule ?) — %s", e)

    def _create_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache (
                    key        TEXT PRIMARY KEY,
                    value      TEXT NOT NULL,
                    unit       TEXT DEFAULT '',
                    source     TEXT DEFAULT '',
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS history (
                    name   TEXT NOT NULL,
                    ts     REAL NOT NULL,
                    source TEXT DEFAULT '',
                    value  TEXT NOT NULL,
                    unit   TEXT DEFAULT '',
                    PRIMARY KEY (name, ts)
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_name_ts ON history(name, ts)"
            )
            # Index COUVRANT (name, ts, value) : les lectures de graphes sont
            # toutes de la forme « valeurs d'une série sur une fenêtre de temps ».
            # Avec le seul index (name, ts), SQLite trouve les ts par l'index
            # puis va chercher `value` ligne par ligne dans la table — autant
            # d'accès aléatoires, ce qui domine le coût sur la microSD d'un
            # RPi 3. Le triplet permet de répondre depuis l'index seul.
            # Mesuré sur une base de 41 Mo, cache chaud : 206 ms → 140 ms pour
            # 79 000 points ; le gain est plus net à froid. Coût : ~25 % de
            # taille de base en plus, et un index à maintenir en écriture
            # (quelques centaines de lignes/minute côté data_broker).
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_name_ts_value "
                "ON history(name, ts, value)"
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ytdlp_jobs (
                    id         TEXT PRIMARY KEY,
                    ts         TEXT NOT NULL,
                    url        TEXT NOT NULL,
                    params     TEXT NOT NULL DEFAULT '{}',
                    folder     TEXT NOT NULL DEFAULT '',
                    files      TEXT NOT NULL DEFAULT '[]',
                    status     TEXT NOT NULL DEFAULT 'running',
                    created_at REAL NOT NULL
                )
            """)

    def write(self, key: str, value, unit: str = "", source: str = "") -> None:
        """Insère ou met à jour une entrée dans le cache."""
        with self._lock:
            try:
                with self._connect() as conn:
                    self._upsert_cache(conn, key, value, unit, source, time.time())
            except Exception as e:
                logger.error("DataCache.write(%s): %s", key, e)

    def read(self, key: str) -> dict | None:
        """
        Retourne {"value": …, "unit": …, "source": …, "updated_at": float}
        ou None si la clé est absente du cache.
        La valeur est désérialisée depuis JSON.
        """
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT value, unit, source, updated_at FROM cache WHERE key = ?",
                    (key,),
                ).fetchone()
            if row is None:
                return None
            return {
                "value":      json.loads(row[0]),
                "unit":       row[1],
                "source":     row[2],
                "updated_at": row[3],
            }
        except Exception as e:
            logger.error("DataCache.read(%s): %s", key, e)
            return None

    # ── Séries temporelles ────────────────────────────────────────────────────

    def log_raw(self, name: str, ts: float, value, unit: str, source: str) -> None:
        """Insère une ligne dans history à un timestamp précis, sans déduplication."""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO history (name,ts,source,value,unit) VALUES (?,?,?,?,?)",
                        (name, ts, source, str(value), unit),
                    )
            except Exception as e:
                logger.error("DataCache.log_raw(%s): %s", name, e)

    def log_raw_many(self, rows: list[tuple]) -> None:
        """Insère plusieurs lignes history en une seule transaction. rows: [(name, ts, source, value, unit), ...]"""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO history (name,ts,source,value,unit) VALUES (?,?,?,?,?)",
                        rows,
                    )
            except Exception as e:
                logger.error("DataCache.log_raw_many: %s", e)

    def update_history_ts(self, name: str, old_ts: float, new_ts: float) -> None:
        """Met à jour le timestamp d'une ligne history (fenêtre glissante capteurs)."""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE OR IGNORE history SET ts=? WHERE name=? AND ts=?",
                        (new_ts, name, old_ts),
                    )
            except Exception as e:
                logger.error("DataCache.update_history_ts(%s): %s", name, e)

    def log(self, name: str, value, unit: str, source: str,
            force: bool = False) -> None:
        """
        Enregistre une entrée dans la table history avec write-on-change + heartbeat.

        N'écrit que si (source, value, unit, bucket) diffère de la dernière entrée connue,
        où bucket = int(now // LOG_HEARTBEAT_INTERVAL). Cela garantit un point en base
        toutes les 30 min même si la valeur ne change pas, rendant les graphes continus.
        La signature est mémorisée dans la table cache (clé log.last.<name>).
        force=True : bypass write-on-change, toujours écrire (à utiliser à la source MQTT).
        """
        self.log_many([(name, value, unit, source)], force=force)

    def log_many(self, entries: list[tuple], force: bool = False) -> None:
        """
        Comme log(), mais pour plusieurs séries en UNE SEULE transaction.
        entries : [(name, value, unit, source), …] — toutes horodatées au même ts.

        Un appel = un BEGIN/COMMIT, là où N appels à log() en coûtaient N.
        collector_loop en enregistre jusqu'à 42 par cycle réseau (6 séries
        globales + 3 par appareil NextDNS) : sur la microSD d'un RPi 3, le coût
        est dominé par le nombre de transactions, pas par le volume écrit.

        Une exception annule tout le lot (et non la seule ligne fautive) : ces
        séries sont écrites ensemble et se lisent ensemble, mieux vaut un trou
        franc qu'un cycle à moitié enregistré.
        """
        if not entries:
            return
        now    = time.time()
        bucket = int(now // LOG_HEARTBEAT_INTERVAL)
        with self._lock:
            try:
                with self._connect() as conn:
                    for name, value, unit, source in entries:
                        sig_new = (str(source), str(value), str(unit), bucket)
                        sig_key = f"log.last.{name}"
                        if not force:
                            row = conn.execute(
                                "SELECT value FROM cache WHERE key=?", (sig_key,)
                            ).fetchone()
                            if row and tuple(json.loads(row[0])) == sig_new:
                                has_data = conn.execute(
                                    "SELECT 1 FROM history WHERE name=? LIMIT 1", (name,)
                                ).fetchone()
                                if has_data:
                                    continue
                        conn.execute(
                            "INSERT OR REPLACE INTO history (name,ts,source,value,unit) "
                            "VALUES (?,?,?,?,?)",
                            (name, now, source, str(value), unit),
                        )
                        conn.execute(
                            "INSERT INTO cache (key,value,unit,source,updated_at) VALUES (?,?,?,?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                            "unit=excluded.unit, source=excluded.source, updated_at=excluded.updated_at",
                            (sig_key, json.dumps(list(sig_new)), "", "datalogger", now),
                        )
            except Exception as e:
                logger.error("DataCache.log_many(%d entrées): %s", len(entries), e)

    def record_measurements(self, ts: float, inserts: list[tuple],
                            ts_updates: list[tuple]) -> None:
        """
        Persiste toutes les mesures d'UN message MQTT en une seule transaction :
        dernière valeur connue (table cache) + point de série (table history).

        inserts    : [(cache_key, series, value, unit, source), …]
                     → UPSERT cache + INSERT history au timestamp ts
        ts_updates : [(cache_key, series, value, unit, source, old_ts), …]
                     → UPSERT cache + déplacement du ts d'une ligne existante
                       (fenêtre glissante de sensor_store, cf. _buf_step)

        Un SNZB-02P publie température ET humidité dans le même message : la
        version précédente en faisait 4 transactions distinctes (2 write + 2
        log_raw/update_history_ts). Une seule suffit, et les deux mesures
        partagent alors exactement le même horodatage.
        """
        if not inserts and not ts_updates:
            return
        with self._lock:
            try:
                with self._connect() as conn:
                    for key, series, value, unit, source in inserts:
                        self._upsert_cache(conn, key, value, unit, source, ts)
                        conn.execute(
                            "INSERT OR IGNORE INTO history (name,ts,source,value,unit) "
                            "VALUES (?,?,?,?,?)",
                            (series, ts, source, str(value), unit),
                        )
                    for key, series, value, unit, source, old_ts in ts_updates:
                        self._upsert_cache(conn, key, value, unit, source, ts)
                        conn.execute(
                            "UPDATE OR IGNORE history SET ts=? WHERE name=? AND ts=?",
                            (ts, series, old_ts),
                        )
            except Exception as e:
                logger.error("DataCache.record_measurements: %s", e)

    @staticmethod
    def _upsert_cache(conn: sqlite3.Connection, key: str, value,
                      unit: str, source: str, ts: float) -> None:
        """UPSERT d'une entrée cache sur une connexion/transaction déjà ouverte."""
        conn.execute(
            """
            INSERT INTO cache (key, value, unit, source, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value      = excluded.value,
                unit       = excluded.unit,
                source     = excluded.source,
                updated_at = excluded.updated_at
            """,
            (key, json.dumps(value, ensure_ascii=False), unit, source, ts),
        )

    def read_history(
        self,
        name: str,
        since_ts: float | None = None,
        limit: int | None = None,
        until_ts: float | None = None,
    ) -> list[dict]:
        """
        Retourne [{ts, source, value, unit}, …] trié ASC pour la série <name>.
        since_ts : borne basse INCLUSE (ts >= since_ts).
        until_ts : borne haute EXCLUE (ts < until_ts) — filtrer en SQL plutôt qu'en
                   Python évite de désérialiser des lignes qu'on jette ensuite.
        limit    : nombre maximum de lignes retournées — les PLUS RÉCENTES, le
                   résultat restant trié ASC.
        """
        try:
            where  = "name=?"
            params: list = [name]
            if since_ts is not None:
                where += " AND ts >= ?"
                params.append(since_ts)
            if until_ts is not None:
                where += " AND ts < ?"
                params.append(until_ts)
            cols = "ts, source, value, unit"
            if limit is None:
                query = f"SELECT {cols} FROM history WHERE {where} ORDER BY ts ASC"
            else:
                # Les N plus récentes : on trie DESC pour la limite, puis on
                # réordonne ASC — un LIMIT sur un ORDER BY ASC renverrait les
                # plus ANCIENNES.
                query = (f"SELECT * FROM (SELECT {cols} FROM history WHERE {where} "
                         f"ORDER BY ts DESC LIMIT {int(limit)}) ORDER BY ts ASC")
            with self._lock, self._connect() as conn:
                rows = conn.execute(query, params).fetchall()
            return [{"ts": r[0], "source": r[1], "value": r[2], "unit": r[3]}
                    for r in rows]
        except Exception as e:
            logger.error("DataCache.read_history(%s): %s", name, e)
            return []

    # Les séries numériques sont stockées en TEXT (la colonne value accueille
    # aussi des libellés : weather_sky, window_*_contact…). Ce garde-fou écarte
    # les valeurs non numériques AVANT le CAST, sans quoi SQLite convertirait
    # "True" en 0.0 et polluerait les courbes.
    _NUMERIC_GUARD = "(value GLOB '[0-9]*' OR value GLOB '-[0-9]*')"

    def read_series(
        self,
        name: str,
        since_ts: float | None = None,
        until_ts: float | None = None,
    ) -> list[tuple[float, float]]:
        """
        Retourne [(ts, valeur_float), …] trié ASC — variante numérique et
        allégée de read_history() pour les graphes.

        Trois économies par rapport à read_history() + conversion en Python,
        déterminantes sur un RPi 3 où une série de capteur dépasse 100 000
        lignes : deux colonnes au lieu de quatre, le CAST fait par SQLite (en C)
        au lieu d'un float() par ligne, et aucun dict intermédiaire.
        """
        try:
            query  = f"SELECT ts, CAST(value AS REAL) FROM history WHERE name=? AND {self._NUMERIC_GUARD}"
            params: list = [name]
            if since_ts is not None:
                query += " AND ts >= ?"
                params.append(since_ts)
            if until_ts is not None:
                query += " AND ts < ?"
                params.append(until_ts)
            query += " ORDER BY ts ASC"
            with self._lock, self._connect() as conn:
                return conn.execute(query, params).fetchall()
        except Exception as e:
            logger.error("DataCache.read_series(%s): %s", name, e)
            return []

    def read_history_latest(self, name: str) -> dict | None:
        """
        Dernière ligne de la série <name>, ou None si la série est vide.

        À préférer systématiquement à read_history(name)[-1] : l'index
        (name, ts) rend la requête O(1), là où lire toute la série pour n'en
        garder que le dernier point coûtait ~300 ms sur une série de 100 000
        lignes (et bien davantage sur microSD).
        """
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT ts, source, value, unit FROM history WHERE name=? "
                    "ORDER BY ts DESC LIMIT 1", (name,),
                ).fetchone()
            if row is None:
                return None
            return {"ts": row[0], "source": row[1], "value": row[2], "unit": row[3]}
        except Exception as e:
            logger.error("DataCache.read_history_latest(%s): %s", name, e)
            return None

    def series_extremes(self, name: str, since_ts: float | None = None) -> dict | None:
        """
        Extrema numériques de la série <name> :
        {"min", "min_ts", "max", "max_ts"} ou None si aucune valeur numérique.

        Calculé par SQLite : MIN()/MAX() sont des agrégats, et la forme
        `MAX(CAST(value AS REAL)), ts` exploite l'extension bare-column de
        SQLite, qui renvoie le ts de la ligne où l'extremum a été atteint.
        Évite de transférer toute la série pour en tirer deux points.
        """
        try:
            where  = f"name=? AND {self._NUMERIC_GUARD}"
            params: list = [name]
            if since_ts is not None:
                where += " AND ts >= ?"
                params.append(since_ts)
            with self._lock, self._connect() as conn:
                lo = conn.execute(
                    f"SELECT MIN(CAST(value AS REAL)), ts FROM history WHERE {where}",
                    params).fetchone()
                hi = conn.execute(
                    f"SELECT MAX(CAST(value AS REAL)), ts FROM history WHERE {where}",
                    params).fetchone()
            if not lo or lo[0] is None:
                return None
            return {"min": lo[0], "min_ts": lo[1], "max": hi[0], "max_ts": hi[1]}
        except Exception as e:
            logger.error("DataCache.series_extremes(%s): %s", name, e)
            return None

    # ── Jobs yt-dlp ───────────────────────────────────────────────────────────

    def log_ytdlp_job(self, job_id: str, ts: str, url: str,
                      params: dict, folder: str) -> None:
        """Enregistre un nouveau job yt-dlp en base."""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO ytdlp_jobs "
                        "(id, ts, url, params, folder, status, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                        (job_id, ts, url, json.dumps(params), folder, time.time()),
                    )
            except Exception as e:
                logger.error("DataCache.log_ytdlp_job: %s", e)

    def update_ytdlp_job(self, job_id: str, status: str,
                         files: list | None = None) -> None:
        """Met à jour le statut et la liste de fichiers d'un job yt-dlp."""
        with self._lock:
            try:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE ytdlp_jobs SET status=?, files=? WHERE id=?",
                        (status, json.dumps(files or []), job_id),
                    )
            except Exception as e:
                logger.error("DataCache.update_ytdlp_job: %s", e)

    # ── Migration CSV → SQLite (one-shot au premier démarrage) ────────────────

    def _migrate_legacy_csvs(self) -> None:
        """
        Importe tous les CSV du dossier history/ voisin de la base dans la table
        history, puis renomme les fichiers en .csv.migrated pour ne pas les
        re-traiter. Avec DATABASE = "data/cache.db", il s'agit de data/history/.

        Format CSV attendu : timestamp,source,value,unit  (ISO 8601 → ts Unix)
        Exception : enedis_daily_consumption.csv  → timestamp converti en midi local.
        """
        history_dir = self._path.parent / "history"
        if not history_dir.exists():
            return

        csv_files = sorted(p for p in history_dir.glob("*.csv")
                           if not p.name.endswith(".migrated"))
        if not csv_files:
            return

        total = 0
        with self._lock, self._connect() as conn:
            for path in csv_files:
                try:
                    with open(path, newline="", encoding="utf-8") as f:
                        rows = list(csv.DictReader(f))
                except Exception as e:
                    logger.error("DataCache._migrate_legacy_csvs: lecture %s — %s", path.name, e)
                    continue

                # Nom de série : stem du fichier, sauf pour Enedis
                if path.stem == "enedis_daily_consumption":
                    series_name = "enedis_daily"
                else:
                    series_name = path.stem

                imported = 0
                for row in rows:
                    try:
                        raw_ts = row.get("timestamp", "")
                        if series_name == "enedis_daily":
                            d  = date.fromisoformat(raw_ts[:10])
                            ts = datetime(d.year, d.month, d.day, 12, 0).timestamp()
                        else:
                            ts = datetime.fromisoformat(raw_ts).timestamp()
                        conn.execute(
                            "INSERT OR IGNORE INTO history (name,ts,source,value,unit) "
                            "VALUES (?,?,?,?,?)",
                            (series_name, ts,
                             row.get("source", ""), row.get("value", ""), row.get("unit", "")),
                        )
                        imported += 1
                    except Exception:
                        continue

                path.rename(path.with_suffix(".csv.migrated"))
                total += imported
                logger.info("DataCache: %s — %d lignes importées", series_name, imported)

        logger.info("DataCache: migration terminée — %d lignes au total", total)

    # ── Purge de l'historique ─────────────────────────────────────────────────

    def purge_history(self, keep_days: int = 90,
                      keep_forever_prefixes: tuple = ("enedis", "weather_temperature_daily_mean")) -> int:
        """
        Supprime les lignes history plus vieilles que `keep_days`, sauf les séries
        dont le nom commence par un des préfixes de `keep_forever_prefixes` :
          enedis_daily                   — ~3 ans de données utiles, volume négligeable
          weather_temperature_daily_mean — backfill OpenMeteo archive mis en regard
                                           de la conso Enedis (1 point/jour, et le
                                           re-télécharger coûte des appels API)
        Retourne le nombre de lignes supprimées.
        """
        cutoff = time.time() - keep_days * 86400
        like_excl = " AND ".join(f"name NOT LIKE '{p}%'" for p in keep_forever_prefixes)
        try:
            with self._lock:
                with self._connect() as conn:
                    cur = conn.execute(
                        f"DELETE FROM history WHERE ts < ? AND {like_excl}", (cutoff,)
                    )
                return cur.rowcount
        except Exception as e:
            logger.error("DataCache.purge_history: %s", e)
            return 0

    # ── Fraîcheur du cache ────────────────────────────────────────────────────

    def get_stale_categories(self) -> dict[str, float]:
        """
        Retourne {catégorie: âge_en_secondes} pour les catégories dont
        la clé LA PLUS RÉCENTE dépasse son seuil de fraîcheur configuré.
        Les clés orphelines (anciennes rooms renommées, etc.) sont ignorées.
        Exemple : {"weather": 50400.0, "sensor": 4200.0}
        """
        now = time.time()
        cat_latest: dict[str, float] = {}   # catégorie → timestamp le plus récent
        try:
            with self._lock, self._connect() as conn:
                rows = conn.execute("SELECT key, updated_at FROM cache").fetchall()
            for key, updated_at in rows:
                cat = key.split(".")[0]
                if cat in STALE_THRESHOLDS:
                    cat_latest[cat] = max(cat_latest.get(cat, 0.0), updated_at)
        except Exception as e:
            logger.error("DataCache.get_stale_categories: %s", e)
            return {}

        return {
            cat: now - latest
            for cat, latest in cat_latest.items()
            if (now - latest) > STALE_THRESHOLDS[cat]
        }

    # ── Statistiques (mini-dashboard data_broker) ─────────────────────────────

    # Énumère les valeurs DISTINCTES de history.name par bonds successifs dans
    # l'index (name, ts) : une recherche par série au lieu d'un balayage complet.
    # SQLite ne fait pas ce « skip scan » de lui-même pour SELECT DISTINCT — il
    # parcourt les 231 000 entrées de l'index (22 ms) là où 54 recherches
    # coûtent 0,09 ms. Le gain croît avec la taille de la base.
    _SKIP_SCAN_NAMES = """
        WITH RECURSIVE n(name) AS (
            SELECT MIN(name) FROM history
            UNION ALL
            SELECT (SELECT MIN(name) FROM history WHERE name > n.name)
            FROM n WHERE n.name IS NOT NULL
        )
        SELECT name FROM n WHERE name IS NOT NULL
    """

    def get_stats(self) -> dict:
        """
        Retourne des statistiques d'introspection sur la DB, pour le
        mini-dashboard de supervision du data_broker :
          {
            "db_size_bytes": int,
            "cache_rows": int,
            "history_rows": int,
            "series": [{"name", "rows", "oldest_ts", "newest_ts"}, …],  # tri par newest_ts desc
          }
        N'écrit rien — lecture seule, sûre à appeler à haute fréquence.

        Appelée toutes les INTERVAL_STATUS_MS (5 s) tant qu'un onglet du
        mini-dashboard est ouvert, elle est découpée en deux :

          • les bornes temporelles de chaque série, obtenues par recherches
            d'index (~0,7 ms sur 231 000 lignes) — recalculées à chaque appel,
            ce sont elles qui pilotent les badges « À JOUR / PÉRIMÉ » ;
          • le NOMBRE de lignes par série et au total, qui exige de compter
            toutes les entrées de l'index (~50 ms) et ne peut pas être obtenu
            autrement — mémoïsé _COUNTS_TTL_S.

        Avant ce découpage, un unique `GROUP BY name` payait les 50 ms toutes
        les 5 secondes, pour un compteur qui bouge de quelques lignes par minute.
        """
        try:
            db_size = self._path.stat().st_size if self._path.exists() else 0
        except OSError:
            db_size = 0
        try:
            with self._lock, self._connect() as conn:
                cache_rows = conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
                names = [r[0] for r in conn.execute(self._SKIP_SCAN_NAMES)]
                bounds = {}
                for name in names:
                    # ORDER BY ts ± LIMIT 1 : deux descentes dans l'index
                    # (name, ts), sans lire la moindre ligne de la table.
                    oldest = conn.execute(
                        "SELECT ts FROM history WHERE name=? ORDER BY ts ASC LIMIT 1",
                        (name,)).fetchone()
                    newest = conn.execute(
                        "SELECT ts FROM history WHERE name=? ORDER BY ts DESC LIMIT 1",
                        (name,)).fetchone()
                    if oldest and newest:
                        bounds[name] = (oldest[0], newest[0])
                counts, history_rows = self._series_counts(conn, len(names))

            series = [
                {"name": name, "rows": counts.get(name, 0),
                 "oldest_ts": oldest, "newest_ts": newest}
                for name, (oldest, newest) in bounds.items()
            ]
            series.sort(key=lambda s: s["newest_ts"], reverse=True)
            return {
                "db_size_bytes": db_size,
                "cache_rows": cache_rows,
                "history_rows": history_rows,
                "series": series,
            }
        except Exception as e:
            logger.error("DataCache.get_stats: %s", e)
            return {"db_size_bytes": db_size, "cache_rows": 0, "history_rows": 0, "series": []}

    def _series_counts(self, conn: sqlite3.Connection,
                       n_series: int) -> tuple[dict[str, int], int]:
        """
        Retourne ({série: nombre de lignes}, total), mémoïsé _COUNTS_TTL_S.

        Appelée sous self._lock, avec la connexion déjà ouverte. Le cache est
        aussi invalidé quand le nombre de séries change, pour qu'une nouvelle
        série n'attende pas l'expiration du TTL avant d'afficher son compte.
        """
        now = time.time()
        if (self._counts_cache is not None
                and (now - self._counts_ts) < _COUNTS_TTL_S
                and len(self._counts_cache[0]) == n_series):
            return self._counts_cache
        rows = conn.execute(
            "SELECT name, COUNT(*) FROM history GROUP BY name").fetchall()
        counts = dict(rows)
        self._counts_cache = (counts, sum(counts.values()))
        self._counts_ts    = now
        return self._counts_cache


data_cache = DataCache()
