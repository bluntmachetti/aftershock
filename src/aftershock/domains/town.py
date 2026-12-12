"""Town (disaster response) as a :class:`aftershock.domains.Domain`.

A thin adapter over ``town.arms.build_arm``: it adds no behaviour, so a Town run
made through the domain runner is the same simulation as one made through the
historical ``run`` command. The historical "arm" is the controller set.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from aftershock.domains import DomainSetup, MetricSpec
from aftershock.kernel.protocol import Observation
from aftershock.kernel.versions import PROTOCOL_CURRENT

SYNTHETIC = "synthetic"
_PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PACKS_DIR = Path(__file__).resolve().parents[3] / "scenarios"

_OPTION_KEYS = frozenset({
    "pools", "doctrine", "role_models", "contract_trim", "society_tools", "seed_sampler",
})

_ROLE_LABELS = {
    "commander": "Incident commander",
    "medical": "Medical lead",
    "rescue": "Rescue lead",
    "fire": "Fire lead",
    "infrastructure": "Infrastructure lead",
    "comms": "Public communications",
    "solo": "Single controller",
}


def _pack_path(scenario: str) -> Path:
    return _PACKS_DIR / scenario / "scenario.json"


class TownDomain:
    id = "town"
    version = "1"

    def scenarios(self) -> tuple[str, ...]:
        packs: list[str] = []
        if _PACKS_DIR.is_dir():
            packs = sorted(
                p.name for p in _PACKS_DIR.iterdir()
                if _PACK_ID_RE.match(p.name) and (p / "scenario.json").is_file()
            )
        return (SYNTHETIC, *packs)

    def controllers(self) -> tuple[str, ...]:
        from aftershock.town.arms import ARMS

        return tuple(ARMS)

    def validate(self, *, scenario: str, controller: str, options: dict[str, Any]) -> None:
        if controller not in self.controllers():
            raise ValueError(
                f"unknown controller {controller!r}; valid: {list(self.controllers())}"
            )
        if scenario != SYNTHETIC and (
            not _PACK_ID_RE.match(scenario) or not _pack_path(scenario).is_file()
        ):
            raise ValueError(f"unknown scenario {scenario!r}; valid: {list(self.scenarios())}")
        unknown = sorted(set(options) - _OPTION_KEYS)
        if unknown:
            raise ValueError(f"unknown options {unknown}; valid: {sorted(_OPTION_KEYS)}")
        if scenario != SYNTHETIC and options.get("pools") is not None:
            raise ValueError("'pools' cannot be combined with a scenario pack (it defines its own)")
        self._resolve_pools(options.get("pools"))

    @staticmethod
    def _resolve_pools(pools: Any) -> dict[str, int] | None:
        if pools is None:
            return None
        from aftershock.town.state import POOL_SIZES, SCARCITY_PRESETS

        if isinstance(pools, str):
            if pools not in SCARCITY_PRESETS:
                raise ValueError(
                    f"unknown pools preset {pools!r}; valid: {sorted(SCARCITY_PRESETS)}"
                )
            return dict(SCARCITY_PRESETS[pools])
        if not isinstance(pools, dict):
            raise ValueError("'pools' must be a preset name or a {resource: count} mapping")
        for kind, count in pools.items():
            if kind not in POOL_SIZES:
                raise ValueError(f"unknown resource {kind!r}; valid: {sorted(POOL_SIZES)}")
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise ValueError(f"pool size for {kind!r} must be a positive integer")
        return {str(k): int(v) for k, v in pools.items()}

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
        from aftershock.town.arms import build_arm

        options = options or {}
        pack = None
        manifest: dict[str, Any] = {"arm": controller}
        if scenario != SYNTHETIC:
            from aftershock.town.scenario import load_scenario

            pack = load_scenario(_pack_path(scenario))
            manifest["scenario"] = {"id": pack.id, "name": pack.name, "hazard": pack.hazard}
        setup = build_arm(
            controller,
            seed,
            provider,
            scenario=pack,
            society_tools=bool(options.get("society_tools", False)),
            seed_sampler=bool(options.get("seed_sampler", False)),
            pool_sizes=self._resolve_pools(options.get("pools")),
            doctrine=bool(options.get("doctrine", True)),
            role_models=options.get("role_models"),
            contract_trim=bool(options.get("contract_trim", True)),
            protocol=protocol,
        )
        return DomainSetup(
            world=setup.world,
            society=setup.society,
            agents=setup.agents,
            registry=setup.registry,
            roles=setup.roles,
            resolver=setup.resolver,
            default_timeout_s=setup.default_timeout_s,
            manifest=manifest,
        )

    def metrics(self) -> tuple[MetricSpec, ...]:
        return (
            MetricSpec("lives_saved", "simulated lives", "higher",
                       "lives at risk in missions resolved before their deadline", primary=True),
            MetricSpec("lives_lost", "simulated lives", "lower",
                       "lives at risk in missions that failed"),
            MetricSpec("missions_resolved", "missions", "higher", "missions completed"),
            MetricSpec("missions_failed", "missions", "lower", "missions past their deadline"),
            MetricSpec("missions_open", "missions", "neutral", "missions still open"),
            MetricSpec("panic", "index 0-1", "lower", "public panic level"),
            MetricSpec("resource_utilization", "fraction", "neutral",
                       "share of pooled resources in use"),
            MetricSpec("avg_response_ticks", "ticks", "lower",
                       "mean ticks from a mission opening to its first resource"),
        )

    def render_observation(self, observation: Observation) -> str:
        from aftershock.llm.digest import render_observation

        return render_observation(observation)

    def presentation(self) -> dict[str, Any]:
        return {
            "title": "Town — disaster response",
            "description": (
                "Role agents negotiate scarce rescue resources after an earthquake; "
                "the outcome is simulated lives saved."
            ),
            "primary_metric": "lives_saved",
            "roles": dict(_ROLE_LABELS),
            "entities": {"work": "mission", "place": "district", "resource": "resource pool"},
            "scopes": {
                "shared": "every agent sees the same coarse town state",
            },
            "milestone_events": [
                "mission_spawned", "mission_resolved", "mission_failed", "road_unblocked",
            ],
        }


DOMAIN = TownDomain()
