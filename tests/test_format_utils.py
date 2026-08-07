"""Tests unitaires pour modules/format_utils.py — formatage d'affichage."""

from modules.format_utils import fmt_age, fmt_bytes


# ── fmt_bytes() ───────────────────────────────────────────────────────────────

class TestFmtBytes:
    def test_terabytes(self):
        assert fmt_bytes(8_000_000_000_000) == "8.0 TB"

    def test_gigabytes(self):
        assert fmt_bytes(1_500_000_000) == "1.5 GB"

    def test_megabytes(self):
        assert fmt_bytes(2_000_000) == "2.0 MB"

    def test_megabytes_large(self):
        assert fmt_bytes(500_000_000) == "500.0 MB"

    def test_kilobytes(self):
        assert fmt_bytes(1024) == "1.0 KB"

    def test_bytes_fallback(self):
        assert fmt_bytes(812) == "812 B"

    def test_zero(self):
        assert fmt_bytes(0) == "0 B"

    def test_scale_boundaries_are_inclusive(self):
        assert fmt_bytes(1e3) == "1.0 KB"
        assert fmt_bytes(1e6) == "1.0 MB"
        assert fmt_bytes(1e9) == "1.0 GB"
        assert fmt_bytes(1e12) == "1.0 TB"


# ── fmt_age() ─────────────────────────────────────────────────────────────────

class TestFmtAge:
    def test_seconds(self):
        assert fmt_age(42) == "42 s"

    def test_seconds_truncated(self):
        assert fmt_age(42.9) == "42 s"

    def test_minutes(self):
        assert fmt_age(7 * 60 + 30) == "7 min"

    def test_hours(self):
        assert fmt_age(3 * 3600 + 720) == "3.2 h"

    def test_days(self):
        assert fmt_age(36 * 3600) == "1.5 j"

    def test_unit_boundaries(self):
        assert fmt_age(59) == "59 s"
        assert fmt_age(60) == "1 min"
        assert fmt_age(3599) == "59 min"
        assert fmt_age(3600) == "1.0 h"
        assert fmt_age(86399) == "24.0 h"
        assert fmt_age(86400) == "1.0 j"
