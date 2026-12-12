"""Run validity: was a recorded experiment's machinery sound? (pure; reads one run dir)

:func:`assess_run` classifies a recorded run from its files alone:

- ``valid``        — the files are complete and consistent, every agent's
  controller answered (or was deliberately silent), every outcome reached the
  agent it belonged to, and no message fell through an unconfigured route.
  A valid run can have a terrible outcome: everyone dying is a result, not a
  harness failure.
- ``invalid``      — at least one *problem*: the experiment cannot be trusted as
  run (a provider or harness failure, a lost outcome, an unrouted escalation,
  a tampered or partial run directory, a controller other than the intended one).
- ``unassessable`` — no problem was found, but the run predates the lifecycle
  trace (``trace.ndjson``), so the trace-based checks could not run. Such a run
  is never reported ``valid`` by default.

*Warnings* never change the verdict (unpriced usage, outcomes produced on the
last tick that the run ended before delivering, tolerated failures).

Every entry in ``problems`` / ``warnings`` has a stable ``code``, a ``message``,
a ``count`` and up to :data:`MAX_POINTERS` ``pointers`` (``tick``, ``agent``,
trace ``event`` id and/or ``detail``), one entry per code.

Codes (problem unless marked warning):

``FILES``                  run files missing, unparseable, inconsistent, or not
                           matching the hashes recorded in ``run.json``
``NOT_FINALIZED``          ``run.json`` lacks the ``ticks_completed`` marker
``PRE_MARKER_FORMAT``      (warning) the run predates run format 2: no marker, no
                           trace — completeness unprovable, verdict ``unassessable``
``AGENT_FAILURE``          an agent's controller timed out, raised, or returned a
                           provider/adapter/parse error on more than
                           ``max_failed_fraction`` of its ticks
``AGENT_FAILURE_TOLERATED`` (warning) failures within ``max_failed_fraction``
``ANOMALY``                a ``kernel.anomaly`` trace event
``MISSING_FEEDBACK``       an outcome (proposal ruling, refused reply, rejected
                           decision) never delivered to the agent it belongs to
``FEEDBACK_AFTER_END``     (warning) an outcome from the last tick; the run ended
                           before the next delivery opportunity
``UNROUTED``               a proposal declined by ``kernel:default`` with "no
                           arbiter configured" (the historical unrouted escalation)
``EMPTY_REASON``           a rejection, or a declined ruling issued by the kernel
                           or resolver, with an empty reason
``UNPRICED``               (warning) model usage under a model with no known price;
                           usage is kept, cost is incomplete
``CONTROLLER_MISMATCH``    ``run.json`` declares intended controllers and a seat's
                           recorded controller (kind, model, prompt hash, and the
                           silence schedule when the intent states one), the
                           models it was billed or prompted under, or the system
                           prompt its inputs were rendered under differ from the
                           intent — or no controller was recorded for the seat,
                           or the record does not state what the intent names, or
                           (the run having recorded its inputs) a model call has
                           no recorded system prompt hash
``NO_EXECUTION_EVIDENCE``  a seat declared model-backed answered a tick with no
                           model usage recorded for it (it was not scheduled to be
                           silent and did not fail): nothing shows the call was made
``UNSCHEDULED_SILENCE``    a seat with a declared intent reported a scheduled
                           silence on a tick outside every silence window the
                           recorded configuration states for it (a wrapper
                           recorded without a window schedules nothing)

``SILENCE_NOT_KEPT``       a seat with a declared intent answered (or failed) on a
                           tick inside a silence window the recorded configuration
                           states for it: the silence the run was configured with
                           is not what happened

The last four run only when ``run.json`` carries ``intended_controllers``. The
verdict then has a ``controllers`` section: per seat the intent, the recorded
controller, and how many ticks carried a model call, were scheduled silence, or
had no evidence of a call. Declaring an intent is a claim; the run is valid only
if its own records bear the claim out.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from aftershock.interventions import is_scheduled_silence
from aftershock.kernel.recorder import TRACE_FILE, load_observations, verify_run_files

# Default tolerance: no agent failure is tolerated.
DEFAULT_MAX_FAILED_FRACTION = 0.0

# Pointers kept per problem/warning entry (the count is always exact).
MAX_POINTERS = 20

# The marker the legacy counterfactual ``kill_agent`` intervention leaves.
_KILLED_MARKER = re.compile(r"^killed@\d+$")

# ``kernel:default``'s reason for an arbitrated proposal with no arbiter.
UNROUTED_REASON = "no arbiter configured"

_NOT_FINALIZED_PREFIX = "run.json has no ticks_completed marker"

# Trace event types that carry an outcome owed to one agent, and the field naming
# that agent (``proposal.resolved`` names it through its submitted cause).
_OUTCOME_RECIPIENT_FIELD = {
    "proposal.rejected": "sender",
    "reply.rejected": "responder",
    "decision.rejected": "agent",
}

VERDICTS = ("valid", "invalid", "unassessable")


def is_intentional_silence(error: str) -> bool:
    """True for a scheduled silence (``silenced@N``) or the legacy ``killed@N`` marker."""
    return is_scheduled_silence(error) or bool(_KILLED_MARKER.match(error))


def failure_class(error: str, kernel_class: str | None = None) -> str:
    """Classify a non-silence ``AgentResponse.error``.

    ``kernel_class`` is the trace's ``error_class`` (``timeout`` / ``exception`` /
    ``agent``); an ``agent`` error is refined from its text.
    """
    if kernel_class in ("timeout", "exception"):
        return kernel_class
    if error == "timeout":
        return "timeout"
    if error.startswith("provider error"):
        return "provider"
    if error.startswith("parse error"):
        return "parse"
    if kernel_class is None and re.match(r"^[A-Za-z_][\w.]*\(", error):
        return "exception"  # repr(exc) as the engine records it, no trace to say so
    return "adapter"


class _Findings:
    """Accumulates problems/warnings as one entry per code."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}

    def add(self, severity: str, code: str, message: str, **pointer: Any) -> None:
        key = (severity, code)
        entry = self._entries.get(key)
        if entry is None:
            entry = {"code": code, "message": message, "count": 0, "pointers": []}
            self._entries[key] = entry
        entry["count"] += 1
        ptr = {k: v for k, v in sorted(pointer.items()) if v is not None}
        if ptr and len(entry["pointers"]) < MAX_POINTERS:
            entry["pointers"].append(ptr)

    def problem(self, code: str, message: str, **pointer: Any) -> None:
        self.add("problem", code, message, **pointer)

    def warning(self, code: str, message: str, **pointer: Any) -> None:
        self.add("warning", code, message, **pointer)

    def entries(self, severity: str) -> list[dict[str, Any]]:
        return [
            self._entries[k] for k in sorted(self._entries) if k[0] == severity
        ]


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_ndjson(path: Path, findings: _Findings) -> list[dict[str, Any]] | None:
    """Parsed lines of an NDJSON file (None when absent); bad lines are FILES problems."""
    if not path.exists():
        return None
    rows: list[dict[str, Any]] = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            findings.problem("FILES", "run files are incomplete or inconsistent",
                             detail=f"{path.name} line {i} does not parse")
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _check_files(run_dir: Path, manifest: dict[str, Any] | None, findings: _Findings) -> None:
    # A run written before run format 2 never had the finalized marker (nor a trace):
    # its completeness cannot be proven either way, which is a warning, not a problem.
    pre_marker = (
        manifest is not None
        and "run_format_version" not in manifest
        and not (run_dir / TRACE_FILE).exists()
    )
    for message in verify_run_files(run_dir):
        if message.startswith(_NOT_FINALIZED_PREFIX) and pre_marker:
            findings.warning(
                "PRE_MARKER_FORMAT",
                "the run predates the finalized marker; completeness cannot be proven",
                detail=message,
            )
        elif message.startswith(_NOT_FINALIZED_PREFIX):
            findings.problem("NOT_FINALIZED", "the run was never finalized", detail=message)
        else:
            findings.problem("FILES", "run files are incomplete or inconsistent",
                             detail=message)
    if manifest is None:
        return
    recorded = manifest.get("files")
    if not isinstance(recorded, dict):
        return
    for name in sorted(recorded):
        path = run_dir / name
        if not path.is_file():
            findings.problem("FILES", "run files are incomplete or inconsistent",
                             detail=f"{name} is listed in run.json but missing")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != recorded[name]:
            findings.problem("FILES", "run files are incomplete or inconsistent",
                             detail=f"{name} does not match the hash recorded in run.json")


def _roster(manifest: dict[str, Any], ticks: list[dict[str, Any]]) -> list[str]:
    roster = manifest.get("roster")
    if isinstance(roster, dict) and roster:
        return sorted(roster)
    seen: set[str] = set()
    for row in ticks:
        seen.update(row.get("observation_digests", {}) or {})
    return sorted(seen)


def _agent_statuses(
    trace: list[dict[str, Any]] | None, ticks: list[dict[str, Any]]
) -> list[tuple[int, str, str, str, str | None]]:
    """(tick, agent, status, error, trace event id) per agent response.

    ``status``: ``ok`` / ``silent`` / ``scheduled`` / a failure class. From the
    trace when present, else from the ``responses`` in ticks.ndjson.
    """
    out: list[tuple[int, str, str, str, str | None]] = []
    if trace is not None:
        for e in trace:
            if e.get("type") != "agent.response":
                continue
            error = str(e.get("error") or "")
            status = str(e.get("status"))
            if status == "error":
                status = (
                    "scheduled" if is_intentional_silence(error)
                    else failure_class(error, e.get("error_class"))
                )
            out.append((int(e.get("tick", -1)), str(e.get("agent")), status, error, e.get("id")))
        return out
    for row in ticks:
        tick = int(row.get("tick", -1))
        for resp in row.get("responses", []) or []:
            error = str(resp.get("error") or "")
            if error:
                status = "scheduled" if is_intentional_silence(error) else failure_class(error)
            elif resp.get("decisions") or resp.get("proposals") or resp.get("responses"):
                status = "ok"
            else:
                status = "silent"
            out.append((tick, str(resp.get("agent_id")), status, error, None))
    return out


def _check_agents(
    statuses: list[tuple[int, str, str, str, str | None]],
    roster: list[str],
    max_failed_fraction: float,
    findings: _Findings,
) -> dict[str, dict[str, Any]]:
    by_agent: dict[str, dict[str, Any]] = {
        aid: {
            "ticks": 0, "ok_ticks": 0, "chose_silence_ticks": 0,
            "scheduled_silent_ticks": 0, "failed_ticks": 0, "failure_classes": {},
        }
        for aid in roster
    }
    failures: dict[str, list[tuple[int, str, str, str | None]]] = {}
    for tick, agent, status, error, eid in statuses:
        row = by_agent.setdefault(agent, {
            "ticks": 0, "ok_ticks": 0, "chose_silence_ticks": 0,
            "scheduled_silent_ticks": 0, "failed_ticks": 0, "failure_classes": {},
        })
        row["ticks"] += 1
        if status == "ok":
            row["ok_ticks"] += 1
        elif status == "silent":
            row["chose_silence_ticks"] += 1
        elif status == "scheduled":
            row["scheduled_silent_ticks"] += 1
        else:
            row["failed_ticks"] += 1
            classes = row["failure_classes"]
            classes[status] = classes.get(status, 0) + 1
            failures.setdefault(agent, []).append((tick, status, error, eid))
    for agent in sorted(by_agent):
        row = by_agent[agent]
        row["failure_classes"] = dict(sorted(row["failure_classes"].items()))
        row["failed_fraction"] = (row["failed_ticks"] / row["ticks"]) if row["ticks"] else 0.0
        if not row["failed_ticks"]:
            continue
        over = row["failed_fraction"] > max_failed_fraction
        for tick, status, error, eid in failures[agent]:
            detail = f"{status}: {error[:160]}"
            if over:
                findings.problem(
                    "AGENT_FAILURE",
                    "an agent's controller failed (timeout, exception, provider, "
                    "adapter or parse error) — not a chosen or scheduled silence",
                    tick=tick, agent=agent, event=eid, detail=detail,
                )
            else:
                findings.warning(
                    "AGENT_FAILURE_TOLERATED",
                    f"controller failures within max_failed_fraction={max_failed_fraction}",
                    tick=tick, agent=agent, event=eid, detail=detail,
                )
    return {aid: by_agent[aid] for aid in sorted(by_agent)}


def _check_trace(
    trace: list[dict[str, Any]],
    roster: list[str],
    last_tick: int | None,
    findings: _Findings,
) -> dict[str, int]:
    """ANOMALY, MISSING_FEEDBACK, FEEDBACK_AFTER_END, UNROUTED, EMPTY_REASON, and
    trace completeness (every agent answers every recorded tick)."""
    by_id = {e.get("id"): e for e in trace}
    # Completeness: the engine emits one agent.response per agent per tick.
    if last_tick is not None and roster:
        answered: dict[int, set[str]] = {}
        for e in trace:
            if e.get("type") == "agent.response":
                answered.setdefault(int(e.get("tick", -1)), set()).add(str(e.get("agent")))
        for tick in range(last_tick + 1):
            missing = sorted(set(roster) - answered.get(tick, set()))
            if missing:
                findings.problem(
                    "FILES", "run files are incomplete or inconsistent", tick=tick,
                    detail=f"trace.ndjson has no agent.response for {', '.join(missing)}",
                )
        beyond = sorted({int(e.get("tick", -1)) for e in trace} - set(range(last_tick + 1)))
        if beyond:
            findings.problem(
                "FILES", "run files are incomplete or inconsistent",
                detail=f"trace.ndjson has events for ticks outside the run: {beyond}",
            )

    # Delivered feedback: (recipient, cause event id).
    delivered: set[tuple[str, str]] = set()
    for e in trace:
        if e.get("type") == "feedback.delivered":
            for cause in e.get("cause", []) or []:
                delivered.add((str(e.get("to")), cause))
    dropped: dict[tuple[str, str], str] = {}
    for e in trace:
        if e.get("type") == "feedback.dropped":
            for cause in e.get("cause", []) or []:
                dropped[(str(e.get("to")), cause)] = str(e.get("reason") or "dropped")

    outcomes = 0
    for e in trace:
        etype = e.get("type")
        eid = e.get("id")
        tick = int(e.get("tick", -1))
        if etype == "kernel.anomaly":
            findings.problem("ANOMALY", "the kernel recorded an anomaly", tick=tick, event=eid,
                             detail=f"{e.get('where')}: {e.get('detail')}")
            continue
        recipient: str | None = None
        if etype in _OUTCOME_RECIPIENT_FIELD:
            recipient = e.get(_OUTCOME_RECIPIENT_FIELD[etype])
        elif etype == "proposal.resolved":
            for cause in e.get("cause", []) or []:
                src = by_id.get(cause)
                if src is not None and src.get("type") == "proposal.submitted":
                    recipient = src.get("sender")
                    break
        else:
            continue

        reason = e.get("reason")
        declined = etype != "proposal.resolved" or e.get("accepted") is False
        if etype == "proposal.resolved" and declined:
            decided_by = str(e.get("decided_by") or "")
            if decided_by == "kernel:default" and UNROUTED_REASON in str(reason or ""):
                findings.problem(
                    "UNROUTED",
                    "a proposal fell through to an unconfigured arbiter ('no arbiter "
                    "configured'): an experiment that depends on it is invalid",
                    tick=tick, agent=recipient, event=eid, detail=e.get("proposal_id"),
                )
            # A responder's own note may be empty; only kernel/resolver reasons count.
            issued_by_machinery = decided_by.startswith("kernel:") or decided_by == ""
            if issued_by_machinery and not reason:
                findings.problem("EMPTY_REASON", "a refusal was recorded with no reason",
                                 tick=tick, agent=recipient, event=eid)
        elif declined and not reason:
            findings.problem("EMPTY_REASON", "a refusal was recorded with no reason",
                             tick=tick, agent=recipient, event=eid)

        if recipient is None:
            continue
        outcomes += 1
        if (str(recipient), str(eid)) in delivered:
            continue
        if last_tick is not None and tick >= last_tick:
            findings.warning(
                "FEEDBACK_AFTER_END",
                "an outcome from the last tick; the run ended before it could be delivered",
                tick=tick, agent=recipient, event=eid,
            )
        else:
            findings.problem(
                "MISSING_FEEDBACK",
                "an outcome never reached the agent it belongs to",
                tick=tick, agent=recipient, event=eid,
                detail=(
                    f"{etype} (dropped by the kernel: {dropped[(str(recipient), str(eid))]})"
                    if (str(recipient), str(eid)) in dropped
                    else etype
                ),
            )
    return {"outcomes": outcomes, "trace_events": len(trace)}


def _check_unrouted_in_ticks(ticks: list[dict[str, Any]], findings: _Findings) -> None:
    """UNROUTED from the tick records alone, for runs that have no trace."""
    for row in ticks:
        tick = int(row.get("tick", -1))
        senders = {
            p.get("proposal_id"): p.get("sender")
            for resp in row.get("responses", []) or []
            for p in resp.get("proposals", []) or []
        }
        for ruling in row.get("rulings", []) or []:
            if (
                ruling.get("decided_by") == "kernel:default"
                and UNROUTED_REASON in str(ruling.get("reason") or "")
            ):
                findings.problem(
                    "UNROUTED",
                    "a proposal fell through to an unconfigured arbiter ('no arbiter "
                    "configured'): an experiment that depends on it is invalid",
                    tick=tick, agent=senders.get(ruling.get("proposal_id")),
                    detail=ruling.get("proposal_id"),
                )


def _usage_models(ticks: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Models billed per agent, from the usage recorded in ticks.ndjson."""
    out: dict[str, set[str]] = {}
    for row in ticks:
        for resp in row.get("responses", []) or []:
            usage = resp.get("usage")
            if isinstance(usage, dict) and usage.get("model"):
                out.setdefault(str(resp.get("agent_id")), set()).add(str(usage["model"]))
    return out


def _rendered_models(observations: Iterable[dict[str, Any]] | None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for row in observations or ():
        rendered = row.get("rendered")
        if isinstance(rendered, dict) and rendered.get("model"):
            out.setdefault(str(row.get("agent_id")), set()).add(str(rendered["model"]))
    return out


def _check_cost(
    manifest: dict[str, Any], usage_models: dict[str, set[str]], findings: _Findings
) -> dict[str, Any]:
    from aftershock.llm.provider import is_priced

    cost = manifest.get("cost") if isinstance(manifest.get("cost"), dict) else {}
    by_model: dict[str, Any] = (cost or {}).get("by_model", {}) or {}
    models = set(by_model) | {m for ms in usage_models.values() for m in ms}
    unpriced = sorted(m for m in models if not is_priced(m))
    for model in unpriced:
        stats = by_model.get(model, {}) if isinstance(by_model.get(model), dict) else {}
        findings.warning(
            "UNPRICED",
            "usage recorded for a model with no known price: usage is kept, cost is "
            "incomplete — derive no per-dollar figure",
            detail=(
                f"{model}: calls={stats.get('calls', 0)} "
                f"prompt_tokens={stats.get('prompt_tokens', 0)} "
                f"completion_tokens={stats.get('completion_tokens', 0)}"
            ),
        )
    return {"cost_complete": not unpriced, "unpriced_models": unpriced}


def _intent(entry: Any) -> dict[str, Any]:
    return entry if isinstance(entry, dict) else {}


SOURCE_EFFECTIVE_CONFIG = "effective_config.controllers"
SOURCE_PROBE = "actual_controllers"


def _is_tick(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def recorded_controllers(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Seat -> the controller the run recorded for it when it was built.

    ``effective_config.controllers`` (written by the runner from the seats that
    actually ran, after any replacement) is used when present; otherwise a probe's
    ``actual_controllers``. Each entry: ``source`` (which of the two), ``kind`` (a
    wrapped seat reports the kind of the controller inside the wrapper), ``model``,
    ``prompt_sha256``, the silence ``windows`` its wrappers schedule as
    ``(from_tick, until_tick or None)``, and ``unwindowed_wrappers``: how many
    wrappers are recorded around the seat with no readable window. Such a wrapper
    schedules nothing: only a window makes a silence a scheduled one.
    """
    config = manifest.get("effective_config")
    source = config.get("controllers") if isinstance(config, dict) else None
    label = SOURCE_EFFECTIVE_CONFIG
    if not isinstance(source, dict) or not source:
        source = manifest.get("actual_controllers")
        label = SOURCE_PROBE
    if not isinstance(source, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for seat in sorted(source):
        entry = source[seat]
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == "gated":
            kind = entry.get("controller_kind")
        windows: list[tuple[int, int | None]] = []
        unwindowed = 0
        wrappers = entry.get("wrappers")
        for wrapper in wrappers if isinstance(wrappers, list) else []:
            silence = wrapper.get("silence") if isinstance(wrapper, dict) else None
            at_tick = wrapper.get("at_tick") if isinstance(wrapper, dict) else None
            window: tuple[int, int | None] | None = None
            if isinstance(silence, dict) and _is_tick(silence.get("from_tick")):
                until = silence.get("until_tick")
                if until is None or (_is_tick(until) and until > silence["from_tick"]):
                    window = (silence["from_tick"], until)
            elif _is_tick(at_tick):
                window = (at_tick, None)
            if window is None:
                unwindowed += 1  # a wrapper is recorded, its window is not
            else:
                windows.append(window)
        out[str(seat)] = {
            "source": label, "kind": kind, "model": entry.get("model"),
            "prompt_sha256": entry.get("prompt_sha256"),
            "windows": windows, "unwindowed_wrappers": unwindowed,
        }
    return out


def _window_key(window: tuple[int, int | None]) -> tuple[int, int]:
    return window[0], -1 if window[1] is None else window[1]


def _intended_windows(value: Any) -> list[tuple[int, int | None]] | None:
    """The silence windows an intent states, sorted; None when it is not a list of
    ``{"from_tick": int, "until_tick": int or null}`` with each end after its start."""
    if not isinstance(value, list):
        return None
    out: list[tuple[int, int | None]] = []
    for entry in value:
        if not isinstance(entry, dict) or not _is_tick(entry.get("from_tick")):
            return None
        until = entry.get("until_tick")
        if until is not None and not (_is_tick(until) and until > entry["from_tick"]):
            return None
        out.append((entry["from_tick"], until))
    return sorted(out, key=_window_key)


def _windows_text(windows: list[tuple[int, int | None]]) -> str:
    if not windows:
        return "none"
    return ", ".join(
        f"from tick {start}" + ("" if until is None else f" until tick {until}")
        for start, until in windows
    )


def _config_difference(want: dict[str, Any], have: dict[str, Any]) -> str | None:
    """What in a seat's recorded controller is not what its intent names, or None."""
    want_kind, want_model = want.get("kind"), want.get("model")
    want_prompt = want.get("prompt_sha256")
    if want_kind and have["kind"] != want_kind:
        return f"intended kind {want_kind}, recorded {have['kind']}"
    if want_model and have["model"] != want_model:
        if have["model"]:
            return f"intended model {want_model}, recorded {have['model']}"
        if have["source"] == SOURCE_EFFECTIVE_CONFIG:
            # The runner writes the model of every model-backed seat it builds.
            return f"intended model {want_model}, and the recorded controller names none"
        # A probe's record may name no model; that is settled by the models the seat
        # was billed and prompted under, checked with the run's evidence.
    if want_prompt and have["prompt_sha256"] != want_prompt:
        if have["prompt_sha256"]:
            return "the recorded prompt hash is not the intended one"
        return "the intent names a prompt hash and the recorded controller states none"
    if "silence" in want:
        planned = _intended_windows(want["silence"])
        if planned is None:
            return "the intended silence is not a list of windows"
        if have["unwindowed_wrappers"]:
            return ("a wrapper is recorded around the seat with no window; the intended "
                    f"silence is {_windows_text(planned)}")
        recorded = sorted(have["windows"], key=_window_key)
        if recorded != planned:
            return (f"intended silence {_windows_text(planned)}, "
                    f"recorded silence {_windows_text(recorded)}")
    return None


def controller_config_problems(
    intended: dict[str, Any], recorded: dict[str, dict[str, Any]]
) -> list[tuple[str, str]]:
    """(seat, what differs) for every intended seat whose recorded controller is not it.

    Compares what was built, not what it did: a seat with no recorded controller,
    another kind, another model, another prompt hash (when the intent names one) or
    another silence schedule (when the intent states one, as a list of
    ``{"from_tick", "until_tick"}`` windows, empty for a seat that is never to be
    silent). What the intent names, the record must state: a record that leaves out
    the model or the prompt hash is not the intended controller.
    """
    out: list[tuple[str, str]] = []
    for seat in sorted(intended):
        have = recorded.get(seat)
        if have is None:
            out.append((seat, "no controller recorded for this seat"))
            continue
        detail = _config_difference(_intent(intended[seat]), have)
        if detail is not None:
            out.append((seat, detail))
    return out


def _silence_is_scheduled(have: dict[str, Any], tick: int) -> bool:
    return any(
        start <= tick and (until is None or tick < until) for start, until in have["windows"]
    )


def _rendered_system(
    observations: Iterable[dict[str, Any]] | None,
) -> dict[tuple[int, str], str | None] | None:
    """Per (tick, seat), the hash of the system prompt the seat's recorded input was
    rendered under; None for a row that states none. None when the run recorded no
    inputs at all, so there is nothing to read."""
    if observations is None:
        return None
    out: dict[tuple[int, str], str | None] = {}
    for row in observations:
        rendered = row.get("rendered")
        tick = row.get("tick")
        if not isinstance(rendered, dict) or not isinstance(tick, int):
            continue
        stated = rendered.get("system_sha256")
        out[(tick, str(row.get("agent_id")))] = str(stated) if stated else None
    return out


def _tick_models(
    ticks: list[dict[str, Any]], observations: Iterable[dict[str, Any]] | None
) -> tuple[dict[tuple[int, str], str], dict[str, set[str]]]:
    """Per (tick, seat) the model usage was recorded under, and per seat every model
    it was billed or prompted under."""
    billed: dict[tuple[int, str], str] = {}
    seen: dict[str, set[str]] = {}
    for row in ticks:
        tick = int(row.get("tick", -1))
        for resp in row.get("responses", []) or []:
            usage = resp.get("usage")
            if isinstance(usage, dict) and usage.get("model"):
                seat = str(resp.get("agent_id"))
                billed[(tick, seat)] = str(usage["model"])
                seen.setdefault(seat, set()).add(str(usage["model"]))
    for seat, models in _rendered_models(observations).items():
        seen.setdefault(seat, set()).update(models)
    return billed, seen


def _check_controllers(
    manifest: dict[str, Any],
    ticks: list[dict[str, Any]],
    statuses: list[tuple[int, str, str, str, str | None]],
    observations: Iterable[dict[str, Any]] | None,
    findings: _Findings,
) -> dict[str, dict[str, Any]] | None:
    """Hold a declared intent to the run's own records. None when none is declared.

    Three things per intended seat: the controller recorded when the run was built
    is the intended one; every model the seat was billed or prompted under is the
    intended one (none at all for a scripted seat), and when the intent names a
    prompt and the run recorded its inputs, the input recorded for every tick the
    seat made a model call on states that system prompt; and a seat declared
    model-backed has model usage recorded on every tick it answered. A
    tick the seat was scheduled to be silent owes no call, provided the tick is
    inside a silence window the recorded configuration states; a failed tick is
    already a failure.
    """
    intended = manifest.get("intended_controllers")
    if not isinstance(intended, dict):
        return None
    mismatch = "a seat's controller is not shown to be the intended one"
    recorded = recorded_controllers(manifest)
    seat_codes: dict[str, set[str]] = {seat: set() for seat in intended}

    def problem(code: str, message: str, seat: str, **pointer: Any) -> None:
        seat_codes[seat].add(code)
        findings.problem(code, message, agent=seat, **pointer)

    for seat, detail in controller_config_problems(intended, recorded):
        problem("CONTROLLER_MISMATCH", mismatch, seat, detail=detail)
    observations = None if observations is None else list(observations)
    billed, seen = _tick_models(ticks, observations)
    rendered = _rendered_system(observations)
    by_seat: dict[str, list[tuple[int, str, str | None]]] = {}
    for tick, agent, status, _error, eid in statuses:
        by_seat.setdefault(agent, []).append((tick, status, eid))

    summary: dict[str, dict[str, Any]] = {}
    for seat in sorted(intended):
        want = _intent(intended[seat])
        want_kind, want_model = want.get("kind"), want.get("model")
        have = recorded.get(seat)
        models = seen.get(seat, set())
        if want_kind == "scripted" and models:
            problem("CONTROLLER_MISMATCH", mismatch, seat,
                    detail=f"intended scripted, model usage under {sorted(models)}")
        elif want_model and models and models != {want_model}:
            problem("CONTROLLER_MISMATCH", mismatch, seat,
                    detail=f"intended model {want_model}, recorded {sorted(models)}")
        want_prompt = want.get("prompt_sha256")
        if want_prompt and rendered is not None:
            # What the seat was actually sent, whatever its recorded controller states:
            # the input recorded for each tick it made a model call on.
            calls = sorted(tick for tick, who in billed if who == seat)
            other = [t for t in calls if rendered.get((t, seat)) not in (None, want_prompt)]
            unstated = [t for t in calls if rendered.get((t, seat)) is None]
            if other:
                problem("CONTROLLER_MISMATCH", mismatch, seat, tick=other[0],
                        detail=f"its recorded input on {len(other)} tick(s) was rendered "
                               "under a system prompt other than the intended one")
            elif unstated:
                problem("CONTROLLER_MISMATCH", mismatch, seat, tick=unstated[0],
                        detail=f"its model call on {len(unstated)} tick(s) has no recorded "
                               "system prompt hash, so the prompt it was sent is not shown")
        row = {
            "intended": {"kind": want_kind, "model": want_model},
            "recorded": None if have is None else {"kind": have["kind"], "model": have["model"]},
            "ticks": 0, "model_call_ticks": 0, "scheduled_silent_ticks": 0,
            "unevidenced_ticks": 0, "failed_ticks_without_a_call": 0,
        }
        for tick, status, eid in by_seat.get(seat, []):
            row["ticks"] += 1
            if status == "scheduled":
                row["scheduled_silent_ticks"] += 1
                if have is not None and not _silence_is_scheduled(have, tick):
                    problem(
                        "UNSCHEDULED_SILENCE",
                        "a seat reported a scheduled silence that the recorded "
                        "configuration does not schedule",
                        seat, tick=tick, event=eid,
                    )
                continue
            if have is not None and _silence_is_scheduled(have, tick):
                problem(
                    "SILENCE_NOT_KEPT",
                    "a seat answered on a tick its recorded configuration schedules it "
                    "to be silent",
                    seat, tick=tick, event=eid,
                )
            if want_kind != "llm":
                continue
            if (tick, seat) in billed:
                row["model_call_ticks"] += 1
            elif status in ("ok", "silent"):
                row["unevidenced_ticks"] += 1
                problem(
                    "NO_EXECUTION_EVIDENCE",
                    "a seat declared model-backed answered a tick with no model usage "
                    "recorded: nothing shows its call was made",
                    seat, tick=tick, event=eid,
                )
            else:
                row["failed_ticks_without_a_call"] += 1
        if want_kind == "llm" and not row["ticks"]:
            problem(
                "NO_EXECUTION_EVIDENCE",
                "a seat declared model-backed answered a tick with no model usage "
                "recorded: nothing shows its call was made",
                seat, detail="the seat never answered in this run",
            )
        # Exact, where the pointers above are capped: every code raised for this seat.
        row["problems"] = sorted(seat_codes[seat])
        summary[seat] = row
    return summary


def assess_run(
    run_dir: Path | str, *, max_failed_fraction: float = DEFAULT_MAX_FAILED_FRACTION
) -> dict[str, Any]:
    """Classify a recorded run as ``valid`` / ``invalid`` / ``unassessable``.

    Reads ``run.json``, ``ticks.ndjson``, ``world.ndjson``, ``trace.ndjson`` and
    (when present) ``observations.ndjson``; writes nothing. ``max_failed_fraction``
    is the share of an agent's ticks that may fail before the run is invalid
    (default :data:`DEFAULT_MAX_FAILED_FRACTION`: none).
    """
    run_dir = Path(run_dir)
    findings = _Findings()
    manifest = _read_json(run_dir / "run.json")
    _check_files(run_dir, manifest, findings)
    manifest = manifest or {}
    ticks = _read_ndjson(run_dir / "ticks.ndjson", findings) or []
    trace = _read_ndjson(run_dir / TRACE_FILE, findings)
    try:
        observations = load_observations(run_dir)
    except ValueError:
        observations = None
        findings.problem("FILES", "run files are incomplete or inconsistent",
                         detail="observations.ndjson does not parse")

    completed = manifest.get("ticks_completed")
    last_tick: int | None = None
    if isinstance(completed, int):
        last_tick = completed - 1
    elif ticks:
        last_tick = max(int(r.get("tick", -1)) for r in ticks)

    roster = _roster(manifest, ticks)
    statuses = _agent_statuses(trace, ticks)
    by_agent = _check_agents(statuses, roster, max_failed_fraction, findings)
    counts: dict[str, Any] = {
        "ticks": len(ticks),
        "agents": len(by_agent),
        "trace": trace is not None,
    }
    if trace is not None:
        counts.update(_check_trace(trace, roster, last_tick, findings))
    else:
        _check_unrouted_in_ticks(ticks, findings)
    usage_models = _usage_models(ticks)
    counts.update(_check_cost(manifest, usage_models, findings))
    controllers = _check_controllers(manifest, ticks, statuses, observations, findings)

    problems = findings.entries("problem")
    warnings = findings.entries("warning")
    unassessable_reason: str | None = None
    if problems:
        verdict = "invalid"
    elif trace is None:
        verdict = "unassessable"
        unassessable_reason = (
            "no trace.ndjson: the run predates the lifecycle trace, so feedback, routing "
            "and anomaly checks could not run"
        )
    else:
        verdict = "valid"
    out: dict[str, Any] = {
        "verdict": verdict,
        "problems": problems,
        "warnings": warnings,
        "by_agent": by_agent,
        "counts": counts,
        "max_failed_fraction": max_failed_fraction,
    }
    if controllers is not None:
        out["controllers"] = controllers
    if unassessable_reason is not None:
        out["unassessable_reason"] = unassessable_reason
    return out
