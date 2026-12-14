"""Run one simulation of any registered domain and write its run directory.

This is the only place that turns a :class:`aftershock.domains.Domain` into a
recorded run. It knows nothing about a particular domain: no arm names, no
mission kinds, no order queues. The manifest it writes (``run.json``) is
self-describing — which domain and version, which scenario and controller set,
which protocol, which metrics the scores mean and which way is better — so a
viewer or verifier can open a run without assuming a domain.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aftershock.domains import DEFAULT_DOMAIN, Domain, DomainSetup, get_domain
from aftershock.fingerprint import effective_config, fingerprint
from aftershock.kernel.agents import Agent
from aftershock.kernel.engine import Engine, RunSummary
from aftershock.kernel.protocol import TickRecord
from aftershock.kernel.recorder import (
    DestinationBusy,
    Recorder,
    Reservation,
    canonical_json,
    verify_run_files,
)
from aftershock.kernel.routing import policy_for
from aftershock.kernel.versions import RUN_FORMAT_VERSION
from aftershock.validity import controller_config_problems, recorded_controllers

MANIFEST_VERSION = 2

# Keys the runner owns in run.json. A domain's manifest block may not overwrite them.
RESERVED_MANIFEST_KEYS = frozenset({
    "manifest_version", "run_id", "seed", "ticks", "domain", "scenario_id", "controller",
    "options", "protocol_version", "run_format_version", "metrics", "presentation",
    "roster", "final_scores", "cost", "ticks_completed", "end_reason",
    "tick_accounting_version", "files", "replicate", "config_fingerprint", "effective_config",
})


def _run_files(run_dir: Path) -> list[Path]:
    """The files directly in a run directory: what a run's manifest hashes."""
    if not run_dir.is_dir():
        return []
    return [path for path in sorted(run_dir.iterdir())
            if path.is_file() or path.is_symlink()]


def _check_run_id(run_id: str) -> None:
    """A run id names one directory inside the output directory, and nothing else.

    The run directory is the output directory joined with the id, and an overwrite
    removes the files in it: an id that is a path (``..``, ``a/b``, an absolute path)
    would point that at a directory the run does not own.
    """
    if (run_id in {".", ".."} or "/" in run_id or "\\" in run_id or "\0" in run_id
            or Path(run_id).is_absolute()):
        raise ValueError(
            f"run id {run_id!r} is not the name of one directory: it may not be "
            "'.' or '..' or contain a path separator"
        )


class ControllerMismatch(ValueError):
    """The seats a run was built with are not the controllers its manifest declares."""


@dataclass
class DomainRun:
    summary: RunSummary
    manifest: dict[str, Any]
    run_dir: Path
    problems: list[str] = field(default_factory=list)  # run-file consistency problems


def file_sha256(path: Path) -> str:
    """SHA-256 of a file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def default_run_id(domain: str, scenario: str, controller: str, seed: int) -> str:
    return f"{domain}-{scenario}-{controller}-seed{seed}"


def _merge(manifest: dict[str, Any], extra: dict[str, Any] | None, source: str) -> None:
    """Merge a domain-supplied block into the manifest (one level deep for dicts)."""
    if not extra:
        return
    clash = RESERVED_MANIFEST_KEYS & set(extra)
    if clash:
        raise ValueError(f"{source} may not set reserved manifest keys: {sorted(clash)}")
    for key in sorted(extra):
        value = extra[key]
        if isinstance(value, dict) and isinstance(manifest.get(key), dict):
            manifest[key] = {**manifest[key], **value}
        else:
            manifest[key] = value


def run_domain(
    *,
    seed: int,
    ticks: int,
    out_dir: Path,
    domain: str = DEFAULT_DOMAIN,
    scenario: str | None = None,
    controller: str | None = None,
    options: dict[str, Any] | None = None,
    run_id: str | None = None,
    protocol: str = "current",
    provider: Any | None = None,
    record_observations: bool = False,
    agent_timeout_s: float | None = None,
    overwrite: bool = False,
    replicate: int = 0,
    tick_listener: Callable[[TickRecord, dict[str, Any]], None] | None = None,
    agent_factory: Callable[[DomainSetup], dict[str, Agent]] | None = None,
    manifest_extra: dict[str, Any] | None = None,
    reservation: Reservation | None = None,
) -> DomainRun:
    """Build and run one (domain, scenario, controller, seed) cell.

    The run directory belongs to one run at a time. It is reserved
    (:class:`~aftershock.kernel.recorder.Reservation`) before it is looked at and
    stays reserved until the run's last file is final, so of two runs that choose
    the same directory at the same time, in two threads or two processes, one is
    refused with :class:`~aftershock.kernel.recorder.DestinationBusy` (a
    ``FileExistsError``) and the other's files are not cleared, truncated or mixed
    with its own. ``overwrite`` does not change that: it replaces a run that is
    there, never one that is still being written. The reservation ends with the
    run, however it ends, and with the process if that is killed; what a retry then
    finds is an ordinary directory, finished or not. A caller that owns the directory
    for longer than this one run (a pilot holds every cell it plans until its summary
    is written) passes its own ``reservation``: it must be a live hold on the run
    directory, the run is made under it, and it is not released here.

    Refuses to write into a directory that already holds a run, or any other file,
    unless ``overwrite`` is set, so recorded evidence is never replaced by accident
    and a file this run did not write is never taken for its own. With ``overwrite``
    the run replaces what is there: once the request has passed every check, each
    file in the run directory is removed before anything is prepared or recorded,
    so no file of the replaced run (its observations, an ``aborted.json``, an
    analysis written beside it) is hashed into the new manifest or read as the new
    run's. Subdirectories are left alone. ``run_id`` must be the name of one
    directory (no path separator, not ``.`` or ``..``) and the run directory may
    not be a link, so the directory a run writes to, and an overwrite clears, is
    always inside ``out_dir``. The checks that come before the clearing are those
    on the request: domain, scenario, controller, options, run id, the declared
    controllers, and that the manifest can be written; and, because the domain's
    build and ``agent_factory`` run in between, that the path still names the
    directory that was reserved. A request refused by one of them has written
    nothing, and a directory that was created only to reserve it is removed again.
    A failure after that, in the domain's prepare hook or in the run itself, leaves
    the directory incomplete: the replaced run is gone and the new one is not
    finished (its ``run.json`` has no ``ticks_completed``).
    ``options`` must be JSON-serialisable; it is recorded verbatim in the manifest,
    so it must never carry a secret. The resolved configuration (code hash, domain,
    scenario, controllers with model and prompt hashes, options, protocol, budget,
    seed, ``replicate``) and its fingerprint are written into run.json at creation.

    ``agent_factory`` replaces the domain's controllers after the domain has built
    its world (used to play recorded decisions back through the same world, rules
    and evidence hooks); the manifest and fingerprint then describe the replacement
    controllers. ``manifest_extra`` adds caller-owned, non-reserved manifest blocks.

    A manifest that declares ``intended_controllers`` (seat -> ``{"kind", "model"}``
    and optionally ``"prompt_sha256"``) is a claim about the seats, so it is held to
    the seats that were actually built, after ``agent_factory``: if a declared seat
    is missing, of another kind, on another model or on another prompt, the run is
    refused with :class:`ControllerMismatch` before tick 0 and nothing is written.
    What the seats then *do* is checked from the recorded run by
    :func:`aftershock.validity.assess_run`.
    """
    dom = get_domain(domain)
    scenario = scenario if scenario is not None else dom.scenarios()[0]
    controller = controller if controller is not None else dom.controllers()[0]
    options = dict(options or {})
    try:
        options = json.loads(json.dumps(options, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"run options must be JSON-serialisable: {exc}") from exc
    dom.validate(scenario=scenario, controller=controller, options=options)
    policy = policy_for(protocol)

    run_id = run_id or default_run_id(dom.id, scenario, controller, seed)
    _check_run_id(run_id)
    run_dir = out_dir / run_id
    if run_dir.is_symlink():
        # The name is inside the output directory; what it names is not.
        raise ValueError(
            f"{run_dir} is a link, not a directory of the output directory: a run is "
            "not written, and nothing is cleared, through a link"
        )
    request: dict[str, Any] = dict(
        dom=dom, scenario=scenario, controller=controller, options=options, policy=policy,
        seed=seed, ticks=ticks, out_dir=out_dir, run_id=run_id, provider=provider,
        record_observations=record_observations, agent_timeout_s=agent_timeout_s,
        overwrite=overwrite, replicate=replicate, tick_listener=tick_listener,
        agent_factory=agent_factory, manifest_extra=manifest_extra,
    )
    if reservation is not None:
        if not reservation.holds(run_dir):
            raise ValueError(
                f"the reservation given is not a live hold on {run_dir}: a run is made "
                "only in a directory that is held for it"
            )
        return _run_reserved(reservation, **request)
    # Reserved before anything in it is looked at: two runs that choose this directory
    # at once are ordered here, and only one of them goes on.
    try:
        hold = Reservation(run_dir, follow_links=False)
    except DestinationBusy as busy:
        raise DestinationBusy(
            f"{run_dir} is being written by another run, or held for one; choose another "
            "run id" + (": an overwrite replaces a run that is there, not one that is "
                        "still being written" if overwrite else "")
        ) from busy
    with hold:
        return _run_reserved(hold, **request)


def _run_reserved(
    hold: Reservation,
    *,
    dom: Domain,
    scenario: str,
    controller: str,
    options: dict[str, Any],
    policy: Any,
    seed: int,
    ticks: int,
    out_dir: Path,
    run_id: str,
    provider: Any | None,
    record_observations: bool,
    agent_timeout_s: float | None,
    overwrite: bool,
    replicate: int,
    tick_listener: Callable[[TickRecord, dict[str, Any]], None] | None,
    agent_factory: Callable[[DomainSetup], dict[str, Agent]] | None,
    manifest_extra: dict[str, Any] | None,
) -> DomainRun:
    """The run itself, from the first look at its directory to its last file, all of
    it under ``hold``."""
    run_dir = out_dir / run_id
    if not overwrite:
        if (run_dir / "run.json").exists():
            raise FileExistsError(
                f"{run_dir} already holds a run; choose another run id or pass overwrite"
            )
        leftover = _run_files(run_dir)
        if leftover:
            # No manifest, so not a run; but whatever is there would be hashed into
            # this run's manifest as if this run had written it.
            raise FileExistsError(
                f"{run_dir} already holds files that are not this run's "
                f"({', '.join(path.name for path in leftover)}); "
                "choose another run id or pass overwrite"
            )

    setup = dom.build(
        scenario=scenario, controller=controller, seed=seed, provider=provider,
        options=options, protocol=policy.version,
    )
    if agent_factory is not None:
        replaced = agent_factory(setup)
        if set(replaced) != set(setup.agents):
            raise ValueError("agent_factory must return exactly the domain's agent ids")
        setup = dataclasses.replace(setup, agents=dict(replaced))
    timeout_s = agent_timeout_s if agent_timeout_s is not None else setup.default_timeout_s
    config = effective_config(
        domain=dom.id,
        domain_version=dom.version,
        scenario={"id": scenario},
        arm=controller,
        agents=setup.agents,
        protocol=policy.version,
        ticks=ticks,
        seed=seed,
        replicate=replicate,
        agent_timeout_s=timeout_s,
        provider=provider,
        options=options,
    )
    manifest: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "run_id": run_id,
        "seed": seed,
        "ticks": ticks,
        "domain": {"id": dom.id, "version": dom.version},
        "scenario_id": scenario,
        "controller": controller,
        "options": options,
        "protocol_version": policy.version,
        "run_format_version": RUN_FORMAT_VERSION,
        "metrics": [m.to_dict() for m in dom.metrics()],
        "presentation": dom.presentation(),
        "roster": {aid: setup.society.role_of(aid) for aid in sorted(setup.agents)},
        "replicate": replicate,
        "config_fingerprint": fingerprint(config),
        "effective_config": config,
    }
    _merge(manifest, setup.manifest, "the domain manifest")
    _merge(manifest, manifest_extra, "manifest_extra")
    intended = manifest.get("intended_controllers")
    if intended is not None:
        if not isinstance(intended, dict):
            raise ValueError("intended_controllers must map each seat to its intent")
        differing = controller_config_problems(intended, recorded_controllers(manifest))
        if differing:
            raise ControllerMismatch(
                "the seats built for this run are not the declared controllers: "
                + "; ".join(f"{seat}: {detail}" for seat, detail in differing)
            )

    try:
        canonical_json(manifest)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"the run's manifest cannot be written as JSON: {exc}") from exc

    # Reached only with ``overwrite`` when the directory holds files, and only after
    # every check above: a refused request has removed nothing. The domain's build and
    # the caller's agent_factory have run since the directory was reserved, so that
    # the path is not a link, and still names the directory that is held, is checked
    # again here: the reservation is on that directory, not on whatever was put in
    # its place.
    if run_dir.is_symlink():
        raise ValueError(
            f"{run_dir} is a link, not a directory of the output directory: nothing is "
            "cleared through a link"
        )
    if not hold.still_names():
        raise ValueError(
            f"{run_dir} is no longer the directory this run reserved: it was moved or "
            "replaced while the run was being built, and what is there now is not this "
            "run's to clear or to write to"
        )
    for path in _run_files(run_dir):
        path.unlink()

    # Evidence that must predate every action is frozen before tick 0 and its
    # digest goes into the manifest the recorder writes first.
    if setup.prepare is not None:
        _merge(manifest, setup.prepare(run_dir), "the domain prepare hook")

    recorder = Recorder(out_dir, run_id, manifest, record_observations=record_observations,
                        reservation=hold)
    try:
        engine = Engine(
            world=setup.world,
            society=setup.society,
            agents=setup.agents,
            registry=setup.registry,
            roles=setup.roles,
            resolver=setup.resolver,
            recorder=recorder,
            seed=seed,
            max_ticks=ticks,
            agent_timeout_s=timeout_s,
            tick_listener=tick_listener,
            protocol=policy,
        )
        summary = asyncio.run(engine.run())
    finally:
        # The engine closes the recorder when a run ends; one that is interrupted
        # closes its files here.
        recorder.close()

    manifest_path = run_dir / "run.json"
    final: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    if setup.finalize is not None:
        _merge(final, setup.finalize(run_dir), "the domain finalize hook")
    final["files"] = {
        path.name: file_sha256(path)
        for path in sorted(run_dir.iterdir())
        if path.is_file() and path.name != "run.json"
    }
    manifest_path.write_text(canonical_json(final), encoding="utf-8")
    return DomainRun(
        summary=summary, manifest=final, run_dir=run_dir, problems=verify_run_files(run_dir)
    )
