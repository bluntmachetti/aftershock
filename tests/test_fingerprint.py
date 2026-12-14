"""The effective-configuration fingerprint: what it covers, what it ignores, and that
no secret can ever enter it."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

import aftershock.fingerprint as fp_mod
from aftershock.bench import run_bench
from aftershock.fingerprint import describe_agent, effective_config, fingerprint
from aftershock.llm.provider import MockProvider
from aftershock.town.arms import build_arm


def _base_kwargs() -> dict[str, Any]:
    setup = build_arm("scripted", 42, None)
    return dict(
        domain="town",
        domain_version=None,
        scenario={"kind": "synthetic", "generator": "town.new_town"},
        arm="scripted",
        agents=setup.agents,
        protocol="society-protocol/2",
        ticks=24,
        seed=42,
        replicate=0,
        agent_timeout_s=5.0,
        provider=None,
        options={},
        resources={"ambulance": 6},
        playbook={"doctrine_sha256": "a" * 64, "enabled": True},
        flags={"society_tools": False, "seed_sampler": False, "contract_trim": True,
               "doctrine": True, "role_models": None, "intervention": None},
        scoring={"conformance": "conformance/1", "tick_accounting": 2},
    )


def test_fingerprint_is_stable_and_canonical() -> None:
    a = effective_config(**_base_kwargs())
    b = effective_config(**_base_kwargs())
    assert fingerprint(a) == fingerprint(b)
    assert len(fingerprint(a)) == 64
    # Key order does not matter.
    reordered = dict(reversed(list(a.items())))
    assert fingerprint(reordered) == fingerprint(a)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("domain", "other"),
        ("domain_version", 2),
        ("scenario", {"kind": "pack", "id": "x", "digest": "d" * 64}),
        ("arm", "society"),
        ("protocol", "society-protocol/1"),
        ("ticks", 25),
        ("seed", 43),
        ("replicate", 1),
        ("agent_timeout_s", 6.0),
        ("options", {"knob": 1}),
        ("resources", {"ambulance": 5}),
        ("playbook", {"doctrine_sha256": "b" * 64, "enabled": True}),
        ("playbook", {"doctrine_sha256": "a" * 64, "enabled": False}),
        ("flags", {"society_tools": True}),
        ("scoring", {"conformance": "conformance/2", "tick_accounting": 2}),
    ],
)
def test_every_covered_field_changes_the_fingerprint(field: str, value: Any) -> None:
    base = fingerprint(effective_config(**_base_kwargs()))
    kwargs = _base_kwargs()
    kwargs[field] = value
    assert fingerprint(effective_config(**kwargs)) != base


def test_each_flag_changes_the_fingerprint() -> None:
    base_kwargs = _base_kwargs()
    base = fingerprint(effective_config(**base_kwargs))
    for key, value in base_kwargs["flags"].items():
        kwargs = _base_kwargs()
        kwargs["flags"] = {**kwargs["flags"], key: (not value) if isinstance(value, bool)
                           else {"x": 1}}
        assert fingerprint(effective_config(**kwargs)) != base, key


def test_code_hash_changes_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    base = fingerprint(effective_config(**_base_kwargs()))
    monkeypatch.setattr(fp_mod, "code_sha256", lambda: "0" * 64)
    assert fingerprint(effective_config(**_base_kwargs())) != base


def test_git_metadata_is_informational(monkeypatch: pytest.MonkeyPatch) -> None:
    config = effective_config(**_base_kwargs())
    changed = copy.deepcopy(config)
    changed["code"]["git_sha"] = "deadbeef"
    changed["code"]["dirty"] = not config["code"].get("dirty", False)
    assert fingerprint(changed) == fingerprint(config)


def test_controllers_cover_model_prompt_tools_and_gating() -> None:
    prov = MockProvider(script=lambda m, s, u: '{"decisions": []}')
    base = build_arm("society", 42, prov)
    tools = build_arm("society", 42, prov, society_tools=True)
    plus = build_arm("society", 42, prov, role_models={"medical": "qwen3.5-plus"})
    nodoc = build_arm("society", 42, prov, doctrine=False)
    legacy = build_arm("society", 42, prov, protocol="society-protocol/1")

    d = describe_agent(base.agents["medical"])
    assert d["kind"] == "llm"
    assert d["provider"] == "mock"
    assert len(d["prompt_sha256"]) == 64
    assert describe_agent(plus.agents["medical"])["model"] == "qwen3.5-plus"
    assert describe_agent(plus.agents["medical"]) != d
    assert describe_agent(tools.agents["medical"])["tools_sha256"] != d["tools_sha256"]
    assert describe_agent(nodoc.agents["medical"])["prompt_sha256"] != d["prompt_sha256"]
    assert describe_agent(legacy.agents["medical"]) != d

    from aftershock.town.counterfactual import GatedAgent

    gated = describe_agent(GatedAgent(base.agents["medical"], 5))
    assert gated["kind"] == "gated"
    assert gated["controller_kind"] == "llm"
    assert gated["wrappers"] == [{"class": "GatedAgent", "at_tick": 5}]

    scripted = describe_agent(build_arm("scripted", 42, None).agents["medical"])
    assert scripted["kind"] == "scripted"
    assert "prompt_sha256" not in scripted


def test_sampling_temperature_is_part_of_the_controller_identity() -> None:
    """Two seats with the same model and prompt that sample differently are different
    controllers: a cached run made at one temperature must not be reused for another."""
    from aftershock.kernel.roles import RoleSpec
    from aftershock.llm.agent import LLMAgent

    prov = MockProvider(script=lambda m, s, u: '{"decisions": []}')

    def seat(temperature: float) -> LLMAgent:
        role = RoleSpec(name="seat", system_prompt="same prompt", model="same-model",
                        temperature=temperature)
        return LLMAgent("seat", role, prov, "same contract")

    cold, warm = describe_agent(seat(0.0)), describe_agent(seat(1.0))
    assert cold["temperature"] == 0.0 and warm["temperature"] == 1.0
    assert {k: v for k, v in cold.items() if k != "temperature"} == {
        k: v for k, v in warm.items() if k != "temperature"}

    def config(agent: LLMAgent) -> dict[str, Any]:
        return effective_config(
            domain="test", domain_version=1, scenario={"id": "s"}, arm="a",
            agents={"seat": agent}, protocol="society-protocol/2", ticks=3, seed=1,
            provider=prov,
        )

    assert fingerprint(config(seat(0.0))) != fingerprint(config(seat(1.0)))
    assert fingerprint(config(seat(0.3))) == fingerprint(config(seat(0.3)))


def test_irrelevant_changes_do_not_change_the_fingerprint(tmp_path: Path) -> None:
    """Output directory, wall-clock and run order do not enter the fingerprint."""
    manifest = {"ticks": 6, "seeds": [42, 57], "arms": ["scripted"]}
    run_bench(manifest, None, tmp_path / "a")
    run_bench({**manifest, "seeds": [57, 42]}, None, tmp_path / "elsewhere" / "b")
    for seed in (42, 57):
        a = json.loads((tmp_path / "a" / f"scripted-seed{seed}" / "run.json").read_text("utf-8"))
        b = json.loads(
            (tmp_path / "elsewhere" / "b" / f"scripted-seed{seed}" / "run.json").read_text("utf-8")
        )
        assert a["config_fingerprint"] == b["config_fingerprint"]


class _FakeKeyedProvider(MockProvider):
    """A provider carrying a fake key and endpoint, like a real hosted provider."""

    FAKE_KEY = "sk-FAKE-DO-NOT-LEAK-0123456789"
    FAKE_URL = "https://fake-endpoint.invalid/compatible-mode/v1"

    def __init__(self) -> None:
        super().__init__(script=lambda m, s, u: '{"decisions": []}')
        self._api_key = self.FAKE_KEY
        self.api_key = self.FAKE_KEY
        self._base_url = self.FAKE_URL
        self.base_url = self.FAKE_URL
        self.headers = {"Authorization": f"Bearer {self.FAKE_KEY}"}


def _walk_strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in [str(k), *_walk_strings(v)]]
    if isinstance(value, list):
        return [s for v in value for s in _walk_strings(v)]
    return [str(value)]


def test_no_secret_reaches_config_or_run_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", _FakeKeyedProvider.FAKE_KEY)
    prov = _FakeKeyedProvider()
    run_bench({"ticks": 2, "seeds": [42], "arms": ["society"]}, prov, tmp_path)
    cell = tmp_path / "society-seed42"
    config = json.loads((cell / "run.json").read_text("utf-8"))["effective_config"]
    strings = _walk_strings(config)
    for needle in (_FakeKeyedProvider.FAKE_KEY, "fake-endpoint", "://", str(tmp_path)):
        assert not any(needle in s for s in strings), needle
    for path in cell.rglob("*"):
        if path.is_file():
            text = path.read_text("utf-8", errors="replace")
            assert _FakeKeyedProvider.FAKE_KEY not in text, path.name
            assert "fake-endpoint" not in text, path.name


def test_provider_label_never_leaks_the_url() -> None:
    class _Hosted:
        base_url = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"

    class _Unknown:
        base_url = "https://my-private-host.example/v1"

    assert fp_mod.provider_label(_Hosted()) == "dashscope-intl"
    label = fp_mod.provider_label(_Unknown())
    assert label is not None and "://" not in label and "my-private-host" not in label
    assert fp_mod.provider_label(None) is None


@pytest.mark.parametrize(
    "options",
    [{"api_key": "x"}, {"endpoint": "https://h.example/v1"}, {"data": "/srv/data/file"}],
)
def test_secret_like_or_local_values_are_refused(options: dict[str, Any]) -> None:
    kwargs = _base_kwargs()
    kwargs["options"] = options
    with pytest.raises(ValueError, match="fingerprint"):
        effective_config(**kwargs)
