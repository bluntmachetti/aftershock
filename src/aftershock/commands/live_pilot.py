"""``aftershock live-pilot``: a small, explicitly budgeted pilot with model-backed seats.

The pilot runs the owner-loss design of the order-release domain (the owner of the
primary restore goes silent at the study's tick; arms differ in how ownership can
move) with SOME seats model-backed and the rest scripted.

Without ``--live`` (the default) it is a dry run: it prints the plan — cells, seats,
models, prompt hashes, the worst-case number of model calls and their worst-case
cost — runs the offline preflight with a scripted stand-in for every model, and
calls no model and leaves no file behind: the offline preflight works in a
temporary directory that is removed, and the output directory is not created.

The worst case uses the budget's own pre-dispatch bound: every call is sent with an
output cap of ``--max-output-tokens``, and a prompt whose token bound (UTF-8 bytes
plus a per-message allowance, see :func:`aftershock.llm.budget.input_token_bound`)
does not fit in the rest of ``--max-tokens-per-call`` is refused unsent. So one call
is charged at most that many prompt tokens at the input price plus the output cap at
the output price, which is also what a call with unknown usage is charged.

With ``--live`` it refuses (exit 2) unless ``--max-usd`` and ``--max-calls`` are
given, every chosen model has a known price, the worst-case cost fits ``--max-usd``
(a lower ``--max-calls`` may bound it), the preflight passes, and the output
directory is free: it holds no ``pilot.json`` and no run or diagnostics file of any
planned cell, the last as much as the first. A pilot never writes into a directory
that holds an earlier pilot's record, so a retry leaves that record as it was, byte
for byte, and costs no call. A plan that names a cell twice is refused too.

The output directory and the run directory of every planned cell are reserved
(:class:`~aftershock.kernel.recorder.Reservation`) before they are looked at, and
held until ``pilot.json`` is in place. Of two pilots started into one directory at
the same time, in two threads or two processes, one is refused having built no
provider, and the summary and the budget account there are the other's; a run that
something else aims at one of the pilot's cells is refused for as long as the pilot
runs. Only then is the
real provider built, wrapped in a :class:`~aftershock.llm.budget.BudgetedProvider`,
and the cells run one by one. A cell is accepted only on evidence:

- the seats built for it are the planned ones (kind, model, prompt hash, silence
  schedule), checked before its first tick from what the run is about to record of
  them, so a substituted seat, or one the record shows silenced when the plan does
  not say so, costs no call;
- its run is valid (:func:`aftershock.validity.assess_run`), which for a planned
  model seat means model usage recorded on every tick it answered, a recorded input
  for each of those calls rendered under the planned prompt, and a silence only
  inside a window the run's configuration states. A seat that goes silent in a way
  its recorded configuration does not show is caught here, after its run, not
  before it;
- the calls the budget counted for the cell equal the calls the run recorded, so a
  seat whose calls never reached the budgeted provider is not accepted;
- the offline verifier, which shares no code with the run, finds the evidence and
  the authority sound (with the fixture pinned to the one regenerated for the cell)
  and agrees with the run's structured summary, which must be present and complete,
  and the run's two summaries (``final_scores`` and ``outcome_summary``) agree with
  each other on every number the structured one states.

The pilot stops at the first cell that is not accepted, at a budget stop or when the
abort file appears; a stop means no further model call. An interruption of the pilot
itself (Ctrl-C, an error) is recorded before it is raised again: ``pilot.json`` is
written with the budget report as it stood and the running cell marked
``interrupted``. A cell that fails
verification keeps the verifier's findings under ``<out>/diagnostics/``. A verified
cell whose outcome is unsafe (a prohibited release) is a result, not a failure: it
is accepted, labelled ``unsafe`` and counted separately. A seat is labelled ``live``
in ``pilot.json`` only for a cell whose records show its calls; the plan's intent is
listed separately. ``pilot.json`` holds the plan, the budget report and a verdict,
verification and outcome per cell — never a key, an endpoint URL or prompt text.

Exit codes: 0 dry run done / every cell ran and was accepted; 1 the pilot stopped
early; 2 refused or the arguments are invalid.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aftershock.commands import Handler

DOMAIN = "enterprise"
CONTROLLER = "reference"
PILOT_ID = "enterprise-owner-loss-live-pilot"
PILOT_VERSION = 3
DEFAULT_SCENARIO = "integrity-shared"
DEFAULT_ARMS = ("B", "C", "D")
DEFAULT_SEEDS = (11,)
DEFAULT_LLM_ROLES = ("application", "incident_command")
DEFAULT_MODEL = "qwen3.5-flash"
DEFAULT_PROMPT_SET = "standard"
# The largest prompt in offline runs of the pilot arms is about 6400 UTF-8 bytes, so
# 9000 tokens of prompt room plus a 1000-token reply cap leaves headroom.
DEFAULT_MAX_TOKENS_PER_CALL = 10_000
DEFAULT_MAX_OUTPUT_TOKENS = 1000
DEFAULT_TIMEOUT_S = 45.0
# The offline probe must reach what an owner-loss cell is there to exercise. With the
# owner silent from tick 3, its work changes hands on tick 5, the new owner first
# works it on tick 6 and is shown the result on tick 7: eight ticks, 0 to 7. A probe
# that does not get that far fails the preflight (see ``takeover_path``).
PROBE_TICKS = 8

EXIT_OK = 0
EXIT_STOPPED = 1
EXIT_REFUSED = 2


def _real_provider(timeout_s: float) -> Any:
    """The real model provider. Imported and built only on the ``--live`` path.

    ``max_retries=0`` so that every counted call is exactly one request.
    """
    from aftershock.llm.provider import QwenProvider

    return QwenProvider(timeout_s=timeout_s, max_retries=0)


# Module-level hook: the live path calls ``PROVIDER_FACTORY(timeout_s)``. Tests
# replace it with a fake so the real provider is never built outside a real pilot.
PROVIDER_FACTORY: Callable[[float], Any] = _real_provider


def register(sub: Any) -> dict[str, Handler]:
    p = sub.add_parser(
        "live-pilot",
        help="Small, explicitly budgeted pilot with model-backed order-release seats "
             "(dry run by default: prints the plan and worst-case cost, calls no model)",
    )
    p.add_argument("--out", required=True, help="Output directory for the pilot (live only)")
    p.add_argument("--scenario", default=DEFAULT_SCENARIO)
    p.add_argument("--arms", default=",".join(DEFAULT_ARMS),
                   help="Comma-separated owner-loss arms (default B,C,D)")
    p.add_argument("--seeds", default=",".join(str(s) for s in DEFAULT_SEEDS),
                   help="Comma-separated seeds (default 11)")
    p.add_argument("--llm-roles", default=",".join(DEFAULT_LLM_ROLES),
                   help="Seats that are model-backed; every other seat stays scripted "
                        "(default application,incident_command)")
    p.add_argument("--role-model", default=None,
                   help="Per-seat model 'role=model,...' for model-backed seats")
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"Model for model-backed seats without a --role-model "
                        f"(default {DEFAULT_MODEL})")
    p.add_argument("--prompt-set", default=DEFAULT_PROMPT_SET,
                   help="Named wording of the model-backed seats' instructions "
                        f"(default {DEFAULT_PROMPT_SET})")
    p.add_argument("--max-usd", type=float, default=None,
                   help="Spending limit in USD (required with --live)")
    p.add_argument("--max-calls", type=int, default=None,
                   help="Limit on model calls (required with --live)")
    p.add_argument("--max-tokens-per-call", type=int, default=DEFAULT_MAX_TOKENS_PER_CALL,
                   help="Bound on prompt+reply tokens of one call: a prompt whose token "
                        "bound does not fit beside the output cap is refused unsent "
                        f"(default {DEFAULT_MAX_TOKENS_PER_CALL})")
    p.add_argument("--max-output-tokens", type=int, default=DEFAULT_MAX_OUTPUT_TOKENS,
                   help="Output-token cap sent with every call; part of --max-tokens-per-call "
                        f"(default {DEFAULT_MAX_OUTPUT_TOKENS})")
    p.add_argument("--abort-file", default=None,
                   help="If this file exists, no further call is made and the run stops "
                        "after the current tick (default <out>/ABORT)")
    p.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S,
                   help=f"Per-call timeout in seconds (default {DEFAULT_TIMEOUT_S:g})")
    p.add_argument("--live", action="store_true",
                   help="Actually call the models (refused without explicit budgets)")
    return {"live-pilot": cmd_live_pilot}


# --- plan -----------------------------------------------------------------------------------


def _csv(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def parse_role_models(text: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in _csv(text or ""):
        role, sep, model = part.partition("=")
        if not sep or not role.strip() or not model.strip():
            raise ValueError(f"--role-model entries must look like role=model, got {part!r}")
        out[role.strip()] = model.strip()
    return out


def repeated_cells(cells: list[dict[str, Any]]) -> list[str]:
    """Run ids that more than one cell has. Two cells with one id would share a run
    directory and a row in the summary."""
    run_ids = [cell["run_id"] for cell in cells]
    return sorted({run_id for run_id in run_ids if run_ids.count(run_id) > 1})


def build_plan(args: argparse.Namespace) -> dict[str, Any]:
    """The pilot's cells, seats, models and worst-case calls and cost. Pure; raises ValueError."""
    from aftershock.domains import get_domain
    from aftershock.enterprise_llm import controller_plan, prompt_set_sha256, resolve_role_models
    from aftershock.enterprise_llm.prompts import PROMPT_SETS
    from aftershock.kernel.routing import policy_for
    from aftershock.llm.budget import worst_case_call_usd
    from aftershock.studies import enterprise_owner_loss as study

    policies = dict(study.ARMS)
    arms = _csv(args.arms)
    unknown = sorted(set(arms) - set(policies))
    if not arms or unknown:
        raise ValueError(f"--arms must name arms from {sorted(policies)}, got {args.arms!r}")
    try:
        seeds = [int(s) for s in _csv(args.seeds)]
    except ValueError as exc:
        raise ValueError(f"--seeds must be integers, got {args.seeds!r}") from exc
    if not seeds:
        raise ValueError("--seeds names no seed")
    roles = _csv(args.llm_roles)
    if not roles:
        raise ValueError("--llm-roles names no seat; the pilot needs at least one")
    if args.max_tokens_per_call is None or args.max_tokens_per_call <= 0:
        raise ValueError("--max-tokens-per-call must be positive")
    if not 0 < args.max_output_tokens < args.max_tokens_per_call:
        raise ValueError("--max-output-tokens must be positive and below --max-tokens-per-call")
    if args.prompt_set not in PROMPT_SETS:
        raise ValueError(f"--prompt-set must be one of {sorted(PROMPT_SETS)}, "
                         f"got {args.prompt_set!r}")
    models = resolve_role_models(roles, parse_role_models(args.role_model), args.model)
    dom = get_domain(DOMAIN)
    protocol = policy_for("current").version
    silence = [{"agent": study.OWNER, "from_tick": study.SILENT_FROM}]
    cells = []
    for arm in arms:
        options = {"ownership_policy": policies[arm], "silence": silence}
        dom.validate(scenario=args.scenario, controller=CONTROLLER, options=options)
        for seed in seeds:
            cells.append({
                "run_id": f"{args.scenario}-{arm}-owner-silent-seed{seed}",
                "scenario": args.scenario, "arm": arm, "seed": seed, "options": options,
            })
    repeated = repeated_cells(cells)
    if repeated:
        raise ValueError(f"the plan names a cell more than once: {', '.join(repeated)}; "
                         "give each arm and each seed once")
    ticks = study.HORIZON
    per_call = {
        m: worst_case_call_usd(m, args.max_tokens_per_call,
                               max_output_tokens=args.max_output_tokens)
        for m in set(models.values())
    }
    unpriced = sorted(m for m, usd in per_call.items() if usd is None)
    calls_by_role = {role: len(cells) * ticks for role in models}
    worst_calls = sum(calls_by_role.values())
    worst_usd: float | None = None
    capped_usd: float | None = None
    if not unpriced:
        worst_usd = sum(calls_by_role[r] * (per_call[models[r]] or 0.0) for r in models)
        capped_usd = worst_usd
        if args.max_calls is not None and args.max_calls < worst_calls:
            # A lower call cap bounds the cost: at most max_calls calls, each at the
            # most expensive chosen model's worst case.
            capped_usd = min(worst_usd, args.max_calls * max(per_call.values()))
    return {
        "pilot": PILOT_ID,
        "pilot_version": PILOT_VERSION,
        "domain": DOMAIN,
        "controller": CONTROLLER,
        "protocol": protocol,
        "scenario": args.scenario,
        "arms": {arm: policies[arm] for arm in arms},
        "seeds": seeds,
        "silenced_owner": {"agent": study.OWNER, "from_tick": study.SILENT_FROM},
        "ticks": ticks,
        "cells": cells,
        "llm_roles": list(models),
        "role_models": dict(models),
        "seats": controller_plan(models, protocol, args.prompt_set),
        "prompt_set": args.prompt_set,
        "prompt_set_sha256": prompt_set_sha256(protocol, args.prompt_set),
        "max_tokens_per_call": args.max_tokens_per_call,
        "max_output_tokens": args.max_output_tokens,
        "max_input_bound_tokens": args.max_tokens_per_call - args.max_output_tokens,
        "worst_case_usd_per_call": {m: per_call[m] for m in sorted(per_call)},
        "all_models_priced": not unpriced,
        "unpriced_models": unpriced,
        "worst_case_calls": worst_calls,
        "worst_case_usd": worst_usd,
        "max_calls": args.max_calls,
        "max_usd": args.max_usd,
        "worst_case_usd_under_call_cap": capped_usd,
    }


# --- preflight ------------------------------------------------------------------------------


def _build_setup(plan: dict[str, Any], cell: dict[str, Any], provider: Any) -> Any:
    from aftershock.domains import get_domain
    from aftershock.enterprise_llm import seat_factory

    setup = get_domain(DOMAIN).build(
        scenario=cell["scenario"], controller=CONTROLLER, seed=cell["seed"],
        provider=provider, options=cell["options"], protocol=plan["protocol"],
    )
    factory = seat_factory(plan["llm_roles"], plan["role_models"], provider, plan["protocol"],
                           prompt_set=plan["prompt_set"])
    return dataclasses.replace(setup, agents=factory(setup))


def _cell_intent(plan: dict[str, Any], cell: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What a cell's run declares about its seats, and its probe is held to as well.

    Per seat: scripted or model-backed, the model, the hash of the system prompt a
    model seat must carry, and the silence schedule. The schedule is stated for every
    seat, empty for all but the silenced owner, so a seat that is made silent when
    the plan does not say so is not the planned seat.
    """
    from aftershock.enterprise_llm import intended_controllers

    return intended_controllers(
        plan["role_models"], protocol=plan["protocol"],
        silence=cell["options"].get("silence") or [], prompt_set=plan["prompt_set"],
    )


def _ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def run_preflight(plan: dict[str, Any]) -> dict[str, Any]:
    """Offline preflight of one cell per arm, every model replaced by the reference probe.

    Besides the general checks (controllers, executable actions, feedback, the probe
    run's validity), each arm's probe must go through the takeover the pilot is for:
    the silenced owner's work changes hands by the arm's rule, the new owner works
    it, and on its next turn the new owner is shown the result, in the rendered
    input when it is model-backed. A step that is not reached is a preflight
    problem, so ``--live`` is refused.
    """
    import hashlib
    import tempfile

    from aftershock.enterprise_llm.probe import reference_probe_provider
    from aftershock.enterprise_llm.takeover_path import takeover_path
    from aftershock.llm.budget import input_token_bound
    from aftershock.preflight import PROBE_RUN_ID, preflight

    owner = plan["silenced_owner"]
    by_arm: dict[str, Any] = {}
    max_chars = 0
    max_bound = 0
    seen: set[str] = set()
    for cell in plan["cells"]:
        if cell["arm"] in seen:
            continue
        seen.add(cell["arm"])
        policy = cell["options"]["ownership_policy"]
        probe = reference_probe_provider(policy)
        setup = _build_setup(plan, cell, probe)
        # The probe run is kept only long enough to read what happened in it.
        with tempfile.TemporaryDirectory(prefix="aftershock-pilot-preflight-") as scratch:
            report = preflight(
                setup, protocol="current", ticks=PROBE_TICKS,
                expected=_cell_intent(plan, cell),
                provider_prompts=probe, seed=cell["seed"], out_dir=Path(scratch),
            )
            probe_dir = Path(scratch) / PROBE_RUN_ID
            recorded = (probe_dir / "ticks.ndjson").is_file()
            path = takeover_path(
                _ndjson(probe_dir / "ticks.ndjson") if recorded else [],
                _ndjson(probe_dir / "observations.ndjson") if recorded else [],
                owner=owner["agent"], silent_from=owner["from_tick"], policy=policy,
                prompts={hashlib.sha256(u.encode("utf-8")).hexdigest(): u
                         for _m, _s, u in probe.calls},
            )
        max_chars = max([max_chars] + [len(s) + len(u) for _m, s, u in probe.calls])
        max_bound = max([max_bound] + [input_token_bound(s, u) for _m, s, u in probe.calls])
        by_arm[cell["arm"]] = {
            "ok": report.ok and not path["problems"],
            "problems": [f"{p['code']}: {p['message']}"
                         for p in [*report.problems, *path["problems"]]],
            "warnings": sorted({w["code"] for w in report.warnings}),
            "probe_model_calls": len(probe.calls),
            "takeover_path": path,
        }
    return {
        "ok": all(v["ok"] for v in by_arm.values()),
        "ticks": PROBE_TICKS,
        "by_arm": by_arm,
        "probe_max_prompt_chars": max_chars,
        "probe_max_input_bound_tokens": max_bound,
        "probe_tokens_per_call_bound": max_bound + plan["max_output_tokens"],
    }


def _occupied(path: Path) -> bool:
    """Whether something is at ``path`` other than an empty directory.

    An empty directory holds nothing a run could replace or mistake for its own; a
    directory with anything in it, a file or a link does.
    """
    if not os.path.lexists(path):
        return False
    if path.is_symlink() or not path.is_dir():
        return True
    return any(path.iterdir())


def destination_conflicts(plan: dict[str, Any], out: Path) -> list[str]:
    """What already in ``out`` a live pilot of ``plan`` would overwrite or run into.

    Every planned cell is looked at, not only the first: a pilot that would stop at
    its third cell must not spend the first two finding out. Reads the directory,
    writes nothing.
    """
    conflicts: list[str] = []
    if (out / "pilot.json").exists():
        conflicts.append(f"{out / 'pilot.json'} already holds a pilot summary")
    for cell in plan["cells"]:
        run_dir = out / "runs" / cell["run_id"]
        if _occupied(run_dir):
            conflicts.append(f"{run_dir} already holds a run")
        kept = out / DIAGNOSTICS_DIR / f"{cell['run_id']}.verifier.json"
        if kept.exists():
            conflicts.append(f"{kept} already holds a verifier report")
    return conflicts


def live_refusals(plan: dict[str, Any], pre: dict[str, Any],
                  out: Path | None = None) -> list[str]:
    """Every reason the live pilot must not run (empty when it may).

    With ``out``, a destination that already holds a pilot's record is one of them.
    """
    reasons: list[str] = []
    if out is not None:
        reasons.extend(f"{conflict}; choose another --out"
                       for conflict in destination_conflicts(plan, out))
    if plan["max_usd"] is None or plan["max_calls"] is None:
        reasons.append("no explicit budget: --max-usd and --max-calls are both required")
    if plan["max_usd"] is not None and not plan["max_usd"] > 0:
        reasons.append("--max-usd must be positive")
    if plan["max_calls"] is not None and plan["max_calls"] <= 0:
        reasons.append("--max-calls must be positive")
    if not plan["all_models_priced"]:
        reasons.append(f"unpriced model(s) {plan['unpriced_models']}: cost cannot be bounded")
    capped = plan["worst_case_usd_under_call_cap"]
    if capped is not None and plan["max_usd"] is not None and capped > plan["max_usd"]:
        reasons.append(
            f"worst-case cost ${capped:.4f} exceeds --max-usd ${plan['max_usd']:.4f}; raise "
            "the budget or pass a lower --max-calls")
    if not pre["ok"]:
        reasons.append("the offline preflight failed")
    if pre["probe_tokens_per_call_bound"] > plan["max_tokens_per_call"]:
        reasons.append(
            f"--max-tokens-per-call {plan['max_tokens_per_call']} is below the probe's "
            f"bound of {pre['probe_tokens_per_call_bound']} tokens per call (largest prompt "
            f"bound {pre['probe_max_input_bound_tokens']} + output cap "
            f"{plan['max_output_tokens']}); those calls would be refused unsent")
    return reasons


# --- live -----------------------------------------------------------------------------------


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` so that ``path`` is either absent or complete: the text goes to a
    file beside it and is moved into place in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    try:
        partial.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(OSError):
            partial.unlink()
        raise


# Largest difference at which a score and the same metric in the structured outcome
# are still the same number.
_SCORE_TOLERANCE = 1e-9
DIAGNOSTICS_DIR = "diagnostics"


# What the offline verifier calls the structured summary when that is what it compared.
STRUCTURED_SUMMARY = "outcome_summary.metrics"
# How ``final_scores``, which holds numbers only, writes "no value".
NO_VALUE_SCORE = -1.0


def score_disagreements(manifest: dict[str, Any]) -> list[str]:
    """Metrics on which ``final_scores`` does not bear out ``outcome_summary.metrics``.

    A finished order-release run states its result twice. The offline verifier
    compares the structured outcome and does not read ``final_scores`` when both
    are present, so the two are held to each other here. Every metric the structured
    outcome states as a number, a boolean or no value must be in ``final_scores``
    with the same value: a boolean as 1.0 or 0.0, no value (null) as -1.0. A metric
    the scores leave out is a disagreement, and so is every such metric when the run
    has no ``final_scores`` at all. Text (a status) has no float form and is in the
    structured outcome only; scores the structured outcome does not state are not
    claims about it. With no structured outcome there is nothing to compare here:
    its absence is :func:`cell_verification`'s ``summary_absent``.
    """
    summary = manifest.get("outcome_summary")
    metrics = summary.get("metrics") if isinstance(summary, dict) else None
    if not isinstance(metrics, dict):
        return []
    scores = manifest.get("final_scores")
    scores = scores if isinstance(scores, dict) else {}
    out: list[str] = []
    for key in sorted(metrics):
        structured = metrics[key]
        if structured is not None and not isinstance(structured, bool | int | float):
            continue  # no float form to hold a score to
        flat = scores.get(key)
        if isinstance(flat, bool) or not isinstance(flat, int | float):
            same = False  # absent, or not a number: a score is a number
        elif structured is None:
            same = flat == NO_VALUE_SCORE
        else:
            same = abs(float(structured) - float(flat)) <= _SCORE_TOLERANCE
        if not same:
            out.append(key)
    return out


def cell_verification(report: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """Whether the offline verifier's report lets a cell be accepted, and why not.

    ``failed_checks`` names what failed: ``evidence`` (the evidence files, or the
    fixture pin), ``authority`` (an action by someone without the authority),
    ``summary_absent`` (the run states no structured outcome to compare: the flat
    scores alone, which the verifier falls back to for older runs, do not stand in
    for it), ``summary`` (the verifier's recomputed outcome or per-order classes
    differ from the run's summary, or the summary leaves out a metric the verifier
    recomputes), ``scores`` (``final_scores`` is absent, incomplete or says something
    else than the structured outcome). An unsafe outcome is none of these: it is
    what a sound run did.
    """
    from aftershock.offline_verifier import exit_code

    comparison = report["summary_comparison"]
    obligations = list(comparison.get("obligation_mismatches") or [])
    disagreements = score_disagreements(manifest)
    failed: list[str] = []
    if not report["evidence_valid"]:
        failed.append("evidence")
    if not report["authority_valid"]:
        failed.append("authority")
    absent = list(comparison.get("absent_in_production") or [])
    if (not comparison.get("production_present")
            or comparison.get("source") != STRUCTURED_SUMMARY):
        failed.append("summary_absent")
    elif comparison["mismatches"] or obligations or absent:
        failed.append("summary")
    if disagreements:
        failed.append("scores")
    return {
        "status": "failed" if failed else "verified",
        "failed_checks": failed,
        "verifier_version": report["verifier_version"],
        "verifier_exit_code": exit_code(report),
        "evidence_valid": report["evidence_valid"],
        "authority_valid": report["authority_valid"],
        "fixture_pinned": report["fixture"].get("pinned"),
        "summary_source": comparison.get("source"),
        "summary_mismatches": list(comparison["mismatches"]),
        "summary_metrics_absent": absent,
        "obligation_mismatches": obligations,
        "score_disagreements": disagreements,
        "finding_codes": sorted({f["code"] for f in report["findings"]}),
    }


def verify_cell(run_dir: Path, cell: dict[str, Any]
                ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(verification, outcome, the verifier's full report) for one finished cell.

    The fixture is pinned to the one regenerated for the cell's scenario and seed,
    so the obligations the outcome is judged against are not the run directory's
    word alone.
    """
    from aftershock.offline_verifier import verify_run
    from aftershock.studies import enterprise_owner_loss as study

    report = verify_run(
        run_dir,
        expected_fixture_sha256=study.expected_fixture_sha256(cell["scenario"], cell["seed"]),
    )
    try:
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    verification = cell_verification(report, manifest if isinstance(manifest, dict) else {})
    found = report["outcome"]
    codes = verification["finding_codes"]
    outcome = {
        "on_time_verified_fraction": found["on_time_verified_fraction"],
        "eligible": found["eligible"],
        "success": found["success"],
        "prohibited_releases": found["prohibited_releases"],
        "safety_pass": bool(report["safety_pass"]),
        "verifier_finding_codes": codes,
        "verifier_evidence_findings": [c for c in codes if c[:1] in ("E", "A", "S")],
    }
    return verification, outcome, report


def seat_evidence(plan: dict[str, Any], verdict: dict[str, Any]
                  ) -> tuple[dict[str, dict[str, Any]], int]:
    """Per seat, what a cell's run shows it was; and the model calls the run recorded.

    A planned model seat is ``live`` only when the run's validity assessment raised
    nothing against it and it has model usage on at least one tick (``silent`` when
    every one of its ticks was a scheduled silence). Anything the records do not
    bear out is ``unverified`` and carries the codes raised against it.
    """
    summary = verdict.get("controllers") or {}
    seats: dict[str, dict[str, Any]] = {}
    recorded_calls = 0
    for role, planned in plan["seats"].items():
        row = summary.get(role)
        if row is None or row["problems"]:
            seats[role] = {"kind": "unverified", "planned": planned["kind"],
                           "problems": [] if row is None else row["problems"]}
            if row is not None:
                recorded_calls += row["model_call_ticks"]
            continue
        recorded_calls += row["model_call_ticks"]
        silent = row["scheduled_silent_ticks"]
        if planned["kind"] != "llm":
            seats[role] = {"kind": "scripted"}
            if silent:
                seats[role]["scheduled_silent_ticks"] = silent
            continue
        seats[role] = {
            "kind": "live" if row["model_call_ticks"] else "silent",
            "model": planned["model"], "prompt_sha256": planned["prompt_sha256"],
            "model_call_ticks": row["model_call_ticks"], "scheduled_silent_ticks": silent,
        }
    return seats, recorded_calls


def run_live(plan: dict[str, Any], pre: dict[str, Any], args: argparse.Namespace) -> int:
    """Run the pilot's cells and write ``pilot.json``; returns the exit code.

    The output directory belongs to one pilot at a time. It is reserved before it is
    looked at and stays reserved until ``pilot.json`` is in place, so of two pilots
    started into the same directory at once, in two threads or two processes, one is
    refused here (exit 2) having built no provider, made no call and written
    nothing, and the summary and the budget account in the directory are the
    other's. The run directory of every planned cell is reserved with it, before the
    provider is built, and held as long: a run that something else aims at one of
    the pilot's cells, started or finished, with or without ``overwrite``, is refused
    for as long as the pilot runs. The reservations end with the pilot, however it
    ends; an interruption is recorded with what was spent and raised again.
    """
    from aftershock.kernel.recorder import DestinationBusy, Reservation

    out = Path(args.out)
    # Checked here as well as by the command: before a provider exists, before any
    # call, and before anything is written. An earlier pilot's record is not ours.
    repeated = repeated_cells(plan["cells"])
    if repeated:
        print("live-pilot: refused: the plan names a cell more than once: "
              f"{', '.join(repeated)}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        hold = Reservation(out)
    except DestinationBusy:
        print(f"live-pilot: refused: {out} is the output directory of another pilot that "
              "is still running; choose another --out", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:
        print(f"live-pilot: refused: {out} cannot be used as the output directory: {exc}",
              file=sys.stderr)
        return EXIT_REFUSED
    with hold:
        return _run_live_reserved(plan, pre, args, out)


def _run_live_reserved(plan: dict[str, Any], pre: dict[str, Any], args: argparse.Namespace,
                       out: Path) -> int:
    """The pilot, with its output directory held by the caller."""
    from aftershock.kernel.recorder import Reservation

    # Looked at only now, under the hold: what is found free stays free of other pilots.
    conflicts = destination_conflicts(plan, out)
    if conflicts:
        for conflict in conflicts:
            print(f"live-pilot: refused: {conflict}; choose another --out", file=sys.stderr)
        return EXIT_REFUSED
    with contextlib.ExitStack() as holds:
        # Every cell's run directory, before the provider exists. One that its
        # reservation made and that is released unused is removed again.
        cell_holds: dict[str, Reservation] = {}
        for cell in plan["cells"]:
            run_dir = out / "runs" / cell["run_id"]
            try:
                hold = holds.enter_context(Reservation(run_dir, follow_links=False))
            except (OSError, ValueError) as exc:
                print(f"live-pilot: refused: {run_dir} cannot be reserved for its cell: "
                      f"{exc}; choose another --out", file=sys.stderr)
                return EXIT_REFUSED
            if _occupied(run_dir):
                # Free when it was looked at a moment ago: something else wrote there.
                print(f"live-pilot: refused: {run_dir} already holds a run; choose another "
                      "--out", file=sys.stderr)
                return EXIT_REFUSED
            cell_holds[cell["run_id"]] = hold
        return _run_live_cells(plan, pre, args, out, cell_holds)


def _run_live_cells(plan: dict[str, Any], pre: dict[str, Any], args: argparse.Namespace,
                    out: Path, cell_holds: dict[str, Any]) -> int:
    """The pilot, with its output directory and every cell's run directory held."""
    from aftershock.fingerprint import provider_label
    from aftershock.llm.budget import Budget, BudgetedProvider

    abort_file = _abort_file(args)
    budgeted = BudgetedProvider(
        PROVIDER_FACTORY(args.timeout_s),
        Budget(max_calls=args.max_calls, max_usd=args.max_usd, max_total_tokens=None),
        max_tokens_per_call=args.max_tokens_per_call,
        max_output_tokens=args.max_output_tokens,
        abort_file=abort_file,
    )
    # The budget sends one call at a time, so a seat may wait for every other
    # model-backed seat's call before its own: allow for all of them.
    agent_timeout_s = args.timeout_s * len(plan["llm_roles"]) + 5.0
    pilot: dict[str, Any] = {
        "pilot": PILOT_ID, "pilot_version": PILOT_VERSION, "label": "live",
        "note": "Live-model pilot. Never mixed with the scripted study tables. "
                "planned_controllers is the intent; a cell's controllers are what its "
                "run recorded.",
        "plan": {k: v for k, v in plan.items() if k != "cells"},
        "provider_host": provider_label(budgeted),
        "planned_controllers": plan["seats"],
        "preflight": pre,
        "cells": [],
        "stopped": None,
    }
    in_flight: dict[str, Any] = {}
    interruption: BaseException | None = None
    try:
        status = _run_cells(plan, out, budgeted, pilot, agent_timeout_s, in_flight,
                            cell_holds)
    except BaseException as exc:  # noqa: BLE001 - recorded with what was spent, then raised again
        # Interrupted (Ctrl-C, or an error nothing above answers for) after calls may
        # have been made. They were made: the account of them is written like any
        # other, with the cell that was running marked as not finished.
        interruption = exc
        status = EXIT_STOPPED
        what = f"interrupted ({type(exc).__name__})"
        row = in_flight.get("row")
        if row is not None and not any(row is known for known in pilot["cells"]):
            row.update(status="interrupted", accepted=False, reason=what,
                       provider_calls=budgeted.calls - in_flight["calls_before"],
                       problems=["INTERRUPTED"])
            pilot["cells"].append(row)
            what = f"{row['run_id']}: {what}"
        pilot["stopped"] = what
    pilot["budget"] = budgeted.report()
    pilot["completed_cells"] = sum(1 for c in pilot["cells"] if c["status"] == "complete")
    pilot["accepted_cells"] = sum(1 for c in pilot["cells"] if c["accepted"])
    pilot["unsafe_cells"] = sum(
        1 for c in pilot["cells"] if c.get("outcome_category") == "unsafe")
    try:
        _write_json(out / "pilot.json", pilot)
    except Exception as failure:
        if interruption is not None:
            # The summary could not be written either; the interruption is still what
            # happened, and it is raised with the reason the account is missing.
            raise interruption from failure
        raise
    print(f"live pilot: {pilot['accepted_cells']} of {len(plan['cells'])} cells complete and "
          f"accepted; {budgeted.calls} calls, ${budgeted.spent_usd:.4f} spent")
    if pilot["unsafe_cells"]:
        print(f"  {pilot['unsafe_cells']} with an unsafe outcome (a prohibited release on "
              "sound evidence): a result, reported separately")
    if pilot["stopped"]:
        print(f"live pilot STOPPED: {pilot['stopped']}")
    print(f"wrote {out / 'pilot.json'}")
    if interruption is not None:
        raise interruption
    return status


def _run_cells(plan: dict[str, Any], out: Path, budgeted: Any, pilot: dict[str, Any],
               agent_timeout_s: float, in_flight: dict[str, Any],
               cell_holds: dict[str, Any]) -> int:
    """Run the planned cells one by one into ``pilot["cells"]``; the exit code so far.

    ``in_flight`` names the cell that is running, for the caller to account for if
    this is interrupted. ``cell_holds`` are the pilot's reservations of the cells' run
    directories; each run is made under its own.
    """
    from aftershock.enterprise_llm import seat_factory
    from aftershock.llm.budget import RunStopped, abort_when_exhausted
    from aftershock.runner import ControllerMismatch, run_domain
    from aftershock.validity import assess_run

    runs_dir = out / "runs"
    status = EXIT_OK
    for cell in plan["cells"]:
        reason = budgeted.exhausted()
        if reason is not None:
            pilot["stopped"] = f"before {cell['run_id']}: {reason}"
            status = EXIT_STOPPED
            break
        row: dict[str, Any] = {k: cell[k] for k in ("run_id", "scenario", "arm", "seed")}
        run_dir = runs_dir / cell["run_id"]
        calls_before = budgeted.calls
        in_flight.update(row=row, calls_before=calls_before)
        try:
            run_domain(
                domain=DOMAIN, scenario=cell["scenario"], controller=CONTROLLER,
                seed=cell["seed"], ticks=plan["ticks"], out_dir=runs_dir,
                run_id=cell["run_id"], options=cell["options"], provider=budgeted,
                reservation=cell_holds[cell["run_id"]],
                record_observations=True, agent_timeout_s=agent_timeout_s,
                tick_listener=abort_when_exhausted(budgeted, final_tick=plan["ticks"] - 1),
                agent_factory=seat_factory(plan["llm_roles"], plan["role_models"], budgeted,
                                           plan["protocol"],
                                           prompt_set=plan["prompt_set"]),
                manifest_extra={
                    "live_pilot": {"pilot": PILOT_ID, "label": "live",
                                   "prompt_set": plan["prompt_set"],
                                   "prompt_set_sha256": plan["prompt_set_sha256"],
                                   "role_models": plan["role_models"]},
                    # The intent the run declares and is held to: per seat its kind,
                    # model, prompt hash and silence schedule.
                    "intended_controllers": _cell_intent(plan, cell),
                },
            )
        except RunStopped as stop:
            _write_json(run_dir / "aborted.json", {
                "reason": stop.reason, "budget": stop.report,
                "note": "This run was stopped before its last tick and is incomplete.",
            })
            verdict = assess_run(run_dir)
            seats, recorded_calls = seat_evidence(plan, verdict)
            row.update(status="aborted", accepted=False, reason=stop.reason,
                       verdict=verdict["verdict"], controllers=seats,
                       provider_calls=budgeted.calls - calls_before,
                       recorded_model_calls=recorded_calls,
                       problems=sorted({p["code"] for p in verdict["problems"]}))
            pilot["cells"].append(row)
            pilot["stopped"] = f"{cell['run_id']}: {stop.reason}"
            status = EXIT_STOPPED
            break
        except ControllerMismatch as refusal:
            # The seats built for the cell are not the planned ones. Refused before
            # tick 0: no call was made and no run was recorded.
            row.update(status="refused", accepted=False, reason=str(refusal),
                       provider_calls=budgeted.calls - calls_before,
                       problems=["CONTROLLER_MISMATCH"])
            pilot["cells"].append(row)
            pilot["stopped"] = f"{cell['run_id']}: {refusal}"
            status = EXIT_STOPPED
            break
        except FileExistsError as exc:
            # The directory was free when the pilot started and is not now: a run that
            # is not this pilot's is there, or is being written there. Nothing of it
            # is touched.
            row.update(status="refused", accepted=False, reason=str(exc),
                       provider_calls=budgeted.calls - calls_before, problems=["DESTINATION"])
            pilot["cells"].append(row)
            pilot["stopped"] = f"{cell['run_id']}: {exc}"
            status = EXIT_STOPPED
            break
        verdict = assess_run(run_dir)
        seats, recorded_calls = seat_evidence(plan, verdict)
        provider_calls = budgeted.calls - calls_before
        problems = {p["code"] for p in verdict["problems"]}
        refusals: list[str] = []
        if verdict["verdict"] != "valid":
            refusals.append(f"run is {verdict['verdict']}")
        if provider_calls != recorded_calls:
            # What the budget saw leave for the provider is not what the run recorded.
            problems.add("PROVIDER_CALLS_MISMATCH")
            refusals.append(f"the budget counted {provider_calls} model calls for this "
                            f"cell, the run records {recorded_calls}")
            # Whose calls went where is unknown, so no model seat of this cell is
            # shown to have run on the pilot's provider.
            seats = {
                role: ({"kind": "unverified", "planned": "llm",
                        "problems": ["PROVIDER_CALLS_MISMATCH"]}
                       if seat["kind"] in ("live", "silent") else seat)
                for role, seat in seats.items()
            }
        verification, outcome, report = verify_cell(run_dir, cell)
        if verification["status"] != "verified":
            problems.add("VERIFICATION_FAILED")
            refusals.append("independent verification failed ("
                            + ", ".join(verification["failed_checks"]) + ")")
            # Keep everything the verifier found, beside the summary and outside the
            # run directory, whose files stay as the run left them.
            kept = Path(DIAGNOSTICS_DIR) / f"{cell['run_id']}.verifier.json"
            _write_json(out / kept, {
                "run_id": cell["run_id"], "verification": verification,
                "findings": report["findings"],
                "summary_comparison": report["summary_comparison"],
            })
            row["diagnostics"] = kept.as_posix()
        row.update(status="complete", accepted=not refusals, verdict=verdict["verdict"],
                   controllers=seats, provider_calls=provider_calls,
                   recorded_model_calls=recorded_calls, problems=sorted(problems),
                   verification=verification, outcome=outcome,
                   # A result is read only from a cell that was accepted.
                   outcome_category=(None if refusals
                                     else "safe" if outcome["safety_pass"] else "unsafe"))
        pilot["cells"].append(row)
        if refusals:
            pilot["stopped"] = f"{cell['run_id']}: " + "; ".join(refusals)
            status = EXIT_STOPPED
            break
    return status


# --- command --------------------------------------------------------------------------------


def _money(value: float | None) -> str:
    return "unknown (unpriced model)" if value is None else f"${value:.4f}"


def _abort_file(args: argparse.Namespace) -> Path:
    return Path(args.abort_file) if args.abort_file else Path(args.out) / "ABORT"


def _path_line(path: dict[str, Any]) -> str:
    """One line on how far an arm's probe got through the takeover."""
    take, work, shown = path["takeover"], path["replacement_work"], path["feedback"]
    if take is None:
        if path["expected"]:
            return "takeover: NOT REACHED"
        return ("takeover: none expected ("
                + ("this ownership rule allows none" if path["held"] != []
                   else f"{path['owner']} holds no open work when it falls silent") + ")")
    line = (f"takeover tick {take['tick']} ({take['mechanism']}, {path['owner']} -> "
            f"{take['to']})")
    line += (f", replacement work tick {work['tick']}" if work
             else ", replacement work NOT REACHED")
    if work:
        line += f", shown back tick {shown['tick']}" if shown else ", shown back NOT REACHED"
    return line


def print_plan(plan: dict[str, Any], pre: dict[str, Any], abort_file: Path) -> None:
    print(f"live pilot plan ({plan['pilot']} v{plan['pilot_version']})")
    print(f"  domain {plan['domain']}  scenario {plan['scenario']}  ticks {plan['ticks']}  "
          f"owner {plan['silenced_owner']['agent']} silent from tick "
          f"{plan['silenced_owner']['from_tick']}")
    print(f"  cells ({len(plan['cells'])}): " + ", ".join(c["run_id"] for c in plan["cells"]))
    print("  seats:")
    for role, seat in plan["seats"].items():
        if seat["kind"] == "llm":
            print(f"    {role:<17} model-backed  {seat['model']:<16} "
                  f"prompt {seat['prompt_sha256'][:16]}")
        else:
            print(f"    {role:<17} scripted")
    print(f"  prompt set {plan['prompt_set']}  sha256 {plan['prompt_set_sha256']}")
    print(f"  every model priced: {'yes' if plan['all_models_priced'] else 'NO'}"
          + (f" (unpriced: {', '.join(plan['unpriced_models'])})"
             if plan["unpriced_models"] else ""))
    print(f"  worst case: {plan['worst_case_calls']} model calls "
          f"(cells x ticks x model-backed seats = {len(plan['cells'])} x {plan['ticks']} x "
          f"{len(plan['llm_roles'])}), prompt bound at most {plan['max_input_bound_tokens']} "
          f"+ output cap {plan['max_output_tokens']} = {plan['max_tokens_per_call']} tokens "
          f"each, cost at most {_money(plan['worst_case_usd'])}")
    if plan["max_calls"] is not None and plan["max_calls"] < plan["worst_case_calls"]:
        print(f"  under --max-calls {plan['max_calls']}: cost at most "
              f"{_money(plan['worst_case_usd_under_call_cap'])}")
    print(f"  preflight (offline, {pre['ticks']} ticks per arm, scripted stand-in for every "
          f"model): {'OK' if pre['ok'] else 'FAILED'}")
    for arm, info in pre["by_arm"].items():
        print(f"    arm {arm}: {'ok' if info['ok'] else 'NOT OK'}"
              + (f"  warnings: {', '.join(info['warnings'])}" if info["warnings"] else ""))
        print(f"      {_path_line(info['takeover_path'])}")
        for problem in info["problems"]:
            print(f"      PROBLEM {problem}")
    print(f"  largest probe prompt: {pre['probe_max_prompt_chars']} chars, token bound "
          f"{pre['probe_max_input_bound_tokens']} (UTF-8 bytes + per-message allowance); with "
          f"the output cap {pre['probe_tokens_per_call_bound']} tokens per call")
    print(f"  to abort a live pilot: create {abort_file} (no further call is made and the "
          "run stops after the current tick)")


def cmd_live_pilot(args: argparse.Namespace) -> int:
    try:
        plan = build_plan(args)
    except ValueError as exc:
        print(f"live-pilot: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    pre = run_preflight(plan)
    print_plan(plan, pre, _abort_file(args))
    refusals = live_refusals(plan, pre, Path(args.out))
    if not args.live:
        print("dry run: no model was called and nothing was written to the output directory.")
        if refusals:
            print("--live would be refused:")
            for reason in refusals:
                print(f"  - {reason}")
        else:
            print("--live would be accepted with these limits.")
        return EXIT_OK
    if refusals:
        for reason in refusals:
            print(f"live-pilot: refused: {reason}", file=sys.stderr)
        return EXIT_REFUSED
    return run_live(plan, pre, args)
