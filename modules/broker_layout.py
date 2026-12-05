"""
HomeOS data_broker — modules/broker_layout.py
Layout du mini-dashboard de supervision : une seule page, thème Cyberpunk
partagé avec les autres apps HomeOS (charte homeOS : modules/theme.py → homeos_theme.py, assets/00-homeos-*.css).
"""

from dash import dcc, html

import config as CFG
from modules.theme import CP, FONT_HUD, FONT_MONO, card_style, label_style, section_title_style, value_style

SOURCES = [
    ("mqtt",      "MQTT / ZIGBEE2MQTT"),
    ("weather",   "MÉTÉO (OPENMETEO)"),
    ("enedis",    "ENEDIS"),
    ("network",   "RÉSEAU (NMAP)"),
    ("nextdns",   "NEXTDNS"),
    ("synology",  "NAS SYNOLOGY"),
]


def _link_button(text: str, link_id: str) -> html.A:
    """Bouton topbar vers un autre dashboard HomeOS (href résolu côté client)."""
    return html.A(text, id=link_id, href="#", className="link-btn")


def _topbar() -> html.Div:
    return html.Div([
        html.Div([
            html.Div([
                html.Span("DATA"),
                html.Span("BROKER", style={"color": CP["yellow"]}),
            ], style={
                "fontSize": "26px", "fontWeight": "700",
                "letterSpacing": "4px", "color": CP["cyan"], "lineHeight": "1",
            }),
            html.Div(CFG.HOME_NAME.upper(), style={
                "fontSize": "12px", "letterSpacing": "3px",
                "color": CP["text_dim"], "fontFamily": FONT_MONO, "marginTop": "3px",
            }),
        ], style={"padding": "12px 20px", "minWidth": "220px"}),
        html.Div(style={"flex": "1"}),
        # Liens vers les dashboards voisins, à gauche de l'horloge
        html.Div([
            _link_button("◂ EXTENDED DASHBOARD", "btn-open-extended"),
            _link_button("MAIN DASHBOARD ▸", "btn-open-main"),
        ], style={"display": "flex", "alignItems": "center", "gap": "10px",
                  "padding": "10px 16px", "borderLeft": "1px solid rgba(0,229,255,0.1)",
                  "borderRight": "1px solid rgba(0,229,255,0.1)"}),
        html.Div([
            html.Div(id="broker-clock", style={
                "fontSize": "28px", "fontWeight": "700", "fontFamily": FONT_MONO,
                "color": CP["yellow"], "letterSpacing": "3px", "lineHeight": "1",
            }),
        ], style={"padding": "10px 20px", "textAlign": "right"}),
    ], style={
        "display": "flex", "alignItems": "stretch",
        "borderBottom": "1px solid rgba(0,229,255,0.15)",
        "background": "rgba(6,8,16,0.97)", "flexShrink": "0",
    })


def _source_card(source_id: str, title: str, refreshable: bool = True) -> html.Div:
    children = [
        html.Div([
            html.Div(title, style=label_style()),
            html.Div(style={
                "width": "10px", "height": "10px", "borderRadius": "50%",
                "background": CP["text_dim"],
            }, id=f"src-dot-{source_id}"),
        ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center"}),
        html.Div("—", id=f"src-state-{source_id}", style=value_style(size="22px")),
        html.Div("—", id=f"src-detail-{source_id}", style={
            "fontSize": "12px", "color": CP["text_dim"], "fontFamily": FONT_MONO,
            "marginTop": "6px", "minHeight": "16px",
        }),
    ]
    if refreshable:
        children.append(html.Button(
            "FORCER LE RAFRAÎCHISSEMENT", id=f"src-refresh-{source_id}", n_clicks=0, style={
                "marginTop": "10px", "width": "100%", "background": "transparent",
                "border": f"1px solid {CP['border']}", "color": CP["cyan"],
                "fontFamily": FONT_MONO, "fontSize": "11px", "letterSpacing": "1px",
                "padding": "6px", "cursor": "pointer",
            },
        ))
    return html.Div(children, style=card_style(accent=CP["cyan"]))


def _db_stats_panel() -> html.Div:
    return html.Div([
        html.Div(f"BASE DE DONNÉES — {CFG.DATABASE}", style=section_title_style()),
        html.Div([
            html.Div([
                html.Div("TAILLE FICHIER", style=label_style()),
                html.Div("—", id="db-size", style=value_style(size="26px")),
            ], style={"flex": "1"}),
            html.Div([
                html.Div("CACHE SIZE", style=label_style()),
                html.Div("—", id="db-cache-rows", style=value_style(size="26px", color=CP["yellow"])),
            ], style={"flex": "1"}),
            html.Div([
                html.Div("HISTORY SIZE", style=label_style()),
                html.Div("—", id="db-history-rows", style=value_style(size="26px", color=CP["green"])),
            ], style={"flex": "1"}),
            html.Div([
                html.Div("TYPES OF ENTRIES", style=label_style()),
                html.Div("—", id="db-series-count", style=value_style(size="26px")),
            ], style={"flex": "1"}),
        ], style={"display": "flex", "gap": "20px", "marginBottom": "16px"}),
        html.Div(id="db-series-table"),
    ], style=card_style(accent=CP["yellow"], extra={"marginTop": "8px"}))


def build_layout() -> html.Div:
    return html.Div([
        dcc.Interval(id="interval-status", interval=CFG.INTERVAL_STATUS_MS, n_intervals=0),
        dcc.Interval(id="interval-clock", interval=1_000, n_intervals=0),
        # Cibles des boutons topbar — l'URL finale est construite côté client
        # (cf. app.py) à partir du hostname courant.
        # getattr : un config.py antérieur à ces clés reste utilisable.
        dcc.Store(id="links-cfg", data={
            "extended": {"port": getattr(CFG, "EXTENDED_DASHBOARD_PORT", 8070),
                         "url":  getattr(CFG, "EXTENDED_DASHBOARD_URL", "")},
            "main":     {"port": getattr(CFG, "MAIN_DASHBOARD_PORT", 8050),
                         "url":  getattr(CFG, "MAIN_DASHBOARD_URL", "")},
        }),
        _topbar(),
        html.Div([
            html.Div("SOURCES DE DONNÉES", style=section_title_style()),
            html.Div([
                _source_card(sid, title, refreshable=(sid != "mqtt"))
                for sid, title in SOURCES
            ], style={
                "display": "grid",
                "gridTemplateColumns": "repeat(auto-fit, minmax(260px, 1fr))",
                "gap": "16px", "marginBottom": "8px",
            }),
            _db_stats_panel(),
        ], style={"padding": "20px", "overflowY": "auto", "flex": "1"}),
    ], style={
        "display": "flex", "flexDirection": "column", "height": "100vh",
        "background": CP["bg0"], "fontFamily": FONT_HUD,
    })
