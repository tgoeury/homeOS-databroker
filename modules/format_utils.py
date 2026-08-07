"""
HomeOS — modules/format_utils.py
Formatage de valeurs pour l'affichage. Sans dépendance : ni config, ni I/O.

Existait en deux exemplaires divergents (broker_callbacks._fmt_bytes, qui
s'arrêtait au Ko, et synology_client._fmt_bytes, qui montait au To en sautant
le Ko). Une seule échelle complète couvre les deux usages : la taille du
fichier SQLite et les volumes du NAS.
"""

# Multiples décimaux (1 ko = 1000 o), comme DSM et les fabricants de disques —
# pas les multiples binaires de 1024.
_SCALES = (
    (1e12, "TB"),
    (1e9,  "GB"),
    (1e6,  "MB"),
    (1e3,  "KB"),
)


def fmt_bytes(n: float) -> str:
    """Taille en octets → chaîne lisible ("51.6 MB", "1.4 TB", "812 B")."""
    for factor, unit in _SCALES:
        if n >= factor:
            return f"{n / factor:.1f} {unit}"
    return f"{int(n)} B"


def fmt_age(seconds: float) -> str:
    """Ancienneté en secondes → chaîne lisible ("42 s", "7 min", "3.2 h", "1.5 j")."""
    if seconds < 60:
        return f"{int(seconds)} s"
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} j"
