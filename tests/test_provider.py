"""Tests for aftershock.llm.provider — offline only, no real network calls."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from aftershock.kernel.protocol import TokenUsage
from aftershock.llm.provider import (
    MODEL_PRICES_USD_PER_MTOK,
    ChatResult,
    MockProvider,
    ProviderError,
    QwenProvider,
    _compute_cost,
    classify_endpoint,
    endpoint_label,
    known_models,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok_response(
    text: str = '{"decisions": []}',
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
    model: str = "qwen3.5-flash",
) -> httpx.Response:
    body = {
        "choices": [{"message": {"content": text}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
        "model": model,
    }
    return httpx.Response(200, json=body)


def _status_response(status_code: int) -> httpx.Response:
    return httpx.Response(status_code, text="error")


# ---------------------------------------------------------------------------
# QwenProvider construction
# ---------------------------------------------------------------------------


def test_missing_api_key_raises_at_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="DASHSCOPE_API_KEY"):
        QwenProvider(api_key=None)


def test_explicit_api_key_does_not_raise() -> None:
    # Should not raise even with env cleared
    provider = QwenProvider(api_key="test-key-123")
    assert provider is not None


# ---------------------------------------------------------------------------
# JSON-mode request shaping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_json_mode_body_shape() -> None:
    """json_mode=True must add response_format json_object + enable_thinking false,
    and must NOT set max_tokens."""
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash",
            system="sys",
            user="usr",
            temperature=0.3,
            json_mode=True,
        )

    assert len(captured) == 1
    body = captured[0]
    assert body["response_format"] == {"type": "json_object"}
    assert body["enable_thinking"] is False
    assert "max_tokens" not in body


@pytest.mark.asyncio
async def test_non_json_mode_omits_response_format() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash",
            system="sys",
            user="usr",
            temperature=0.3,
            json_mode=False,
        )

    body = captured[0]
    assert "response_format" not in body
    assert "enable_thinking" not in body


# ---------------------------------------------------------------------------
# Authorization header
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authorization_header_is_bearer() -> None:
    captured_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers)
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="my-secret-key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(model="qwen3.5-flash", system="s", user="u", temperature=0.3)

    assert captured_headers[0]["authorization"] == "Bearer my-secret-key"


# ---------------------------------------------------------------------------
# Retry behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_429_then_200_succeeds() -> None:
    responses = [_status_response(429), _ok_response()]
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        nonlocal call_count
        r = responses[call_count]
        call_count += 1
        return r

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=2)

    with patch("asyncio.sleep"):
        result = await provider.chat(model="qwen3.5-flash", system="s", user="u", temperature=0.3)

    assert isinstance(result, ChatResult)
    assert call_count == 2


@pytest.mark.asyncio
async def test_retry_429_three_times_raises_provider_error() -> None:
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        return _status_response(429)

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=2)

    with patch("asyncio.sleep"), pytest.raises(ProviderError):
        await provider.chat(model="qwen3.5-flash", system="s", user="u", temperature=0.3)

    # 1 initial + 2 retries = 3 total attempts
    assert call_count == 3


# ---------------------------------------------------------------------------
# Cost math
# ---------------------------------------------------------------------------


def test_cost_usd_math_qwen35_flash() -> None:
    """Verify cost calculation for qwen3.5-flash with known token counts."""
    prompt_tokens = 1000
    completion_tokens = 500
    model = "qwen3.5-flash"

    input_price, output_price = MODEL_PRICES_USD_PER_MTOK[model]
    expected_cost = (prompt_tokens * input_price + completion_tokens * output_price) / 1_000_000

    assert _compute_cost(model, prompt_tokens, completion_tokens) == pytest.approx(expected_cost)


@pytest.mark.asyncio
async def test_cost_usd_in_chat_result() -> None:
    """ChatResult.usage.cost_usd must match expected math from the mocked response."""
    prompt_tokens = 800
    completion_tokens = 200
    model = "qwen3.5-flash"

    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        return _ok_response(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=model,
        )

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        result = await provider.chat(model=model, system="s", user="u", temperature=0.3)

    input_price, output_price = MODEL_PRICES_USD_PER_MTOK[model]
    expected = (prompt_tokens * input_price + completion_tokens * output_price) / 1_000_000

    assert result.usage.cost_usd == pytest.approx(expected)
    assert result.usage.prompt_tokens == prompt_tokens
    assert result.usage.completion_tokens == completion_tokens
    assert result.usage.model == model


def test_unknown_model_cost_is_zero() -> None:
    assert _compute_cost("unknown-model-xyz", 1000, 500) == 0.0


# ---------------------------------------------------------------------------
# MockProvider
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mock_provider_records_calls() -> None:
    provider = MockProvider(script=["reply1", "reply2"])
    await provider.chat(model="m1", system="sys1", user="usr1", temperature=0.3)
    await provider.chat(model="m2", system="sys2", user="usr2", temperature=0.3)

    assert len(provider.calls) == 2
    assert provider.calls[0] == ("m1", "sys1", "usr1")
    assert provider.calls[1] == ("m2", "sys2", "usr2")


@pytest.mark.asyncio
async def test_mock_provider_len_div_4_token_counts() -> None:
    system = "a" * 40  # 40 chars → 10 prompt tokens
    text = "b" * 20  # 20 chars → 5 completion tokens
    provider = MockProvider(script=[text])

    result = await provider.chat(model="qwen3.5-flash", system=system, user="u", temperature=0.3)

    assert result.usage.prompt_tokens == len(system) // 4
    assert result.usage.completion_tokens == len(text) // 4


@pytest.mark.asyncio
async def test_mock_provider_cost_math() -> None:
    system = "x" * 400  # 100 prompt tokens
    text = "y" * 200  # 50 completion tokens
    model = "qwen3.5-flash"
    provider = MockProvider(script=[text])

    result = await provider.chat(model=model, system=system, user="u", temperature=0.3)

    prompt_tokens = len(system) // 4
    completion_tokens = len(text) // 4
    input_price, output_price = MODEL_PRICES_USD_PER_MTOK[model]
    expected = (prompt_tokens * input_price + completion_tokens * output_price) / 1_000_000

    assert result.usage.cost_usd == pytest.approx(expected)


@pytest.mark.asyncio
async def test_mock_provider_callable_script() -> None:
    def script(model: str, system: str, user: str) -> str:
        return f"echo:{model}"

    provider = MockProvider(script=script)
    result = await provider.chat(model="qwen3.5-flash", system="s", user="u", temperature=0.3)
    assert result.text == "echo:qwen3.5-flash"


@pytest.mark.asyncio
async def test_mock_provider_exhausted_raises() -> None:
    provider = MockProvider(script=["only-one"])
    await provider.chat(model="m", system="s", user="u", temperature=0.3)
    with pytest.raises(ProviderError, match="exhausted"):
        await provider.chat(model="m", system="s", user="u", temperature=0.3)


@pytest.mark.asyncio
async def test_mock_provider_usage_is_token_usage() -> None:
    provider = MockProvider(script=["hello"])
    result = await provider.chat(model="qwen-plus", system="s", user="u", temperature=0.3)
    assert isinstance(result.usage, TokenUsage)


# ---------------------------------------------------------------------------
# Tool-mode request shaping and response parsing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_mode_request_shape() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _tool_ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash",
            system="sys",
            user="usr",
            temperature=0.3,
            json_mode=False,
            tools=[{"type": "function", "function": {"name": "test_tool", "parameters": {}}}],
            tool_choice="auto",
        )

    body = captured[0]
    assert "tools" in body
    assert body["tool_choice"] == "auto"
    assert body["parallel_tool_calls"] is True
    assert body["enable_thinking"] is False
    assert "response_format" not in body


def _tool_ok_response() -> httpx.Response:
    body = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "test_tool",
                                "arguments": '{"key": "value"}',
                            },
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        "model": "qwen3.5-flash",
    }
    return httpx.Response(200, json=body)


@pytest.mark.asyncio
async def test_tool_calls_parsed_from_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        return _tool_ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        result = await provider.chat(
            model="qwen3.5-flash",
            system="sys",
            user="usr",
            temperature=0.3,
            json_mode=False,
            tools=[{"type": "function", "function": {"name": "test_tool", "parameters": {}}}],
        )

    assert result.text == ""
    assert result.tool_calls is not None
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["function"]["name"] == "test_tool"
    assert result.usage.cost_usd > 0


# ---------------------------------------------------------------------------
# M1: seed forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_added_to_body_when_set() -> None:
    """A non-None seed is forwarded as a top-level body field (JSON mode)."""
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash", system="s", user="u", temperature=0.3, seed=123456
        )

    assert captured[0]["seed"] == 123456


@pytest.mark.asyncio
async def test_seed_omitted_when_none() -> None:
    """No seed key in the body when seed is None (the legacy default)."""
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(model="qwen3.5-flash", system="s", user="u", temperature=0.3)

    assert "seed" not in captured[0]


@pytest.mark.asyncio
async def test_seed_added_in_tool_mode() -> None:
    """Seed is forwarded in tool mode as well (harmless if the model ignores it)."""
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _tool_ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash", system="s", user="u", temperature=0.3,
            json_mode=False,
            tools=[{"type": "function", "function": {"name": "t", "parameters": {}}}],
            seed=777,
        )

    assert captured[0]["seed"] == 777


@pytest.mark.asyncio
async def test_mock_provider_records_seed_calls() -> None:
    """MockProvider records seeds in .seed_calls without disturbing .calls shape."""
    provider = MockProvider(script=["r1", "r2"])
    await provider.chat(model="m", system="s", user="u", temperature=0.3, seed=5)
    await provider.chat(model="m", system="s", user="u", temperature=0.3)

    assert provider.seed_calls == [5, None]
    # .calls keeps its pinned 3-tuple shape
    assert provider.calls[0] == ("m", "s", "u")


@pytest.mark.asyncio
async def test_mock_provider_accepts_tool_calls_dict() -> None:
    tool_calls = [
        {
            "function": {
                "name": "no_op",
                "arguments": "{}",
            }
        }
    ]
    provider = MockProvider(script=[{"tool_calls": tool_calls}])

    result = await provider.chat(
        model="qwen3.5-flash",
        system="sys",
        user="usr",
        temperature=0.3,
        tools=[{"type": "function", "function": {"name": "no_op", "parameters": {}}}],
    )

    assert result.text == ""
    assert result.tool_calls == tool_calls
    assert len(provider.calls) == 1


# ---------------------------------------------------------------------------
# Self-hosted endpoint support (FIELD-NOTES §22): base_url precedence,
# endpoint detection, and reasoning_effort gating. The cloud DashScope request
# body must stay byte-identical — the local path is purely additive.
# ---------------------------------------------------------------------------


def test_base_url_defaults_to_dashscope_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    """No explicit base_url and no env → the DashScope cloud endpoint (is_dashscope)."""
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    provider = QwenProvider(api_key="key")
    assert "dashscope" in provider._base_url
    assert provider._is_dashscope is True


def test_base_url_honors_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """DASHSCOPE_BASE_URL points the provider at a self-hosted endpoint (trailing
    slash trimmed); such an endpoint is not DashScope."""
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "http://192.168.4.153:11434/v1/")
    provider = QwenProvider(api_key="key")
    assert provider._base_url == "http://192.168.4.153:11434/v1"
    assert provider._is_dashscope is False


def test_base_url_explicit_arg_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit base_url= wins over DASHSCOPE_BASE_URL (arg > env > cloud)."""
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "http://from-env:11434/v1")
    provider = QwenProvider(api_key="key", base_url="http://explicit:8000/v1")
    assert provider._base_url == "http://explicit:8000/v1"
    assert provider._is_dashscope is False


@pytest.mark.asyncio
async def test_reasoning_effort_none_on_self_hosted_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-DashScope endpoint gets reasoning_effort:'none' so a Qwen3 thinking
    model doesn't burn reasoning tokens (Ollama's /v1 ignores enable_thinking)."""
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(
        api_key="key",
        base_url="http://localhost:11434/v1",
        transport=transport,
        max_retries=0,
    )

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5:9b", system="s", user="u", temperature=0.3, json_mode=True
        )

    assert captured[0]["reasoning_effort"] == "none"


@pytest.mark.asyncio
async def test_reasoning_effort_absent_on_dashscope_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cloud body stays byte-identical: no reasoning_effort key on DashScope."""
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(api_key="key", transport=transport, max_retries=0)

    with patch("asyncio.sleep"):
        await provider.chat(
            model="qwen3.5-flash", system="s", user="u", temperature=0.3, json_mode=True
        )

    assert "reasoning_effort" not in captured[0]


# ---------------------------------------------------------------------------
# Cross-family endpoint support: OpenRouter/Featherless key resolution, body
# shaping (Qwen-only params stay off non-Qwen hosts), provenance labels, and
# external prices via AFTERSHOCK_MODEL_PRICES.
# ---------------------------------------------------------------------------


_DS_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"


def test_classify_endpoint_cases() -> None:
    assert classify_endpoint(_DS_URL) == "dashscope"
    assert classify_endpoint("https://openrouter.ai/api/v1") == "openrouter"
    assert classify_endpoint("https://api.featherless.ai/v1") == "featherless"
    assert classify_endpoint("http://localhost:11434/v1") == "ollama"


def test_endpoint_label_cases() -> None:
    assert endpoint_label(None) == "scripted"
    assert endpoint_label(_DS_URL) == "dashscope-intl"
    assert endpoint_label("https://openrouter.ai/api/v1") == "openrouter"
    assert endpoint_label("https://api.featherless.ai/v1") == "featherless"
    assert endpoint_label("http://localhost:11434/v1") == "ollama-k12"


def test_openrouter_uses_its_own_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key-xyz")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    provider = QwenProvider(base_url="https://openrouter.ai/api/v1")
    assert provider._endpoint == "openrouter"
    assert provider._api_key == "or-key-xyz"


def test_openrouter_missing_key_raises_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Qwen key present must NOT satisfy an OpenRouter endpoint (no cross-leak)."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "qwen-secret")
    with pytest.raises(ProviderError, match="OPENROUTER_API_KEY"):
        QwenProvider(base_url="https://openrouter.ai/api/v1")


@pytest.mark.asyncio
async def test_openrouter_body_omits_qwen_only_params() -> None:
    """OpenRouter json_mode body carries response_format but NOT enable_thinking or
    reasoning_effort (Qwen-only fields that a strict router would reject)."""
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return _ok_response()

    transport = httpx.MockTransport(handler)
    provider = QwenProvider(
        api_key="or-key",
        base_url="https://openrouter.ai/api/v1",
        transport=transport,
        max_retries=0,
    )
    with patch("asyncio.sleep"):
        await provider.chat(
            model="openai/gpt-5", system="s", user="u", temperature=0.3, json_mode=True
        )

    body = captured[0]
    assert body["response_format"] == {"type": "json_object"}
    assert "enable_thinking" not in body
    assert "reasoning_effort" not in body


def test_extra_prices_extend_known_models_and_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AFTERSHOCK_MODEL_PRICES", '{"openai/gpt-5": [1.25, 10.0]}')
    assert "openai/gpt-5" in known_models()
    expected = (1000 * 1.25 + 500 * 10.0) / 1_000_000
    assert _compute_cost("openai/gpt-5", 1000, 500) == pytest.approx(expected)
    # Qwen table still authoritative; genuinely-unknown model still costs 0.
    assert "qwen3.5-flash" in known_models()
    assert _compute_cost("mystery/model", 1000, 500) == 0.0


def test_extra_prices_malformed_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AFTERSHOCK_MODEL_PRICES", "not-json-and-not-a-path")
    assert known_models() == set(MODEL_PRICES_USD_PER_MTOK)
    assert _compute_cost("anything", 100, 100) == 0.0


# ---------------------------------------------------------------------------
# Unpriced models: usage kept, cost marked incomplete (never "free")
# ---------------------------------------------------------------------------


def test_is_priced_table_extra_and_explicit_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from aftershock.llm.provider import is_priced

    monkeypatch.setenv("AFTERSHOCK_MODEL_PRICES", '{"local-free": [0, 0]}')
    assert is_priced("qwen3.5-flash")
    assert is_priced("local-free")  # an explicit price of 0 is priced
    assert not is_priced("mystery-model")
    assert not is_priced("")


def test_cost_report_flags_unpriced_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    from aftershock.kernel.ledger import CostLedger
    from aftershock.llm.provider import cost_report

    monkeypatch.delenv("AFTERSHOCK_MODEL_PRICES", raising=False)
    ledger = CostLedger()
    ledger.record(0, "a", TokenUsage(prompt_tokens=1000, completion_tokens=100,
                                     cost_usd=0.00014, model="qwen3.5-flash"))
    ledger.record(0, "b", TokenUsage(prompt_tokens=500, completion_tokens=50,
                                     cost_usd=0.0, model="mystery-model"))
    ledger.record(1, "b", TokenUsage(prompt_tokens=300, completion_tokens=30,
                                     cost_usd=0.0, model="mystery-model"))
    rep = cost_report(ledger.totals())
    assert rep["cost_complete"] is False
    assert rep["unpriced"] == {
        "mystery-model": {"calls": 2, "prompt_tokens": 800, "completion_tokens": 80},
    }
    assert rep["priced_cost_usd"] == pytest.approx(0.00014)
    assert rep["prompt_tokens"] == 1800  # usage preserved
    assert rep["by_model"]["mystery-model"]["calls"] == 2


def test_cost_report_fully_priced_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from aftershock.kernel.ledger import CostLedger
    from aftershock.llm.provider import cost_report

    monkeypatch.delenv("AFTERSHOCK_MODEL_PRICES", raising=False)
    ledger = CostLedger()
    ledger.record(0, "a", TokenUsage(prompt_tokens=10, completion_tokens=1,
                                     cost_usd=0.5, model="qwen3-max"))
    totals = ledger.totals()
    rep = cost_report(totals)
    assert rep["cost_complete"] is True
    assert rep["unpriced"] == {}
    assert rep["priced_cost_usd"] == pytest.approx(0.5)
    for k, v in totals.items():
        assert rep[k] == v


def test_cost_report_tokens_without_model_are_unpriced() -> None:
    from aftershock.llm.provider import cost_report

    totals = {"prompt_tokens": 10, "completion_tokens": 2, "cost_usd": 0.0,
              "by_agent": {}, "by_model": {}}
    rep = cost_report(totals)
    assert rep["cost_complete"] is False
    assert rep["unpriced"]["<unlabelled>"]["prompt_tokens"] == 10
