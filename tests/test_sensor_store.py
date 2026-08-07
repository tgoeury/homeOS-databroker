"""Tests unitaires pour modules/sensor_store.py — SensorStore."""
import time
from unittest.mock import patch

import pytest


# ── Fixtures ──────────────────────────────────────────────────────────────────

ZIGBEE_DEVICES_FIXTURE = {
    "salon_sensor":   {"room": "salon",  "type": "SNZB-02P"},
    "bureau_sensor":  {"room": "bureau", "type": "SNZB-02P"},
    "plant_sensor_1": {"plant": "ficus", "type": "SGS01Z"},
    "window_sensor_1": {"window": "salon-fenetre-1", "type": "SNZB-04"},
}


@pytest.fixture
def store():
    """SensorStore fraîche avec data_cache et ZIGBEE_DEVICES mockés."""
    with (
        patch("modules.sensor_store.data_cache") as mock_dc,
        patch("modules.sensor_store.CFG") as mock_cfg,
    ):
        mock_cfg.ZIGBEE_DEVICES = ZIGBEE_DEVICES_FIXTURE
        from modules.sensor_store import SensorStore
        s = SensorStore()
        s._mock_dc = mock_dc
        yield s


def _inserted(store) -> list[tuple]:
    """
    Mesures insérées en base lors du DERNIER update(), sous la forme
    [(clé_cache, série, valeur, unité), …] — la source est omise, elle ne fait
    que reprendre le type et le nom du device.
    """
    calls = store._mock_dc.record_measurements.call_args_list
    if not calls:
        return []
    _ts, inserts, _updates = calls[-1].args
    return [(key, series, val, unit) for key, series, val, unit, _src in inserts]


# ── update() ──────────────────────────────────────────────────────────────────

class TestUpdate:
    def test_stores_payload_for_zigbee_topic(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.4, "humidity": 58})
        with store._lock:
            data = store._data.get("salon_sensor")
        assert data is not None
        assert data["temperature"] == 21.4
        assert data["humidity"] == 58

    def test_ignores_topic_with_three_parts(self, store):
        store.update("zigbee2mqtt/salon_sensor/availability", {"state": "online"})
        with store._lock:
            assert "salon_sensor" not in store._data

    def test_ignores_single_part_topic(self, store):
        store.update("zigbee2mqtt", {"something": 1})
        with store._lock:
            assert store._data == {}

    def test_ignores_bridge_device(self, store):
        store.update("zigbee2mqtt/bridge", {"state": "online"})
        with store._lock:
            assert "bridge" not in store._data

    def test_sets_timestamp_on_update(self, store):
        before = time.time()
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 20.0})
        after = time.time()
        with store._lock:
            ts = store._data["salon_sensor"]["_ts"]
        assert before <= ts <= after

    def test_merges_payload_with_existing_data(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        store.update("zigbee2mqtt/salon_sensor", {"humidity": 55})
        with store._lock:
            d = store._data["salon_sensor"]
        assert "temperature" in d
        assert "humidity" in d

    def test_soil_moisture_persisted_to_data_cache(self, store):
        store.update("zigbee2mqtt/plant_sensor_1", {"soil_moisture": 42.0, "battery": 98})
        assert _inserted(store) == [("plant.ficus.soil_moisture",
                                    "plant_ficus_soil_moisture", 42.0, "%")]

    def test_temperature_persisted_to_data_cache(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        assert _inserted(store) == [("sensor.salon.temperature",
                                    "sensor_salon_temperature", 21.0, "°C")]

    def test_contact_persisted_to_data_cache(self, store):
        store.update("zigbee2mqtt/window_sensor_1", {"contact": False, "battery": 90})
        assert _inserted(store) == [("window.salon-fenetre-1.contact",
                                    "window_salon-fenetre-1_contact", False, "")]

    def test_unknown_fields_are_not_persisted(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"battery": 90, "linkquality": 42})
        store._mock_dc.record_measurements.assert_not_called()

    def test_non_numeric_value_is_skipped(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": "n/a", "humidity": 55})
        assert _inserted(store) == [("sensor.salon.humidity",
                                    "sensor_salon_humidity", 55.0, "%")]

    def test_whole_message_is_one_transaction(self, store):
        """Température + humidité d'un même message = un seul appel en base."""
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0, "humidity": 58})
        assert store._mock_dc.record_measurements.call_count == 1
        series = [row[1] for row in _inserted(store)]
        assert series == ["sensor_salon_temperature", "sensor_salon_humidity"]

    def test_all_measurements_share_one_timestamp(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0, "humidity": 58})
        ts = store._mock_dc.record_measurements.call_args.args[0]
        assert ts == store._data["salon_sensor"]["_ts"]

    def test_stable_value_moves_ts_instead_of_inserting(self, store):
        """Trois relevés identiques : le troisième déplace le point (fenêtre glissante)."""
        for _ in range(3):
            store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        _ts, inserts, updates = store._mock_dc.record_measurements.call_args.args
        assert inserts == []
        assert [u[1] for u in updates] == ["sensor_salon_temperature"]


# ── get_field() ───────────────────────────────────────────────────────────────

class TestGetField:
    def test_returns_value_when_fresh(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.4})
        val = store.get_field("salon_sensor", "temperature")
        assert val == pytest.approx(21.4)

    def test_returns_none_for_unknown_device(self, store):
        assert store.get_field("nonexistent", "temperature") is None

    def test_returns_none_for_missing_field(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        assert store.get_field("salon_sensor", "humidity") is None

    def test_returns_none_when_expired(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        with store._lock:
            store._data["salon_sensor"]["_ts"] = time.time() - 1000
        assert store.get_field("salon_sensor", "temperature", max_age=900) is None

    def test_returns_value_when_within_max_age(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        with store._lock:
            store._data["salon_sensor"]["_ts"] = time.time() - 500
        val = store.get_field("salon_sensor", "temperature", max_age=900)
        assert val is not None


# ── get_room_value() / get_plant_value() ──────────────────────────────────────

class TestRoomPlantLookup:
    def test_get_room_value_maps_room_to_device(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 22.0})
        val = store.get_room_value("salon", "temperature")
        assert val == pytest.approx(22.0)

    def test_get_room_value_returns_none_for_unknown_room(self, store):
        assert store.get_room_value("cuisine", "temperature") is None

    def test_get_room_value_returns_none_when_no_data(self, store):
        assert store.get_room_value("salon", "temperature") is None

    def test_get_plant_value_maps_plant_to_device(self, store):
        store.update("zigbee2mqtt/plant_sensor_1", {"soil_moisture": 42.0})
        val = store.get_plant_value("ficus")
        assert val == pytest.approx(42.0)

    def test_get_plant_value_returns_none_for_unknown_plant(self, store):
        assert store.get_plant_value("monstera") is None

    def test_get_window_value_maps_window_to_device(self, store):
        store.update("zigbee2mqtt/window_sensor_1", {"contact": True})
        assert store.get_window_value("salon-fenetre-1") is True

    def test_get_window_value_reflects_open_state(self, store):
        store.update("zigbee2mqtt/window_sensor_1", {"contact": False})
        assert store.get_window_value("salon-fenetre-1") is False

    def test_get_window_value_returns_none_for_unknown_window(self, store):
        assert store.get_window_value("chambre1-fenetre-1") is None


# ── unmapped_devices() / mapped_active_count() ────────────────────────────────

class TestDiscovery:
    def test_unmapped_devices_excludes_configured(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        unmapped = store.unmapped_devices()
        assert "salon_sensor" not in unmapped

    def test_unmapped_devices_includes_unknown(self, store):
        store.update("zigbee2mqtt/unknown_device", {"linkquality": 100})
        unmapped = store.unmapped_devices()
        assert "unknown_device" in unmapped

    def test_known_devices_lists_all_seen(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        store.update("zigbee2mqtt/bureau_sensor", {"temperature": 19.0})
        devices = store.known_devices()
        assert "salon_sensor" in devices
        assert "bureau_sensor" in devices

    def test_mapped_active_count_with_fresh_data(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        assert store.mapped_active_count() == 1

    def test_mapped_active_count_ignores_stale(self, store):
        store.update("zigbee2mqtt/salon_sensor", {"temperature": 21.0})
        with store._lock:
            store._data["salon_sensor"]["_ts"] = time.time() - 1000
        assert store.mapped_active_count(max_age=900) == 0

    def test_mapped_active_count_zero_when_no_data(self, store):
        assert store.mapped_active_count() == 0


# ── _plant_id_for() ───────────────────────────────────────────────────────────

class TestPlantIdFor:
    def test_returns_configured_plant_id(self, store):
        pid = store._plant_id_for("plant_sensor_1")
        assert pid == "ficus"

    def test_returns_safe_id_for_unconfigured_device(self, store):
        pid = store._plant_id_for("unknown device!")
        assert pid == "unknown_device_"

    def test_caches_lookup_result(self, store):
        store._plant_id_for("plant_sensor_1")
        store._plant_id_for("plant_sensor_1")
        assert "plant_sensor_1" in store._id_cache["plant"]

    def test_plant_and_window_caches_are_separate(self, store):
        """Un device mappé "window" ne doit pas être vu comme une plante."""
        store._window_id_for("window_sensor_1")
        assert store._id_cache["plant"] == {}
        assert store._plant_id_for("window_sensor_1") == "window_sensor_1"
