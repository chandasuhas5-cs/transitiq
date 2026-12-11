"""TRANSITIQ design system for the NiceGUI frontend: page shell, cards, stats, data-label chips."""
from __future__ import annotations

import html
from pathlib import Path
from contextlib import contextmanager
from typing import Iterator

from nicegui import ui

from frontend.session import Ctx

_STATIC = Path(__file__).with_name("static")
_V = int(max(f.stat().st_mtime for f in _STATIC.iterdir()))  # cache-busting version

HEAD = f"""
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Sora:wght@500;600;700&family=JetBrains+Mono:wght@500&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="">
<link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css" crossorigin="">
<link rel="stylesheet" href="https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
<script src="https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js" crossorigin=""></script>
<link rel="stylesheet" href="/tiq-static/transitiq.css?v={_V}">
<script src="/tiq-static/transitmap.js?v={_V}"></script>
<meta name="color-scheme" content="dark">
"""

LABELS = {"REAL GTFS": "real", "SIMULATED": "sim", "ESTIMATED": "est", "USER-SUBMITTED": "user", "SYNTHETIC": "syn"}
CROWD_COLORS = {"Low": "#34d399", "Moderate": "#eab308", "High": "#f97316", "Extreme": "#f05252"}
CHART_TEXT = "#8a9bb8"


def esc(s: object) -> str:
    return html.escape(str(s if s is not None else ""))


def chip(label: str) -> ui.html:
    cls = LABELS.get(label.split(" ")[0] if label not in LABELS else label, "syn")
    for k, v in LABELS.items():
        if label.startswith(k):
            cls = v
    return ui.html(f'<span class="tiq-chip {cls}">{esc(label)}</span>', sanitize=False)


def crowd_badge(level: str | None) -> ui.html:
    lvl = level if level in CROWD_COLORS else "Low"
    return ui.html(f'<span class="tiq-crowd {lvl}">{esc(level or "Unknown")}</span>', sanitize=False)


def card(classes: str = "", delay: float = 0) -> ui.card:
    c = ui.card().classes(f"tiq-card tiq-enter p-5 {classes}").props("flat")
    if delay:
        c.style(f"animation-delay:{delay:.2f}s")
    return c


def section_title(text: str, kicker: str | None = None, label: str | None = None) -> None:
    with ui.column().classes("gap-0"):
        if kicker:
            ui.label(kicker).classes("tiq-kicker")
        with ui.row().classes("items-center gap-2"):
            ui.label(text).classes("tiq-section-title")
            if label:
                chip(label)


def stat(label: str, value: float | int | str, suffix: str = "", sub: str | None = None, icon: str | None = None,
         decimals: int = 0, data_label: str | None = None, delay: float = 0) -> None:
    with card("min-w-[180px] flex-1", delay):
        with ui.row().classes("items-center justify-between w-full"):
            ui.label(label).classes("tiq-muted text-sm")
            if icon:
                ui.icon(icon).classes("text-cyan-300 text-xl")
        if isinstance(value, (int, float)):
            ui.html(f'<div class="tiq-stat-value" data-count-to="{value}" data-dec="{decimals}" data-suffix="{esc(suffix)}">'
                    f'{value:,.{decimals}f}{esc(suffix)}</div>', sanitize=False)
        else:
            ui.label(str(value)).classes("tiq-stat-value")
        with ui.row().classes("items-center gap-2"):
            if sub:
                ui.label(sub).classes("tiq-muted text-xs")
            if data_label:
                chip(data_label)


def count_up() -> None:
    ui.run_javascript("window.TIQ && TIQ.countUp()")


def bar(pct: float, color: str = "#22d3ee") -> None:
    w = max(0.0, min(100.0, pct))
    ui.html(f'<div class="tiq-bar"><span style="width:{w:.1f}%;background:{color}"></span></div>', sanitize=False).classes("w-full")


def load_color(lf: float | None) -> str:
    if lf is None:
        return "#22d3ee"
    return CROWD_COLORS["Extreme"] if lf > 1.05 else CROWD_COLORS["High"] if lf > 0.9 else \
        CROWD_COLORS["Moderate"] if lf > 0.6 else CROWD_COLORS["Low"]


def echart_base() -> dict:
    return {"backgroundColor": "transparent", "textStyle": {"color": CHART_TEXT, "fontFamily": "Inter"},
            "grid": {"left": 48, "right": 16, "top": 36, "bottom": 32},
            "tooltip": {"trigger": "axis", "backgroundColor": "#111a2e", "borderColor": "#22304d", "textStyle": {"color": "#e6edf7"}},
            "legend": {"textStyle": {"color": CHART_TEXT}, "top": 0},
            "animationDuration": 700}


NAV = {
    "passenger": [("/passenger", "Passenger")],
    "operator": [("/operator", "Operator")],
    "admin": [("/admin", "Admin")],
}


@contextmanager
def shell(ctx: Ctx, active: str = "") -> Iterator[None]:
    ui.add_head_html(HEAD)
    ui.colors(primary="#22d3ee", secondary="#14b8a6", accent="#a78bfa", positive="#34d399", negative="#f05252", warning="#f5b83d", info="#22d3ee", dark="#111a2e", dark_page="#0a1020")
    ui.query("body").classes("tiq-page-fade")
    with ui.header().classes("tiq-header px-4 py-2 items-center justify-between"):
        with ui.row().classes("items-center gap-6 no-wrap"):
            ui.html('<a href="/" class="tiq-brand text-lg">TRANSIT<b>IQ</b></a>', sanitize=False)
            links = [("/", "Home")]
            if ctx.user:
                for role in ("passenger", "operator", "admin"):
                    if role in ctx.user["roles"]:
                        links += NAV[role]
            ui.html('<nav class="tiq-nav">' + "".join(
                f'<a href="{h}" class="{"active" if h == active else ""}">{esc(t)}</a>' for h, t in links) + "</nav>",
                sanitize=False)
        with ui.row().classes("items-center gap-3 no-wrap"):
            if ctx.user:
                ui.label(ctx.user["name"]).classes("tiq-muted text-sm hidden md:block")
                with ui.button(icon="account_circle").props("flat round color=cyan"):
                    with ui.menu().classes("tiq-card"):
                        ui.label(ctx.user["email"]).classes("px-4 pt-3 text-sm tiq-muted")
                        ui.label("Roles: " + ", ".join(ctx.user["roles"])).classes("px-4 text-xs tiq-muted")
                        for h, t in links[1:]:
                            ui.menu_item(t, on_click=lambda h=h: ui.navigate.to(h))
                        ui.html(f'<form method="post" action="/auth/logout" class="px-4 pb-3 pt-2">'
                                f'<input type="hidden" name="csrf_token" value="{esc(ctx.csrf)}">'
                                f'<button class="tiq-btn-ghost px-3 py-1 text-sm" style="border:1px solid #22304d;border-radius:8px">'
                                f'Sign out</button></form>', sanitize=False)
            else:
                ui.button("Sign in", on_click=lambda: ui.navigate.to("/login")).classes("tiq-btn-primary").props("unelevated no-caps")
    with ui.column().classes("tiq-page gap-6"):
        yield
    footer()


def footer() -> None:
    ui.html("""
    <footer style="border-top:1px solid #22304d;margin-top:24px">
      <div class="tiq-page" style="padding-top:20px;padding-bottom:28px;font-size:13px;color:#8a9bb8;display:flex;flex-wrap:wrap;gap:24px;justify-content:space-between">
        <div><span class="tiq-brand">TRANSIT<b>IQ</b></span><br>Predict Demand. Prevent Crowding. Move Smarter.</div>
        <div style="max-width:620px">
          Map tiles &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors.
          Routes, stops and timetables: Hubballi&ndash;Dharwad (HDBRTS) GTFS published by
          <a href="https://github.com/reclaimchennai/India_GTFS" target="_blank" rel="noopener">Reclaim Chennai / India_GTFS</a>.
          Demand, fleet and occupancy figures are synthetic or estimated; bus positions are simulated from the timetable.
          This is an independent prototype, not an official HDBRTS service.
        </div>
      </div>
    </footer>""", sanitize=False).classes("w-full")
