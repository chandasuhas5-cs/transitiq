from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ID = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:\-]+$")
HHMM = Field(..., pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class ReportIn(BaseModel):
    stop_id: str = ID
    crowd_level: Literal["Low", "Moderate", "High", "Extreme"]
    passenger_count: int | None = Field(None, ge=0, le=500)
    route_id: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_.:\-]+$")


class BookingIn(BaseModel):
    route_id: str = ID
    origin_stop: str = ID
    destination_stop: str = ID


class BookingStatusIn(BaseModel):
    status: Literal["Waiting", "Boarded", "Completed", "Cancelled"]


class MissedIn(BaseModel):
    route_id: str = ID


class OptimizeIn(BaseModel):
    apply: bool = False


class SimulateIn(BaseModel):
    demand_multiplier: float = Field(1.0, ge=0.1, le=5)
    extra_buses: int = Field(0, ge=-20, le=50)
    bus_capacity: int | None = Field(None, ge=10, le=200)
    departure_interval_mins: float | None = Field(None, ge=2, le=120)
    route_ids: list[str] = Field(default_factory=list, max_length=700)


class DispatchApproveIn(BaseModel):
    route_id: str = ID
    bus_id: str = ID


class ClassScheduleIn(BaseModel):
    institution: str = Field(..., min_length=2, max_length=120)
    stop_id: str = ID
    day_of_week: int = Field(..., ge=0, le=6)
    start_time: str = HHMM
    end_time: str = HHMM
    expected_students: int = Field(..., ge=1, le=20000)


class EventIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    stop_id: str = ID
    event_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    start_time: str = HHMM
    end_time: str = HHMM
    expected_attendance: int = Field(..., ge=1, le=200000)


class DemandUpdateIn(BaseModel):
    route_id: str = ID
    baseline: int | None = Field(None, ge=0, le=100000)


class SettingsIn(BaseModel):
    values: dict[str, float]


class RoleIn(BaseModel):
    user_id: int = Field(..., ge=1)
    role: Literal["operator"]  # admin is never grantable through the API
    grant: bool


class BusActionIn(BaseModel):
    action: Literal["maintenance", "repair", "retire", "release"]


class AlertIn(BaseModel):
    kind: Literal["service_delay", "stop_notice"]
    message: str = Field(..., min_length=3, max_length=300)
    route_id: str | None = Field(None, max_length=64)
    stop_id: str | None = Field(None, max_length=64)
