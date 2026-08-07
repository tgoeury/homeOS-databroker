"""
HomeOS — modules/sensor_store.py
Store thread-safe des dernières valeurs Zigbee2MQTT.

Alimentation : mqtt_client appelle sensor_store.update(topic, payload).
Lecture      : callbacks appellent get_room_value() / get_plant_value().
Découverte   : unmapped_devices() retourne les appareils non encore configurés.

Historique   : toute valeur reçue (température, humidité, luminosité, soil_moisture, contact)
               est immédiatement persistée dans la base SQLite (DATABASE, config.py)
               via data_cache.write() (dernière valeur connue) et data_cache.log()
               (série temporelle).
               Force=True : bypass write-on-change, chaque message MQTT est enregistré.
"""

import threading
import time

import config as CFG
from modules.data_cache import data_cache

_PLANT_MAX_AGE = 24 * 3600   # 24 h — les capteurs plantes envoient rarement
_WINDOW_MAX_AGE = 3 * 3600   # 3 h — les SNZB-04 n'ont pas de heartbeat périodique fiable


def _safe_id(name: str) -> str:
    """Transforme un nom de device en identifiant sûr pour les noms de séries SQLite."""
    return "".join(c if c.isalnum() or c == "-" else "_" for c in name.lower())


class SensorStore:
    # Sous-topics Zigbee2MQTT à ignorer (bridge, availability, etc.)
    _SKIP_DEVICES = {"bridge", "log", "logging", "ota"}

    def __init__(self):
        self._lock = threading.Lock()
        # { friendly_name: { champ: valeur, ..., "_ts": float } }
        self._data: dict[str, dict] = {}
        # Caches du mapping device_name → plant_id / window_id, pour éviter de
        # re-parcourir CFG.ZIGBEE_DEVICES à chaque message (cf. _mapped_id_for)
        self._id_cache: dict[str, dict[str, str | None]] = {"plant": {}, "window": {}}
        # Fenêtre glissante (j, k) par série history : (j_val, j_ts, k_val, k_ts)
        # j = dernière valeur reçue ; k = avant-dernière
        self._buf: dict[str, tuple] = {}

    def _mapped_id_for(self, device: str, kind: str) -> str:
        """
        Retourne l'identifiant configuré pour ce device sous la clé `kind`
        ("plant" ou "window"), ou l'identifiant sanitisé du device à défaut.
        Mémoïsé par (kind, device) : appelé à chaque message MQTT, il n'a pas à
        reparcourir ZIGBEE_DEVICES.
        """
        cache = self._id_cache[kind]
        if device not in cache:
            cache[device] = (CFG.ZIGBEE_DEVICES.get(device) or {}).get(kind)
        return cache[device] or _safe_id(device)

    def _plant_id_for(self, device: str) -> str:
        """Retourne le plant_id configuré pour ce device, ou l'identifiant sanitisé du device."""
        return self._mapped_id_for(device, "plant")

    def _window_id_for(self, device: str) -> str:
        """Retourne le window_id configuré pour ce device, ou l'identifiant sanitisé du device."""
        return self._mapped_id_for(device, "window")

    # ── Fenêtre glissante ─────────────────────────────────────────────────────

    def _buf_step(self, name: str, val_str: str, now: float) -> tuple:
        """
        Avance la fenêtre (j, k) pour la série <name>.
        Retourne ("insert", val_str, now) ou ("update_ts", old_j_ts, now).
        Doit être appelé sous self._lock.

        Règle :
          - Si i == j == k : UPDATE le record de j dans history (ts j_ts → now).
          - Sinon          : INSERT i dans history, décaler k ← j, j ← i.
        """
        entry = self._buf.get(name)
        if entry is None:
            self._buf[name] = (val_str, now, None, None)
            return ("insert", val_str, now)

        j_val, j_ts, k_val, k_ts = entry

        if k_val is None:
            self._buf[name] = (val_str, now, j_val, j_ts)
            return ("insert", val_str, now)

        if val_str == j_val == k_val:
            self._buf[name] = (val_str, now, k_val, k_ts)
            return ("update_ts", j_ts, now)

        self._buf[name] = (val_str, now, j_val, j_ts)
        return ("insert", val_str, now)

    # ── Alimentation ──────────────────────────────────────────────────────────

    def _measurements(self, device: str, payload: dict) -> list[tuple]:
        """
        Traduit un payload Zigbee2MQTT en mesures à persister :
        [(cache_key, series, valeur, unité, source), …], liste vide si le
        message ne porte aucune mesure connue.

        Les trois familles de capteurs (température/humidité de pièce, humidité
        du sol des plantes, contact de fenêtre) ne diffèrent que par le nom de
        clé, le nom de série et la conversion de la valeur — le reste du
        traitement leur est commun, et vit dans update().
        """
        out: list[tuple] = []
        dev_cfg = CFG.ZIGBEE_DEVICES.get(device) or {}

        room_id = dev_cfg.get("room")
        if room_id:
            src = f"{dev_cfg.get('type', 'snzb02p').upper()} · Zigbee2MQTT · {device}"
            for field, unit in (("temperature", "°C"), ("humidity", "%"), ("luminosity", "lux")):
                if field in payload:
                    try:
                        val = round(float(payload[field]), 1)
                    except (TypeError, ValueError):
                        continue
                    out.append((f"sensor.{room_id}.{field}",
                                f"sensor_{room_id}_{field}", val, unit, src))

        if "soil_moisture" in payload:
            try:
                val = round(float(payload["soil_moisture"]), 1)
            except (TypeError, ValueError):
                val = None
            if val is not None:
                plant_id = self._plant_id_for(device)
                out.append((f"plant.{plant_id}.soil_moisture",
                            f"plant_{plant_id}_soil_moisture", val, "%",
                            f"SGS01Z · Zigbee2MQTT · {device}"))

        if "contact" in payload:
            window_id = self._window_id_for(device)
            out.append((f"window.{window_id}.contact",
                        f"window_{window_id}_contact", bool(payload["contact"]), "",
                        f"SNZB-04 · Zigbee2MQTT · {device}"))

        return out

    def update(self, topic: str, payload: dict) -> None:
        """
        Stocke le payload d'un topic MQTT et le persiste immédiatement en base.
        Seulement les topics de la forme zigbee2mqtt/<device> (longueur 2).
        Les sous-topics (availability, set, get…) et bridge/ sont ignorés.

        Toutes les mesures d'un message partent en UNE transaction SQLite
        (data_cache.record_measurements) : un SNZB-02P publie température et
        humidité ensemble, ce qui coûtait quatre transactions.
        """
        parts = topic.split("/")
        if len(parts) != 2:
            return
        device = parts[1]
        if device in self._SKIP_DEVICES:
            return
        now = time.time()
        with self._lock:
            if device not in self._data:
                self._data[device] = {}
            self._data[device].update(payload)
            self._data[device]["_ts"] = now

        measurements = self._measurements(device, payload)
        if not measurements:
            return

        inserts: list[tuple] = []
        updates: list[tuple] = []
        with self._lock:
            for key, series, val, unit, src in measurements:
                action = self._buf_step(series, str(val), now)
                if action[0] == "insert":
                    inserts.append((key, series, val, unit, src))
                else:
                    updates.append((key, series, val, unit, src, action[1]))

        data_cache.record_measurements(now, inserts, updates)

    # ── Lecture par champ ─────────────────────────────────────────────────────

    def get_field(self, device_name: str, field: str, max_age: float = 900) -> float | None:
        """Retourne la valeur d'un champ pour un device, None si absent ou périmé.
        max_age=900 : 3× l'intervalle max du SNZB-02P (300 s), tolère les retards Zigbee."""
        with self._lock:
            d = self._data.get(device_name)
            if not d:
                return None
            if time.time() - d.get("_ts", 0) > max_age:
                return None
            val = d.get(field)
            try:
                return float(val) if val is not None else None
            except (TypeError, ValueError):
                return None

    # ── Lookup par pièce / plante (via CFG.ZIGBEE_DEVICES) ───────────────────

    def _value_by_mapping(self, kind: str, target_id: str, field: str,
                          max_age: float) -> float | None:
        """
        Première valeur non périmée de `field` parmi les devices dont
        CFG.ZIGBEE_DEVICES[device][kind] vaut target_id. None si aucun.
        Socle commun de get_room_value / get_plant_value / get_window_value,
        qui ne différaient que par la clé de mapping et le champ interrogé.
        """
        for dev_name, dev_cfg in CFG.ZIGBEE_DEVICES.items():
            if dev_cfg.get(kind) == target_id:
                val = self.get_field(dev_name, field, max_age)
                if val is not None:
                    return val
        return None

    def get_room_value(self, room_id: str, field: str, max_age: float = 900) -> float | None:
        """
        Retourne la valeur d'un champ pour la pièce donnée.
        Cherche dans CFG.ZIGBEE_DEVICES le(s) device(s) avec "room" == room_id.
        """
        return self._value_by_mapping("room", room_id, field, max_age)

    def get_plant_value(self, plant_id: str, field: str = "soil_moisture",
                        max_age: float = _PLANT_MAX_AGE) -> float | None:
        """
        Retourne la valeur sol pour un capteur plante.
        Cherche dans CFG.ZIGBEE_DEVICES le device avec "plant" == plant_id.
        max_age étendu à 24h car les SGS01Z envoient bien moins fréquemment
        que les capteurs température/humidité.
        """
        return self._value_by_mapping("plant", plant_id, field, max_age)

    def get_window_value(self, window_id: str, max_age: float = _WINDOW_MAX_AGE) -> bool | None:
        """
        Retourne l'état contact d'un capteur de fenêtre (True = fermée, False = ouverte).
        Cherche dans CFG.ZIGBEE_DEVICES le device avec "window" == window_id.
        """
        val = self._value_by_mapping("window", window_id, "contact", max_age)
        return None if val is None else bool(val)

    # ── Découverte ────────────────────────────────────────────────────────────

    def known_devices(self) -> list[str]:
        """Tous les noms de devices ayant envoyé au moins un message."""
        with self._lock:
            return list(self._data.keys())

    def unmapped_devices(self) -> dict:
        """
        Devices présents dans le store mais absents de CFG.ZIGBEE_DEVICES.
        Sert à la section de découverte de l'onglet Capteurs.
        """
        mapped = set(CFG.ZIGBEE_DEVICES.keys())
        with self._lock:
            return {
                name: dict(data)
                for name, data in self._data.items()
                if name not in mapped
            }

    def get_device_snapshot(self, device_name: str) -> dict | None:
        """Copie des dernières données d'un device, None si inconnu."""
        with self._lock:
            d = self._data.get(device_name)
            return dict(d) if d else None

    def mapped_active_count(self, max_age: float = 900) -> int:
        """Nombre de devices configurés ayant envoyé des données récentes."""
        now = time.time()
        count = 0
        with self._lock:
            for dev_name in CFG.ZIGBEE_DEVICES:
                d = self._data.get(dev_name)
                if d and (now - d.get("_ts", 0)) <= max_age:
                    count += 1
        return count


sensor_store = SensorStore()
