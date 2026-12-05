"""Tests unitaires pour modules/enedis_service.py — utilitaires date + stockage."""
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch, call
import threading
import time

import pytest

import modules.enedis_service as es
from modules.enedis_service import (
    _date_to_ts,
    _ts_to_date,
    _default_history_start,
    EnedisService,
)


# ── Utilitaires de date ───────────────────────────────────────────────────────

class TestDateUtils:
    def test_date_to_ts_is_noon(self):
        d = date(2024, 6, 15)
        ts = _date_to_ts(d)
        dt = datetime.fromtimestamp(ts)
        assert dt.hour == 12
        assert dt.minute == 0

    def test_date_to_ts_ts_to_date_round_trip(self):
        d = date(2024, 1, 20)
        assert _ts_to_date(_date_to_ts(d)) == d

    def test_ts_to_date_uses_local_time(self):
        d = date(2024, 3, 10)
        ts = datetime(2024, 3, 10, 12, 0).timestamp()
        assert _ts_to_date(ts) == d

    def test_default_history_start_is_three_years_ago(self):
        start = _default_history_start()
        today = date.today()
        expected_year = today.year - 3
        assert start.year == expected_year
        assert start.month == today.month
        assert start.day == today.day


# ── is_configured() ──────────────────────────────────────────────────────────

class TestIsConfigured:
    def _make_service(self, token="", prm=""):
        with patch("modules.enedis_service.threading.Thread"):
            with patch("modules.enedis_service.CFG") as mock_cfg:
                mock_cfg.ENEDIS_TOKEN = token
                mock_cfg.ENEDIS_PRM   = prm
                svc = EnedisService()
        return svc

    def test_false_when_both_empty(self):
        svc = self._make_service("", "")
        with patch("modules.enedis_service.CFG") as mock_cfg:
            mock_cfg.ENEDIS_TOKEN = ""
            mock_cfg.ENEDIS_PRM   = ""
            assert svc.is_configured() is False

    def test_false_when_token_only(self):
        svc = self._make_service()
        with patch("modules.enedis_service.CFG") as mock_cfg:
            mock_cfg.ENEDIS_TOKEN = "token123"
            mock_cfg.ENEDIS_PRM   = ""
            assert svc.is_configured() is False

    def test_true_when_both_present(self):
        svc = self._make_service()
        with patch("modules.enedis_service.CFG") as mock_cfg:
            mock_cfg.ENEDIS_TOKEN = "token123"
            mock_cfg.ENEDIS_PRM   = "prm456"
            assert svc.is_configured() is True


# ── _store_rows() ─────────────────────────────────────────────────────────────

class TestStoreRows:
    @pytest.fixture
    def service(self, tmp_path):
        """EnedisService avec thread désactivé et data_cache pointant vers tmp."""
        from modules.data_cache import DataCache
        dc = DataCache(path=tmp_path / "cache.db")
        with (
            patch("modules.enedis_service.threading.Thread"),
            patch("modules.enedis_service.data_cache", dc),
        ):
            svc = EnedisService()
            svc._dc = dc
        return svc, dc

    def test_store_rows_writes_to_history(self, service):
        svc, dc = service
        with patch("modules.enedis_service.data_cache", dc):
            svc._store_rows([("2024-06-01", 12.345)])
        rows = dc.read_history("enedis_daily")
        assert len(rows) == 1
        assert rows[0]["value"] == "12.345"
        assert rows[0]["unit"] == "kWh"

    def test_store_rows_timestamp_is_noon(self, service):
        svc, dc = service
        with patch("modules.enedis_service.data_cache", dc):
            svc._store_rows([("2024-06-15", 8.0)])
        rows = dc.read_history("enedis_daily")
        dt = datetime.fromtimestamp(rows[0]["ts"])
        assert dt.hour == 12

    def test_store_rows_multiple_days(self, service):
        svc, dc = service
        with patch("modules.enedis_service.data_cache", dc):
            svc._store_rows([
                ("2024-06-01", 10.0),
                ("2024-06-02", 11.0),
                ("2024-06-03", 12.0),
            ])
        rows = dc.read_history("enedis_daily")
        assert len(rows) == 3

    def test_store_rows_invalid_date_silently_skipped(self, service):
        svc, dc = service
        with patch("modules.enedis_service.data_cache", dc):
            svc._store_rows([("invalid-date", 5.0), ("2024-06-01", 9.0)])
        rows = dc.read_history("enedis_daily")
        assert len(rows) == 1


# ── read_history() ────────────────────────────────────────────────────────────

class TestReadHistory:
    @pytest.fixture
    def service_with_data(self, tmp_path):
        from modules.data_cache import DataCache
        dc = DataCache(path=tmp_path / "cache.db")
        dates = [date(2024, 6, i) for i in range(1, 6)]
        for d, kwh in zip(dates, [10.0, 11.0, 12.0, 11.5, 9.0]):
            ts = _date_to_ts(d)
            with dc._lock, dc._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO history (name,ts,source,value,unit) VALUES (?,?,?,?,?)",
                    ("enedis_daily", ts, "enedis", str(kwh), "kWh"),
                )
        with (
            patch("modules.enedis_service.threading.Thread"),
            patch("modules.enedis_service.data_cache", dc),
        ):
            svc = EnedisService()
        return svc, dc

    def test_returns_sorted_list(self, service_with_data):
        svc, dc = service_with_data
        with patch("modules.enedis_service.data_cache", dc):
            rows = svc.read_history()
        dates = [r["date"] for r in rows]
        assert dates == sorted(dates)

    def test_returns_correct_kwh(self, service_with_data):
        svc, dc = service_with_data
        with patch("modules.enedis_service.data_cache", dc):
            rows = svc.read_history()
        assert rows[0]["kwh"] == pytest.approx(10.0)

    def test_deduplicates_same_date(self, service_with_data):
        svc, dc = service_with_data
        # Insère une entrée dupliquée pour le 01/06
        d = date(2024, 6, 1)
        ts2 = _date_to_ts(d) + 0.001
        with dc._lock, dc._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO history (name,ts,source,value,unit) VALUES (?,?,?,?,?)",
                ("enedis_daily", ts2, "enedis", "99.0", "kWh"),
            )
        with patch("modules.enedis_service.data_cache", dc):
            rows = svc.read_history()
        june_1_rows = [r for r in rows if r["date"] == date(2024, 6, 1)]
        assert len(june_1_rows) == 1


# ── _schedule_loop / thread démarrage ────────────────────────────────────────

class TestThreadStartup:
    def test_thread_started_on_init(self):
        mock_thread = MagicMock()
        with patch("modules.enedis_service.threading.Thread", return_value=mock_thread):
            EnedisService()
        mock_thread.start.assert_called_once()

    def test_thread_is_daemon(self):
        created_thread = None

        def capture_thread(*args, **kwargs):
            nonlocal created_thread
            created_thread = threading.Thread(*args, **kwargs)
            return created_thread

        with patch("modules.enedis_service.threading.Thread", side_effect=capture_thread):
            try:
                EnedisService()
            except Exception:
                pass
        if created_thread:
            assert created_thread.daemon is True


# ── _fetch_chunk() — API conso.boris.sh « consommation_quotidienne » ─────────

def _resp(status, body):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = str(body)
    r.content = b"x"
    return r


class TestFetchChunk:
    @pytest.fixture
    def svc(self):
        with patch("modules.enedis_service.threading.Thread"):
            return EnedisService()

    def _call(self, svc, resp, start=date(2026, 11, 26), end=date(2026, 12, 5)):
        with (
            patch("modules.enedis_service.CFG") as cfg,
            patch("modules.enedis_service.requests.get", return_value=resp) as get,
        ):
            cfg.ENEDIS_PRM, cfg.ENEDIS_TOKEN = "12345678901234", "tok"
            return svc._fetch_chunk(start, end), get

    def test_uses_new_endpoint_and_params(self, svc):
        _, get = self._call(svc, _resp(200, {"grandeur": []}))
        url = get.call_args.args[0]
        assert url.endswith("/api/consommation_quotidienne")
        assert get.call_args.kwargs["params"] == {
            "pointId": "12345678901234", "dateDebut": "2026-11-26", "dateFin": "2026-12-05",
        }

    def test_parses_points_wh_to_kwh(self, svc):
        body = {"grandeur": [{"grandeurMetier": "CONS", "unite": "Wh", "points": [
            {"v": "31040", "d": "2026-11-26"}, {"v": "37792", "d": "2026-12-04"}]}]}
        rows, _ = self._call(svc, _resp(200, body))
        assert rows == [("2026-11-26", 31.04), ("2026-12-04", 37.792)]

    def test_404_is_an_error_not_empty_data(self, svc):
        body = {"status": 404, "message": "Cette API a été coupée par Enedis."}
        rows, _ = self._call(svc, _resp(404, body))
        assert rows is None
        assert "404" in svc.last_error and "coupée" in svc.last_error

    def test_400_history_deadline_retries_one_year_later(self, svc):
        err = _resp(400, {"status": 400, "error": {
            "error": "ADAM-DC-0016",
            "error_description": "La date de début doit etre superieure à la date limite d'historique."}})
        ok = _resp(200, {"grandeur": [{"points": [{"v": "1000", "d": "2025-01-01"}]}]})
        with (
            patch("modules.enedis_service.CFG"),
            patch("modules.enedis_service.requests.get", side_effect=[err, ok]) as get,
        ):
            rows = svc._fetch_chunk(date(2023, 1, 1), date(2025, 6, 1))
        assert rows == [("2025-01-01", 1.0)]
        assert get.call_args.kwargs["params"]["dateDebut"] == "2024-01-01"

    def test_400_other_error_reports_description(self, svc):
        err = _resp(400, {"status": 400, "error": {
            "error": "ADAM-ERR0152",
            "error_description": "La date de fin doit être antérieure ou égale à la date du jour."}})
        rows, _ = self._call(svc, err)
        assert rows is None
        assert "date de fin" in svc.last_error

    def test_unreadable_body_is_an_error(self, svc):
        rows, _ = self._call(svc, _resp(200, ["unexpected"]))
        assert rows is None
        assert svc.last_error.startswith("Réponse illisible")
