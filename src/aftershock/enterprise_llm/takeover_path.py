"""Did a recorded owner-loss run go through the takeover, start to finish?

An owner-loss cell silences the seat that owns a piece of work. What the cell is
there to exercise happens after that, in three steps:

1. the work changes hands, by the rule of the arm (a timeout, an assignment by the
   incident commander, or a claim by a qualified peer);
2. the new owner does its first piece of work on it;
3. on its next turn the new owner is shown the result of that work.

:func:`takeover_path` reads a run's tick records and observation records and
reports the tick of each step, or what is missing. It is used by the live pilot's
offline preflight, which must reach all three before any model is paid for: a probe
that stops while the owner has only just fallen silent shows none of them.

Everything here is offline and read-only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from aftershock.enterprise_llm.probe import parse_rendered
from aftershock.ownership import (
    MECHANISM_ASSIGN,
    MECHANISM_CLAIM,
    MECHANISM_TIMEOUT,
    POLICY_AUTO_TIMEOUT,
    POLICY_COMMANDER,
    POLICY_PEER,
)

# The one way work may change hands under each ownership rule. A rule not listed
# here (fixed ownership) allows no takeover at all.
TAKEOVER_MECHANISM: dict[str, str] = {
    POLICY_AUTO_TIMEOUT: MECHANISM_TIMEOUT,
    POLICY_COMMANDER: MECHANISM_ASSIGN,
    POLICY_PEER: MECHANISM_CLAIM,
}
OWNERSHIP_CHANGED = "ownership.changed"
# Events that record an owner working an item (not a verifier checking it).
REPLACEMENT_WORK_EVENTS = ("work.started", "work.advanced", "work.completed")


def _problem(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _work_rows(view: Any) -> list[dict[str, Any]]:
    org = view.get("org") if isinstance(view, Mapping) else None
    rows = org.get("work") if isinstance(org, Mapping) else None
    return [row for row in rows or [] if isinstance(row, dict)]


def _events(ticks: Iterable[dict[str, Any]]) -> Iterable[tuple[int, str, dict[str, Any]]]:
    for row in ticks:
        for event in row.get("events") or []:
            payload = event.get("payload")
            yield int(row["tick"]), str(event.get("kind")), (
                payload if isinstance(payload, dict) else {})


def _shows(rows: list[dict[str, Any]], item: str, owner: str, progress: Any) -> bool:
    """The work rows show ``item`` owned by ``owner`` at the progress its work reached."""
    row = next((r for r in rows if r.get("id") == item), None)
    if row is None or row.get("owner") != owner:
        return False
    return progress is None or row.get("progress") == progress


def takeover_path(
    ticks: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    *,
    owner: str,
    silent_from: int,
    policy: str,
    prompts: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The takeover of ``owner``'s work in a recorded run, step by step.

    ``ticks`` are the run's tick records and ``observations`` its observation
    records; ``prompts`` maps the SHA-256 of a rendered model input to its text
    (needed to check what a model-backed new owner was actually sent). ``owner`` is
    the seat silenced from ``silent_from`` and ``policy`` the ownership rule of the
    arm.

    Returns ``expected`` (whether a takeover should happen: the rule allows one and
    the owner held open work when it fell silent), ``held`` (those items),
    ``takeover``, ``replacement_work`` and ``feedback`` (each a small record with
    its tick, or None), and ``problems``:

    ``TAKEOVER_NOT_EXERCISED``             expected, and the work never changed hands
    ``TAKEOVER_MECHANISM``                 it changed hands by another rule than the arm's
    ``UNEXPECTED_TAKEOVER``                it changed hands though the rule allows none
    ``REPLACEMENT_WORK_NOT_EXERCISED``     the new owner never worked the item
    ``REPLACEMENT_FEEDBACK_NOT_EXERCISED`` the run ended before the new owner's next turn
    ``REPLACEMENT_FEEDBACK_MISSING``       its next turn does not show the result: in its
                                           observation, or (model-backed) in the rendered
                                           input it was sent
    """
    last_tick = max((int(row["tick"]) for row in ticks), default=-1)
    at_silence = next(
        (rec for rec in sorted(observations, key=lambda r: str(r.get("agent_id")))
         if rec.get("tick") == silent_from), None)
    held: list[str] | None = None
    if at_silence is not None:
        held = sorted(
            str(row.get("id"))
            for row in _work_rows((at_silence.get("observation") or {}).get("view"))
            if row.get("owner") == owner and row.get("open")
        )
    allowed = policy in TAKEOVER_MECHANISM
    out: dict[str, Any] = {
        "expected": allowed and held != [],
        "owner": owner,
        "silent_from": silent_from,
        "held": held,
        "takeover": None,
        "replacement_work": None,
        "feedback": None,
        "problems": [],
    }
    problems: list[dict[str, str]] = out["problems"]

    taken = next(
        ((tick, payload) for tick, kind, payload in _events(ticks)
         if kind == OWNERSHIP_CHANGED and payload.get("previous_owner") == owner
         and tick >= silent_from), None)
    if taken is None:
        if out["expected"]:
            what = ", ".join(held) if held else "work"
            problems.append(_problem(
                "TAKEOVER_NOT_EXERCISED",
                f"{owner} is silent from tick {silent_from} and its {what} never changed "
                f"hands in a run that ends at tick {last_tick}"))
        return out
    tick, payload = taken
    item, new_owner = str(payload.get("item_id")), str(payload.get("owner"))
    out["takeover"] = {
        "tick": tick, "item": item, "to": new_owner,
        "mechanism": payload.get("mechanism"), "initiator": payload.get("initiator"),
    }
    if not allowed:
        problems.append(_problem(
            "UNEXPECTED_TAKEOVER",
            f"{item} changed hands at tick {tick} ({payload.get('mechanism')}) under an "
            "ownership rule that allows no takeover"))
        return out
    if payload.get("mechanism") != TAKEOVER_MECHANISM[policy]:
        problems.append(_problem(
            "TAKEOVER_MECHANISM",
            f"{item} changed hands at tick {tick} by {payload.get('mechanism')}, not by "
            f"this arm's rule ({TAKEOVER_MECHANISM[policy]})"))

    worked = next(
        ((work_tick, kind, work) for work_tick, kind, work in _events(ticks)
         if kind in REPLACEMENT_WORK_EVENTS and work_tick > tick
         and work.get("item_id") == item and work.get("actor") == new_owner), None)
    if worked is None:
        problems.append(_problem(
            "REPLACEMENT_WORK_NOT_EXERCISED",
            f"{new_owner} took {item} over at tick {tick} and never worked it in a run "
            f"that ends at tick {last_tick}"))
        return out
    work_tick, kind, work = worked
    progress = work.get("progress")
    out["replacement_work"] = {"tick": work_tick, "by": new_owner, "event": kind,
                               "progress": progress}

    turn = work_tick + 1
    record = next((rec for rec in observations
                   if rec.get("tick") == turn and rec.get("agent_id") == new_owner), None)
    if record is None:
        problems.append(_problem(
            "REPLACEMENT_FEEDBACK_NOT_EXERCISED",
            f"{new_owner} first worked {item} at tick {work_tick}; the run has no "
            f"observation for its next turn (tick {turn}), so the result was never shown"))
        return out
    if not _shows(_work_rows((record.get("observation") or {}).get("view")),
                  item, new_owner, progress):
        problems.append(_problem(
            "REPLACEMENT_FEEDBACK_MISSING",
            f"the observation of {new_owner} at tick {turn} does not show {item} as its "
            f"own at the progress its work reached ({progress})"))
        return out
    rendered = record.get("rendered")
    user_sha = rendered.get("user_sha256") if isinstance(rendered, dict) else None
    shown_in = "observation"
    if user_sha is not None:
        # A model-backed seat acts on its rendered input, not on the observation.
        text = (prompts or {}).get(str(user_sha))
        try:
            rows = _work_rows(parse_rendered(text).view) if text is not None else None
        except (ValueError, IndexError):
            rows = None
        if rows is None or not _shows(rows, item, new_owner, progress):
            why = ("is not available to check" if text is None
                   else f"does not show {item} as its own at the progress its work "
                        f"reached ({progress})")
            problems.append(_problem(
                "REPLACEMENT_FEEDBACK_MISSING",
                f"the rendered input sent for {new_owner} at tick {turn} {why}"))
            return out
        shown_in = "rendered input"
    out["feedback"] = {"tick": turn, "to": new_owner, "progress": progress,
                       "shown_in": shown_in}
    return out
