"""Administrator console: users & roles, thresholds, fleet, GTFS import, audit log. Requires MFA."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from fastapi import Request
from nicegui import events, run, ui

from app.database.db import get_conn, iso, rows
from app.services import app_settings, audit, dispatch_service, network, seed
from frontend.session import Ctx
from frontend.theme import card, chip, section_title, shell

MAX_GTFS_BYTES = 50 * 1024 * 1024


@ui.page("/admin", title="Admin · TRANSITIQ")
def admin_page(request: Request):
    ctx = Ctx(request)
    if (redirect := ctx.guard_page("admin")):
        return redirect
    with shell(ctx, "/admin"):
        section_title("System administration", "ADMIN CONSOLE")
        ui.label("Every change here is audit-logged. Sensitive changes need a sign-in within the last few minutes.") \
            .classes("tiq-muted text-sm")
        with ui.tabs().props("dense align=left inline-label no-caps").classes("w-full") as tabs:
            t_users, t_set, t_fleet, t_gtfs, t_audit = (ui.tab("Users & roles", icon="manage_accounts"),
                                                        ui.tab("Thresholds", icon="tune"), ui.tab("Fleet", icon="directions_bus"),
                                                        ui.tab("GTFS data", icon="map"), ui.tab("Audit log", icon="fact_check"))
        with ui.tab_panels(tabs, value=t_users, animated=True).classes("w-full bg-transparent"):
            with ui.tab_panel(t_users).classes("p-0"):
                users_view(ctx)
            with ui.tab_panel(t_set).classes("p-0"):
                settings_view(ctx)
            with ui.tab_panel(t_fleet).classes("p-0"):
                fleet_admin(ctx)
            with ui.tab_panel(t_gtfs).classes("p-0"):
                gtfs_view(ctx)
            with ui.tab_panel(t_audit).classes("p-0"):
                audit_view()


@ui.refreshable
def users_view(ctx: Ctx) -> None:
    with get_conn() as conn:
        users = rows(conn, "SELECT u.id, u.email, u.name, u.provider, u.email_verified, u.mfa_enabled, "
                           "GROUP_CONCAT(r.role) roles FROM users u LEFT JOIN user_roles r ON r.user_id=u.id GROUP BY u.id ORDER BY u.id")
    with card("w-full"):
        section_title("Accounts")
        ui.label("Admins can grant or revoke the operator role. The admin role is only granted through the ADMIN_EMAILS "
                 "allowlist (provider-verified email) or the provisioning script — never from this screen.").classes("tiq-muted text-xs")
        table = ui.table(columns=[
            {"name": "id", "label": "ID", "field": "id"}, {"name": "email", "label": "Email", "field": "email", "align": "left"},
            {"name": "provider", "label": "Sign-in", "field": "provider"},
            {"name": "verified", "label": "Email verified", "field": "verified"},
            {"name": "mfa", "label": "MFA", "field": "mfa"}, {"name": "roles", "label": "Roles", "field": "roles", "align": "left"},
        ], rows=[{**u, "verified": "yes" if u["email_verified"] else "no", "mfa": "on" if u["mfa_enabled"] else "—"}
                 for u in users], row_key="id", selection="single", pagination=15).props("dense flat").classes("w-full")

        def set_operator(grant: bool) -> None:
            user = ctx.check("admin", recent=True, next_url="/admin")
            if not user:
                return
            if not table.selected:
                ui.notify("Select an account first.", type="warning")
                return
            target = table.selected[0]["id"]
            with get_conn() as conn:
                if grant:
                    conn.execute("INSERT OR IGNORE INTO user_roles VALUES (?,?,?,?)", (target, "operator", f"admin:{user['id']}", iso()))
                else:
                    conn.execute("DELETE FROM user_roles WHERE user_id=? AND role='operator'", (target,))
                conn.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (target,))
            audit.log(user, "role.grant" if grant else "role.revoke", str(target), {"role": "operator"})
            ui.notify("Role updated; that user's sessions were signed out.", type="positive")
            users_view.refresh()

        with ui.row().classes("gap-2 mt-2"):
            ui.button("Grant operator", on_click=lambda: set_operator(True)).classes("tiq-btn-primary").props("unelevated no-caps")
            ui.button("Revoke operator", on_click=lambda: set_operator(False)).classes("tiq-btn-ghost").props("outline no-caps")


def settings_view(ctx: Ctx) -> None:
    cfg = app_settings.get_all()
    labels = {"crowding_threshold": "Crowding threshold (load factor)", "underutilisation_threshold": "Under-utilisation threshold",
              "historical_weight": "Historical weight", "recent_weight": "Recent-report weight",
              "report_half_life_mins": "Report half-life (min)", "report_stale_after_mins": "Reports stale after (min)",
              "duplicate_window_mins": "Duplicate report window (min)", "max_reports_per_hour": "Max reports per rider per hour"}
    with card("w-full max-w-3xl"):
        section_title("Model thresholds & assumptions")
        ui.label("Historical + recent weights must sum to 1. These are tunable assumptions, not scientific constants.") \
            .classes("tiq-muted text-xs")
        inputs = {}
        with ui.element("div").classes("grid w-full gap-3 mt-2").style("grid-template-columns:repeat(auto-fill,minmax(240px,1fr))"):
            for k, v in cfg.items():
                lo, hi = app_settings.BOUNDS[k]
                inputs[k] = ui.number(labels[k], value=v, min=lo, max=hi, step=0.01 if hi <= 2 else 1) \
                    .props("outlined dense color=cyan")

        def save() -> None:
            user = ctx.check("admin", recent=True, next_url="/admin")
            if not user:
                return
            changed = {k: float(i.value) for k, i in inputs.items() if i.value is not None and float(i.value) != cfg[k]}
            if not changed:
                ui.notify("Nothing changed.")
                return
            try:
                app_settings.update(changed, user["email"])
            except ValueError as exc:
                ui.notify(str(exc), type="warning")
                return
            cfg.update(changed)
            audit.log(user, "settings.update", None, changed)
            ui.notify("Settings saved.", type="positive")

        ui.button("Save settings", on_click=save).classes("tiq-btn-primary mt-3").props("unelevated no-caps")


@ui.refreshable
def fleet_admin(ctx: Ctx) -> None:
    with get_conn() as conn:
        buses = rows(conn, "SELECT b.bus_id, b.status, b.capacity, b.operating_cost_per_trip cost, b.assigned_route_id, "
                           "r.short_name, b.depot FROM buses b LEFT JOIN routes r ON r.route_id=b.assigned_route_id ORDER BY "
                           "CASE b.status WHEN 'ReliefDispatch' THEN 0 WHEN 'Available' THEN 1 WHEN 'Maintenance' THEN 2 ELSE 3 END, b.bus_id")
    with card("w-full"):
        with ui.row().classes("items-center gap-2"):
            section_title("Fleet")
            chip("SYNTHETIC")
        ui.label("The GTFS feed has no fleet data; vehicles are estimated from the timetable (one per concurrent trip) "
                 "plus a reserve pool.").classes("tiq-muted text-xs")
        table = ui.table(columns=[
            {"name": "bus_id", "label": "Bus", "field": "bus_id", "align": "left", "sortable": True},
            {"name": "status", "label": "Status", "field": "status", "sortable": True},
            {"name": "route", "label": "Route", "field": "short_name"}, {"name": "capacity", "label": "Capacity", "field": "capacity"},
            {"name": "cost", "label": "₹/trip", "field": "cost"}, {"name": "depot", "label": "Depot", "field": "depot"},
        ], rows=buses, row_key="bus_id", selection="single", pagination=12).props("dense flat").classes("w-full")
        table.add_slot("top-right", r'''<q-input dense outlined debounce="250" v-model="props.filter" placeholder="Search" color="cyan"/>''')

        def act(action: str) -> None:
            user = ctx.check("admin", recent=True, next_url="/admin")
            if not user:
                return
            if not table.selected:
                ui.notify("Select a bus first.", type="warning")
                return
            bid = table.selected[0]["bus_id"]
            try:
                res = dispatch_service.release_bus(user, bid) if action == "release" else \
                    dispatch_service.set_bus_status(user, bid, action)
            except (ValueError, LookupError) as exc:
                ui.notify(str(exc), type="warning")
                return
            ui.notify(f"{bid}: {res['status']}", type="positive")
            fleet_admin.refresh()

        with ui.row().classes("gap-2 mt-2"):
            for a, label in [("release", "Release to pool"), ("maintenance", "Send to maintenance"), ("repair", "Mark repaired"),
                             ("retire", "Retire")]:
                ui.button(label, on_click=lambda a=a: act(a)).classes("tiq-btn-ghost").props("outline no-caps")


def gtfs_view(ctx: Ctx) -> None:
    with get_conn() as conn:
        logs = rows(conn, "SELECT imported_at, source, stats_json FROM gtfs_import_log ORDER BY id DESC LIMIT 5")
    with card("w-full max-w-3xl"):
        with ui.row().classes("items-center gap-2"):
            section_title("GTFS network data")
            chip("REAL GTFS")
        ui.label("Re-import the Hubballi–Dharwad feed, or upload a GTFS ZIP manually if the download is unavailable. "
                 "Imports are validated and repeatable; rider reports are preserved.").classes("tiq-muted text-xs")
        for l in logs:
            s = json.loads(l["stats_json"])
            ui.label(f"{l['imported_at']} · {l['source']} · {s.get('stops')} stops, {s.get('routes')} routes, "
                     f"{s.get('trips')} trips, {s.get('stop_times')} stop times, {s.get('shapes')} shapes, "
                     f"{s.get('errors', 0)} errors · service {s.get('feed_start')}–{s.get('feed_end')}").classes("text-sm")

        async def handle(e: events.UploadEventArguments) -> None:
            user = ctx.check("admin", recent=True, next_url="/admin")
            if not user:
                return
            data = await e.file.read()
            if len(data) > MAX_GTFS_BYTES:
                ui.notify("File too large (max 50 MB).", type="warning")
                return
            from scripts.import_gtfs import GTFSError, import_feed
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "upload.zip"
                p.write_bytes(data)
                try:
                    stats = await run.io_bound(import_feed, p, None, "manual upload")
                except (GTFSError, OSError, ValueError) as exc:
                    ui.notify(f"Import failed: {exc}", type="negative")
                    audit.log(user, "gtfs.import", "upload", {"error": str(exc)}, "failure")
                    return
            network.clear_caches()
            seed.seed_if_empty()
            audit.log(user, "gtfs.import", "upload", {k: stats[k] for k in ("stops", "routes", "trips")})
            ui.notify(f"Imported {stats['stops']} stops, {stats['routes']} routes, {stats['trips']} trips.", type="positive")

        ui.upload(label="Upload GTFS ZIP", auto_upload=True, on_upload=handle, max_file_size=MAX_GTFS_BYTES) \
            .props('accept=".zip" color=cyan flat bordered').classes("w-full mt-2")


def audit_view() -> None:
    items = audit.recent(200)
    with card("w-full"):
        section_title("Audit log")
        ui.table(columns=[
            {"name": "at", "label": "Time (UTC)", "field": "at", "align": "left"},
            {"name": "actor", "label": "Actor", "field": "actor_email", "align": "left"},
            {"name": "action", "label": "Action", "field": "action", "align": "left"},
            {"name": "target", "label": "Target", "field": "target"}, {"name": "outcome", "label": "Outcome", "field": "outcome"},
            {"name": "ip", "label": "IP", "field": "ip"},
        ], rows=items, row_key="id", pagination=20).props("dense flat").classes("w-full")
