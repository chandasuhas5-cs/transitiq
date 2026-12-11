import math

import pytest

from app.algorithms.smart_transit_dispatch import (
    Booking, BookingStatus, Bus, BusStatus, DispatchAction, OperatorRole, Route,
    TransitOperator, TransitSystem, build_demo_system,
)

OPERATOR = TransitOperator("OP-1", "Operator", OperatorRole.OPERATOR)


def test_r1_demo_values():
    system, _ = build_demo_system()
    r1 = system.routes["R1"]
    assert r1.passenger_demand == 145
    assert r1.total_capacity() == 100
    assert r1.overflow() == 45
    assert math.isclose(r1.estimate_avg_wait_time(), 24.31, abs_tol=0.01)
    [rec] = system.recommend_additional_trips()
    assert rec.route_id == "R1" and rec.bus_id == "BUS-04"
    extra, saved, benefit, net_gain = (rec.extra_passengers_served, rec.wait_time_saved_mins,
                                       rec.total_benefit, rec.net_gain)
    assert extra == 45
    assert math.isclose(rec.new_wait_mins, 10.0, abs_tol=1e-9)
    assert saved == 14.3
    assert math.isclose(benefit, 698.38, abs_tol=0.01)
    assert math.isclose(net_gain, 578.38, abs_tol=0.01)


def test_recommendation_is_immutable():
    system, _ = build_demo_system()
    [rec] = system.recommend_additional_trips()
    with pytest.raises(AttributeError):
        rec.net_gain = 0  # type: ignore[misc]


def test_invalid_bus_transitions():
    bus = Bus("B", 50, 100)
    bus.retire()
    with pytest.raises(ValueError):
        bus.assign_to_route("R1")
    b2 = Bus("B2", 50, 100)
    b2.enter_maintenance()
    with pytest.raises(ValueError):
        b2.assign_to_route("R1")
    b2.repair()
    b2.assign_to_route("R1")
    with pytest.raises(ValueError):
        b2.retire()  # Assigned -> Retired is not allowed
    with pytest.raises(ValueError):
        b2.assign_to_route("R2", is_relief=True)  # already assigned


def test_invalid_booking_transitions_and_cancel():
    bk = Booking("BK", "P", "R1", "A", "B", 4.0)
    with pytest.raises(ValueError):
        bk.update_status(BookingStatus.COMPLETED)
    bk.update_status("Waiting")
    bk.update_status(BookingStatus.BOARDED)
    with pytest.raises(ValueError):
        bk.cancel()
    bk.update_status(BookingStatus.COMPLETED)
    bk2 = Booking("BK2", "P", "R1", "A", "B", 4.0)
    bk2.cancel()
    assert bk2.status is BookingStatus.CANCELLED
    with pytest.raises(ValueError):
        bk2.update_status(BookingStatus.WAITING)


def test_cancel_booking_updates_demand():
    system, _ = build_demo_system()
    system.cancel_booking("BK-8821")
    assert system.routes["R1"].passenger_demand == 144


def test_capacity_and_zero_capacity():
    r = Route("RX", "Empty", [], 60, 2.0, baseline_demand=10)
    assert r.total_capacity() == 0
    assert r.load_factor() == float("inf")
    assert r.estimate_avg_wait_time() == 60
    assert Route("RY", "Idle", [], 60, 2.0).load_factor() == 0.0


def test_demand_sync_counts_only_active_states():
    system, rider = build_demo_system()
    bk = rider.create_booking("R2", "H1", "H2")
    assert system.routes["R2"].passenger_demand == 36
    bk.update_status(BookingStatus.WAITING)
    bk.update_status(BookingStatus.BOARDED)
    system.sync_route_demand()
    assert system.routes["R2"].passenger_demand == 36
    bk.update_status(BookingStatus.COMPLETED)
    system.sync_route_demand()
    assert system.routes["R2"].passenger_demand == 35


def test_allocation_goes_to_highest_load():
    system, _ = build_demo_system()
    assert system.allocate_buses() == [("BUS-04", "R1")]
    assert system.fleet["BUS-04"].status is BusStatus.ASSIGNED
    assert "BUS-04" in system.routes["R1"].assigned_buses
    assert system.allocate_buses() == []  # nothing free; never double-assign


def test_allocation_skips_maintenance_and_retired():
    system, _ = build_demo_system()
    system.fleet["BUS-04"].enter_maintenance()
    assert system.allocate_buses() == []


def test_rebalancing_releases_only_safe_buses():
    system = TransitSystem()
    system.add_route(Route("A", "Quiet", [], 60, 2.0, baseline_demand=20))
    system.add_route(Route("B", "Busy", [], 60, 2.0, baseline_demand=90))
    for i in range(3):
        system.add_bus(Bus(f"A{i}", 50, 100), "A")
    system.add_bus(Bus("B0", 50, 100), "B")
    released = system.rebalance_fleet()
    # load 20/150 -> release -> 20/100=0.2 -> release -> 20/50=0.4 stops (not under 0.30)
    assert [r for _, r in released] == ["A", "A"]
    assert system.routes["A"].bus_count == 1
    assert system.routes["B"].bus_count == 1
    assert system.allocate_buses()[0][1] == "B"


def test_rebalancing_never_strips_last_bus():
    system = TransitSystem()
    system.add_route(Route("A", "Quiet", [], 60, 2.0, baseline_demand=1))
    system.add_bus(Bus("A0", 50, 100), "A")
    assert system.rebalance_fleet() == []
    assert system.routes["A"].bus_count == 1


def test_dispatch_without_approval_is_rejected():
    system, _ = build_demo_system()
    [rec] = system.recommend_additional_trips()
    with pytest.raises(PermissionError):
        system.dispatch_relief_bus(rec)
    assert system.fleet["BUS-04"].is_available()


def test_dispatch_with_approval_updates_state_and_alerts():
    system, rider = build_demo_system()
    [rec] = system.recommend_additional_trips()
    bus = OPERATOR.approve_dispatch(system, rec)
    assert bus.status is BusStatus.RELIEF_DISPATCH and bus.assigned_route_id == "R1"
    assert system.routes["R1"].total_capacity() == 150
    assert len(system.dispatch_history) == 1
    assert rider.alerts and "BUS-04" in rider.alerts[0]
    with pytest.raises(ValueError):  # same recommendation cannot dispatch twice
        OPERATOR.approve_dispatch(system, rec)


def test_fleet_shortage_flagged():
    system, _ = build_demo_system()
    system.fleet["BUS-04"].retire()
    [rec] = system.recommend_additional_trips()
    assert rec.action is DispatchAction.FLEET_SHORTAGE and rec.bus_id is None


def test_threshold_change_requires_admin():
    system, _ = build_demo_system()
    with pytest.raises(PermissionError):
        OPERATOR.adjust_threshold(system, crowding=0.8)
    TransitOperator("AD", "Admin", OperatorRole.ADMIN).adjust_threshold(system, crowding=0.8)
    assert system.crowding_threshold == 0.8
    with pytest.raises(ValueError):
        system.set_thresholds(crowding=0.2, underutilisation=0.3)
