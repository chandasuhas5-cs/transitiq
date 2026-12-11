"""Stop queue model (ESTIMATED).

occupancy % = current passengers / capacity * 100;  available = capacity - current passengers
served = min(waiting, available);  unserved = waiting - served;  next queue = unserved + new arrivals
Baseline wait = headway / 2; passengers left behind wait an extra headway per bus they miss.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from app.database.db import get_conn, iso, one, rows, transaction
from app.services import network


@dataclass(slots=True)
class TripStep:
    trip: int
    waiting: int
    available_seats: int
    served: int
    unserved: int
    occupancy_pct: float


def occupancy_pct(current: int, capacity: int) -> float:
    return 0.0 if capacity <= 0 else current / capacity * 100


def available_capacity(current: int, capacity: int) -> int:
    return max(0, capacity - current)


def simulate_queue(initial_waiting: int, arrivals_per_headway: int, capacity: int,
                   onboard_per_trip: int, trips: int, headway_mins: float) -> dict:
    waiting, steps = initial_waiting, []
    total_served = total_wait_extra = 0.0
    for i in range(trips):
        seats = available_capacity(onboard_per_trip, capacity)
        served = min(waiting, seats)
        unserved = waiting - served
        steps.append(TripStep(i + 1, waiting, seats, served, unserved,
                              round(occupancy_pct(onboard_per_trip + served, capacity), 1)))
        total_served += served
        total_wait_extra += unserved * headway_mins  # each left-behind passenger waits another headway
        waiting = unserved + arrivals_per_headway
    return {"steps": [asdict(s) for s in steps], "passengers_served": int(total_served),
            "final_queue": waiting, "baseline_wait_mins": round(headway_mins / 2, 1),
            "extra_wait_passenger_mins": round(total_wait_extra, 1), "data_label": "ESTIMATED"}


def extra_wait_for_position(position: int, seats_per_bus: int, headway_mins: float) -> float:
    """A passenger at queue position p (1-based) boards on bus ceil(p/seats); extra = (buses missed) * headway."""
    if seats_per_bus <= 0:
        return float("inf")
    return (math.ceil(position / seats_per_bus) - 1) * headway_mins


def _headway(route_id: str) -> float:
    tph = network.trips_per_hour(network.service_day()).get((route_id, network.now_local().hour), 0)
    return 60.0 / tph if tph else 60.0


def record_missed(user_id: int | None, stop_id: str, route_id: str, expected_onboard_ratio: float = 0.9,
                  capacity: int = 60) -> dict:
    if stop_id not in network.stop_index() or route_id not in network.route_map():
        raise ValueError("Unknown stop or route")
    if route_id not in network.routes_at_stop(stop_id):
        raise ValueError("That route does not serve this stop")
    with get_conn() as conn, transaction(conn):
        conn.execute("INSERT INTO missed_boardings (user_id, stop_id, route_id, reported_at) VALUES (?,?,?,?)",
                     (user_id, stop_id, route_id, iso()))
        conn.execute("""INSERT INTO passenger_queues (stop_id, route_id, waiting, missed, updated_at) VALUES (?,?,1,1,?)
                        ON CONFLICT(stop_id, route_id) DO UPDATE SET waiting=waiting+1, missed=missed+1,
                        updated_at=excluded.updated_at""", (stop_id, route_id, iso()))
        q = one(conn, "SELECT waiting FROM passenger_queues WHERE stop_id=? AND route_id=?", (stop_id, route_id))
    seats = available_capacity(round(capacity * expected_onboard_ratio), capacity)
    hw = _headway(route_id)
    return {"stop_id": stop_id, "route_id": route_id, "queue_position": q["waiting"],
            "headway_mins": round(hw, 1), "seats_expected_next_bus": seats,
            "estimated_extra_wait_mins": round(hw + extra_wait_for_position(q["waiting"], max(seats, 1), hw), 1),
            "data_label": "ESTIMATED"}


def stop_queues(stop_id: str) -> list[dict]:
    with get_conn() as conn:
        res = rows(conn, "SELECT q.route_id, r.short_name, q.waiting, q.missed, q.updated_at FROM passenger_queues q "
                         "JOIN routes r USING(route_id) WHERE q.stop_id=? ORDER BY q.waiting DESC", (stop_id,))
    for r in res:
        r["headway_mins"] = round(_headway(r["route_id"]), 1)
    return res


def serve_next_trip(stop_id: str, route_id: str, available_seats: int, new_arrivals: int = 0) -> dict:
    """Apply one departure to a stored queue (operator action)."""
    with get_conn() as conn, transaction(conn):
        q = one(conn, "SELECT waiting FROM passenger_queues WHERE stop_id=? AND route_id=?", (stop_id, route_id))
        waiting = q["waiting"] if q else 0
        served = min(waiting, max(0, available_seats))
        nxt = waiting - served + max(0, new_arrivals)
        conn.execute("""INSERT INTO passenger_queues (stop_id, route_id, waiting, missed, updated_at) VALUES (?,?,?,0,?)
                        ON CONFLICT(stop_id, route_id) DO UPDATE SET waiting=excluded.waiting, updated_at=excluded.updated_at""",
                     (stop_id, route_id, nxt, iso()))
    return {"served": served, "unserved": waiting - served, "next_queue": nxt}
