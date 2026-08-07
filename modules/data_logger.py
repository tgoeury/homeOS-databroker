"""
HomeOS — modules/data_logger.py
Façade légère vers DataCache.log() — conservée pour compatibilité des appelants.

Tout l'historique est stocké dans la base SQLite désignée par DATABASE
(config.py), table history. Les anciens CSV du dossier history/ voisin de la
base ne sont plus utilisés (importés une seule fois par DataCache au démarrage).
"""

from modules.data_cache import data_cache


class DataLogger:
    def log(self, name: str, value, unit: str, source: str) -> None:
        data_cache.log(name, value, unit, source)

    def log_many(self, entries: list[tuple]) -> None:
        """Plusieurs séries en une seule transaction. entries: [(name, value, unit, source), …]"""
        data_cache.log_many(entries)


data_logger = DataLogger()
