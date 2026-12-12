"""Byte-identity pin: every model-facing surface under PROTOCOL_LEGACY.

The published studies ran under PROTOCOL_LEGACY. The SHA-256 digests below were
captured from the unmodified renderers (before protocol versioning existed) and pin
every system prompt, decision contract, tool schema and tool contract the legacy
protocol produces: society in JSON and tool mode (contract trim on/off, doctrine
on/off, lessons on/off) plus the swarm and solo arms. Any change to legacy text
fails here; changes for the current protocol must be gated on the protocol version.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from aftershock.kernel.roles import load_roles
from aftershock.kernel.versions import PROTOCOL_LEGACY
from aftershock.llm.provider import MockProvider
from aftershock.town import arms as _arms
from aftershock.town.arms import build_arm
from aftershock.town.prompts import build_llm_agents
from aftershock.town.tool_contract import tool_contract

LEGACY_SHA256: dict[str, str] = {
    "society trim=False tools=False doctrine=False lessons=False": (
        "30bba45162e8f6eb9062acaff4a58df89a3f5a2148b4eac29305821e5da86da7"
    ),
    "society trim=False tools=False doctrine=False lessons=True": (
        "576cb88d4a622749a1d5932ed91e6500313bf6dccfcbd79d1a78a4f3ab97ee2d"
    ),
    "society trim=False tools=False doctrine=True lessons=False": (
        "7180dd15f326fd581689d5575da978f0effe0ac4ce61f910c62b6a0712c698c7"
    ),
    "society trim=False tools=False doctrine=True lessons=True": (
        "91fe575864663289c2afd89cd1fdd54d81c40d040bcaa9330546dee909cb259b"
    ),
    "society trim=False tools=True doctrine=False lessons=False": (
        "da3e558f095811b37ab48a6587bb8365e7fab26f7747e33279ae2bee5990cbd4"
    ),
    "society trim=False tools=True doctrine=False lessons=True": (
        "23a06851d6247e0fc9ff3ed600c92961e97bbe02890ef3193f5f81cb06a5cdf6"
    ),
    "society trim=False tools=True doctrine=True lessons=False": (
        "8408ce41e1af8f6187774bb742274afd61d2a18a4d8bfcfdf282853ce0dfa90c"
    ),
    "society trim=False tools=True doctrine=True lessons=True": (
        "216aa64069749dd97929b812ab9a39f897c5ee9ed42b589d5367905eb674ab0a"
    ),
    "society trim=True tools=False doctrine=False lessons=False": (
        "7ba9153ab82179a9c519a9b2baca537e3ccd3cad4bc32f7150f7ef9509090f96"
    ),
    "society trim=True tools=False doctrine=False lessons=True": (
        "9ad886eefcf402f1a2f919c945c74ea5d41c6d058c3748f3a193f3faa119bb82"
    ),
    "society trim=True tools=False doctrine=True lessons=False": (
        "e16eaf9ba18f8ec47c237f6c2eb209537daa8151795782690b05139abcaad061"
    ),
    "society trim=True tools=False doctrine=True lessons=True": (
        "fea556d601586a880ff87434687b0ae6f3a5a3a4da08588479f33f8ca0aeaa9e"
    ),
    "society trim=True tools=True doctrine=False lessons=False": (
        "da3e558f095811b37ab48a6587bb8365e7fab26f7747e33279ae2bee5990cbd4"
    ),
    "society trim=True tools=True doctrine=False lessons=True": (
        "23a06851d6247e0fc9ff3ed600c92961e97bbe02890ef3193f5f81cb06a5cdf6"
    ),
    "society trim=True tools=True doctrine=True lessons=False": (
        "8408ce41e1af8f6187774bb742274afd61d2a18a4d8bfcfdf282853ce0dfa90c"
    ),
    "society trim=True tools=True doctrine=True lessons=True": (
        "216aa64069749dd97929b812ab9a39f897c5ee9ed42b589d5367905eb674ab0a"
    ),
    "solo trim=False": (
        "48d15cdba280e6fad7b3c72d40db6a37f4948b2d8072f28715db71ee13ed39f9"
    ),
    "solo trim=True": (
        "3ea9c651e171b8a334b39ff230ac54b41103add3f1f6824dba4a61f2093269df"
    ),
    "swarm trim=False": (
        "1ffef857c36a23c3882542afb1421b45864695006799c790fb866b0857486d47"
    ),
    "swarm trim=True": (
        "74884f119128a1f9fd73e08751cbbc6f2e7b1e8142f01c7df4698af7fc82ef25"
    ),
    "tool_contract False": (
        "5e71533eff37139e653335553f4af1da03b92eb625f1fa983bd9afb5c83c65a8"
    ),
    "tool_contract True": (
        "c35526cbb46bc8d91ba8e7fc12c82240d6df143c79ec2488dcf7480c5dcea3b7"
    ),
}

_LESSONS = ["Stage rescue early.", "Escalate sooner."]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _render(agents: dict[str, Any]) -> str:
    out = {
        aid: agents[aid]._system + "\n<<TOOLS>>\n"
        + json.dumps(agents[aid]._tool_defs, sort_keys=True)
        for aid in sorted(agents)
    }
    return json.dumps(out, sort_keys=True)


def _legacy_surfaces() -> dict[str, str]:
    roles = load_roles(_arms._TOWN_DIR / "roles")
    provider = MockProvider(["{}"])
    res: dict[str, str] = {}
    for trim in (True, False):
        for tools in (False, True):
            for doc in (True, False):
                for lessons in (None, _LESSONS):
                    agents = build_llm_agents(
                        roles, provider, lessons=lessons, force_tools=tools,
                        doctrine=doc, contract_trim=trim, protocol=PROTOCOL_LEGACY,
                    )
                    key = (
                        f"society trim={trim} tools={tools} doctrine={doc}"
                        f" lessons={bool(lessons)}"
                    )
                    res[key] = _render(agents)
    for arm in ("swarm", "solo"):
        for trim in (True, False):
            setup = build_arm(arm, 42, provider, contract_trim=trim, protocol=PROTOCOL_LEGACY)
            res[f"{arm} trim={trim}"] = _render(setup.agents)
    res["tool_contract True"] = tool_contract(True, protocol=PROTOCOL_LEGACY)
    res["tool_contract False"] = tool_contract(False, protocol=PROTOCOL_LEGACY)
    return res



@pytest.fixture(scope="module")
def surfaces() -> dict[str, str]:
    return _legacy_surfaces()


def test_every_legacy_surface_is_pinned(surfaces: dict[str, str]) -> None:
    assert set(surfaces) == set(LEGACY_SHA256)


@pytest.mark.parametrize("key", sorted(LEGACY_SHA256))
def test_legacy_surface_is_byte_identical(surfaces: dict[str, str], key: str) -> None:
    assert _sha(surfaces[key]) == LEGACY_SHA256[key], key

