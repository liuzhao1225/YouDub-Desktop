"""Application configuration and OS-backed secret storage."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from .errors import AppError

ProtocolKind = Literal["openai", "anthropic", "gemini"]
ImageProtocolKind = Literal["volcengine", "openai", "gemini", "openrouter"]
ThemeMode = Literal["system", "light", "dark"]
UiLanguage = Literal["zh", "en", "ja"]

DEFAULT_VOLCENGINE_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_SEEDREAM_MODEL = "doubao-seedream-5-5-261028"
SEEDREAM_MODEL_PRESETS = [
    "doubao-seedream-5-5-261028",
    "doubao-seedream-5-0-260128",
    "doubao-seedream-4-5-251128",
    "doubao-seedream-4-0-250828",
    "doubao-seededit-3-0-i2i-250628",
]
OPENAI_IMAGE_MODEL_PRESETS = [
    "gpt-image-1.5",
    "gpt-image-1",
    "gpt-image-1-mini",
]
GEMINI_IMAGE_MODEL_PRESETS = [
    "gemini-2.5-flash-image",
    "gemini-3-pro-image-preview",
]
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_IMAGE_MODEL_PRESETS = [
    "bytedance-seed/seedream-5-5",
    "google/gemini-2.5-flash-image",
    "black-forest-labs/flux.2-klein-4b",
]
IMAGE_SECRET_PREFIX = "image:"


class LLMProviderConfig(BaseModel):
    id: str
    name: str
    protocol: ProtocolKind = "openai"
    preset: str = "custom"
    base_url: str = ""
    default_model: str = ""
    models: list[str] = Field(default_factory=list)
    enabled: bool = True


class ImageProviderConfig(BaseModel):
    id: str = "volcengine"
    name: str = "火山方舟 (Seedream)"
    protocol: ImageProtocolKind = "volcengine"
    preset: str = "volcengine"
    base_url: str = DEFAULT_VOLCENGINE_BASE_URL
    default_model: str = DEFAULT_SEEDREAM_MODEL
    models: list[str] = Field(default_factory=lambda: list(SEEDREAM_MODEL_PRESETS))
    enabled: bool = True


def _default_image_providers() -> list[ImageProviderConfig]:
    return [ImageProviderConfig()]


class AppConfig(BaseModel):
    ui_language: UiLanguage = "zh"
    theme: ThemeMode = "system"
    data_dir: str | None = None
    proxy_url: str = ""
    ffmpeg_path: str = ""
    llm_providers: list[LLMProviderConfig] = Field(default_factory=list)
    image_providers: list[ImageProviderConfig] = Field(default_factory=_default_image_providers)


def default_config_dir() -> Path:
    override = os.getenv("YOUDUB_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "YouDub"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "YouDub"
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / "youdub"


def default_data_dir() -> Path:
    override = os.getenv("YOUDUB_DATA_DIR", "").strip() or os.getenv("YOUDUB_DESKTOP_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Movies" / "YouDub").resolve()
    if sys.platform == "win32":
        return (Path.home() / "Videos" / "YouDub").resolve()
    return (Path.home() / "YouDub").resolve()


def _default_providers() -> list[LLMProviderConfig]:
    return [
        LLMProviderConfig(
            id="openai",
            name="DeepSeek / OpenAI",
            protocol="openai",
            preset="deepseek",
            base_url="https://api.deepseek.com/v1",
            default_model="deepseek-chat",
            models=["deepseek-chat", "deepseek-reasoner"],
            enabled=True,
        )
    ]


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        if os.name == "posix":
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def is_loopback_host(base_url: str) -> bool:
    host = (urllib.parse.urlsplit(base_url.strip()).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def provider_requires_api_key(provider: LLMProviderConfig | ImageProviderConfig) -> bool:
    if isinstance(provider, LLMProviderConfig) and provider.preset in {"ollama", "lmstudio"}:
        return False
    return not is_loopback_host(provider.base_url)


def mask_secret(secret: str) -> str:
    value = secret.strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


class SecretStore:
    """Stores provider API keys using Electron safeStorage when present, or 0600 local JSON."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._bridge_url = os.getenv("YOUDUB_SECRETS_BRIDGE_URL", "").strip().rstrip("/")
        self._bridge_token = os.getenv("YOUDUB_SECRETS_TOKEN", "").strip()
        self._raw_sig: tuple[int, int, int] | None = None
        self._raw_cache: dict[str, dict[str, str]] | None = None
        self._plain_cache: dict[str, str] = {}

    def _file_sig(self) -> tuple[int, int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _read_raw(self) -> dict[str, dict[str, str]]:
        sig = self._file_sig()
        if sig is None:
            self._raw_sig = None
            self._raw_cache = {}
            self._plain_cache.clear()
            return {}
        if self._raw_cache is not None and self._raw_sig == sig:
            return self._raw_cache
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._raw_sig = None
            self._raw_cache = None
            self._plain_cache.clear()
            return {}
        parsed = raw if isinstance(raw, dict) else {}
        self._raw_sig = sig
        self._raw_cache = parsed
        self._plain_cache.clear()
        return parsed

    def _encrypt(self, plaintext: str) -> dict[str, str]:
        if self._bridge_url and self._bridge_token:
            try:
                response = httpx.post(
                    f"{self._bridge_url}/encrypt",
                    headers={"Authorization": f"Bearer {self._bridge_token}"},
                    json={"plaintext": plaintext},
                    timeout=3.0,
                )
            except httpx.HTTPError as exc:
                raise AppError(
                    503,
                    "SECRET_STORE_UNAVAILABLE",
                    f"OS secret store bridge is unavailable ({type(exc).__name__}).",
                ) from exc
            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise AppError(
                        503,
                        "SECRET_STORE_UNAVAILABLE",
                        "OS secret store bridge returned an invalid response.",
                    ) from exc
                if isinstance(data, dict) and isinstance(data.get("ciphertext"), str):
                    return {"scheme": "electron-safeStorage", "ciphertext": data["ciphertext"]}
                raise AppError(
                    503,
                    "SECRET_STORE_UNAVAILABLE",
                    "OS secret store bridge returned an invalid ciphertext payload.",
                )
            if response.status_code == 503:
                # Electron explicitly returns 503 when OS encryption is unavailable (e.g. headless Linux).
                return {"scheme": "local-file", "value": base64.b64encode(plaintext.encode("utf-8")).decode("ascii")}
            raise AppError(
                503,
                "SECRET_STORE_UNAVAILABLE",
                f"OS secret store bridge rejected encryption request (HTTP {response.status_code}).",
            )
        return {"scheme": "local-file", "value": base64.b64encode(plaintext.encode("utf-8")).decode("ascii")}

    def _decrypt(self, entry: dict[str, str]) -> str | None:
        scheme = entry.get("scheme")
        if scheme == "electron-safeStorage":
            ciphertext = entry.get("ciphertext", "")
            if not ciphertext or not (self._bridge_url and self._bridge_token):
                return ""
            try:
                response = httpx.post(
                    f"{self._bridge_url}/decrypt",
                    headers={"Authorization": f"Bearer {self._bridge_token}"},
                    json={"ciphertext": ciphertext},
                    timeout=3.0,
                )
                if response.status_code == 200:
                    data = response.json()
                    return data.get("plaintext", "") if isinstance(data, dict) else ""
                return None
            except httpx.HTTPError:
                return None
        if scheme == "local-file":
            encoded = entry.get("value", "")
            if not encoded:
                return ""
            try:
                return base64.b64decode(encoded.encode("ascii")).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return ""
        return ""

    def get(self, provider_id: str) -> str:
        raw = self._read_raw()
        if provider_id in self._plain_cache:
            return self._plain_cache[provider_id]
        entry = raw.get(provider_id)
        if not isinstance(entry, dict):
            self._plain_cache[provider_id] = ""
            return ""
        decrypted = self._decrypt(entry)
        if decrypted is None:
            return ""
        self._plain_cache[provider_id] = decrypted
        return decrypted

    def has(self, provider_id: str) -> bool:
        return bool(self.get(provider_id).strip())

    def set(self, provider_id: str, plaintext: str | None) -> None:
        raw = dict(self._read_raw())
        if plaintext is None or not plaintext.strip():
            raw.pop(provider_id, None)
        else:
            raw[provider_id] = self._encrypt(plaintext.strip())
        _atomic_write_json(self.path, raw)
        self._raw_sig = self._file_sig()
        self._raw_cache = raw
        self._plain_cache.pop(provider_id, None)

    def delete(self, provider_id: str) -> None:
        self.set(provider_id, None)


class SettingsStore:
    """Manages application settings, data directory lifecycle, and LLM provider configs."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = (config_dir or default_config_dir()).expanduser().resolve()
        self.config_path = self.config_dir / "config.json"
        self.secrets = SecretStore(self.config_dir / "secrets.json")
        self._data_path_cache: tuple[str, Path] | None = None
        self._config = self._load()

    def _backup_corrupt_config(self) -> Path | None:
        backup = self.config_path.with_name(f"{self.config_path.name}.corrupt.{int(time.time() * 1000)}")
        try:
            os.replace(self.config_path, backup)
            if os.name == "posix":
                os.chmod(backup, stat.S_IRUSR | stat.S_IWUSR)
            return backup
        except OSError:
            return None

    def _load(self) -> AppConfig:
        env_data_dir = os.getenv("YOUDUB_DATA_DIR", "").strip()
        if self.config_path.is_file():
            try:
                loaded = AppConfig.model_validate_json(self.config_path.read_text(encoding="utf-8"))
                if not loaded.llm_providers:
                    loaded.llm_providers = _default_providers()
                if not loaded.image_providers:
                    loaded.image_providers = _default_image_providers()
                if env_data_dir and not loaded.data_dir:
                    loaded.data_dir = str(Path(env_data_dir).expanduser().resolve())
                return loaded
            except ValueError:
                self._backup_corrupt_config()
            except OSError:
                pass
        config = AppConfig(
            data_dir=str(Path(env_data_dir).expanduser().resolve()) if env_data_dir else None,
            llm_providers=_default_providers(),
            image_providers=_default_image_providers(),
        )
        return config

    def save(self) -> None:
        _atomic_write_json(self.config_path, self._config.model_dump())

    @property
    def config(self) -> AppConfig:
        return self._config

    def data_path(self) -> Path | None:
        raw = self._config.data_dir
        if not raw:
            return None
        cached = self._data_path_cache
        if cached is not None and cached[0] == raw:
            return cached[1]
        resolved = Path(raw).expanduser().resolve()
        self._data_path_cache = (raw, resolved)
        return resolved

    def prepare_data_dir(self, raw_path: str) -> Path:
        candidate_str = raw_path.strip()
        if not candidate_str:
            raise AppError(422, "INVALID_DIRECTORY", "Data directory path is required.")
        candidate = Path(candidate_str).expanduser().resolve()
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            for sub in ("models", "runtime", "tasks", "uploads"):
                (candidate / sub).mkdir(parents=True, exist_ok=True)
            probe = candidate / ".youdub-write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            raise AppError(
                422,
                "DIRECTORY_NOT_WRITABLE",
                f"Cannot write to directory: {candidate} ({exc})",
            ) from exc
        return candidate

    def commit_data_dir(self, candidate: Path) -> Path:
        previous = self._config.data_dir
        self._config.data_dir = str(candidate)
        self._data_path_cache = (self._config.data_dir, candidate)
        try:
            self.save()
        except BaseException:
            self._config.data_dir = previous
            self._data_path_cache = None
            raise
        return candidate

    def configure_data_dir(self, raw_path: str) -> Path:
        candidate = self.prepare_data_dir(raw_path)
        return self.commit_data_dir(candidate)

    YOUTUBE_COOKIES_SECRET_KEY = "youtube_cookies"

    @staticmethod
    def _normalize_netscape_cookies(raw: str) -> str:
        text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            return ""
        valid_lines = 0
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
                continue
            if stripped.count("\t") < 6:
                raise AppError(
                    422,
                    "INVALID_COOKIES",
                    "Expected Netscape HTTP Cookie File format (7 tab-separated columns per cookie line).",
                )
            valid_lines += 1
        if valid_lines == 0:
            raise AppError(
                422,
                "INVALID_COOKIES",
                "No cookie entries found in Netscape HTTP Cookie File.",
            )
        return text + "\n"

    def validate_youtube_cookies(self, youtube_cookies: str | None) -> str | None:
        if youtube_cookies is None:
            return None
        return self._normalize_netscape_cookies(youtube_cookies)

    def update_general(
        self,
        *,
        ui_language: UiLanguage | None = None,
        theme: ThemeMode | None = None,
        data_dir: str | None = None,
        proxy_url: str | None = None,
        ffmpeg_path: str | None = None,
        youtube_cookies: str | None = None,
        clear_youtube_cookies: bool = False,
    ) -> AppConfig:
        normalized_cookies = None if clear_youtube_cookies else self.validate_youtube_cookies(youtube_cookies)
        candidate_dir = self.prepare_data_dir(data_dir) if data_dir is not None else None
        if clear_youtube_cookies:
            self.secrets.delete(self.YOUTUBE_COOKIES_SECRET_KEY)
        elif normalized_cookies is not None:
            if normalized_cookies:
                self.secrets.set(self.YOUTUBE_COOKIES_SECRET_KEY, normalized_cookies)
            else:
                self.secrets.delete(self.YOUTUBE_COOKIES_SECRET_KEY)
        previous = self._config.model_copy(deep=True)
        if ui_language is not None:
            self._config.ui_language = ui_language
        if theme is not None:
            self._config.theme = theme
        if ffmpeg_path is not None:
            self._config.ffmpeg_path = ffmpeg_path.strip()
        if proxy_url is not None:
            self._config.proxy_url = proxy_url.strip()
        if candidate_dir is not None:
            self._config.data_dir = str(candidate_dir)
            self._data_path_cache = (self._config.data_dir, candidate_dir)
        try:
            self.save()
        except BaseException:
            self._config = previous
            self._data_path_cache = None
            raise
        return self._config

    def get_provider(self, provider_id: str) -> LLMProviderConfig | None:
        return next((item for item in self._config.llm_providers if item.id == provider_id), None)

    def upsert_provider(
        self,
        provider: LLMProviderConfig,
        *,
        api_key: str | None = None,
        clear_api_key: bool = False,
    ) -> LLMProviderConfig:
        # Persist secret changes before mutating in-memory provider routing so a
        # failed encryption bridge never pairs a new base_url with an old key.
        if clear_api_key:
            self.secrets.delete(provider.id)
        elif api_key is not None and api_key.strip():
            self.secrets.set(provider.id, api_key)
        previous_list = list(self._config.llm_providers)
        existing = self.get_provider(provider.id)
        if existing is None:
            self._config.llm_providers.append(provider)
        else:
            idx = self._config.llm_providers.index(existing)
            self._config.llm_providers[idx] = provider
        try:
            self.save()
        except BaseException:
            self._config.llm_providers = previous_list
            raise
        return provider

    def delete_provider(self, provider_id: str) -> None:
        before = len(self._config.llm_providers)
        self._config.llm_providers = [p for p in self._config.llm_providers if p.id != provider_id]
        if len(self._config.llm_providers) == before:
            raise AppError(404, "PROVIDER_NOT_FOUND", f"LLM provider {provider_id!r} does not exist.")
        self.secrets.delete(provider_id)
        self.save()

    @staticmethod
    def _build_provider_view(
        provider: LLMProviderConfig | ImageProviderConfig,
        secret: str,
        requires_key: bool,
    ) -> dict[str, object]:
        configured = bool(
            provider.enabled
            and provider.base_url.strip()
            and provider.default_model.strip()
            and (bool(secret) or not requires_key)
        )
        return {
            **provider.model_dump(),
            "requiresApiKey": requires_key,
            "hasApiKey": bool(secret),
            "apiKeyHint": mask_secret(secret),
            "available": configured,
            "unavailableReason": None if configured else "Provider connection is not configured.",
        }

    def provider_view(self, provider: LLMProviderConfig) -> dict[str, object]:
        secret = self.secrets.get(provider.id)
        return self._build_provider_view(provider, secret, provider_requires_api_key(provider))

    @staticmethod
    def image_secret_key(provider_id: str) -> str:
        return f"{IMAGE_SECRET_PREFIX}{provider_id}"

    def get_image_provider(self, provider_id: str) -> ImageProviderConfig | None:
        return next((item for item in self._config.image_providers if item.id == provider_id), None)

    def get_image_api_key(self, provider_id: str) -> str:
        return self.secrets.get(self.image_secret_key(provider_id))

    def upsert_image_provider(
        self,
        provider: ImageProviderConfig,
        *,
        api_key: str | None = None,
        clear_api_key: bool = False,
    ) -> ImageProviderConfig:
        secret_key = self.image_secret_key(provider.id)
        if clear_api_key:
            self.secrets.delete(secret_key)
        elif api_key is not None and api_key.strip():
            self.secrets.set(secret_key, api_key)
        previous_list = list(self._config.image_providers)
        existing = self.get_image_provider(provider.id)
        if existing is None:
            self._config.image_providers.append(provider)
        else:
            idx = self._config.image_providers.index(existing)
            self._config.image_providers[idx] = provider
        try:
            self.save()
        except BaseException:
            self._config.image_providers = previous_list
            raise
        return provider

    def delete_image_provider(self, provider_id: str) -> None:
        if len(self._config.image_providers) <= 1:
            raise AppError(400, "LAST_PROVIDER", "At least one image provider must remain configured.")
        before = len(self._config.image_providers)
        self._config.image_providers = [p for p in self._config.image_providers if p.id != provider_id]
        if len(self._config.image_providers) == before:
            raise AppError(404, "PROVIDER_NOT_FOUND", f"Image provider {provider_id!r} does not exist.")
        self.secrets.delete(self.image_secret_key(provider_id))
        self.save()

    def image_provider_view(self, provider: ImageProviderConfig) -> dict[str, object]:
        secret = self.get_image_api_key(provider.id)
        return self._build_provider_view(provider, secret, provider_requires_api_key(provider))

    def settings_view(self) -> dict[str, object]:
        return {
            "ui_language": self._config.ui_language,
            "theme": self._config.theme,
            "data_dir": self._config.data_dir,
            "default_data_dir": str(default_data_dir()),
            "proxy_url": self._config.proxy_url,
            "ffmpeg_path": self._config.ffmpeg_path,
            "has_youtube_cookies": self.secrets.has(self.YOUTUBE_COOKIES_SECRET_KEY),
            "llm_providers": [self.provider_view(p) for p in self._config.llm_providers],
            "image_providers": [self.image_provider_view(p) for p in self._config.image_providers],
        }
