"""Effective-configuration fingerprint and verified resume for experiment cells.

An experiment cell is one recorded run that a study may reuse instead of re-running.
Reuse is only honest when the cached run was produced by exactly the configuration
being requested, so every cell records the fully resolved configuration it ran
under (:func:`effective_config`) and its hash (:func:`fingerprint`) in ``run.json``.

:func:`cell_state` classifies what an existing cell directory holds, and
:func:`prepare_cell` applies the resume policy: only a ``complete`` cell is reused;
our own interrupted or damaged cell is re-run; a cell produced by a different
configuration, or one recorded before fingerprints existed, is never overwritten
unless the caller explicitly asks.

The configuration is built from an explicit allowlist of fields. It never carries
environment variables, API keys, tokens, endpoint URLs or local paths — a provider
appears only as a host label (``dashscope-intl``, ``openrouter``, ``mock``...).

Domain-generic: nothing here imports a particular domain.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

from aftershock.kernel.recorder import Reservation, canonical_json, verify_run_files

FINGERPRINT_SCHEMA = 1

# Recorded in ``effective_config["code"]`` for the reader's benefit but excluded from
# the fingerprint: a run writing into a git checkout makes it dirty, and the same
# source can sit at many commits. The source hash is what identifies the code.
INFORMATIONAL_CODE_KEYS = ("git_sha", "dirty")

ON_CONFLICT_CHOICES = ("error", "rerun")

_PACKAGE_ROOT = Path(__file__).resolve().parent
_CODE_SUFFIXES = (".py", ".yaml")
_FP_RE = re.compile(r'"config_fingerprint"\s*:\s*"([0-9a-f]{64})"')
_SECRET_KEY_RE = re.compile(r"(api[_-]?key|secret|token|password|authorization)", re.I)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@functools.lru_cache(maxsize=1)
def _package_code_sha256() -> str:
    h = hashlib.sha256()
    files = sorted(
        (
            p for p in _PACKAGE_ROOT.rglob("*")
            if p.is_file() and p.suffix in _CODE_SUFFIXES and "__pycache__" not in p.parts
        ),
        key=lambda p: p.relative_to(_PACKAGE_ROOT).as_posix(),
    )
    for path in files:
        h.update(path.relative_to(_PACKAGE_ROOT).as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def code_sha256() -> str:
    """SHA-256 over the installed package's ``*.py`` and ``*.yaml`` files.

    Files are taken from the package location (not the working directory) in
    sorted relative-path order, so the hash needs no git and does not depend on
    where the command runs. Computed once per process.
    """
    return _package_code_sha256()


@functools.lru_cache(maxsize=1)
def _git_info() -> dict[str, Any]:
    """``git_sha``/``dirty`` for the package checkout; empty outside git (informational)."""
    def _git(*args: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", *args], capture_output=True, text=True, timeout=5, cwd=_PACKAGE_ROOT,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    sha = _git("rev-parse", "HEAD")
    if not sha:
        return {}
    status = _git("status", "--porcelain")
    return {"git_sha": sha, "dirty": bool(status)}


def code_block() -> dict[str, Any]:
    """The ``code`` field: the source hash, plus git sha/dirty when available."""
    return {"sha256": code_sha256(), **_git_info()}


def provider_label(provider: Any | None) -> str | None:
    """A host label for a provider — never its URL or key. None when no provider."""
    if provider is None:
        return None
    base_url = getattr(provider, "base_url", None)
    if isinstance(base_url, str):
        try:
            from aftershock.llm.provider import endpoint_label

            return endpoint_label(base_url)
        except Exception:  # noqa: BLE001 - an unrecognised host is labelled, not leaked
            return "custom"
    name = type(provider).__name__.lower()
    return name.removesuffix("provider") or "custom"


def _primitive(value: Any) -> Any:
    """A JSON-safe rendering of a wrapper's parameter (dataclasses expanded)."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return repr(value)


def describe_agent(agent: Any) -> dict[str, Any]:
    """Resolved controller of one agent: class, kind, and for LLM agents the model,
    prompt hash, tool-schema hash, provider host label and protocol.

    Wrappers that delegate through ``_base`` (counterfactual gates, scheduled
    silences) are unwrapped and listed with their scheduling parameters, so a gated
    controller never fingerprints the same as the bare one.
    """
    wrappers: list[dict[str, Any]] = []
    inner = agent
    while True:
        base = getattr(inner, "_base", None)
        if base is None or base is inner:
            break
        wrapper: dict[str, Any] = {"class": type(inner).__name__}
        for attr in ("_at_tick", "_silence"):
            if hasattr(inner, attr):
                wrapper[attr.lstrip("_")] = _primitive(getattr(inner, attr))
        wrappers.append(wrapper)
        inner = base

    desc: dict[str, Any] = {
        "class": f"{type(inner).__module__}.{type(inner).__qualname__}",
        "role": getattr(inner, "role", None),
    }
    system = getattr(inner, "_system", None)
    provider = getattr(inner, "_provider", None)
    record = getattr(inner, "controller_record", None)
    if callable(record):
        # The agent states its own resolved controller (identifiers and hashes only).
        desc.update(record())
        desc["provider"] = provider_label(provider)
    elif isinstance(system, str) or provider is not None:
        role_spec = getattr(inner, "_role", None)
        tools = getattr(inner, "_tool_defs", None)
        desc.update({
            "kind": "llm",
            "model": getattr(role_spec, "model", None),
            "prompt_sha256": _sha256_text(system) if isinstance(system, str) else None,
            "tools_sha256": (
                _sha256_text(json.dumps(tools, sort_keys=True, separators=(",", ":")))
                if tools else None
            ),
            "provider": provider_label(provider),
            "temperature": getattr(role_spec, "temperature", None),
            "engine_seeded": getattr(inner, "_engine_seed", None) is not None,
            "protocol": getattr(inner, "_protocol", None),
        })
    else:
        desc["kind"] = "scripted"
    if wrappers:
        desc["kind"] = "gated"
        desc["controller_kind"] = "llm" if "model" in desc else "scripted"
        desc["wrappers"] = wrappers
    return desc


def _canonical(value: Any, what: str) -> Any:
    try:
        return json.loads(json.dumps(value, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be JSON-serialisable: {exc}") from exc


def _assert_public(value: Any, path: str = "config") -> None:
    """Refuse anything that looks like a secret, an endpoint URL or a local path."""
    if isinstance(value, dict):
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)):
                raise ValueError(f"{path}.{key}: secret-like field may not enter a fingerprint")
            _assert_public(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _assert_public(item, f"{path}[{i}]")
    elif isinstance(value, str) and ("://" in value or value.startswith(("/", "~"))):
        raise ValueError(f"{path}: URLs and local paths may not enter a fingerprint")


def effective_config(
    *,
    domain: str,
    domain_version: Any,
    scenario: Mapping[str, Any],
    arm: str,
    agents: Mapping[str, Any],
    protocol: str,
    ticks: int,
    seed: int,
    replicate: int = 0,
    agent_timeout_s: float | None = None,
    provider: Any | None = None,
    options: Mapping[str, Any] | None = None,
    resources: Mapping[str, Any] | None = None,
    playbook: Mapping[str, Any] | None = None,
    flags: Mapping[str, Any] | None = None,
    scoring: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The fully resolved, canonical configuration of one experiment cell.

    The domain-generic core (code, domain, scenario, controller set, per-agent
    controllers and prompt hashes, options, protocol, budget, seed, replicate) can
    be built for any domain from its built agents. ``resources``, ``playbook``,
    ``flags`` and ``scoring`` carry domain/study-specific settings (for Town: pool
    sizes, the doctrine file hash, the bench knobs, scorer versions).
    """
    controllers = {aid: describe_agent(agents[aid]) for aid in sorted(agents)}
    config: dict[str, Any] = {
        "schema": FINGERPRINT_SCHEMA,
        "code": code_block(),
        "domain": {"id": domain, "version": domain_version},
        "scenario": dict(scenario),
        "arm": arm,
        "controllers": controllers,
        "prompts": {aid: c.get("prompt_sha256") for aid, c in controllers.items()},
        "provider": {
            "host": provider_label(provider),
            "timeout_s": getattr(provider, "_timeout_s", None) if provider else None,
        },
        "options": dict(options or {}),
        "resources": dict(resources or {}),
        "playbook": dict(playbook or {}),
        "flags": dict(flags or {}),
        "protocol": protocol,
        "scoring": dict(scoring or {}),
        "budget": {"ticks": ticks, "agent_timeout_s": agent_timeout_s},
        "seed": seed,
        "replicate": replicate,
    }
    config = _canonical(config, "effective config")
    _assert_public(config)
    return config


def _hashed_view(config: Mapping[str, Any]) -> dict[str, Any]:
    view = dict(config)
    code = view.get("code")
    if isinstance(code, dict):
        view["code"] = {k: v for k, v in code.items() if k not in INFORMATIONAL_CODE_KEYS}
    return view


def fingerprint(config: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical JSON of ``config`` (informational code keys excluded)."""
    return hashlib.sha256(canonical_json(_hashed_view(config)).encode("utf-8")).hexdigest()


def diff_keys(expected: Mapping[str, Any], recorded: Mapping[str, Any] | None) -> list[str]:
    """Top-level keys whose (hashed) values differ; every key when nothing was recorded."""
    a = _hashed_view(expected)
    if recorded is None:
        return sorted(a)
    b = _hashed_view(recorded)
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


# ---------------------------------------------------------------------------
# Verified resume
# ---------------------------------------------------------------------------


class CellState(StrEnum):
    ABSENT = "absent"  # nothing there
    COMPLETE = "complete"  # finalized, our fingerprint, files verified -> reuse
    PARTIAL = "partial"  # our fingerprint, but unfinished or inconsistent -> re-run
    CORRUPT = "corrupt"  # unparseable files, our fingerprint recoverable -> re-run
    MISMATCH = "mismatch"  # a different configuration produced it -> protect
    LEGACY = "legacy"  # no fingerprint anywhere (pre-fingerprint or unknown) -> protect


class CellConflictError(RuntimeError):
    """An existing cell may not be reused and must not be overwritten implicitly."""

    def __init__(self, cell_dir: Path, state: CellState, differing_keys: list[str]) -> None:
        self.cell_dir = cell_dir
        self.state = state
        self.differing_keys = differing_keys
        if state is CellState.LEGACY:
            why = "holds a run with no configuration fingerprint (recorded before " \
                  "fingerprints, or its provenance cannot be established)"
        else:
            why = "was produced by a different configuration " \
                  f"(differing: {', '.join(differing_keys) or 'unknown'})"
        super().__init__(
            f"{cell_dir} {why}; refusing to reuse or overwrite it. Use a different "
            "output directory, or pass --overwrite-mismatched (on_conflict='rerun') "
            "to replace it."
        )


def _read_json(path: Path) -> tuple[Any, str | None]:
    """(parsed, raw_text); parsed is None when unreadable or invalid."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, None
    try:
        return json.loads(raw), raw
    except json.JSONDecodeError:
        return None, raw


def _last_tick_digest(cell_dir: Path) -> str | None:
    try:
        lines = (cell_dir / "ticks.ndjson").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.strip():
            try:
                return json.loads(line).get("world_digest")
            except (json.JSONDecodeError, AttributeError):
                return None
    return None


def cell_state(
    cell_dir: Path, expected_fingerprint: str, *, summary_name: str = "summary.json"
) -> CellState:
    """Classify what ``cell_dir`` holds relative to ``expected_fingerprint``."""
    if not cell_dir.is_dir() or not any(cell_dir.iterdir()):
        return CellState.ABSENT

    manifest, manifest_raw = _read_json(cell_dir / "run.json")
    summary, summary_raw = _read_json(cell_dir / summary_name)

    recorded: str | None = None
    damaged = False
    if isinstance(manifest, dict):
        recorded = manifest.get("config_fingerprint")
    else:
        damaged = True
        match = _FP_RE.search(manifest_raw or "")
        recorded = match.group(1) if match else None
    if recorded is None:
        if isinstance(summary, dict):
            recorded = summary.get("config_fingerprint")
        else:
            match = _FP_RE.search(summary_raw or "")
            recorded = match.group(1) if match else None
    if not isinstance(recorded, str):
        return CellState.LEGACY
    if recorded != expected_fingerprint:
        return CellState.MISMATCH
    if damaged or (summary_raw is not None and not isinstance(summary, dict)):
        return CellState.CORRUPT

    if verify_run_files(cell_dir):
        return CellState.PARTIAL
    if not isinstance(summary, dict):
        return CellState.PARTIAL
    if summary.get("config_fingerprint") != expected_fingerprint:
        return CellState.PARTIAL
    if summary.get("world_digest") != _last_tick_digest(cell_dir):
        return CellState.PARTIAL
    return CellState.COMPLETE


def clear_cell(cell_dir: Path, reservation: Reservation) -> None:
    """Empty a cell directory under the caller's hold on it, keeping the directory.

    The hold is on the directory itself: removing it and making another by the same
    name would leave the new one unheld. ``run.json`` goes last, so a clearing that is
    cut short leaves a cell whose configuration can still be told (if ``run.json``
    was readable to begin with). Nothing is cleared
    through a link.
    """
    if cell_dir.is_symlink():
        raise ValueError(f"{cell_dir} is a link, not a directory: nothing is cleared through it")
    if not reservation.holds(cell_dir):
        raise ValueError(f"the reservation given is not a live hold on {cell_dir}")
    for entry in sorted(cell_dir.iterdir(), key=lambda p: (p.name == "run.json", p.name)):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def prepare_cell(
    cell_dir: Path, config: Mapping[str, Any], *, reservation: Reservation,
    on_conflict: str = "error",
) -> CellState:
    """Apply the resume policy to ``cell_dir`` for ``config``; returns the state found.

    The caller holds the directory (``reservation``) before it is looked at and keeps
    the hold until the cell's last file is written, so what is found here is not being
    written by anyone else and what is cleared is nobody's work in progress.

    ``complete`` -> reuse (the directory is left as is). ``absent``, ``partial``,
    ``corrupt`` -> the directory is cleared so the cell runs again. ``mismatch`` and
    ``legacy`` raise :class:`CellConflictError` unless ``on_conflict="rerun"``, which
    clears the directory instead.
    """
    if on_conflict not in ON_CONFLICT_CHOICES:
        raise ValueError(f"on_conflict must be one of {ON_CONFLICT_CHOICES}, got {on_conflict!r}")
    if not reservation.holds(cell_dir):
        raise ValueError(f"the reservation given is not a live hold on {cell_dir}")
    state = cell_state(cell_dir, fingerprint(config))
    if state is CellState.COMPLETE:
        return state
    if state in (CellState.MISMATCH, CellState.LEGACY) and on_conflict == "error":
        manifest, _ = _read_json(cell_dir / "run.json")
        recorded = manifest.get("effective_config") if isinstance(manifest, dict) else None
        raise CellConflictError(
            cell_dir, state, diff_keys(config, recorded if isinstance(recorded, dict) else None)
        )
    clear_cell(cell_dir, reservation)
    return state
