"""
Tests unitaires pour modules/collector_loop.py — collecte NextDNS.

Cible surtout `network.dns.health` : la clé qui dit si le dernier cycle a
abouti. Les clés de données (network.dns.blocked, …) ne sont écrites qu'en cas
de succès, elles ne peuvent donc pas signaler un échec — un cycle raté les
laisse intactes, et le mini-dashboard les croyait à jour.
"""
from unittest.mock import MagicMock, patch

import pytest

from modules import collector_loop


@pytest.fixture
def cache():
    """data_cache et data_logger remplacés par des espions : aucun accès à la base réelle."""
    with patch.object(collector_loop, "data_cache", MagicMock()) as m, \
         patch.object(collector_loop, "data_logger", MagicMock()):
        yield m


@pytest.fixture
def dns(cache):
    """
    Client NextDNS simulé, configuré, en bonne santé, avec la passe par
    appareil neutralisée (cadence de 600 s, testée séparément).
    """
    collector_loop._last_dns_device_run = 0.0
    client = MagicMock()
    client.configured.return_value = True
    client.last_error = None
    client.get_status.return_value = {"total": 100, "blocked": 20, "rate": 20.0}
    client.get_traffic_countries.return_value = [{"country": "FR", "queries": 100}]
    client.get_devices.return_value = []
    with patch.object(collector_loop, "nextdns_client", client):
        yield client


def _health(cache) -> dict:
    """Valeur écrite sous network.dns.health lors du dernier appel."""
    for call in cache.write.call_args_list:
        if call.args and call.args[0] == "network.dns.health":
            return call.args[1]
    raise AssertionError("network.dns.health non écrit")


class TestHealthKey:
    def test_written_on_success(self, dns, cache):
        assert collector_loop.collect_nextdns_once() is True
        assert _health(cache)["ok"] is True

    def test_reports_failure_when_an_endpoint_errored(self, dns, cache):
        """
        Le cas signalé : les stats passent (donc network.dns.blocked reste
        frais), les destinations échouent. Le cycle ne doit pas être « ok ».
        """
        dns.get_traffic_countries.return_value = []
        dns.last_error = "destinations : ('Connection aborted.', OSError(5, …))"

        assert collector_loop.collect_nextdns_once() is False
        health = _health(cache)
        assert health["ok"] is False
        assert "Connection aborted" in health["error"]
        assert "pays de destination" in health["failed"]

    def test_reports_failure_when_status_unavailable(self, dns, cache):
        dns.get_status.return_value = None
        assert collector_loop.collect_nextdns_once() is False
        assert _health(cache)["ok"] is False

    def test_empty_countries_without_error_is_not_a_failure(self, dns, cache):
        """Une liste vide sans erreur est une réponse légitime (profil calme)."""
        dns.get_traffic_countries.return_value = []
        assert collector_loop.collect_nextdns_once() is True
        assert _health(cache)["ok"] is True

    def test_written_even_when_everything_fails(self, dns, cache):
        dns.get_status.return_value = None
        dns.get_traffic_countries.return_value = []
        dns.get_devices.return_value = []
        dns.last_error = "status : timeout"
        collector_loop.collect_nextdns_once()
        assert _health(cache)["ok"] is False

    def test_skipped_when_not_configured(self, dns, cache):
        dns.configured.return_value = False
        assert collector_loop.collect_nextdns_once() is None
        assert not cache.write.called


class TestGlobalMetrics:
    def test_persists_status_metrics(self, dns, cache):
        collector_loop.collect_nextdns_once()
        written = {c.args[0] for c in cache.write.call_args_list}
        assert {"network.dns.blocked", "network.dns.rate",
                "network.dns.total", "network.dns.countries"} <= written

    def test_no_metric_written_when_status_failed(self, dns, cache):
        dns.get_status.return_value = None
        collector_loop.collect_nextdns_once()
        written = {c.args[0] for c in cache.write.call_args_list}
        assert "network.dns.blocked" not in written


class TestPerDevicePass:
    def test_flags_failure_of_a_device_status(self, dns, cache):
        dns.get_devices.return_value = [{"id": "CQ46P", "name": "lavolte", "queries": 10}]
        # Global OK, mais l'appel scopé sur l'appareil échoue.
        dns.get_status.side_effect = lambda device=None: (
            None if device else {"total": 100, "blocked": 20, "rate": 20.0})
        dns.last_error = "status : boom"
        assert collector_loop.collect_nextdns_once() is False
        assert "détail par appareil" in _health(cache)["failed"]

    def test_throttled_pass_is_not_a_failure(self, dns, cache):
        collector_loop.collect_nextdns_once()          # consomme la fenêtre
        cache.reset_mock()
        assert collector_loop.collect_nextdns_once() is True   # passe sautée
        assert _health(cache)["ok"] is True
