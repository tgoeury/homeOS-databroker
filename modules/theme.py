"""
HomeOS — modules/theme.py
Thème du data broker : la charte graphique homeOS + les constantes propres à ce projet.

Palette (CP), polices et helpers de style viennent de modules/homeos_theme.py, copie de
la charte de référence SmartHome/[prod] homeos_theme posée par son sync.py : ne pas la
modifier ici (tests/test_homeos_theme.py le refuse). Le reste du projet continue
d'importer depuis modules.theme.
"""

import copy

from modules.homeos_theme import (
    CP,
    CUT_LG,
    CUT_MD,
    CUT_SM,
    FONT_HUD,
    FONT_MONO,
    SERIES_COLORS,
    badge_dot_style,
    card_style,
    label_style,
    section_title_style,
    value_style,
)
from modules.homeos_theme import PLOTLY_THEME as _PLOTLY_CHARTE

__all__ = [
    "CP", "CUT_LG", "CUT_MD", "CUT_SM", "FONT_HUD", "FONT_MONO", "PLOTLY_THEME",
    "SERIES_COLORS", "WORLDMAP_HEIGHT", "badge_dot_style", "card_style", "label_style",
    "section_title_style", "value_style",
]

# ── Hauteurs de graphes ────────────────────────────────────────────────────────
WORLDMAP_HEIGHT = 420   # px — figure Plotly ET conteneur CSS dcc.Graph

# ── Thème Plotly ───────────────────────────────────────────────────────────────
# Celui de la charte, plus le suffixe « ° » par défaut sur l'axe Y : comportement
# historique de ce projet (la charte n'impose plus de suffixe).
PLOTLY_THEME = copy.deepcopy(_PLOTLY_CHARTE)
PLOTLY_THEME["yaxis"]["ticksuffix"] = "°"
