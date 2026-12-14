"""The domain boundary: what a simulation domain supplies to the shared engine.

The kernel (``aftershock.kernel``) knows nothing about any domain. A *domain*
packages everything that is specific to one world: how the world is built and
validated, what each role sees and may do, how contention is resolved, which
events fire, when a run ends, what the outcome metrics are called and which way
is better, how an observation is rendered for a model, and how the run should be
labelled in a viewer. Town (disaster response) is the historical default;
further domains register here and reuse the same engine, protocol, registry,
recorder and cost ledger unchanged.

A domain is any object satisfying :class:`Domain`. Built-in domains are loaded
lazily by id so importing this package stays cheap and free of import cycles.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from aftershock.kernel.agents import Agent
from aftershock.kernel.protocol import Observation
from aftershock.kernel.registry import DecisionRegistry
from aftershock.kernel.roles import RoleSpec
from aftershock.kernel.versions import PROTOCOL_CURRENT

DEFAULT_DOMAIN = "town"

DIRECTIONS = ("higher", "lower", "neutral")


@dataclass(frozen=True)
class MetricSpec:
    """One outcome or mechanism metric a domain reports.

    ``direction`` says which way is better (``neutral`` for descriptive counts).
    Metrics from different domains are never on a common scale: a consumer may
    compare a metric across runs of one domain, not across domains.
    """

    name: str
    unit: str
    direction: str
    description: str = ""
    primary: bool = False

    def __post_init__(self) -> None:
        if self.direction not in DIRECTIONS:
            raise ValueError(
                f"metric {self.name!r}: direction must be one of {DIRECTIONS}, "
                f"got {self.direction!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "unit": self.unit,
            "direction": self.direction,
            "description": self.description,
            "primary": self.primary,
        }


@dataclass
class DomainSetup:
    """Everything the engine needs for one run, as built by a domain.

    ``manifest`` is the domain's own block for ``run.json`` (scenario id, version
    and hash, stable entity ids, fixture hashes, controller identities).
    ``prepare`` runs after the run directory exists and before tick 0: use it to
    freeze evidence that must predate every action (for example the obligations a
    run will be judged against). ``finalize`` runs after the last tick: use it to
    write domain evidence files; whatever it returns is merged into ``run.json``.
    """

    world: Any
    society: Any
    agents: dict[str, Agent]
    registry: DecisionRegistry
    roles: dict[str, RoleSpec]
    resolver: Any
    default_timeout_s: float = 5.0
    manifest: dict[str, Any] = field(default_factory=dict)
    prepare: Callable[[Path], dict[str, Any] | None] | None = None
    finalize: Callable[[Path], dict[str, Any] | None] | None = None


@runtime_checkable
class Domain(Protocol):
    """A simulation domain. ``id`` is stable; bump ``version`` when outcomes change."""

    id: str
    version: str

    def scenarios(self) -> tuple[str, ...]:
        """Scenario ids this domain can build (the first is the default)."""
        ...

    def controllers(self) -> tuple[str, ...]:
        """Named controller sets — who drives each role (the first is the default)."""
        ...

    def validate(self, *, scenario: str, controller: str, options: dict[str, Any]) -> None:
        """Raise ``ValueError`` with an actionable message for an invalid request."""
        ...

    def build(
        self,
        *,
        scenario: str,
        controller: str,
        seed: int,
        provider: Any | None = None,
        options: dict[str, Any] | None = None,
        protocol: str = PROTOCOL_CURRENT,
    ) -> DomainSetup:
        """Construct the world, society, agents, registry, roles and resolver.

        ``protocol`` is the society protocol version the run will be executed
        under; a domain with model-backed seats builds their prompts and schemas
        for it. Scripted-only domains may ignore it.
        """
        ...

    def metrics(self) -> tuple[MetricSpec, ...]:
        """Names, units and direction of every score this domain emits."""
        ...

    def render_observation(self, observation: Observation) -> str:
        """Render an observation as the text a model-backed controller is sent."""
        ...

    def presentation(self) -> dict[str, Any]:
        """Labels a viewer needs: title, role names, entity nouns, primary metric."""
        ...


# Built-in domains, loaded on first use. Each module exposes ``DOMAIN``.
_BUILTIN_MODULES: dict[str, str] = {
    "town": "aftershock.domains.town",
    "enterprise": "aftershock.enterprise.domain",
}

_REGISTRY: dict[str, Domain] = {}


def register_domain(domain: Domain) -> None:
    """Register a domain object. Re-registering the same id replaces it."""
    if not domain.id:
        raise ValueError("a domain must have a non-empty id")
    _REGISTRY[domain.id] = domain


def domain_ids() -> tuple[str, ...]:
    """Ids of every known domain (registered or built-in), sorted."""
    return tuple(sorted(set(_REGISTRY) | set(_BUILTIN_MODULES)))


def get_domain(domain_id: str) -> Domain:
    """Return the domain for ``domain_id``, importing a built-in on first use."""
    if domain_id in _REGISTRY:
        return _REGISTRY[domain_id]
    module_name = _BUILTIN_MODULES.get(domain_id)
    if module_name is None:
        raise ValueError(f"unknown domain {domain_id!r}; valid: {list(domain_ids())}")
    try:
        module = import_module(module_name)
    except ModuleNotFoundError as exc:
        raise ValueError(f"domain {domain_id!r} is not available: {exc}") from exc
    domain = module.DOMAIN
    _REGISTRY[domain_id] = domain
    return domain
