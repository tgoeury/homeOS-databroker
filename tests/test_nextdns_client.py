"""Tests unitaires pour modules/nextdns_client.py — NextDNSClient."""
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from modules.nextdns_client import NextDNSClient


@pytest.fixture
def client():
    return NextDNSClient()


@pytest.fixture
def configured_client():
    """Client avec des credentials NextDNS factices."""
    c = NextDNSClient()
    with patch("modules.nextdns_client.config") as mock_cfg:
        mock_cfg.NEXTDNS_API_KEY    = "fake_key_abc123"
        mock_cfg.NEXTDNS_PROFILE_ID = "abc123"
        c._cfg = mock_cfg
    return c


# ── configured() ──────────────────────────────────────────────────────────────

class TestConfigured:
    def test_false_when_api_key_empty(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = ""
            mock_cfg.NEXTDNS_PROFILE_ID = "abc123"
            c = NextDNSClient()
            assert c.configured() is False

    def test_false_when_profile_id_empty(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "key"
            mock_cfg.NEXTDNS_PROFILE_ID = ""
            c = NextDNSClient()
            assert c.configured() is False

    def test_true_when_both_present(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "key"
            mock_cfg.NEXTDNS_PROFILE_ID = "prof"
            c = NextDNSClient()
            assert c.configured() is True


# ── _get() — cache TTL ────────────────────────────────────────────────────────

class TestInternalGet:
    def _make_resp(self, data):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = data
        return resp

    def test_returns_none_when_not_configured(self, client):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = ""
            mock_cfg.NEXTDNS_PROFILE_ID = ""
            c = NextDNSClient()
            assert c._get("analytics/status") is None

    def test_caches_result_within_ttl(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "key"
            mock_cfg.NEXTDNS_PROFILE_ID = "prof"
            c = NextDNSClient()
            resp = self._make_resp({"data": []})
            with patch.object(c._session, "get", return_value=resp) as mock_get:
                c._get("analytics/status")
                c._get("analytics/status")
            mock_get.assert_called_once()   # second call uses cache

    def test_refetches_after_ttl_expired(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "key"
            mock_cfg.NEXTDNS_PROFILE_ID = "prof"
            c = NextDNSClient()
            resp = self._make_resp({"data": []})
            with patch.object(c._session, "get", return_value=resp) as mock_get:
                c._get("analytics/status")
                # Expire le cache
                for key in c._cache:
                    c._cache[key]["ts"] = time.time() - c.TTL - 1
                c._get("analytics/status")
            assert mock_get.call_count == 2


# ── get_status() ──────────────────────────────────────────────────────────────

class TestGetStatus:
    STATUS_RESPONSE = {
        "data": [
            {"status": "allowed",  "queries": 8000},
            {"status": "blocked",  "queries": 2000},
        ]
    }

    def test_returns_none_when_not_configured(self, client):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = ""
            mock_cfg.NEXTDNS_PROFILE_ID = ""
            c = NextDNSClient()
            assert c.get_status() is None

    def test_calculates_total(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=self.STATUS_RESPONSE):
                result = c.get_status()
        assert result["total"] == 10000

    def test_calculates_blocked(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=self.STATUS_RESPONSE):
                result = c.get_status()
        assert result["blocked"] == 2000

    def test_calculates_rate(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=self.STATUS_RESPONSE):
                result = c.get_status()
        assert result["rate"] == pytest.approx(20.0)

    def test_rate_zero_when_no_queries(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value={"data": []}):
                result = c.get_status()
        assert result["rate"] == 0.0

    def test_returns_none_on_api_failure(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=None):
                assert c.get_status() is None


# ── get_traffic_countries() ───────────────────────────────────────────────────

class TestGetTrafficCountries:
    COUNTRIES_RESPONSE = {
        "data": [
            {"code": "US", "queries": 3000},
            {"code": "FR", "queries": 1500},
            {"code": "",   "queries": 500},   # code vide → filtré
        ]
    }

    def test_returns_countries_list(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=self.COUNTRIES_RESPONSE):
                result = c.get_traffic_countries()
        assert len(result) == 2
        assert result[0]["country"] == "US"
        assert result[1]["country"] == "FR"

    def test_filters_empty_country_code(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=self.COUNTRIES_RESPONSE):
                result = c.get_traffic_countries()
        assert all(r["country"] for r in result)

    def test_returns_empty_list_on_failure(self):
        with patch("modules.nextdns_client.config") as mock_cfg:
            mock_cfg.NEXTDNS_API_KEY    = "k"
            mock_cfg.NEXTDNS_PROFILE_ID = "p"
            c = NextDNSClient()
            with patch.object(c, "_get", return_value=None):
                assert c.get_traffic_countries() == []


# ── get_devices() ─────────────────────────────────────────────────────────────

@pytest.fixture
def client_cfg():
    """Client configuré, sans mock de _get : à combiner avec patch.object."""
    with patch("modules.nextdns_client.config") as mock_cfg:
        mock_cfg.NEXTDNS_API_KEY    = "k"
        mock_cfg.NEXTDNS_PROFILE_ID = "p"
        yield NextDNSClient()


class TestGetDevices:
    DEVICES_RESPONSE = {
        "data": [
            {"id": "CQ46P", "name": "lavolte", "queries": 5121},
            {"id": "59LTK", "name": "nothing", "queries": 3398},
            {"queries": 12},                       # sans id → filtré
        ]
    }

    def test_returns_devices_list(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value=self.DEVICES_RESPONSE):
            result = client_cfg.get_devices()
        assert [d["id"] for d in result] == ["CQ46P", "59LTK"]
        assert result[0]["name"] == "lavolte"
        assert result[0]["queries"] == 5121

    def test_filters_entries_without_id(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value=self.DEVICES_RESPONSE):
            assert all(d["id"] for d in client_cfg.get_devices())

    def test_falls_back_to_id_when_name_missing(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value={"data": [{"id": "X", "queries": 1}]}):
            assert client_cfg.get_devices()[0]["name"] == "X"

    def test_returns_empty_list_on_failure(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value=None):
            assert client_cfg.get_devices() == []


# ── Filtre `device` sur status / destinations ─────────────────────────────────

class TestDeviceScope:
    def test_status_passes_device_param(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value={"data": []}) as mock_get:
            client_cfg.get_status(device="CQ46P")
        assert mock_get.call_args[0][1]["device"] == "CQ46P"

    def test_status_omits_device_param_when_global(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value={"data": []}) as mock_get:
            client_cfg.get_status()
        assert "device" not in mock_get.call_args[0][1]

    def test_countries_passes_device_param(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value={"data": []}) as mock_get:
            client_cfg.get_traffic_countries(device="59LTK")
        assert mock_get.call_args[0][1]["device"] == "59LTK"

    def test_countries_omits_device_param_when_global(self, client_cfg):
        with patch.object(client_cfg, "_get", return_value={"data": []}) as mock_get:
            client_cfg.get_traffic_countries()
        assert "device" not in mock_get.call_args[0][1]

    def test_device_scoped_requests_are_cached_separately(self, client_cfg):
        """Le device fait partie de la clé de cache : deux appareils = deux appels."""
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"data": []}
        with patch.object(client_cfg._session, "get", return_value=resp) as mock_get:
            client_cfg.get_status(device="A")
            client_cfg.get_status(device="B")
            client_cfg.get_status(device="A")   # celui-ci vient du cache
        assert mock_get.call_count == 2


# ── last_error — suivi des endpoints en échec ─────────────────────────────────

class TestLastError:
    """
    Le retour None/[] des getters ne distingue pas « l'API n'a rien » de
    « l'appel a échoué » : c'est last_error qui tranche, et dont dépend le
    badge du mini-dashboard.
    """

    def _fail(self, exc):
        return MagicMock(side_effect=exc)

    def test_none_when_no_call_made(self, client_cfg):
        assert client_cfg.last_error is None

    def test_set_on_connection_error(self, client_cfg):
        boom = requests.ConnectionError(
            "('Connection aborted.', OSError(5, 'Input/output error'))")
        with patch.object(client_cfg._session, "get", side_effect=boom):
            client_cfg.get_traffic_countries()
        assert "destinations" in client_cfg.last_error
        assert "Connection aborted" in client_cfg.last_error

    def test_set_on_http_error(self, client_cfg):
        resp = MagicMock()
        resp.status_code = 403
        err  = requests.HTTPError(response=resp)
        resp.raise_for_status.side_effect = err
        with patch.object(client_cfg._session, "get", return_value=resp):
            client_cfg.get_status()
        assert "HTTP 403" in client_cfg.last_error

    def test_cleared_when_endpoint_recovers(self, client_cfg):
        with patch.object(client_cfg._session, "get", side_effect=requests.ConnectionError("boom")):
            client_cfg.get_status()
        assert client_cfg.last_error is not None

        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        ok.json.return_value = {"data": []}
        with patch.object(client_cfg._session, "get", return_value=ok):
            client_cfg.get_status()
        assert client_cfg.last_error is None

    def test_survives_success_of_another_endpoint(self, client_cfg):
        """
        Le cas signalé : analytics/destinations échoue, analytics/status passe.
        L'erreur doit rester visible — sans quoi le dashboard affiche « À JOUR ».
        """
        ok = MagicMock()
        ok.raise_for_status = MagicMock()
        ok.json.return_value = {"data": []}

        def _get(url, **kwargs):
            if "destinations" in url:
                raise requests.ConnectionError("('Connection aborted.', OSError(5, …))")
            return ok

        with patch.object(client_cfg._session, "get", side_effect=_get):
            client_cfg.get_status()
            client_cfg.get_traffic_countries()
        assert client_cfg.last_error is not None
        assert "destinations" in client_cfg.last_error


# ── Robustesse du transport ───────────────────────────────────────────────────

class TestTransport:
    def test_https_adapter_retries_get(self, client_cfg):
        """Les GET doivent être rejoués : une connexion keep-alive fermée entre
        deux cycles casse le premier essai, pas le second."""
        retry = client_cfg._session.get_adapter("https://api.nextdns.io").max_retries
        assert retry.total >= 1
        assert "GET" in retry.allowed_methods

    def test_calls_are_serialized_across_threads(self, client_cfg):
        """
        requests.Session n'est pas thread-safe : deux threads ne doivent jamais
        être dans la requête en même temps (thread collector + callback Dash).
        """
        import threading

        concurrent = []
        inflight   = {"n": 0}

        def _slow(url, **kwargs):
            inflight["n"] += 1
            concurrent.append(inflight["n"])
            time.sleep(0.02)
            inflight["n"] -= 1
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {"data": []}
            return resp

        with patch.object(client_cfg._session, "get", side_effect=_slow):
            threads = [threading.Thread(target=client_cfg.get_status,
                                        kwargs={"device": f"dev{i}"}) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert max(concurrent) == 1

    def test_connection_pool_is_emptied_after_each_call(self, client_cfg):
        """
        Régression : api.nextdns.io ferme la connexion après chaque réponse.
        Réutiliser la socket rendue au pool faisait échouer un appel sur deux
        (« Connection aborted. OSError(5, 'Input/output error') »).
        """
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"data": []}
        with patch.object(client_cfg._session, "get", return_value=resp), \
             patch.object(client_cfg._session, "close") as mock_close:
            client_cfg.get_status()
        mock_close.assert_called_once()

    def test_connection_pool_is_emptied_even_on_failure(self, client_cfg):
        with patch.object(client_cfg._session, "get", side_effect=requests.ConnectionError("boom")), \
             patch.object(client_cfg._session, "close") as mock_close:
            client_cfg.get_status()
        mock_close.assert_called_once()
