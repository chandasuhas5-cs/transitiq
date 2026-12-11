"""What-if simulation lab (SIMULATED). Uses the dispatch engine's Route/Bus model and formulas."""
from __future__ import annotations

import json
from dataclasses import dataclass

from app.algorithms.smart_transit_dispatch import Bus, Route, TransitSystem
from app.database.db import get_conn, iso
from app.services import dispatch_service, queue_model


@dataclass(slots=True)
class Scenario:
    demand_multiplier: float = 1.0
    extra_buses: int = 0             # added (or removed if negative) per selected route
    bus_capacity: int | None = None  # override capacity of every bus
    departure_interval_mins: float | None = None  # overrides fleet: buses = 60 / interval
    route_ids: tuple[str, ...] = ()  # empty = whole network

    def validate(self) -> None:
        if not 0.1 <= self.demand_multiplier <= 5:
            raise ValueError("demand_multiplier must be between 0.1 and 5")
        if not -20 <= self.extra_buses <= 50:
            raise ValueError("extra_buses must be between -20 and 50")
        if self.bus_capacity is not None and not 10 <= self.bus_capacity <= 200:
            raise ValueError("bus_capacity must be between 10 and 200")
        if self.departure_interval_mins is not None and not 2 <= self.departure_interval_mins <= 120:
            raise ValueError("departure_interval_mins must be between 2 and 120")
        if len(self.route_ids) > 700:
            raise ValueError("too many routes")


def _metrics(system: TransitSystem, cost_per_trip: dict[str, float]) -> dict:
    demand = served = cap_total = buses = 0
    wait_weighted = 0.0
    overcrowded = 0
    queue_extra = 0.0
    cost = 0.0
    for r in system.routes.values():
        d, c = r.passenger_demand, r.total_capacity()
        s = min(d, c)
        demand += d; served += s; cap_total += c; buses += r.bus_count
        wait_weighted += r.estimate_avg_wait_time() * d
        overcrowded += r.is_overcrowded(system.crowding_threshold)
        cost += sum(cost_per_trip.get(b, 0) for b in r.assigned_buses)
        if r.bus_count:
            hw = r.operating_window_mins / r.bus_count
            per_trip = d // r.bus_count
            q = queue_model.simulate_queue(0, per_trip, c // r.bus_count, 0, r.bus_count, hw)
            queue_extra += q["extra_wait_passenger_mins"]
    return {"total_demand": demand, "passengers_served": served, "unserved_passengers": demand - served,
            "avg_wait_mins": round(wait_weighted / demand, 2) if demand else 0.0,
            "overcrowded_routes": overcrowded, "routes": len(system.routes), "buses_in_service": buses,
            "seat_capacity": cap_total, "fleet_utilisation_pct": round(served / cap_total * 100, 1) if cap_total else 0.0,
            "demand_satisfaction_pct": round(served / demand * 100, 1) if demand else 100.0,
            "operating_cost_inr": round(cost), "queue_extra_wait_passenger_mins": round(queue_extra),
            "occupancy_pct": round(demand / cap_total * 100, 1) if cap_total else 0.0}


def run(scenario: Scenario, user: dict | None = None) -> dict:
    scenario.validate()
    base, _ = dispatch_service.build_system()
    selected = set(scenario.route_ids) & set(base.routes) if scenario.route_ids else set(base.routes)
    fleet = base.fleet
    costs = {b.bus_id: b.operating_cost_per_trip for b in fleet.values()}
    baseline = _metrics(_subset(base, selected, fleet), costs)

    proposed = TransitSystem(base.crowding_threshold, base.underutilisation_threshold)
    pcost: dict[str, float] = {}
    for rid in sorted(selected):
        r = base.routes[rid]
        proposed.add_route(Route(rid, r.name, list(r.stops), r.operating_window_mins, r.ticket_fare,
                                 baseline_demand=round(r.passenger_demand * scenario.demand_multiplier)))
        caps = [fleet[b].capacity for b in r.assigned_buses] or [60]
        cap = scenario.bus_capacity or round(sum(caps) / len(caps))
        cost = fleet[r.assigned_buses[0]].operating_cost_per_trip if r.assigned_buses else 900.0
        n = round(r.operating_window_mins / scenario.departure_interval_mins) if scenario.departure_interval_mins \
            else r.bus_count + scenario.extra_buses
        for k in range(max(0, n)):
            bid = f"SIM-{rid}-{k}"
            proposed.add_bus(Bus(bid, cap, cost), rid)
            pcost[bid] = cost
    result = {"baseline": baseline, "proposed": _metrics(proposed, pcost),
              "scenario": {
                  "demand_multiplier": scenario.demand_multiplier, "extra_buses": scenario.extra_buses,
                  "bus_capacity": scenario.bus_capacity, "departure_interval_mins": scenario.departure_interval_mins,
                  "route_ids": sorted(selected) if scenario.route_ids else "ALL"},
              "data_label": "SIMULATED"}
    result["delta"] = {k: round(result["proposed"][k] - v, 2) for k, v in baseline.items() if isinstance(v, (int, float))}
    with get_conn() as conn:
        conn.execute("INSERT INTO simulation_results (at, user_id, params_json, baseline_json, proposed_json) VALUES (?,?,?,?,?)",
                     (iso(), user["id"] if user else None, json.dumps(result["scenario"]), json.dumps(baseline),
                      json.dumps(result["proposed"])))
    return result


def _subset(system: TransitSystem, selected: set[str], fleet: dict) -> TransitSystem:
    sub = TransitSystem(system.crowding_threshold, system.underutilisation_threshold)
    for rid in sorted(selected):
        r = system.routes[rid]
        sub.add_route(Route(rid, r.name, list(r.stops), r.operating_window_mins, r.ticket_fare,
                            baseline_demand=r.passenger_demand))
        for b in r.assigned_buses:
            sub.add_bus(Bus(b, fleet[b].capacity, fleet[b].operating_cost_per_trip), rid)
    return sub
