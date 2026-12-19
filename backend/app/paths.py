"""Local model root, application version, and persisted UTC timestamps shared by workers."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

REPO_OR_RESOURCES_ROOT = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def app_version() -> str:
    """Resolve application version from packaged build.json or workspace package.json."""
    for filename in ("build.json", "package.json"):
        candidate = REPO_OR_RESOURCES_ROOT / filename
        if not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        version = payload.get("version") if isinstance(payload, dict) else None
        if isinstance(version, str) and version.strip():
            return version.strip()
    return "0.0.0"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def data_directory() -> Path:
    configured = os.getenv("YOUDUB_DESKTOP_DATA_DIR", "").strip() or os.getenv("YOUDUB_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "YouDub"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "YouDub"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "youdub"
