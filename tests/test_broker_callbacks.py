"""
Tests unitaires pour modules/broker_callbacks.py — badge de statut des sources.

_apply_health() est la garde qui empêche d'afficher « À JOUR » sur une source
dont la dernière collecte a échoué : les données en base sont fraîches (elles
n'ont simplement pas été réécrites), seule la clé `*.health` sait que le cycle
s'est mal passé.
"""
import time
from datetime import date, datetime, timedelta

import pytest

from modules import broker_callbacks
from modules.broker_callbacks import _apply_health, _enedis_state, _tri_state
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


def _noon_ts(days_ago: int) -> float:
    """Horodatage d'un point enedis_daily : midi local du jour mesuré."""
    d = date.today() - timedelta(days=days_ago)
    return datetime(d.year, d.month, d.day, 12, 0).timestamp()


class TestEnedisState:
    """
    Enedis se juge en jours calendaires : le fetch quotidien du matin ne
    rapporte que des journées closes, la veille est donc le mieux qu'on puisse
    avoir. Une règle en heures faisait basculer le badge en PÉRIMÉ chaque
    après-midi (veille à midi = plus de 26 h) sur une collecte pourtant à jour.
    """

    def test_yesterday_is_fresh(self):
        label, color, detail = _enedis_state(_noon_ts(1))
        assert (label, color) == ("À JOUR", CP["green"])
        assert "hier" in detail

    def test_verdict_does_not_depend_on_time_of_day(self, monkeypatch):
        """
        Le cas signalé : le 07/08 en fin d'après-midi, la donnée du 06/08 (midi)
        a plus de 26 h — l'ancienne règle en heures affichait PÉRIMÉ alors que
        le fetch du matin avait fait son travail.
        """
        class _FixedToday(date):
            @classmethod
            def today(cls):
                return date(2026, 8, 7)

        monkeypatch.setattr(broker_callbacks, "date", _FixedToday)
        ts = datetime(2026, 8, 6, 12, 0).timestamp()
        label, _, detail = _enedis_state(ts)
        assert label == "À JOUR"
        assert "06/08" in detail

    def test_today_is_fresh(self):
        assert _enedis_state(_noon_ts(0))[0] == "À JOUR"

    def test_two_days_old_is_stale(self):
        label, color, detail = _enedis_state(_noon_ts(2))
        assert (label, color) == ("PÉRIMÉ", CP["orange"])
        assert "2 jours" in detail

    def test_missing(self):
        assert _enedis_state(None)[0] == "AUCUNE DONNÉE"
