"""Tests unitaires pour DataCache.get_stats() — introspection DB (mini-dashboard)."""
import pytest

from modules.data_cache import DataCache


@pytest.fixture
def dc(tmp_path):
    return DataCache(path=tmp_path / "test.db")


def test_get_stats_empty_db(dc):
    stats = dc.get_stats()
    assert stats["cache_rows"] == 0
    assert stats["history_rows"] == 0
    assert stats["series"] == []
    assert stats["db_size_bytes"] > 0  # le fichier SQLite existe déjà (tables créées)


def test_get_stats_counts_rows_and_series(dc):
    dc.write("sensor.salon.temperature", 21.4, "°C", "test")
    dc.log_raw("sensor_salon_temperature", 1000.0, 21.0, "°C", "test")
    dc.log_raw("sensor_salon_temperature", 2000.0, 21.5, "°C", "test")
    dc.log_raw("sensor_bureau_temperature", 1500.0, 19.0, "°C", "test")

    stats = dc.get_stats()
    assert stats["cache_rows"] == 1
    assert stats["history_rows"] == 3
    assert len(stats["series"]) == 2

    by_name = {s["name"]: s for s in stats["series"]}
    assert by_name["sensor_salon_temperature"]["rows"] == 2
    assert by_name["sensor_salon_temperature"]["oldest_ts"] == 1000.0
    assert by_name["sensor_salon_temperature"]["newest_ts"] == 2000.0
    assert by_name["sensor_bureau_temperature"]["rows"] == 1


def test_get_stats_series_sorted_by_newest_first(dc):
    dc.log_raw("series_old", 1000.0, 1, "", "test")
    dc.log_raw("series_new", 5000.0, 2, "", "test")

    stats = dc.get_stats()
    names = [s["name"] for s in stats["series"]]
    assert names == ["series_new", "series_old"]
