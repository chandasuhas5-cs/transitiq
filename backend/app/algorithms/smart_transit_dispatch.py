"""Smart Transit Dispatch engine — TRANSITIQ core.

Standalone, standard-library-only (Python 3.11+). No GUI, no database, no HTTP.
The FastAPI backend wraps this module through ``app.services.dispatch_service``;
the scheduling logic lives here only.

Run the demo:  python -m app.algorithms.smart_transit_dispatch   (from backend/)
"""
from __future__ import annotations

import heapq
import itertools
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

__all__ = [
    "BusStatus", "BookingStatus", "OperatorRole", "DispatchAction",
    "Passenger", "Booking", "Route", "Bus", "TransitSystem",
    "TransitOperator", "DispatchRecommendation", "build_demo_system",
]


# --------------------------------------------------------------------------- enums
class BusStatus(str, Enum):
    AVAILABLE = "Available"
    ASSIGNED = "Assigned"
    RELIEF_DISPATCH = "ReliefDispatch"
    MAINTENANCE = "Maintenance"
    RETIRED = "Retired"


class BookingStatus(str, Enum):
    BOOKED = "Booked"
    WAITING = "Waiting"
    BOARDED = "Boarded"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"


class OperatorRole(str, Enum):
    OPERATOR = "operator"
    ADMIN = "admin"


class DispatchAction(str, Enum):
    ADD_TRIP = "AddTrip"
    FLEET_SHORTAGE = "FleetShortage"


_BUS_TRANSITIONS: dict[BusStatus, frozenset[BusStatus]] = {
    BusStatus.AVAILABLE: frozenset({BusStatus.ASSIGNED, BusStatus.RELIEF_DISPATCH,
                                    BusStatus.MAINTENANCE, BusStatus.RETIRED}),
    BusStatus.ASSIGNED: frozenset({BusStatus.AVAILABLE, BusStatus.MAINTENANCE}),
    BusStatus.RELIEF_DISPATCH: frozenset({BusStatus.AVAILABLE, BusStatus.MAINTENANCE}),
    BusStatus.MAINTENANCE: frozenset({BusStatus.AVAILABLE}),
    BusStatus.RETIRED: frozenset(),
}

_BOOKING_TRANSITIONS: dict[BookingStatus, frozenset[BookingStatus]] = {
    BookingStatus.BOOKED: frozenset({BookingStatus.WAITING, BookingStatus.CANCELLED}),
    BookingStatus.WAITING: frozenset({BookingStatus.BOARDED, BookingStatus.CANCELLED}),
    BookingStatus.BOARDED: frozenset({BookingStatus.COMPLETED}),
    BookingStatus.COMPLETED: frozenset(),
    BookingStatus.CANCELLED: frozenset(),
}

ACTIVE_BOOKING_STATES = frozenset({BookingStatus.BOOKED, BookingStatus.WAITING, BookingStatus.BOARDED})
WAIT_SAVED_VALUE_PER_PASSENGER_MIN = 0.25  # benefit weight per passenger-minute saved


# --------------------------------------------------------------------------- pure formulas
def headway(operating_window_mins: float, bus_count: int) -> float:
    return operating_window_mins / bus_count if bus_count > 0 else float(operating_window_mins)


def avg_wait_time(operating_window_mins: float, bus_count: int, demand: int, capacity: int) -> float:
    """avg_wait = headway/2 + (max(0, demand-capacity)/demand) * headway."""
    if bus_count <= 0:
        return float(operating_window_mins)
    h = headway(operating_window_mins, bus_count)
    overflow_term = (max(0, demand - capacity) / demand) if demand > 0 else 0.0
    return h / 2 + overflow_term * h


# --------------------------------------------------------------------------- entities
@dataclass(slots=True)
class Booking:
    booking_id: str
    passenger_id: str
    route_id: str
    origin_stop: str
    destination_stop: str
    fare_paid: float
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    _status: BookingStatus = BookingStatus.BOOKED

    @property
    def status(self) -> BookingStatus:
        return self._status

    @property
    def is_active(self) -> bool:
        return self._status in ACTIVE_BOOKING_STATES

    def update_status(self, new_status: BookingStatus | str) -> None:
        new = BookingStatus(new_status)
        if new not in _BOOKING_TRANSITIONS[self._status]:
            raise ValueError(f"Booking {self.booking_id}: invalid transition {self._status.value} -> {new.value}")
        self._status = new

    def cancel(self) -> None:
        self.update_status(BookingStatus.CANCELLED)


@dataclass(slots=True)
class Bus:
    bus_id: str
    capacity: int
    operating_cost_per_trip: float
    _assigned_route_id: str | None = None
    _status: BusStatus = BusStatus.AVAILABLE

    def __post_init__(self) -> None:
        if self.capacity <= 0:
            raise ValueError("Bus capacity must be positive")
        if self.operating_cost_per_trip < 0:
            raise ValueError("Operating cost cannot be negative")

    @property
    def status(self) -> BusStatus:
        return self._status

    @property
    def assigned_route_id(self) -> str | None:
        return self._assigned_route_id

    def _transition(self, new: BusStatus) -> None:
        if new not in _BUS_TRANSITIONS[self._status]:
            raise ValueError(f"Bus {self.bus_id}: invalid transition {self._status.value} -> {new.value}")
        self._status = new

    def is_available(self) -> bool:
        return self._status is BusStatus.AVAILABLE

    def assign_to_route(self, route_id: str, is_relief: bool = False) -> None:
        self._transition(BusStatus.RELIEF_DISPATCH if is_relief else BusStatus.ASSIGNED)
        self._assigned_route_id = route_id

    def unassign(self) -> None:
        if self._status not in (BusStatus.ASSIGNED, BusStatus.RELIEF_DISPATCH):
            raise ValueError(f"Bus {self.bus_id} is not assigned")
        self._transition(BusStatus.AVAILABLE)
        self._assigned_route_id = None

    def enter_maintenance(self) -> None:
        self._transition(BusStatus.MAINTENANCE)
        self._assigned_route_id = None

    def repair(self) -> None:
        if self._status is not BusStatus.MAINTENANCE:
            raise ValueError(f"Bus {self.bus_id} is not in maintenance")
        self._transition(BusStatus.AVAILABLE)

    def retire(self) -> None:
        self._transition(BusStatus.RETIRED)
        self._assigned_route_id = None


@dataclass(slots=True)
class Route:
    """A route aggregates zero or more buses. Only TransitSystem mutates the bus set."""
    route_id: str
    name: str
    stops: list[str]
    operating_window_mins: float
    ticket_fare: float
    baseline_demand: int = 0
    _passenger_demand: int = 0
    _buses: dict[str, Bus] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.operating_window_mins <= 0:
            raise ValueError("Operating window must be positive")
        if self.ticket_fare < 0 or self.baseline_demand < 0:
            raise ValueError("Fare and demand cannot be negative")
        self._passenger_demand = self.baseline_demand

    @property
    def passenger_demand(self) -> int:
        return self._passenger_demand

    @property
    def assigned_buses(self) -> tuple[str, ...]:
        return tuple(sorted(self._buses))

    @property
    def bus_count(self) -> int:
        return len(self._buses)

    def total_capacity(self) -> int:
        return sum(b.capacity for b in self._buses.values())

    def overflow(self) -> int:
        return max(0, self._passenger_demand - self.total_capacity())

    def load_factor(self) -> float:
        cap = self.total_capacity()
        if cap == 0:
            return float("inf") if self._passenger_demand > 0 else 0.0
        return self._passenger_demand / cap

    def is_overcrowded(self, threshold: float = 0.90) -> bool:
        return self.load_factor() > threshold

    def estimate_avg_wait_time(self) -> float:
        return avg_wait_time(self.operating_window_mins, self.bus_count,
                             self._passenger_demand, self.total_capacity())


@dataclass(frozen=True, slots=True)
class DispatchRecommendation:
    route_id: str
    action: DispatchAction
    extra_passengers_served: int
    wait_time_saved_mins: float
    total_benefit: float
    trip_cost: float
    net_gain: float
    bus_id: str | None = None
    current_wait_mins: float = 0.0
    new_wait_mins: float = 0.0


@dataclass(slots=True)
class Passenger:
    passenger_id: str
    name: str
    contact_info: str
    _system: TransitSystem | None = None
    _alerts: list[str] = field(default_factory=list)

    @property
    def alerts(self) -> tuple[str, ...]:
        return tuple(self._alerts)

    def _require_system(self) -> TransitSystem:
        if self._system is None:
            raise RuntimeError("Passenger is not registered with a TransitSystem")
        return self._system

    def check_route_status(self, route_id: str) -> dict[str, object]:
        return self._require_system().route_status(route_id)

    def create_booking(self, route_id: str, origin: str, dest: str, booking_id: str | None = None) -> Booking:
        return self._require_system().register_booking(self.passenger_id, route_id, origin, dest, booking_id)

    def receive_alert(self, message: str) -> None:
        self._alerts.append(message)


@dataclass(slots=True)
class TransitOperator:
    user_id: str
    name: str
    role: OperatorRole

    def _require(self, *roles: OperatorRole) -> None:
        if self.role not in roles:
            raise PermissionError(f"{self.user_id} ({self.role.value}) is not authorised for this action")

    def update_demand(self, system: TransitSystem, route_id: str, baseline_demand: int) -> None:
        self._require(OperatorRole.OPERATOR, OperatorRole.ADMIN)
        system.set_baseline_demand(route_id, baseline_demand)

    def adjust_threshold(self, system: TransitSystem, crowding: float | None = None,
                         underutilisation: float | None = None) -> None:
        self._require(OperatorRole.ADMIN)
        system.set_thresholds(crowding, underutilisation)

    def review_recommendations(self, system: TransitSystem) -> list[DispatchRecommendation]:
        self._require(OperatorRole.OPERATOR, OperatorRole.ADMIN)
        return system.recommend_additional_trips()

    def approve_dispatch(self, system: TransitSystem, rec: DispatchRecommendation) -> Bus:
        self._require(OperatorRole.OPERATOR, OperatorRole.ADMIN)
        return system.dispatch_relief_bus(rec, approver=self)


# --------------------------------------------------------------------------- system
class TransitSystem:
    """Aggregates Routes and Buses; composes (owns) Bookings."""
    __slots__ = ("_routes", "_fleet", "_bookings", "_passengers", "_crowding_threshold",
                 "_underutilisation_threshold", "_dispatch_history", "_booking_seq")

    def __init__(self, crowding_threshold: float = 0.90, underutilisation_threshold: float = 0.30) -> None:
        self._routes: dict[str, Route] = {}
        self._fleet: dict[str, Bus] = {}
        self._bookings: dict[str, Booking] = {}
        self._passengers: dict[str, Passenger] = {}
        self._dispatch_history: list[dict[str, object]] = []
        self._booking_seq = itertools.count(1)
        self._crowding_threshold = 0.90
        self._underutilisation_threshold = 0.30
        self.set_thresholds(crowding_threshold, underutilisation_threshold)

    # ---- read-only views
    @property
    def routes(self) -> dict[str, Route]:
        return dict(self._routes)

    @property
    def fleet(self) -> dict[str, Bus]:
        return dict(self._fleet)

    @property
    def bookings(self) -> dict[str, Booking]:
        return dict(self._bookings)

    @property
    def crowding_threshold(self) -> float:
        return self._crowding_threshold

    @property
    def underutilisation_threshold(self) -> float:
        return self._underutilisation_threshold

    @property
    def dispatch_history(self) -> tuple[dict[str, object], ...]:
        return tuple(self._dispatch_history)

    # ---- configuration
    def set_thresholds(self, crowding: float | None = None, underutilisation: float | None = None) -> None:
        c = self._crowding_threshold if crowding is None else float(crowding)
        u = self._underutilisation_threshold if underutilisation is None else float(underutilisation)
        if not (0 < u < c <= 2.0):
            raise ValueError("Thresholds must satisfy 0 < underutilisation < crowding <= 2.0")
        self._crowding_threshold, self._underutilisation_threshold = c, u

    def _route(self, route_id: str) -> Route:
        try:
            return self._routes[route_id]
        except KeyError:
            raise KeyError(f"Unknown route {route_id}") from None

    def _bus(self, bus_id: str) -> Bus:
        try:
            return self._fleet[bus_id]
        except KeyError:
            raise KeyError(f"Unknown bus {bus_id}") from None

    # ---- registration
    def add_route(self, route: Route) -> Route:
        if route.route_id in self._routes:
            raise ValueError(f"Route {route.route_id} already exists")
        self._routes[route.route_id] = route
        return route

    def add_bus(self, bus: Bus, route_id: str | None = None) -> Bus:
        if bus.bus_id in self._fleet:
            raise ValueError(f"Bus {bus.bus_id} already exists")
        self._fleet[bus.bus_id] = bus
        if route_id is not None:
            self._attach(bus, route_id, is_relief=False)
        return bus

    def register_passenger(self, passenger: Passenger) -> Passenger:
        passenger._system = self
        self._passengers[passenger.passenger_id] = passenger
        return passenger

    def register_booking(self, passenger_id: str, route_id: str, origin: str, dest: str,
                         booking_id: str | None = None) -> Booking:
        route = self._route(route_id)
        bid = booking_id or f"BK-{next(self._booking_seq):06d}"
        if bid in self._bookings:
            raise ValueError(f"Booking {bid} already exists")
        booking = Booking(bid, passenger_id, route_id, origin, dest, route.ticket_fare)
        self._bookings[bid] = booking
        self.sync_route_demand(route_id)
        return booking

    def cancel_booking(self, booking_id: str) -> None:
        booking = self._bookings[booking_id]
        booking.cancel()
        self.sync_route_demand(booking.route_id)

    def set_baseline_demand(self, route_id: str, baseline: int) -> None:
        if baseline < 0:
            raise ValueError("Demand cannot be negative")
        self._route(route_id).baseline_demand = int(baseline)
        self.sync_route_demand(route_id)

    # ---- bus/route relationship (single point of mutation keeps both sides consistent)
    def _attach(self, bus: Bus, route_id: str, is_relief: bool) -> None:
        route = self._route(route_id)
        bus.assign_to_route(route_id, is_relief)  # validates state first
        route._buses[bus.bus_id] = bus

    def _detach(self, bus: Bus) -> None:
        if bus.assigned_route_id is not None:
            self._routes[bus.assigned_route_id]._buses.pop(bus.bus_id, None)
        bus.unassign()

    def assign_bus(self, bus_id: str, route_id: str, is_relief: bool = False) -> None:
        self._attach(self._bus(bus_id), route_id, is_relief)

    def release_bus(self, bus_id: str) -> None:
        self._detach(self._bus(bus_id))

    def set_bus_maintenance(self, bus_id: str) -> None:
        bus = self._bus(bus_id)
        if bus.assigned_route_id is not None:
            self._routes[bus.assigned_route_id]._buses.pop(bus.bus_id, None)
        bus.enter_maintenance()

    # ---- demand
    def sync_route_demand(self, route_id: str | None = None) -> None:
        """Demand = operator baseline + bookings in Booked/Waiting/Boarded."""
        active: dict[str, int] = {}
        for b in self._bookings.values():
            if b.is_active:
                active[b.route_id] = active.get(b.route_id, 0) + 1
        targets = [self._route(route_id)] if route_id else self._routes.values()
        for r in targets:
            r._passenger_demand = r.baseline_demand + active.get(r.route_id, 0)

    def route_status(self, route_id: str) -> dict[str, object]:
        r = self._route(route_id)
        return {
            "route_id": r.route_id, "name": r.name, "demand": r.passenger_demand,
            "capacity": r.total_capacity(), "buses": r.assigned_buses,
            "load_factor": r.load_factor(), "overcrowded": r.is_overcrowded(self._crowding_threshold),
            "avg_wait_mins": round(r.estimate_avg_wait_time(), 2),
        }

    def get_overcrowded_routes(self) -> list[Route]:
        return sorted((r for r in self._routes.values() if r.is_overcrowded(self._crowding_threshold)),
                      key=lambda r: (-r.load_factor(), r.route_id))

    def _free_buses(self) -> list[Bus]:
        return sorted((b for b in self._fleet.values() if b.is_available()), key=lambda b: b.bus_id)

    # ---- allocation
    def allocate_buses(self) -> list[tuple[str, str]]:
        """Give every free bus to the currently highest-load route (max-heap, deterministic ties)."""
        heap = [(-r.load_factor(), r.route_id) for r in self._routes.values() if r.passenger_demand > 0]
        heapq.heapify(heap)
        allocations: list[tuple[str, str]] = []
        for bus in self._free_buses():
            if not heap:
                break
            _, route_id = heapq.heappop(heap)
            self._attach(bus, route_id, is_relief=False)
            allocations.append((bus.bus_id, route_id))
            heapq.heappush(heap, (-self._routes[route_id].load_factor(), route_id))
        return allocations

    def rebalance_fleet(self) -> list[tuple[str, str]]:
        """Release buses from under-used routes while the route keeps >=1 bus and stays uncrowded."""
        released: list[tuple[str, str]] = []
        for route in sorted(self._routes.values(), key=lambda r: r.route_id):
            while route.bus_count > 1 and route.load_factor() < self._underutilisation_threshold:
                # release the smallest bus first (keeps most capacity), ties by id
                candidate = min(route._buses.values(), key=lambda b: (b.capacity, b.bus_id))
                remaining_cap = route.total_capacity() - candidate.capacity
                if remaining_cap <= 0 or route.passenger_demand / remaining_cap > self._crowding_threshold:
                    break
                self._detach(candidate)
                released.append((candidate.bus_id, route.route_id))
        return released

    # ---- recommendations & dispatch
    def evaluate_extra_bus(self, route: Route, bus: Bus) -> DispatchRecommendation:
        demand, cap = route.passenger_demand, route.total_capacity()
        current = route.estimate_avg_wait_time()
        new = avg_wait_time(route.operating_window_mins, route.bus_count + 1, demand, cap + bus.capacity)
        extra = min(route.overflow(), bus.capacity)
        saved = round(current - new, 1)
        benefit = extra * route.ticket_fare + saved * demand * WAIT_SAVED_VALUE_PER_PASSENGER_MIN
        cost = bus.operating_cost_per_trip
        return DispatchRecommendation(route.route_id, DispatchAction.ADD_TRIP, extra, saved,
                                      round(benefit, 4), cost, round(benefit - cost, 4),
                                      bus.bus_id, round(current, 4), round(new, 4))

    def recommend_additional_trips(self) -> list[DispatchRecommendation]:
        free = self._free_buses()
        recs: list[DispatchRecommendation] = []
        for route in self.get_overcrowded_routes():
            if not free:
                recs.append(DispatchRecommendation(route.route_id, DispatchAction.FLEET_SHORTAGE,
                                                   0, 0.0, 0.0, 0.0, 0.0, None,
                                                   round(route.estimate_avg_wait_time(), 4)))
                continue
            options = sorted((self.evaluate_extra_bus(route, b) for b in free),
                             key=lambda rec: (-rec.net_gain, rec.bus_id))
            best = options[0]
            if best.net_gain > 0:
                recs.append(best)
                free = [b for b in free if b.bus_id != best.bus_id]
        return recs

    def dispatch_relief_bus(self, rec: DispatchRecommendation, *,
                            approver: TransitOperator | None = None) -> Bus:
        if approver is None or approver.role not in (OperatorRole.OPERATOR, OperatorRole.ADMIN):
            raise PermissionError("Dispatch requires explicit approval by an authorised operator")
        if rec.action is not DispatchAction.ADD_TRIP or rec.bus_id is None:
            raise ValueError("Only AddTrip recommendations with a bus can be dispatched")
        bus = self._bus(rec.bus_id)
        if not bus.is_available():
            raise ValueError(f"Bus {bus.bus_id} is no longer available ({bus.status.value})")
        route = self._route(rec.route_id)
        self._attach(bus, route.route_id, is_relief=True)
        self._dispatch_history.append({
            "route_id": route.route_id, "bus_id": bus.bus_id, "approved_by": approver.user_id,
            "net_gain": rec.net_gain, "at": datetime.now(timezone.utc).isoformat(),
        })
        message = (f"Relief bus {bus.bus_id} dispatched on {route.name}; "
                   f"expected wait now ~{route.estimate_avg_wait_time():.1f} min")
        notified = {b.passenger_id for b in self._bookings.values()
                    if b.route_id == route.route_id and b.is_active}
        for pid in sorted(notified):
            if pid in self._passengers:
                self._passengers[pid].receive_alert(message)
        return bus


# --------------------------------------------------------------------------- demo
def build_demo_system() -> tuple[TransitSystem, Passenger]:
    system = TransitSystem()
    system.add_route(Route("R1", "City Express", ["S1", "S2", "S3"], 60, 4.00, baseline_demand=144))
    system.add_route(Route("R2", "Harbour Shuttle", ["H1", "H2"], 60, 3.50, baseline_demand=35))
    system.add_bus(Bus("BUS-01", 50, 120), "R1")
    system.add_bus(Bus("BUS-02", 50, 120), "R1")
    system.add_bus(Bus("BUS-03", 50, 120), "R2")
    system.add_bus(Bus("BUS-04", 50, 120))
    rider = system.register_passenger(Passenger("P-001", "Demo Rider", "demo@example.invalid"))
    rider.create_booking("R1", "S1", "S3", booking_id="BK-8821")
    return system, rider


def _demo() -> None:
    system, rider = build_demo_system()
    r1 = system.routes["R1"]
    print(f"R1 demand={r1.passenger_demand} capacity={r1.total_capacity()} overflow={r1.overflow()} "
          f"wait={r1.estimate_avg_wait_time():.2f} min load={r1.load_factor():.2f}")
    for rec in system.recommend_additional_trips():
        print("Recommendation:", rec)
        op = TransitOperator("OP-1", "Duty Operator", OperatorRole.OPERATOR)
        bus = op.approve_dispatch(system, rec)
        print(f"Dispatched {bus.bus_id} -> {bus.assigned_route_id} ({bus.status.value})")
    print("Rider alerts:", rider.alerts)


if __name__ == "__main__":
    _demo()
