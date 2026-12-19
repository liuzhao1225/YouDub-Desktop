"""Shared child-worker IPC helpers (JSON stderr errors, stdout progress, memory release).

Kept stdlib-only at module import time so standalone ``*_process.py`` scripts can import it
directly by path without pulling in server or Pydantic dependencies.
"""

from __future__ import annotations

import gc
import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .errors import ApiError

DEFAULT_WORKER_ERROR_CODES = frozenset({"MODEL_NOT_READY", "INPUT_MISSING", "INVALID_PROVIDER_RESULT"})


def emit_worker_error(code: str, message: str, field: str | None = None) -> int:
    """Emit a single terminal JSON error line to stderr and return exit code 1."""
    payload: dict[str, Any] = {"code": code, "message": message}
    if field is not None:
        payload["field"] = field
    print(json.dumps(payload), file=sys.stderr)
    return 1


def decode_worker_error(
    stderr: str,
    returncode: int,
    *,
    process_name: str,
    stage: str,
    known_codes: frozenset[str] = DEFAULT_WORKER_ERROR_CODES,
    include_stderr_tail: bool = False,
) -> ApiError:
    """Decode the terminal JSON error line emitted by a child worker into an ApiError."""
    from .errors import ApiError

    try:
        error = json.loads(stderr.strip().splitlines()[-1])
    except (ValueError, IndexError):
        error = {}
    if (
        not isinstance(error, dict)
        or error.get("code") not in known_codes
        or not isinstance(error.get("message"), str)
    ):
        suffix = f": {stderr[-1500:]}" if include_stderr_tail and stderr else "."
        error = {
            "code": "WORKER_EXITED",
            "message": f"{process_name} exited with code {returncode}{suffix}",
        }
    status = 503 if error["code"] == "MODEL_NOT_READY" else 502
    return ApiError(
        status,
        error["code"],
        error["message"],
        field=error.get("field"),
        stage=stage,
        action="adjust_settings" if status == 503 else "retry",
    )


def parse_progress_line(line: str) -> dict[str, Any] | None:
    """Parse a JSON object progress line from a child worker's stdout stream."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def release_torch_memory(device: str) -> None:
    """Collect Python garbage and release cached MLX/CUDA/MPS accelerator memory."""
    gc.collect()
    backend = device.partition(":")[0]
    if backend == "mlx":
        mx = sys.modules.get("mlx.core")
        if mx is not None:
            clear_cache = getattr(mx, "clear_cache", None)
            if callable(clear_cache):
                clear_cache()
        return
    torch = sys.modules.get("torch")
    if torch is None:
        return
    if backend == "cuda" and torch.cuda.is_available():
        torch.cuda.empty_cache()
    elif backend == "mps" and torch.backends.mps.is_available():
        torch.mps.empty_cache()
