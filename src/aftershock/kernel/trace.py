"""Deterministic lifecycle trace events (pure, no IO).

The engine emits one event per lifecycle step (agent response, proposal
submitted / rejected / delivered / resolved, reply submitted / rejected, sender
feedback delivered, decision submitted / rejected / applied, world event,
kernel anomaly). The Recorder writes them to ``trace.ndjson``. The trace is
additive: ``TickRecord`` is unchanged and nothing in the simulation reads it.

Event shape::

    {"id": "t0003-0012", "tick": 3, "seq": 12, "type": "<type>",
     "cause": ["<earlier event id>", ...], ...fields}

``seq`` restarts at 0 every tick, so ids sort in emission order.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def event_id(tick: int, seq: int) -> str:
    return f"t{tick:04d}-{seq:04d}"


class TraceLog:
    """Collects one tick's trace events in emission order."""

    def __init__(self) -> None:
        self._tick = 0
        self._seq = 0
        self._events: list[dict[str, Any]] = []

    def begin_tick(self, tick: int) -> None:
        self._tick = tick
        self._seq = 0
        self._events = []

    def emit(self, type_: str, cause: Iterable[str] = (), **fields: Any) -> str:
        """Append an event and return its id. Empty cause ids are dropped."""
        eid = event_id(self._tick, self._seq)
        event: dict[str, Any] = {
            "id": eid,
            "tick": self._tick,
            "seq": self._seq,
            "type": type_,
            "cause": [c for c in cause if c],
        }
        event.update(fields)
        self._events.append(event)
        self._seq += 1
        return eid

    def drain(self) -> list[dict[str, Any]]:
        events, self._events = self._events, []
        return events
