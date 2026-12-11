"""REST API. Every non-public endpoint declares its required role(s) via `require`."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import client_ip, require
from app.core.config import settings
from app.database.db import get_conn, iso, one, rows
from app.schemas import api as S
from app.services import (analytics, app_settings, audit, demand, dispatch_service, network, passenger,
                          queue_model, simulation)

router = APIRouter(prefix="/api")
PASSENGER = require("passenger", "operator", "admin")
OPERATOR = require("operator", "admin")
OPERATOR_RECENT = require("operator", "admin", recent=True)
ADMIN = require("admin")
ADMIN_RECENT = require("admin", recent=True)


def _404(msg: str = "Not found"):
    raise HTTPException(404, msg)


def _stop(stop_id: str) -> dict:
    s = network.stop_index().get(stop_id)
    return s or _404("Unknown stop")


# ------------------------------------------------------------------ public (REAL GTFS data)
@router.get("/health")
def health():
    with get_conn() as conn:
        imp = one(conn, "SELECT imported_at, feed_start, feed_end FROM gtfs_import_log ORDER BY id DESC LIMIT 1")
    return {"status": "ok", "gtfs": imp, "service_day_active": bool(network.active_service_ids(network.service_day())),
            "time": network.now_local().isoformat(timespec="seconds")}


@router.get("/config/map")
def map_config():
    return {"tile_url": settings.tile_url, "attribution": settings.tile_attribution, "bounds": network.network_bounds()}


@router.get("/routes")
def list_routes(q: str = Query("", max_length=60), limit: int = Query(700, ge=1, le=700)):
    return {"routes": network.search_routes(q, limit), "data_label": "REAL GTFS"}


@router.get("/routes/{route_id}")
def get_route(route_id: str):
    r = network.route_map().get(route_id) or _404("Unknown route")
    return {**r, "geometry": network.route_geometry(route_id), "length_km": round(network.route_length_km(route_id), 2),
            "data_label": "REAL GTFS"}


@router.get("/routes/{route_id}/stops")
def get_route_stops(route_id: str):
    if route_id not in network.route_map():
        _404("Unknown route")
    return {"route_id": route_id, "stops": network.route_stops(route_id), "data_label": "REAL GTFS"}


@router.get("/routes/{route_id}/vehicles")
def route_vehicles(route_id: str):
    if route_id not in network.route_map():
        _404("Unknown route")
    return {"route_id": route_id, "geometry": network.route_geometry(route_id),
            "vehicles": network.simulated_vehicles(route_id), "now_sec": network.secs(network.now_local()),
            "data_label": "SIMULATED — schedule-based positions, not live GPS"}


@router.get("/routes/{route_id}/headways")
def route_headways(route_id: str, _s=Depends(OPERATOR)):
    if route_id not in network.route_map():
        _404("Unknown route")
    return analytics.headway_monitor(route_id)


@router.get("/stops")
def list_stops(q: str = Query("", max_length=60)):
    data = network.search_stops(q, 30) if q else network.all_stops()
    return {"stops": data, "count": len(data), "data_label": "REAL GTFS"}


@router.get("/stops/{stop_id}")
def get_stop(stop_id: str):
    s = _stop(stop_id)
    rmap = network.route_map()
    crowd = demand.stop_crowd(stop_id)
    return {**s, "routes": [{"route_id": r, "short_name": rmap[r]["short_name"], "long_name": rmap[r]["long_name"]}
                            for r in network.routes_at_stop(stop_id)],
            "crowd": crowd.as_dict() if crowd else None,
            "latest_reports": demand.recent_reports(stop_id, 5),
            "waiting_estimate": demand.estimated_waiting_at_stop(stop_id),
            "arrivals": network.scheduled_arrivals(stop_id, limit=6), "data_label": "REAL GTFS + ESTIMATED"}


@router.get("/stops/{stop_id}/arrivals")
def stop_arrivals(stop_id: str, limit: int = Query(10, ge=1, le=50)):
    _stop(stop_id)
    return {"stop_id": stop_id, "arrivals": network.scheduled_arrivals(stop_id, limit=limit)}


@router.get("/stops/{stop_id}/pulse")
def stop_pulse(stop_id: str):
    _stop(stop_id)
    return passenger.bus_pulse(stop_id)


@router.get("/crowd")
def crowd():
    return passenger.crowd_overview()


@router.get("/journeys")
def journeys(origin: str = Query(..., max_length=64), destination: str = Query(..., max_length=64)):
    try:
        return passenger.plan_journey(origin, destination)
    except LookupError as exc:
        _404(str(exc))


# ------------------------------------------------------------------ passenger
@router.post("/reports", status_code=201)
def post_report(body: S.ReportIn, s=Depends(PASSENGER)):
    try:
        return demand.submit_report(s["user"]["id"], body.stop_id, body.crowd_level, body.passenger_count, body.route_id)
    except demand.ReportRejected as exc:
        raise HTTPException(429 if "limit" in str(exc) or "recently" in str(exc) else 400, str(exc))


@router.get("/reports")
def get_reports(stop_id: str | None = Query(None, max_length=64), _s=Depends(OPERATOR)):
    return {"reports": demand.recent_reports(stop_id, 200)}


@router.get("/queues/{stop_id}")
def get_queue(stop_id: str, _s=Depends(PASSENGER)):
    _stop(stop_id)
    return {"stop_id": stop_id, "queues": queue_model.stop_queues(stop_id), "data_label": "USER-SUBMITTED + ESTIMATED"}


@router.post("/queues/{stop_id}/missed", status_code=201)
def missed_bus(stop_id: str, body: S.MissedIn, s=Depends(PASSENGER)):
    try:
        return queue_model.record_missed(s["user"]["id"], stop_id, body.route_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/bookings")
def my_bookings(s=Depends(PASSENGER)):
    return {"bookings": passenger.list_bookings(s["user"]["id"])}


@router.post("/bookings", status_code=201)
def new_booking(body: S.BookingIn, s=Depends(PASSENGER)):
    try:
        return passenger.create_booking(s["user"]["id"], body.route_id, body.origin_stop, body.destination_stop)
    except LookupError as exc:
        _404(str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/bookings/{booking_id}/status")
def booking_status(booking_id: str, body: S.BookingStatusIn, s=Depends(PASSENGER)):
    try:
        return passenger.change_booking_status(s["user"]["id"], booking_id, body.status)
    except LookupError:
        _404("Booking not found")
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.get("/alerts")
def my_alerts(s=Depends(PASSENGER)):
    return {"alerts": passenger.alerts_for(s["user"]["id"])}


# ------------------------------------------------------------------ operator
@router.get("/buses")
def buses(_s=Depends(OPERATOR)):
    with get_conn() as conn:
        return {"buses": rows(conn, "SELECT * FROM buses ORDER BY bus_id"), "data_label": "SYNTHETIC fleet"}


@router.get("/buses/{bus_id}")
def bus(bus_id: str, _s=Depends(OPERATOR)):
    with get_conn() as conn:
        b = one(conn, "SELECT * FROM buses WHERE bus_id=?", (bus_id,))
        if not b:
            _404("Unknown bus")
        b["history"] = rows(conn, "SELECT * FROM allocation_history WHERE bus_id=? ORDER BY id DESC LIMIT 20", (bus_id,))
    return b


@router.get("/demand/predict")
def predict(route_id: str | None = Query(None, max_length=64), _s=Depends(OPERATOR)):
    preds = demand.predict_all()
    if route_id:
        if route_id not in preds:
            _404("Unknown route")
        return {**preds[route_id], "day_profile": demand.predict_route_day(route_id)}
    top = sorted(preds.values(), key=lambda p: -p["estimated_demand"])[:50]
    return {"predictions": top, "total": sum(p["estimated_demand"] for p in preds.values()), "data_label": "ESTIMATED"}


@router.post("/demand")
def update_demand(body: S.DemandUpdateIn, s=Depends(OPERATOR)):
    try:
        dispatch_service.set_route_baseline(s["user"], body.route_id, body.baseline)
    except LookupError as exc:
        _404(str(exc))
    return {"ok": True}


@router.get("/analytics")
def get_analytics(_s=Depends(OPERATOR)):
    return {"summary": analytics.summary(), "hourly": analytics.hourly_profile(), "top_routes": analytics.top_routes(10),
            "dispatches": analytics.dispatch_log(20)}


@router.post("/optimize")
def optimize(body: S.OptimizeIn, request: Request, s=Depends(OPERATOR)):
    if body.apply:
        OPERATOR_RECENT(request)  # applying fleet changes is a sensitive operation
    return dispatch_service.optimize(s["user"], body.apply)


@router.post("/simulate")
def simulate(body: S.SimulateIn, s=Depends(OPERATOR)):
    try:
        return simulation.run(simulation.Scenario(body.demand_multiplier, body.extra_buses, body.bus_capacity,
                                                  body.departure_interval_mins, tuple(body.route_ids)), s["user"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/admin/dispatch/recommend")
def recommend(_s=Depends(OPERATOR)):
    return dispatch_service.recommendations()


@router.post("/admin/dispatch/approve")
def approve(body: S.DispatchApproveIn, request: Request, s=Depends(OPERATOR_RECENT)):
    try:
        return dispatch_service.approve(s["user"], body.route_id, body.bus_id)
    except LookupError as exc:
        audit.log(s["user"], "dispatch.approve", f"{body.route_id}/{body.bus_id}", {"error": str(exc)}, "failure",
                  client_ip(request))
        raise HTTPException(409, str(exc))
    except (ValueError, PermissionError) as exc:
        raise HTTPException(409, str(exc))


@router.post("/admin/class-schedules", status_code=201)
def add_class(body: S.ClassScheduleIn, s=Depends(OPERATOR)):
    _stop(body.stop_id)
    if body.end_time <= body.start_time:
        raise HTTPException(400, "end_time must be after start_time")
    with get_conn() as conn:
        cid = conn.execute("INSERT INTO class_schedules (institution, stop_id, day_of_week, start_time, end_time, "
                           "expected_students, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (body.institution, body.stop_id, body.day_of_week, body.start_time, body.end_time,
                            body.expected_students, s["user"]["id"], iso())).lastrowid
    audit.log(s["user"], "class_schedule.create", str(cid), body.model_dump())
    return {"id": cid}


@router.get("/admin/class-schedules")
def list_classes(_s=Depends(OPERATOR)):
    with get_conn() as conn:
        return {"items": rows(conn, "SELECT c.*, s.name AS stop_name FROM class_schedules c JOIN stops s USING(stop_id) ORDER BY c.id DESC")}


@router.post("/admin/events", status_code=201)
def add_event(body: S.EventIn, s=Depends(OPERATOR)):
    _stop(body.stop_id)
    if body.end_time <= body.start_time:
        raise HTTPException(400, "end_time must be after start_time")
    with get_conn() as conn:
        eid = conn.execute("INSERT INTO special_events (name, stop_id, event_date, start_time, end_time, expected_attendance, "
                           "created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                           (body.name, body.stop_id, body.event_date, body.start_time, body.end_time,
                            body.expected_attendance, s["user"]["id"], iso())).lastrowid
    audit.log(s["user"], "event.create", str(eid), body.model_dump())
    return {"id": eid}


@router.get("/admin/events")
def list_events(_s=Depends(OPERATOR)):
    with get_conn() as conn:
        return {"items": rows(conn, "SELECT e.*, s.name AS stop_name FROM special_events e JOIN stops s USING(stop_id) ORDER BY e.event_date DESC")}


@router.post("/admin/alerts", status_code=201)
def post_alert(body: S.AlertIn, s=Depends(OPERATOR)):
    try:
        passenger.broadcast_alert(body.kind, body.message, body.route_id, body.stop_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(s["user"], "alert.broadcast", body.route_id or body.stop_id, {"kind": body.kind})
    return {"ok": True}


# ------------------------------------------------------------------ admin only
@router.get("/admin/settings")
def get_settings(_s=Depends(ADMIN)):
    return {"settings": app_settings.get_all(), "bounds": app_settings.BOUNDS}


@router.post("/admin/settings")
def put_settings(body: S.SettingsIn, s=Depends(ADMIN_RECENT)):
    try:
        merged = app_settings.update(body.values, s["user"]["email"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(s["user"], "settings.update", None, body.values)
    return {"settings": merged}


@router.post("/admin/buses/{bus_id}")
def bus_action(bus_id: str, body: S.BusActionIn, s=Depends(ADMIN_RECENT)):
    try:
        if body.action == "release":
            return dispatch_service.release_bus(s["user"], bus_id)
        return dispatch_service.set_bus_status(s["user"], bus_id, body.action)
    except LookupError as exc:
        _404(str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.get("/admin/users")
def list_users(_s=Depends(ADMIN)):
    with get_conn() as conn:
        users = rows(conn, "SELECT u.id, u.email, u.name, u.provider, u.email_verified, u.mfa_enabled, u.is_active, "
                           "u.created_at, GROUP_CONCAT(r.role) AS roles FROM users u LEFT JOIN user_roles r ON r.user_id=u.id "
                           "GROUP BY u.id ORDER BY u.id")
    return {"users": users}


@router.post("/admin/users/roles")
def set_role(body: S.RoleIn, request: Request, s=Depends(ADMIN_RECENT)):
    """Admins may grant/revoke the operator role. The admin role is never grantable via the API."""
    with get_conn() as conn:
        if not one(conn, "SELECT id FROM users WHERE id=?", (body.user_id,)):
            _404("Unknown user")
        if body.grant:
            conn.execute("INSERT OR IGNORE INTO user_roles VALUES (?,?,?,?)",
                         (body.user_id, body.role, f"admin:{s['user']['id']}", iso()))
        else:
            conn.execute("DELETE FROM user_roles WHERE user_id=? AND role=?", (body.user_id, body.role))
        conn.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (body.user_id,))  # force fresh session
    audit.log(s["user"], "role.grant" if body.grant else "role.revoke", str(body.user_id), {"role": body.role},
              ip=client_ip(request))
    return {"ok": True}


@router.get("/admin/audit")
def audit_logs(limit: int = Query(200, ge=1, le=1000), _s=Depends(ADMIN)):
    return {"items": audit.recent(limit)}
