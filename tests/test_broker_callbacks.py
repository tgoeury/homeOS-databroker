"""
Tests unitaires pour modules/broker_callbacks.py — badge de statut des sources.

_apply_health() est la garde qui empêche d'afficher « À JOUR » sur une source
dont la dernière collecte a échoué : les données en base sont fraîches (elles
n'ont simplement pas été réécrites), seule la clé `*.health` sait que le cycle
s'est mal passé.
"""
import time

import pytest

from modules.broker_callbacks import _apply_health, _tri_state
from modules.theme import CP

_MAX_AGE = 180
_OK = ("À JOUR", CP["green"], "Dernier fetch il y a 30s")


def _entry(value, age: float = 5.0) -> dict:
    return {"value": value, "unit": "", "source": "nextdns",
            "updated_at": time.time() - age}


class TestApplyHealth:
    def test_passthrough_when_healthy(self):
        entry = _entry({"ok": True, "failed": [], "error": None})
        assert _apply_health(entry, 30.0, _MAX_AGE, *_OK) == _OK

    def test_passthrough_when_no_health_recorded(self):
        assert _apply_health(None, 30.0, _MAX_AGE, *_OK) == _OK

    def test_degraded_when_last_cycle_failed(self):
        """Le cas signalé : données fraîches en base, cycle en erreur."""
        entry = _entry({"ok": False, "failed": ["pays de destination"],
                        "error": "destinations : ('Connection aborted.', OSError(5, …))"})
        label, color, detail = _apply_health(entry, 30.0, _MAX_AGE, *_OK)
        assert label == "DÉGRADÉ"
        assert color == CP["orange"]
        assert "Connection aborted" in detail

    def test_failed_when_no_data_at_all(self):
        entry = _entry({"ok": False, "failed": ["statistiques DNS"], "error": None})
        label, color, detail = _apply_health(entry, None, _MAX_AGE, "AUCUNE DONNÉE",
                                             CP["red"], "Aucun fetch")
        assert label == "ÉCHEC"
        assert color == CP["red"]
        assert "statistiques DNS" in detail

    def test_falls_back_to_failed_list_without_error_message(self):
        entry = _entry({"ok": False, "failed": ["pays de destination"], "error": None})
        _, _, detail = _apply_health(entry, 30.0, _MAX_AGE, *_OK)
        assert "pays de destination" in detail

    def test_stale_verdict_is_ignored(self):
        """
        Plus aucun cycle depuis longtemps (service redémarré, boucle morte) :
        c'est l'ancienneté des données qui décrit la situation, pas un vieux
        message d'erreur.
        """
        entry = _entry({"ok": False, "failed": [], "error": "boom"}, age=_MAX_AGE + 60)
        stale = ("PÉRIMÉ", CP["orange"], "Dernier fetch il y a 1h")
        assert _apply_health(entry, 3600.0, _MAX_AGE, *stale) == stale

    def test_ignores_malformed_value(self):
        assert _apply_health(_entry("pas un dict"), 30.0, _MAX_AGE, *_OK) == _OK


class TestTriState:
    def test_fresh(self):
        assert _tri_state(10.0, 180)[0] == "À JOUR"

    def test_stale(self):
        assert _tri_state(500.0, 180)[0] == "PÉRIMÉ"

    def test_missing(self):
        assert _tri_state(None, 180)[0] == "AUCUNE DONNÉE"
