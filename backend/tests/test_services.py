import math
from datetime import timedelta

import pytest


def test_gtfs_import_repeatable_and_valid(app):
    from scripts.import_gtfs import import_feed, parse_time
    from app.core.config import settings
    from app.database.db import get_conn, one
    a = import_feed(settings.gtfs_zip)
    b = import_feed(settings.gtfs_zip)
    assert a["stops"] == b["stops"] and a["trips"] == b["trips"] and a.get("errors", 0) == 0
    with get_conn() as conn:
        assert one(conn, "SELECT COUNT(*) c FROM stops")["c"] == a["stops"]
        assert one(conn, "SELECT COUNT(*) c FROM stops WHERE lat NOT BETWEEN -90 AND 90")["c"] == 0
        bad = one(conn, "SELECT COUNT(*) c FROM stop_times st LEFT JOIN stops s USING(stop_id) WHERE s.stop_id IS NULL")["c"]
        assert bad == 0
        # shape points are ordered by sequence
        seqs = [r[0] for r in conn.execute("SELECT seq FROM route_shapes WHERE shape_id=(SELECT shape_id FROM route_shapes LIMIT 1)")]
        assert seqs == sorted(seqs)
    assert parse_time("25:10:00") == 25 * 3600 + 600
    with pytest.raises(ValueError):
        parse_time("10:61:00")


def test_report_decay_weighting(app):
    from app.services.demand import _aggregate
    from app.database.db import iso, utcnow
    now = utcnow()
    fresh = {"stop_id": "S", "crowd_level": "Extreme", "passenger_count": 80, "reported_at": iso(now)}
    old = {"stop_id": "S", "crowd_level": "Low", "passenger_count": 5, "reported_at": iso(now - timedelta(minutes=60))}
    lam = math.log(2) / 15
    agg = _aggregate([fresh, old], now, lam)
    w_old = math.exp(-lam * 60)
    assert math.isclose(agg.occupancy, (1.2 + 0.35 * w_old) / (1 + w_old), rel_tol=1e-3)
    assert agg.level == "Extreme" and agg.conflicting
    assert agg.passenger_estimate > 70  # recent count dominates


def test_report_validation(app):
    from app.services import demand
    with pytest.raises(demand.ReportRejected):
        demand.submit_report(None, "12182", "Packed", None)
    with pytest.raises(demand.ReportRejected):
        demand.submit_report(None, "12182", "High", 9999)
    with pytest.raises(demand.ReportRejected):
        demand.submit_report(None, "NOPE", "High", None)


def test_queue_model():
    from app.services.queue_model import available_capacity, extra_wait_for_position, occupancy_pct, simulate_queue
    assert occupancy_pct(45, 60) == 75.0 and available_capacity(45, 60) == 15
    r = simulate_queue(initial_waiting=30, arrivals_per_headway=10, capacity=60, onboard_per_trip=40, trips=3, headway_mins=10)
    s = r["steps"]
    assert s[0]["served"] == 20 and s[0]["unserved"] == 10          # min(waiting, seats)
    assert s[1]["waiting"] == 20                                     # unserved + new arrivals
    assert r["baseline_wait_mins"] == 5.0                            # headway / 2
    assert extra_wait_for_position(1, 20, 10) == 0 and extra_wait_for_position(21, 20, 10) == 10


def test_public_endpoints_and_journeys(client):
    assert client.get("/api/health").json()["status"] == "ok"
    stop = client.get("/api/stops/12182").json()
    assert stop["name"] and stop["routes"]
    v = client.get("/api/routes/1/vehicles").json()
    assert v["geometry"] and "SIMULATED" in v["data_label"]
    j = client.get("/api/journeys", params={"origin": "12181", "destination": "7565"}).json()
    assert j["options"], "expected at least one itinerary between Pearl Layout and CBT"
    assert client.get("/api/stops/does-not-exist").status_code == 404


def test_simulation_reports_only_calculated_changes(app):
    from app.services import simulation
    same = simulation.run(simulation.Scenario())
    assert all(v == 0 for v in same["delta"].values())
    more = simulation.run(simulation.Scenario(extra_buses=1))
    assert more["delta"]["avg_wait_mins"] < 0 and more["delta"]["operating_cost_inr"] > 0
    with pytest.raises(ValueError):
        simulation.run(simulation.Scenario(demand_multiplier=50))


def test_relief_dispatch_alert_reaches_passengers(app):
    from app.services import dispatch_service, passenger
    from app.core import security
    from tests.conftest import make_user
    recs = dispatch_service.recommendations()["recommendations"]
    assert recs, "expected at least one relief recommendation"
    rec = recs[0]
    op = security.get_user(make_user(roles=("operator", "passenger"))[0])
    rider_id = make_user()[0]
    dispatch_service.approve(op, rec["route_id"], rec["bus_id"])
    after = dispatch_service.recommendations()["recommendations"]
    assert not any(r["route_id"] == rec["route_id"] and r["bus_id"] == rec["bus_id"] for r in after)
    msgs = [a for a in passenger.alerts_for(rider_id) if a["kind"] == "relief_dispatch"]
    assert msgs and msgs[0]["route_id"] == rec["route_id"]
