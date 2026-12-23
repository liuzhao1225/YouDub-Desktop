"""Multi-protocol LLM client (OpenAI, Anthropic, Gemini) and #196 structured subtitle translation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import urllib.parse
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx

from .errors import AppError
from .settings import LLMProviderConfig, is_loopback_host, provider_requires_api_key

_COMPLETION_TIMEOUT = 180.0
_RETRY_BASE_DELAY_SECONDS = 1.0
_TRANSLATION_ATTEMPTS = 3
_RETRYABLE_ERRORS = {
    "LLM_TIMEOUT", "LLM_NETWORK_ERROR", "LLM_QUOTA_EXCEEDED", "LLM_REQUEST_FAILED", "INVALID_PROVIDER_RESULT",
}

PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "requires_api_key": True,
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-6-luna",
        "models": ["gpt-6-luna"],
        "requires_api_key": True,
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-4-20250514",
        "models": ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"],
        "requires_api_key": True,
    },
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "default_model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "requires_api_key": True,
    },
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "openai/gpt-4o-mini",
        "models": ["openai/gpt-4o-mini", "deepseek/deepseek-chat-v3-0324"],
        "requires_api_key": True,
    },
    "siliconflow": {
        "id": "siliconflow",
        "name": "SiliconFlow",
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "deepseek-ai/DeepSeek-V3",
        "models": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct"],
        "requires_api_key": True,
    },
    "dashscope": {
        "id": "dashscope",
        "name": "DashScope",
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
        "requires_api_key": True,
    },
    "zhipu": {
        "id": "zhipu",
        "name": "Zhipu",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
        "models": ["glm-4-plus", "glm-4-air"],
        "requires_api_key": True,
    },
    "moonshot": {
        "id": "moonshot",
        "name": "Moonshot",
        "protocol": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k"],
        "requires_api_key": True,
    },
    "modelbest": {
        "id": "modelbest",
        "name": "ModelBest (面壁智能)",
        "protocol": "openai",
        "base_url": "https://api.modelbest.cn/v1",
        "default_model": "MiniCPM5-2B",
        "models": ["MiniCPM5-2B", "MiniCPM5-1B"],
        "requires_api_key": True,
    },
    "ollama": {
        "id": "ollama",
        "name": "Ollama (Local)",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:14b",
        "models": [],
        "requires_api_key": False,
    },
    "lmstudio": {
        "id": "lmstudio",
        "name": "LM Studio",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:1234/v1",
        "default_model": "",
        "models": [],
        "requires_api_key": False,
    },
    "custom": {
        "id": "custom",
        "name": "Custom",
        "protocol": "openai",
        "base_url": "",
        "default_model": "",
        "models": [],
        "requires_api_key": True,
    },
}

CHINESE_SUBTITLE_PUNCTUATION_RULES = """\
使用中文标点（，。！？；：“”『』（）；破折号(——)被**禁止**，改用括号或逗号分句；省略号用…）。
冒号后如接列表或解释，按中文习惯断句；引号统一用“”，保持全文风格一致。
对于长句，使用逗号进行更详细的分句。
必须使用标点。"""

LANGUAGE_NAMES = {
    "zh": "Simplified Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "auto": "Auto-detected language",
}


OPENROUTER_APP_HEADERS: dict[str, str] = {
    "HTTP-Referer": "https://github.com/liuzhao1225/YouDub-Desktop",
    "X-Title": "YouDub Desktop",
}


def _is_openrouter_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _is_official_openai_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    return (parsed.hostname or "").lower() == "api.openai.com"


def openrouter_attribution_headers(base_url: str) -> dict[str, str]:
    if _is_openrouter_url(base_url):
        return dict(OPENROUTER_APP_HEADERS)
    return {}


def build_http_client(
    base_url: str,
    *,
    proxy_url: str = "",
    timeout: float = _COMPLETION_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    local = is_loopback_host(base_url)
    proxy = None if local else proxy_url.strip() or None
    try:
        return httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(connect=20.0, read=timeout, write=30.0, pool=20.0),
            trust_env=not local and proxy is None,
            transport=transport,
        )
    except (ValueError, httpx.InvalidURL, ImportError, OSError) as exc:
        # HTTPX may include proxy credentials in configuration exceptions.
        raise AppError(502, "LLM_NETWORK_ERROR", f"Check proxy and TLS settings ({type(exc).__name__}).") from None


def _normalize_openai_base(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


def _normalize_anthropic_base(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    for suffix in ("/v1/messages", "/v1/models", "/messages"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def _normalize_gemini_base(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/v1beta"):
        base = base[:-7]
    return base


def extract_http_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and err.get("message"):
                # Providers may identify auth or quota failures only in code/type.
                return " ".join(str(err[key]) for key in ("type", "code", "message") if err.get(key))
            if isinstance(err, str) and err:
                return err
            if payload.get("message"):
                return str(payload["message"])
    except ValueError:
        pass
    text = response.text.strip()
    return text[:400] or f"HTTP {response.status_code}"


def _completion_data(response: httpx.Response) -> dict[str, Any]:
    status = response.status_code
    if status >= 400:
        message = extract_http_error_message(response)
        if status in (401, 403):
            code = "LLM_AUTH_ERROR"
        elif status == 429 or re.search(
            r"quota|rate[ _-]*limit|too many requests|insufficient[ _-]*(balance|credit)", message, re.I
        ):
            code = "LLM_QUOTA_EXCEEDED"
        elif re.search(
            r"(invalid|incorrect)[ _-]*api[ _-]*key|api[ _-]*key[ _-]*invalid|authentication[ _-]*(fail|error)|unauthorized",
            message, re.I,
        ):
            code = "LLM_AUTH_ERROR"
        elif status < 500:
            code = "TRANSLATION_FAILED"
        else:
            code = "LLM_REQUEST_FAILED"
        raise AppError(502, code, f"HTTP {status}: {message}" if response.content else message)

    try:
        data = response.json()
    except ValueError as exc:
        raise AppError(502, "INVALID_PROVIDER_RESULT", "Expected JSON from the model provider.") from exc
    if not isinstance(data, dict):
        raise AppError(502, "INVALID_PROVIDER_RESULT", "Expected an object from the model provider.")
    return data


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = raw.strip()
    fenced = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(f"Expected JSON object in model output: {raw[:200]}")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Expected top-level JSON object from model.")
    return parsed


def _extract_translated_text(parsed: dict[str, Any], target_language: str) -> str:
    """Require the requested target language key (exact code, case-insensitive code, or language name)."""
    candidate = parsed.get(target_language)
    if candidate is None:
        clean_target = target_language.strip()
        accepted = {clean_target.casefold()}
        lang_name = LANGUAGE_NAMES.get(clean_target) or LANGUAGE_NAMES.get(clean_target.lower())
        if lang_name:
            accepted.add(lang_name.casefold())
        for key, value in parsed.items():
            if isinstance(key, str) and key.strip().casefold() in accepted:
                candidate = value
                break
    if not isinstance(candidate, str) or not candidate.strip():
        raise ValueError(f"Missing translated string for {target_language!r}: {json.dumps(parsed, ensure_ascii=False)[:200]}")
    return candidate.strip()


async def _complete_chat_with_client(
    client: httpx.AsyncClient,
    provider: LLMProviderConfig,
    api_key: str,
    *,
    system: str,
    messages: list[dict[str, str]],
    chosen_model: str,
    json_mode: bool = False,
    max_tokens: int | None = None,
) -> str:
    if provider.protocol == "openai":
        base = _normalize_openai_base(provider.base_url)
        headers = {"Content-Type": "application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        headers.update(openrouter_attribution_headers(provider.base_url))
        openai_messages = [{"role": "system", "content": system}, *messages] if system else list(messages)
        body: dict[str, Any] = {
            "model": chosen_model,
            "messages": openai_messages,
            "temperature": 0.2,
        }
        # GPT-6 models on the official API reject max_tokens and reject a
        # non-default temperature while reasoning; reasoning_effort="none"
        # is OpenAI's recommended starting point for GPT-4.x workloads.
        if _is_official_openai_url(provider.base_url) and chosen_model.startswith("gpt-6"):
            body["reasoning_effort"] = "none"
            if max_tokens:
                body["max_completion_tokens"] = max_tokens
        elif max_tokens:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        response = await client.post(f"{base}/chat/completions", headers=headers, json=body)
        if response.status_code == 400 and json_mode:
            message = extract_http_error_message(response).lower()
            if re.search(r"response_format|json_object|json mode", message) and re.search(
                r"unsupported|not support|doesn't support|unknown parameter|unrecognized", message
            ):
                body.pop("response_format")
                response = await client.post(f"{base}/chat/completions", headers=headers, json=body)
        data = _completion_data(response)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AppError(502, "INVALID_PROVIDER_RESULT", "OpenAI-compatible response lacked message content.") from exc
        return str(content)

    if provider.protocol == "anthropic":
        base = _normalize_anthropic_base(provider.base_url)
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key.strip(),
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": chosen_model,
            "max_tokens": max_tokens or 2048,
            "messages": messages,
        }
        if system:
            body["system"] = system
        response = await client.post(f"{base}/v1/messages", headers=headers, json=body)
        data = _completion_data(response)
        blocks = data.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise AppError(502, "INVALID_PROVIDER_RESULT", "Anthropic response contained no content blocks.")
        text_parts = [str(block.get("text", "")) for block in blocks if isinstance(block, dict) and block.get("type") == "text"]
        return "".join(text_parts)

    if provider.protocol == "gemini":
        base = _normalize_gemini_base(provider.base_url)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key.strip(),
        }
        contents = [
            {
                "role": "model" if msg["role"] == "assistant" else "user",
                "parts": [{"text": msg["content"]}],
            }
            for msg in messages
        ]
        generation_config: dict[str, Any] = {"temperature": 0.2}
        if max_tokens:
            generation_config["maxOutputTokens"] = max_tokens
        if json_mode:
            generation_config["responseMimeType"] = "application/json"
        body = {"contents": contents, "generationConfig": generation_config}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        model_path = chosen_model.removeprefix("models/")
        response = await client.post(
            f"{base}/v1beta/models/{model_path}:generateContent",
            headers=headers,
            json=body,
        )
        data = _completion_data(response)
        try:
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict))
        except (KeyError, IndexError, TypeError) as exc:
            raise AppError(502, "INVALID_PROVIDER_RESULT", "Gemini response contained no candidate text.") from exc

    raise AppError(422, "UNSUPPORTED_PROTOCOL", f"Unsupported protocol: {provider.protocol}")


async def complete_chat(
    provider: LLMProviderConfig,
    api_key: str,
    *,
    system: str,
    messages: list[dict[str, str]],
    model: str | None = None,
    json_mode: bool = False,
    max_tokens: int | None = None,
    proxy_url: str = "",
    timeout: float = _COMPLETION_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
) -> str:
    """Execute one chat completion across OpenAI, Anthropic, or Gemini protocols."""
    chosen_model = (model or provider.default_model).strip()
    if not provider.base_url.strip() or not chosen_model:
        raise AppError(422, "PROVIDER_NOT_CONFIGURED", "LLM base URL and model must be configured.")
    requires_key = provider_requires_api_key(provider)
    if requires_key and not api_key.strip():
        raise AppError(422, "PROVIDER_NOT_CONFIGURED", f"API key is missing for provider {provider.name}.")

    context = nullcontext(client) if client is not None else build_http_client(
        provider.base_url, proxy_url=proxy_url, timeout=timeout, transport=transport
    )
    try:
        async with context as active_client:
            return await _complete_chat_with_client(
                active_client,
                provider,
                api_key,
                system=system,
                messages=messages,
                chosen_model=chosen_model,
                json_mode=json_mode,
                max_tokens=max_tokens,
            )
    except httpx.TimeoutException as exc:
        raise AppError(502, "LLM_TIMEOUT", f"{type(exc).__name__}: {exc}") from exc
    except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError) as exc:
        raise AppError(502, "LLM_NETWORK_ERROR", f"{type(exc).__name__}: {exc}") from exc


async def discover_models(
    provider: LLMProviderConfig,
    api_key: str,
    *,
    proxy_url: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[str]:
    """Query the provider's model list endpoint using its native protocol."""
    if not provider.base_url.strip():
        raise AppError(422, "PROVIDER_NOT_CONFIGURED", "Base URL is required before fetching models.")
    async with build_http_client(provider.base_url, proxy_url=proxy_url, timeout=20.0, transport=transport) as client:
        if provider.protocol == "openai":
            base = _normalize_openai_base(provider.base_url)
            headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
            headers.update(openrouter_attribution_headers(provider.base_url))
            response = await client.get(f"{base}/models", headers=headers)
            if response.status_code >= 400:
                raise AppError(502, "LLM_REQUEST_FAILED", extract_http_error_message(response))
            data = response.json()
            items = data.get("data") if isinstance(data, dict) else []
            return sorted({str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")})

        if provider.protocol == "anthropic":
            base = _normalize_anthropic_base(provider.base_url)
            headers = {
                "x-api-key": api_key.strip(),
                "anthropic-version": "2023-06-01",
            }
            response = await client.get(f"{base}/v1/models", headers=headers)
            if response.status_code >= 400:
                raise AppError(502, "LLM_REQUEST_FAILED", extract_http_error_message(response))
            data = response.json()
            items = data.get("data") if isinstance(data, dict) else []
            return sorted({str(item["id"]) for item in items if isinstance(item, dict) and item.get("id")})

        if provider.protocol == "gemini":
            base = _normalize_gemini_base(provider.base_url)
            headers = {"x-goog-api-key": api_key.strip()}
            response = await client.get(f"{base}/v1beta/models", headers=headers)
            if response.status_code >= 400:
                raise AppError(502, "LLM_REQUEST_FAILED", extract_http_error_message(response))
            data = response.json()
            items = data.get("models") if isinstance(data, dict) else []
            return sorted(
                {str(item["name"]).removeprefix("models/") for item in items if isinstance(item, dict) and item.get("name")}
            )

    raise AppError(422, "UNSUPPORTED_PROTOCOL", f"Unsupported protocol: {provider.protocol}")


async def probe_connection(
    provider: LLMProviderConfig,
    api_key: str,
    *,
    proxy_url: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run a tiny completion probe to verify endpoint, key, and selected model."""
    started = time.monotonic()
    reply = await complete_chat(
        provider,
        api_key,
        system="You are a connectivity check. Reply briefly.",
        messages=[{"role": "user", "content": "Reply with OK."}],
        max_tokens=16,
        timeout=30.0,
        proxy_url=proxy_url,
        transport=transport,
    )
    latency_ms = round((time.monotonic() - started) * 1000)
    return {
        "ok": True,
        "latencyMs": latency_ms,
        "model": provider.default_model,
        "message": reply.strip()[:120] or "OK",
    }


def _translation_system_prompt(source_language: str, target_language: str, source_texts: list[str]) -> str:
    src_name = LANGUAGE_NAMES.get(source_language, source_language)
    tgt_name = LANGUAGE_NAMES.get(target_language, target_language)
    transcript_json = json.dumps(source_texts, ensure_ascii=False)
    lines = [
        f"You are an expert video subtitle translator. Translate spoken lines from {src_name} ({source_language}) into {tgt_name} ({target_language}).",
        "Complete full source transcript for context:",
        transcript_json,
        "",
        "Task rules:",
        f"- In each turn, the user gives one line formatted as JSON {{\"{source_language}\": \"...\"}}.",
        f"- Return ONLY a single valid JSON object formatted as {{\"{target_language}\": \"...\"}}.",
        "- Preserve natural conversational tone, proper nouns, numbers, and terminology consistently across the video.",
        "- Never omit or summarize content, and never output explanations or markdown.",
    ]
    if target_language.split("-", 1)[0].lower() == "zh":
        lines.extend(["", "Chinese punctuation rules:", CHINESE_SUBTITLE_PUNCTUATION_RULES])
    return "\n".join(lines)


async def translate_transcript(
    transcript: dict[str, Any],
    *,
    source_language: str,
    target_language: str,
    provider: LLMProviderConfig,
    api_key: str,
    checkpoint_root: Path,
    model: str | None = None,
    max_completion_tokens: int | None = None,
    proxy_url: str = "",
    timeout: float = _COMPLETION_TIMEOUT,
    on_progress: Callable[[float | None, str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    check_cancel: Callable[[], None] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Translate a transcript one sentence at a time with rolling context & checkpoints (#196)."""
    segments = transcript.get("segments")
    if not isinstance(segments, list) or not segments:
        raise AppError(422, "INVALID_TRANSCRIPT", "Transcript contains no segments to translate.")
    effective_source = transcript.get("detected_language") or source_language
    if effective_source == "auto":
        effective_source = "en"
    chosen_model = (model or provider.default_model).strip()
    source_texts = [str(seg["text"]) for seg in segments]

    digest_input = json.dumps(
        {
            "provider": provider.id,
            "model": chosen_model,
            "source": effective_source,
            "target": target_language,
            "segments": [{"id": seg["id"], "text": seg["text"]} for seg in segments],
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    run_hash = hashlib.sha256(digest_input).hexdigest()[:24]
    checkpoint_dir = checkpoint_root / "translation-progress" / run_hash
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    system_prompt = _translation_system_prompt(effective_source, target_language, source_texts)
    history: list[dict[str, str]] = []
    translated_segments: list[dict[str, str]] = []
    total = len(segments)
    max_history_messages = 60  # 30 prior sentence pairs kept in rolling context window

    async with build_http_client(provider.base_url, proxy_url=proxy_url, timeout=timeout, transport=transport) as client:
        for index, segment in enumerate(segments, start=1):
            if check_cancel is not None:
                check_cancel()
            seg_id = str(segment["id"])
            src_text = str(segment["text"])
            user_payload = json.dumps({effective_source: src_text}, ensure_ascii=False)
            cp_file = checkpoint_dir / f"{index:06d}.json"

            translated_text: str | None = None
            if cp_file.is_file():
                try:
                    cp = json.loads(cp_file.read_text(encoding="utf-8"))
                    if cp.get("segment_id") == seg_id and isinstance(cp.get("text"), str) and cp["text"].strip():
                        translated_text = cp["text"]
                except (OSError, ValueError):
                    translated_text = None

            if translated_text is None:
                for attempt in range(1, _TRANSLATION_ATTEMPTS + 1):
                    if check_cancel is not None:
                        check_cancel()
                    try:
                        window = history[-max_history_messages:]
                        raw_reply = await complete_chat(
                            provider,
                            api_key,
                            system=system_prompt,
                            messages=[*window, {"role": "user", "content": user_payload}],
                            model=chosen_model,
                            json_mode=True,
                            max_tokens=max_completion_tokens,
                            timeout=timeout,
                            proxy_url=proxy_url,
                            transport=transport,
                            client=client,
                        )
                        parsed = _extract_json_object(raw_reply)
                        translated_text = _extract_translated_text(parsed, target_language)
                        break
                    except (AppError, ValueError) as exc:
                        code = exc.code if isinstance(exc, AppError) else "INVALID_PROVIDER_RESULT"
                        if code in _RETRYABLE_ERRORS and attempt < _TRANSLATION_ATTEMPTS:
                            await asyncio.sleep(_RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1))
                            continue
                        if code in {"LLM_REQUEST_FAILED", "INVALID_PROVIDER_RESULT"}:
                            code = "TRANSLATION_FAILED"
                        attempts = "1 attempt" if attempt == 1 else f"{attempt} attempts"
                        raise AppError(
                            exc.status_code if isinstance(exc, AppError) else 502,
                            code,
                            f"Failed translating segment {seg_id} after {attempts}: {exc}",
                        ) from exc

                cp_tmp = checkpoint_dir / f".{index:06d}.tmp"
                cp_tmp.write_text(
                    json.dumps({"segment_id": seg_id, "text": translated_text}, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.replace(cp_tmp, cp_file)

            history.append({"role": "user", "content": user_payload})
            history.append({"role": "assistant", "content": json.dumps({target_language: translated_text}, ensure_ascii=False)})
            translated_segments.append({"segment_id": seg_id, "text": translated_text})
            if on_progress is not None:
                on_progress(index / total, f"Translated {index}/{total}")
            if on_log is not None:
                on_log(f"[translate] ({index}/{total}) {seg_id}: {translated_text}")

    return {
        "source_language": effective_source,
        "target_language": target_language,
        "segments": translated_segments,
    }
