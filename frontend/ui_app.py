"""NiceGUI (Python) frontend for TRANSITIQ, mounted on the FastAPI app."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from nicegui import app as ng_app, ui

from app.core.config import settings
from frontend import pages_admin, pages_auth, pages_operator, pages_passenger  # noqa: F401  (register pages)
from frontend.session import Ctx
from frontend.theme import card, chip, esc, shell
from frontend.widgets import map_view

STATIC = Path(__file__).with_name("static")


@ui.page("/", title="TRANSITIQ — Predict Demand. Prevent Crowding. Move Smarter.")
def landing(request: Request):
    from app.database.db import get_conn, one
    from app.services import network
    ctx = Ctx(request)
    with get_conn() as conn:
        counts = one(conn, "SELECT (SELECT COUNT(*) FROM stops) stops, (SELECT COUNT(*) FROM routes) routes, "
                           "(SELECT COUNT(*) FROM trips) trips, (SELECT COUNT(*) FROM route_shapes) pts, "
                           "(SELECT COUNT(*) FROM demand_reports) reports")
    trips_today = sum(network.trips_per_hour(network.service_day()).values())
    with shell(ctx, "/"):
        with ui.row().classes("w-full gap-8 items-center tiq-enter").style("min-height:480px"):
            with ui.column().classes("flex-1 min-w-[300px] gap-4"):
                ui.label("HUBBALLI–DHARWAD TWIN CITIES").classes("tiq-kicker")
                ui.html('<h1 class="tiq-display" style="font-size:clamp(2.4rem,5vw,3.6rem);line-height:1.05;margin:0">'
                        'Predict demand.<br>Prevent crowding.<br><span style="color:#22d3ee">Move smarter.</span></h1>',
                        sanitize=False)
                ui.label("TRANSITIQ combines the real HDBRTS bus network with crowd reports from riders to estimate "
                         "crowding, flag missed boardings and recommend relief buses — always with an operator in the loop."
                         ).classes("tiq-muted text-lg max-w-xl")
                with ui.row().classes("gap-3 mt-2"):
                    ui.button("Passenger sign-in", icon="directions_bus",
                              on_click=lambda: ui.navigate.to("/passenger" if ctx.user else "/login")
                              ).classes("tiq-btn-primary").props("unelevated no-caps size=lg")
                    ui.button("Operator sign-in", icon="insights",
                              on_click=lambda: ui.navigate.to("/operator" if ctx.has("operator", "admin") else "/login?as=operator")
                              ).classes("tiq-btn-ghost").props("outline no-caps size=lg")
                with ui.row().classes("gap-2 mt-1 items-center"):
                    chip("REAL GTFS"); chip("USER-SUBMITTED"); chip("ESTIMATED"); chip("SIMULATED")
            with ui.column().classes("flex-1 min-w-[300px] w-full"):
                map_view("hero-map", mode="preview", css="tiq-hero-map")
                with ui.row().classes("items-center gap-2 mt-2"):
                    ui.html('<span class="tiq-live-dot"></span>', sanitize=False)
                    ui.label("Busiest real routes with buses moved along their shapes from the timetable (simulated).") \
                        .classes("tiq-muted text-xs")

        with ui.row().classes("w-full gap-4"):
            for i, (label, value, sub) in enumerate([
                ("Bus stops", counts["stops"], "from the published GTFS feed"),
                ("Routes", counts["routes"], "route patterns incl. directions"),
                ("Trips scheduled today", trips_today, "active service calendar"),
                ("Crowd reports", counts["reports"], "submitted by riders"),
            ]):
                with card("flex-1 min-w-[200px]", 0.05 * i):
                    ui.label(label).classes("tiq-muted text-sm")
                    ui.html(f'<div class="tiq-stat-value" data-count-to="{value}">{value:,}</div>', sanitize=False)
                    ui.label(sub).classes("tiq-muted text-xs")
        ui.timer(0.3, lambda: ui.run_javascript("TIQ.countUp()"), once=True)

        ui.label("WHAT IT DOES").classes("tiq-kicker mt-6")
        features = [
            ("groups", "CrowdCheck", "Riders report Low → Extreme crowding at any real stop, in two taps."),
            ("schedule", "BusPulse", "Next scheduled departures with estimated seats, clearly labelled."),
            ("alt_route", "RouteEscape", "Compares direct and one-transfer journeys by time, wait and crowding."),
            ("hourglass_bottom", "MissedBus", "Counts riders left behind and estimates their extra wait."),
            ("radar", "Crowd Radar", "Operators see stop- and route-level crowding across the twin cities."),
            ("local_shipping", "Smart allocation", "Heap-based allocation and relief trips, dispatched only on approval."),
            ("science", "What-if lab", "Change demand, fleet, capacity or intervals and compare outcomes."),
            ("event", "Timetable intelligence", "Class schedules and events feed the demand forecast."),
        ]
        with ui.element("div").classes("grid w-full gap-4").style("grid-template-columns:repeat(auto-fill,minmax(240px,1fr))"):
            for i, (icon, title, text) in enumerate(features):
                with card("", 0.04 * i):
                    ui.icon(icon).classes("text-2xl").style("color:#22d3ee")
                    ui.label(title).classes("tiq-section-title mt-2")
                    ui.label(text).classes("tiq-muted text-sm")

        ui.label("HOW IT WORKS").classes("tiq-kicker mt-6")
        with ui.element("div").classes("grid w-full gap-4").style("grid-template-columns:repeat(auto-fill,minmax(250px,1fr))"):
            steps = [("1", "Real network", "Routes, stops, shapes and timetables are imported from the HDBRTS GTFS feed."),
                     ("2", "Rider signals", "Crowd reports are weighted by recency: w(t) = e^(−λt)."),
                     ("3", "Explainable forecast", "0.4 × historical pattern + 0.6 × recent reports, plus class/event uplift."),
                     ("4", "Operator decides", "The dispatch engine recommends; nothing moves until an operator approves.")]
            for i, (n, t, d) in enumerate(steps):
                with card("", 0.05 * i):
                    ui.html(f'<div class="tiq-display" style="font-size:28px;color:#14b8a6">{n}</div>', sanitize=False)
                    ui.label(t).classes("tiq-section-title")
                    ui.label(d).classes("tiq-muted text-sm")


@ui.page("/forbidden", title="TRANSITIQ — Not permitted")
def forbidden(request: Request):
    with shell(Ctx(request)):
        with card("max-w-lg mx-auto"):
            ui.label("You don't have access to that area").classes("tiq-section-title")
            ui.label("Operator and administrator access is granted by the TRANSITIQ administrators, not at sign-up.") \
                .classes("tiq-muted")
            ui.button("Back to home", on_click=lambda: ui.navigate.to("/")).classes("tiq-btn-primary mt-3").props("no-caps")


def mount(api: FastAPI) -> None:
    ng_app.add_static_files("/tiq-static", str(STATIC))
    ui.run_with(api, title="TRANSITIQ", dark=True, storage_secret=settings.storage_secret, favicon="🚌",
                show_welcome_message=False, reconnect_timeout=10.0)
