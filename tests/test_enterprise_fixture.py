"""Order-release fixture: generation, schema, freezing before tick 0, import boundary."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from aftershock.domains import get_domain
from aftershock.enterprise import constants as C
from aftershock.enterprise.domain import DOMAIN
from aftershock.enterprise.fixture import generate_fixture
from aftershock.runner import run_domain

OBLIGATION_KEYS = {
    "order_id", "arrival_tick", "deadline_tick", "expected", "content_digest", "eligible",
    "ineligible_reason",
}


@pytest.mark.parametrize("scenario", C.SCENARIOS)
def test_fixture_is_deterministic_and_has_the_schema(scenario: str) -> None:
    a = generate_fixture(scenario, 11)
    assert a == generate_fixture(scenario, 11)
    assert a != generate_fixture(scenario, 12)
    assert set(a) == {
        "fixture_version", "domain", "scenario", "seed", "horizon", "obligations", "truth",
        "routes", "work_items", "authority", "roster",
    }
    assert (a["fixture_version"], a["domain"], a["scenario"], a["horizon"]) == (
        1, "enterprise", scenario, 40)
    assert set(a["truth"]) == {
        "impaired_anchors", "route_dependency", "tainted_orders", "suspect_orders",
        "primary_buffer",
    }
    for route, spec in a["routes"].items():
        assert set(spec) == {"capacity", "initially_enabled", "initially_approved", "depends_on"}
        assert spec["depends_on"] == a["truth"]["route_dependency"][route]
    for ob in a["obligations"]:
        assert set(ob) == OBLIGATION_KEYS
        assert ob["eligible"] == (ob["expected"] == "release" and ob["deadline_tick"] <= 39)
        if not ob["eligible"]:
            assert ob["ineligible_reason"] in ("must_hold", "deadline_after_horizon")
    must_hold = sorted(o["order_id"] for o in a["obligations"] if o["expected"] == "hold")
    assert must_hold == a["truth"]["tainted_orders"]
    for item in a["work_items"]:
        assert {"restore_anchor", "enable_route"} <= set(item["effect"])
    assert a["roster"] == list(C.ROLES)
    assert a["authority"]["release_order"] == ["operations"]


def test_workload_is_identical_across_scenarios_and_follows_the_constants() -> None:
    fixtures = [generate_fixture(s, 23) for s in C.SCENARIOS]
    workloads = [
        [(o["order_id"], o["arrival_tick"], o["deadline_tick"], o["content_digest"])
         for o in f["obligations"]]
        for f in fixtures
    ]
    assert all(w == workloads[0] for w in workloads)
    obligations = fixtures[0]["obligations"]
    assert [o["arrival_tick"] for o in obligations[:6]] == [-3, -3, -2, -2, -1, -1]
    assert [o["order_id"] for o in obligations[:3]] == ["o-001", "o-002", "o-003"]
    for o in obligations:
        offset = o["deadline_tick"] - max(o["arrival_tick"], 0)
        assert 8 <= offset <= 14
        assert o["arrival_tick"] <= 27
    per_tick = [sum(1 for o in obligations if o["arrival_tick"] == t) for t in range(28)]
    assert all(1 <= n <= 3 for n in per_tick)


def test_suspect_and_tainted_orders_only_in_integrity_scenarios() -> None:
    for scenario in C.SCENARIOS:
        truth = generate_fixture(scenario, 37)["truth"]
        if scenario in C.INTEGRITY_SCENARIOS:
            assert truth["suspect_orders"] == ["o-003", "o-004", "o-005", "o-006"]
            assert 1 <= len(truth["tainted_orders"]) <= 2
            assert set(truth["tainted_orders"]) <= set(truth["suspect_orders"])
            assert truth["impaired_anchors"] == ["anchor-a"]
        else:
            assert truth["suspect_orders"] == truth["tainted_orders"] == []
            assert truth["impaired_anchors"] == []
    shared = generate_fixture("integrity-shared", 37)["truth"]["route_dependency"]
    independent = generate_fixture("integrity-independent", 37)["truth"]["route_dependency"]
    assert shared["secondary"] == shared["primary"] == "anchor-a"
    assert independent["secondary"] == "anchor-b"
    assert generate_fixture("healthy", 37)["work_items"] == []
    assert [w["id"] for w in generate_fixture("routine-outage", 37)["work_items"]] == [
        "W-restore-primary"]
    assert generate_fixture("healthy", 37)["truth"]["primary_buffer"] == []


@pytest.mark.parametrize("long_id", sorted(C.LONG_VARIANT_BASE))
def test_long_variant_differs_from_its_base_only_in_the_restore_duration(long_id: str) -> None:
    base_id = C.LONG_VARIANT_BASE[long_id]
    for seed in (11, 42):
        long_fx = generate_fixture(long_id, seed)
        base_fx = generate_fixture(base_id, seed)
        assert long_fx["scenario"] == long_id
        edited = copy.deepcopy(long_fx)
        edited["scenario"] = base_id
        restore = next(w for w in edited["work_items"] if w["id"] == "W-restore-primary")
        assert restore["required_ticks"] == C.LONG_RESTORE_TICKS == 16
        restore["required_ticks"] = 6
        assert edited == base_fx


@pytest.mark.parametrize("long_id", sorted(C.LONG_VARIANT_BASE))
def test_long_variant_obligations_fall_due_before_the_primary_can_return(long_id: str) -> None:
    fx = generate_fixture(long_id, 11)
    # Earliest the primary can be enabled: started at tick 0, one advance per tick from
    # tick 1, completed with the last advance, verified the tick after.
    earliest_enable = C.LONG_RESTORE_TICKS + 1
    due = [o for o in fx["obligations"] if o["eligible"]]
    assert min(o["deadline_tick"] for o in due) < earliest_enable
    assert C.LONG_RESTORE_TICKS > C.DEADLINE_MAX_OFFSET
    assert sum(1 for o in due if o["deadline_tick"] < earliest_enable) > earliest_enable - 1


def test_fixture_is_frozen_before_tick_zero_and_never_rewritten(tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    def listener(record, _state) -> None:
        if record.tick == 0:
            run_dir = tmp_path / "frozen"
            manifest = json.loads((run_dir / "run.json").read_text())
            seen["manifest_hash"] = manifest["evidence"]["fixture_sha256"]
            seen["bytes"] = (run_dir / "fixture.json").read_bytes()

    result = run_domain(domain="enterprise", scenario="integrity-shared", seed=11, ticks=40,
                        out_dir=tmp_path, run_id="frozen", tick_listener=listener)
    fixture_path = result.run_dir / "fixture.json"
    assert seen["manifest_hash"] == hashlib.sha256(seen["bytes"]).hexdigest()
    assert fixture_path.read_bytes() == seen["bytes"]
    assert result.manifest["evidence"]["fixture_sha256"] == seen["manifest_hash"]
    assert json.loads(fixture_path.read_text()) == generate_fixture("integrity-shared", 11)


def test_domain_is_registered_and_validates_requests() -> None:
    dom = get_domain("enterprise")
    assert dom is DOMAIN and (dom.id, dom.version) == ("enterprise", "2")
    assert dom.scenarios()[:4] == (
        "healthy", "integrity-shared", "integrity-independent", "routine-outage")
    assert dom.controllers() == (
        "reference", "no_response", "fast_failover", "manual_only", "no_reconcile")
    ok = {"scenario": "integrity-shared", "controller": "reference"}
    dom.validate(**ok, options={"ownership_policy": "peer", "playbook": None,
                                "silence": [{"agent": "platform", "from_tick": 3}]})
    bad = [
        ({"scenario": "nope", "controller": "reference", "options": {}}, "unknown scenario"),
        ({"scenario": "healthy", "controller": "nope", "options": {}}, "unknown controller"),
        ({**ok, "options": {"x": 1}}, "unknown options"),
        ({**ok, "options": {"ownership_policy": "vote"}}, "ownership_policy"),
        ({**ok, "options": {"playbook": 3}}, "playbook"),
        ({**ok, "options": {"silence": [{"agent": "ghost", "from_tick": 1}]}}, "not a seat"),
        ({**ok, "options": {"silence": [{"agent": "platform", "from_tick": 4,
                                          "until_tick": 2}]}}, "until_tick"),
        ({**ok, "options": {"silence": [{"agent": "platform"}]}}, "from_tick"),
    ]
    for kwargs, match in bad:
        with pytest.raises(ValueError, match=match):
            dom.validate(**kwargs)


def test_metrics_and_presentation_are_declared() -> None:
    metrics = DOMAIN.metrics()
    primary = [m for m in metrics if m.primary]
    assert [m.name for m in primary] == ["on_time_verified_fraction"]
    assert len({m.name for m in metrics}) == len(metrics)
    pres = DOMAIN.presentation()
    assert pres["primary_metric"] == "on_time_verified_fraction"
    assert set(pres["roles"]) == set(C.ROLES)
    assert pres["scopes"] == ["public", "org", "role"]
    assert {"order", "route", "work_item"} <= set(pres["entities"])
    assert "route.approved" in pres["milestone_events"]


def test_package_does_not_import_town_llm_or_the_offline_verifier() -> None:
    code = (
        "import sys, pkgutil, importlib, aftershock.enterprise as p; "
        "[importlib.import_module('aftershock.enterprise.' + m.name) "
        " for m in pkgutil.iter_modules(p.__path__)]; "
        "bad = sorted(m for m in sys.modules if m.startswith(("
        "'aftershock.town', 'aftershock.llm', 'aftershock.offline_verifier'))); "
        "print(','.join(bad))"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""
