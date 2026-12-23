"""Tests for multi-protocol LLM clients (OpenAI, Anthropic, Gemini) and #196 translation."""

from __future__ import annotations

import json

import httpx
import pytest

from backend.app.server import llm
from backend.app.server.errors import AppError, TaskCancelledError
from backend.app.server.llm import (
    CHINESE_SUBTITLE_PUNCTUATION_RULES,
    PRESETS,
    discover_models,
    probe_connection,
    translate_transcript,
)
from backend.app.server.settings import OPENAI_IMAGE_MODEL_PRESETS, LLMProviderConfig


@pytest.mark.parametrize("protocol,url_part", [
    ("openai", "/chat/completions"),
    ("anthropic", "/v1/messages"),
    ("gemini", ":generateContent"),
])
@pytest.mark.anyio
async def test_test_connection_and_discover_models_all_protocols(protocol, url_part):
    seen_requests: list[tuple[str, str, dict, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"] == {
            "connect": 20.0, "read": 20.0 if request.method == "GET" else 30.0, "write": 30.0, "pool": 20.0,
        }
        body = json.loads(request.content.decode()) if request.content else None
        seen_requests.append((request.method, str(request.url), dict(request.headers), body))
        if request.method == "GET":
            if protocol == "gemini":
                return httpx.Response(200, json={"models": [{"name": "models/gemini-2.5-flash"}]})
            return httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})
        if protocol == "openai":
            return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        if protocol == "anthropic":
            return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})

    transport = httpx.MockTransport(handler)
    base_url = {
        "openai": "https://api.example.com/v1",
        "anthropic": "https://api.anthropic.com",
        "gemini": "https://generativelanguage.googleapis.com",
    }[protocol]
    provider = LLMProviderConfig(
        id="p1",
        name="Test",
        protocol=protocol,  # type: ignore[arg-type]
        preset=protocol,
        base_url=base_url,
        default_model="model-a",
    )
    models = await discover_models(provider, "secret-key", transport=transport)
    assert models == (["gemini-2.5-flash"] if protocol == "gemini" else ["model-a", "model-b"])

    probe = await probe_connection(provider, "secret-key", transport=transport)
    assert probe["ok"] is True
    assert url_part in seen_requests[-1][1]


def test_modelbest_preset_is_openai_compatible_and_prefilled():
    preset = PRESETS["modelbest"]
    assert preset["id"] == "modelbest"
    assert preset["protocol"] == "openai"
    assert preset["base_url"] == "https://api.modelbest.cn/v1"
    assert preset["default_model"] == "MiniCPM5-2B"
    assert preset["default_model"] in preset["models"]
    assert preset["requires_api_key"] is True


@pytest.mark.anyio
async def test_modelbest_preset_probe_uses_openai_chat_completions():
    preset = PRESETS["modelbest"]
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), json.loads(request.content.decode())))
        assert request.headers["authorization"] == "Bearer mb-key"
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    provider = LLMProviderConfig(
        id="modelbest-1",
        name=preset["name"],
        protocol=preset["protocol"],
        preset=preset["id"],
        base_url=preset["base_url"],
        default_model=preset["default_model"],
    )
    probe = await probe_connection(provider, "mb-key", transport=httpx.MockTransport(handler))
    assert probe["ok"] is True
    assert seen[0][0] == "https://api.modelbest.cn/v1/chat/completions"
    assert seen[0][1]["model"] == "MiniCPM5-2B"


@pytest.mark.anyio
async def test_translate_rolling_context_and_checkpoint_resume(tmp_path, monkeypatch):
    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("backend.app.server.llm.asyncio.sleep", _fast_sleep)
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"] == {
            "connect": 20.0, "read": 180.0, "write": 30.0, "pool": 20.0,
        }
        payload = json.loads(request.content.decode())
        calls.append(payload)
        user_msg = json.loads(payload["messages"][-1]["content"])
        english = user_msg["en"]
        # Fail first request on segment 2 to prove checkpoint + resume skips segment 1
        if english == "Goodbye." and len(calls) == 2:
            return httpx.Response(502, json={"error": {"message": "Temporary gateway failure"}})
        mapping = {"Hello world.": "你好，世界。", "Goodbye.": "再见。"}
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"zh": mapping[english]}, ensure_ascii=False)}}]},
        )

    transport = httpx.MockTransport(handler)
    provider = LLMProviderConfig(
        id="openai",
        name="DeepSeek",
        protocol="openai",
        preset="deepseek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
    )
    transcript = {
        "detected_language": "en",
        "segments": [
            {"id": "segment-000001", "start_ms": 0, "end_ms": 1000, "text": "Hello world."},
            {"id": "segment-000002", "start_ms": 1200, "end_ms": 2200, "text": "Goodbye."},
        ],
    }

    result = await translate_transcript(
        transcript,
        source_language="en",
        target_language="zh",
        provider=provider,
        api_key="sk-test",
        checkpoint_root=tmp_path,
        transport=transport,
    )
    assert result == {
        "source_language": "en",
        "target_language": "zh",
        "segments": [
            {"segment_id": "segment-000001", "text": "你好，世界。"},
            {"segment_id": "segment-000002", "text": "再见。"},
        ],
    }
    # Verify full transcript context & Chinese punctuation rules were injected in system prompt
    system_msg = calls[0]["messages"][0]["content"]
    assert "Hello world." in system_msg and "Goodbye." in system_msg
    assert CHINESE_SUBTITLE_PUNCTUATION_RULES.splitlines()[0] in system_msg
    # Verify 2nd call carried rolling context from turn 1
    assert len(calls[-1]["messages"]) == 4  # system + user1 + assistant1 + user2

    # Second call with same checkpoint_root reuses checkpoints with ZERO HTTP requests!
    before_count = len(calls)
    resumed = await translate_transcript(
        transcript,
        source_language="en",
        target_language="zh",
        provider=provider,
        api_key="sk-test",
        checkpoint_root=tmp_path,
        transport=transport,
    )
    assert resumed == result
    assert len(calls) == before_count


@pytest.fixture
def provider():
    return LLMProviderConfig(
        id="test", name="Test", protocol="openai", preset="openai",
        base_url="https://model.example/v1", default_model="test-model",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
async def test_loopback_ignores_both_proxies(monkeypatch, host):
    monkeypatch.setenv("http_proxy", "invalid://system")
    async with llm.build_http_client(f"http://{host}/v1", proxy_url="invalid://app") as client:
        assert not client.trust_env


@pytest.mark.anyio
async def test_remote_proxy_precedence_and_transport(monkeypatch):
    monkeypatch.setenv("https_proxy", "invalid://user:secret@proxy")
    url = "https://model.example/v1"
    with pytest.raises(AppError) as error:
        llm.build_http_client(url, proxy_url="  ")
    assert error.value.code == "LLM_NETWORK_ERROR"
    assert "secret" not in error.value.message
    async with llm.build_http_client(url, proxy_url=" http://proxy.example:8080 ") as client:
        assert not client.trust_env
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="mock"))
    async with llm.build_http_client(url, transport=transport) as client:
        assert client.trust_env
        assert (await client.get(url)).text == "mock"


async def translate_one(tmp_path, provider, handler, **kwargs):
    return await translate_transcript(
        {"segments": [{"id": "seg-1", "text": "Hello"}]},
        source_language="en", target_language="zh", provider=provider, api_key="test",
        checkpoint_root=tmp_path, transport=httpx.MockTransport(handler), **kwargs,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("failure,code,attempts", [
    (401, "LLM_AUTH_ERROR", 1),
    (403, "LLM_AUTH_ERROR", 1),
    (400, "TRANSLATION_FAILED", 1),
    (404, "TRANSLATION_FAILED", 1),
    (422, "TRANSLATION_FAILED", 1),
    (429, "LLM_QUOTA_EXCEEDED", 3),
    (503, "TRANSLATION_FAILED", 3),
    ("invalid API key", "LLM_AUTH_ERROR", 1),
    ("insufficient_quota", "LLM_QUOTA_EXCEEDED", 3),
    ("rate limit exceeded", "LLM_QUOTA_EXCEEDED", 3),
    (httpx.ReadTimeout, "LLM_TIMEOUT", 3),
    (httpx.ConnectTimeout, "LLM_TIMEOUT", 3),
    (httpx.ConnectError, "LLM_NETWORK_ERROR", 3),
    (httpx.ReadError, "LLM_NETWORK_ERROR", 3),
    (httpx.RemoteProtocolError, "LLM_NETWORK_ERROR", 3),
    (httpx.ProxyError, "LLM_NETWORK_ERROR", 3),
    (200, "TRANSLATION_FAILED", 3),
    ({"choices": []}, "TRANSLATION_FAILED", 3),
    ({"choices": [{"message": {"content": "not JSON"}}]}, "TRANSLATION_FAILED", 3),
])
async def test_translation_error_policy(tmp_path, provider, monkeypatch, failure, code, attempts):
    delays = []
    requests = []

    async def record_sleep(delay):
        delays.append(delay)

    def handler(request):
        requests.append(request)
        if isinstance(failure, int):
            return httpx.Response(failure, text="invalid response")
        if isinstance(failure, str):
            return httpx.Response(400, json={"error": {"message": failure}})
        if isinstance(failure, dict):
            return httpx.Response(200, json=failure)
        raise failure("connection failed")

    monkeypatch.setattr(llm.asyncio, "sleep", record_sleep)
    with pytest.raises(AppError) as error:
        await translate_one(tmp_path, provider, handler)
    assert error.value.code == code
    assert f"seg-1 after {attempts} attempt" in error.value.message
    assert len(requests) == attempts
    assert delays == ([1.0, 2.0] if attempts == 3 else [])


@pytest.mark.anyio
async def test_only_unsupported_json_mode_retries_without_format(tmp_path, provider):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(400, text="response_format is not supported")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"zh":"你好"}'}}]})

    result = await translate_one(tmp_path, provider, handler)
    assert result["segments"][0]["text"] == "你好"
    assert [body.get("response_format") for body in bodies] == [{"type": "json_object"}, None]


@pytest.mark.anyio
async def test_cancel_during_retry_stops_before_next_request(tmp_path, provider, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx.ReadTimeout("timed out")

    def check_cancel():
        if requests:
            raise TaskCancelledError()

    monkeypatch.setattr(llm, "_RETRY_BASE_DELAY_SECONDS", 0)
    with pytest.raises(TaskCancelledError):
        await translate_one(tmp_path, provider, handler, check_cancel=check_cancel)
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", ["openai", "anthropic", "gemini"])
async def test_connection_probe_classifies_auth_without_retry(provider, protocol):
    provider.protocol = protocol
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(403, text="denied")

    with pytest.raises(AppError) as error:
        await probe_connection(provider, "test", transport=httpx.MockTransport(handler))
    assert error.value.code == "LLM_AUTH_ERROR"
    assert len(requests) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("failure,code", [
    ({"type": "authentication_error"}, "LLM_AUTH_ERROR"),
    ({"code": "insufficient_quota"}, "LLM_QUOTA_EXCEEDED"),
    (httpx.ProxyError, "LLM_NETWORK_ERROR"),
    (httpx.ReadTimeout, "LLM_TIMEOUT"),
])
async def test_probe_reports_provider_and_transport_errors(provider, failure, code):
    def handler(request):
        if isinstance(failure, dict):
            return httpx.Response(400, json={"error": {**failure, "message": "Request rejected"}})
        raise failure("Request failed")

    with pytest.raises(AppError) as error:
        await probe_connection(provider, "test", transport=httpx.MockTransport(handler))
    assert error.value.code == code


@pytest.mark.anyio
async def test_openrouter_sends_attribution_headers_and_other_providers_do_not():
    seen: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), dict(request.headers)))
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-4o-mini"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    transport = httpx.MockTransport(handler)
    or_preset = PRESETS["openrouter"]
    or_provider = LLMProviderConfig(
        id="openrouter-1",
        name=or_preset["name"],
        protocol=or_preset["protocol"],
        preset=or_preset["id"],
        base_url=or_preset["base_url"],
        default_model=or_preset["default_model"],
    )
    models = await discover_models(or_provider, "sk-or-test", transport=transport)
    assert models == ["openai/gpt-4o-mini"]
    probe = await probe_connection(or_provider, "sk-or-test", transport=transport)
    assert probe["ok"] is True

    for method, url, headers in seen:
        assert "openrouter.ai" in url
        assert headers.get("http-referer") == llm.OPENROUTER_APP_HEADERS["HTTP-Referer"]
        assert headers.get("x-title") == llm.OPENROUTER_APP_HEADERS["X-Title"]

    seen.clear()
    other_provider = LLMProviderConfig(
        id="deepseek-1",
        name="DeepSeek",
        protocol="openai",
        preset="deepseek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
    )
    await discover_models(other_provider, "sk-ds-test", transport=transport)
    await probe_connection(other_provider, "sk-ds-test", transport=transport)
    for _, _, headers in seen:
        assert "http-referer" not in headers
        assert "x-title" not in headers

    seen.clear()
    repurposed_preset = LLMProviderConfig(
        id="openrouter-repurposed",
        name="Custom Proxy",
        protocol="openai",
        preset="openrouter",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
    )
    await discover_models(repurposed_preset, "sk-ds-test", transport=transport)
    await probe_connection(repurposed_preset, "sk-ds-test", transport=transport)
    for _, _, headers in seen:
        assert "http-referer" not in headers
        assert "x-title" not in headers

    seen.clear()
    custom_openrouter = LLMProviderConfig(
        id="custom-or",
        name="Custom OpenRouter",
        protocol="openai",
        preset="custom",
        base_url="https://api.openrouter.ai/api/v1",
        default_model="openai/gpt-4o-mini",
    )
    await discover_models(custom_openrouter, "sk-or-test", transport=transport)
    await probe_connection(custom_openrouter, "sk-or-test", transport=transport)
    for _, _, headers in seen:
        assert headers.get("http-referer") == llm.OPENROUTER_APP_HEADERS["HTTP-Referer"]
        assert headers.get("x-title") == llm.OPENROUTER_APP_HEADERS["X-Title"]


@pytest.mark.parametrize("url,expected", [
    ("https://openrouter.ai/api/v1", True),
    ("https://api.openrouter.ai/api/v1", True),
    ("https://evil-openrouter.ai/v1", False),
    ("https://openrouter.ai.evil.com/v1", False),
    ("https://openrouter.ai@evil.com/v1", False),
    ("https://evil.com/openrouter.ai/v1", False),
    ("ftp://openrouter.ai/api/v1", False),
])
def test_openrouter_attribution_headers_enforce_strict_hostname(url: str, expected: bool):
    headers = llm.openrouter_attribution_headers(url)
    assert bool(headers) is expected


@pytest.mark.anyio
@pytest.mark.parametrize("wrong_payload", [
    '{"en": "Hello"}',
    '{"ja": "こんにちは"}',
    '{"text": "你好"}',
])
async def test_translation_rejects_wrong_language_json_key(tmp_path, provider, monkeypatch, wrong_payload):
    monkeypatch.setattr(llm, "_RETRY_BASE_DELAY_SECONDS", 0)
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": wrong_payload}}]})

    with pytest.raises(AppError) as error:
        await translate_one(tmp_path, provider, handler)
    assert error.value.code == "TRANSLATION_FAILED"
    assert calls == 3


@pytest.mark.anyio
@pytest.mark.parametrize("accepted_key", ["zh", "ZH", "Simplified Chinese"])
async def test_translation_accepts_case_insensitive_code_or_language_name(tmp_path, provider, accepted_key):
    def handler(_request):
        content = json.dumps({accepted_key: "你好"}, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    result = await translate_one(tmp_path, provider, handler)
    assert result["segments"][0]["text"] == "你好"


def test_openai_preset_uses_supported_models():
    preset = PRESETS["openai"]
    assert preset["default_model"] == "gpt-6-luna"
    assert preset["models"] == ["gpt-6-luna"]
    assert OPENAI_IMAGE_MODEL_PRESETS == ["gpt-image-2.6-sunburst", "gpt-image-2.6-flare"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "base_url,model,expected",
    [
        ("https://api.openai.com/v1", "gpt-6-luna",
         {"reasoning_effort": "none", "max_completion_tokens": 16}),
        ("https://api.example.com/v1", "gpt-6-luna", {"max_tokens": 16}),
        ("https://api.openai.com/v1", "custom-model", {"max_tokens": 16}),
    ],
)
async def test_gpt6_official_openai_probe_params(base_url, model, expected):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    provider = LLMProviderConfig(
        id="p", name="P", protocol="openai", preset="openai",
        base_url=base_url, default_model=model,
    )
    probe = await probe_connection(provider, "sk-test", transport=httpx.MockTransport(handler))
    assert probe["ok"] is True
    for key, value in expected.items():
        assert seen[0][key] == value
    assert ("max_tokens" in seen[0]) == ("max_tokens" in expected)
    assert ("reasoning_effort" in seen[0]) == ("reasoning_effort" in expected)
