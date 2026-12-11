"""Reusable UI widgets: map container, stop search, route picker."""
from __future__ import annotations

import json
from typing import Callable

from nicegui import ui

from app.services import network


def map_view(el_id: str, mode: str = "full", css: str = "tiq-map") -> ui.element:
    el = ui.element("div").props(f'id="{el_id}" role="region" aria-label="Hubballi–Dharwad transit map"').classes(css)
    opts = json.dumps({"mode": mode})
    ui.timer(0.15, lambda: ui.run_javascript(f"TIQ.mount({json.dumps(el_id)}, {opts})", timeout=10), once=True)
    return el


def show_route(el_id: str, route_id: str) -> None:
    ui.run_javascript(f"TIQ.showRoute({json.dumps(el_id)}, {json.dumps(route_id)})", timeout=10)


def focus_stop(el_id: str, stop_id: str) -> None:
    ui.run_javascript(f"TIQ.focusStop({json.dumps(el_id)}, {json.dumps(stop_id)})", timeout=10)


def stop_options() -> dict[str, str]:
    return {s["stop_id"]: f'{s["name"]} · {s["stop_id"]}' for s in network.all_stops()}


def route_options(only_with_trips: bool = True) -> dict[str, str]:
    return {r["route_id"]: f'{r["short_name"]} — {r["long_name"]}' for r in network.all_routes()
            if r["trip_count"] or not only_with_trips}


def stop_select(label: str, on_change: Callable | None = None, value: str | None = None) -> ui.select:
    sel = ui.select(stop_options(), label=label, with_input=True, value=value, on_change=on_change) \
        .props('outlined dense options-dense use-input input-debounce="200" color=cyan behavior=menu').classes("w-full")
    return sel


def route_select(label: str = "Route", on_change: Callable | None = None, value: str | None = None,
                 options: dict[str, str] | None = None) -> ui.select:
    return ui.select(options or route_options(), label=label, with_input=True, value=value, on_change=on_change) \
        .props('outlined dense options-dense use-input input-debounce="200" color=cyan behavior=menu').classes("w-full")


def defer(fn: Callable, *args) -> None:
    """Render an async section right after the page connects (keeps page builds fast)."""
    ui.timer(0.05, lambda: fn(*args), once=True)
