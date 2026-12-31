"""Local Whisper ASR preserving provider segments and word timestamps."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from ..paths import data_directory
from . import qwen_asr
from .audio import audio_info
from .errors import ApiError
from .segments import normalize_asr_result
from .steps import Completed, StageContext
from .worker_protocol import decode_worker_error

MODEL_NAMES = (
    "tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
    "large-v1", "large-v2", "large-v3", "large-v3-turbo", "large", "turbo",
)


def model_directory() -> Path:
    configured = os.getenv("YOUDUB_WHISPER_MODELS_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else data_directory() / "models" / "whisper"


def available_models() -> list[str]:
    """Report checkpoint file metadata without importing/loading Whisper."""
    root = model_directory()
    return [name for name in MODEL_NAMES if (root / f"{name}.pt").is_file()
            and (root / f"{name}.pt").stat().st_size > 0]


def _invalid(message: str) -> ApiError:
    return ApiError(502, "INVALID_PROVIDER_RESULT", message, stage="asr", action="retry")


def run(context: StageContext, progress: Callable[[float | None, str], None]) -> Completed:
    from .media import run_media

    context.check_cancel()
    selected = context.config.asr
    if selected.adapter == "sensevoice":
        from . import sensevoice

        return sensevoice.run(context, progress)
    if selected.adapter == "qwen_asr":
        return qwen_asr.run(context, progress)
    if selected.adapter != "whisper" or selected.device == "remote":
        raise ApiError(422, "INVALID_CONFIG", "ASR requires a local Whisper or Qwen3-ASR model and device.",
                       field="asr", stage="asr")
    if selected.model not in MODEL_NAMES:
        raise ApiError(503, "MODEL_NOT_READY", "The selected Whisper model is not supported.",
                       field="asr.model", stage="asr")
    checkpoint = model_directory() / f"{selected.model}.pt"
    if not checkpoint.is_file() or checkpoint.stat().st_size == 0:
        raise ApiError(503, "MODEL_NOT_READY", "The selected local Whisper checkpoint is missing or empty.",
                       field="asr.model", stage="asr")
    if selected.model.endswith(".en") and context.config.source_language not in {"auto", "en"}:
        raise ApiError(422, "UNSUPPORTED_LANGUAGE", "This Whisper checkpoint only supports English.",
                       field="source_language", stage="asr")
    audio = context.input_files.get("vocals", context.input_files.get("source_audio"))
    if audio is None or not audio.is_file() or audio.stat().st_size == 0:
        raise ApiError(500, "INPUT_MISSING", "The ASR input audio is missing or empty.", stage="asr")
    audio_info(audio, stage="asr")

    context.work_dir.mkdir(parents=True, exist_ok=True)
    raw_path = context.work_dir / "asr_raw.json"
    transcript_path = context.work_dir / "transcript.json"
    progress(None, "Transcribing source audio with Whisper")
    result = run_media(
        [sys.executable, str(Path(__file__).with_name("asr_process.py")),
         "--model-path", str(checkpoint.resolve()), "--audio-path", str(audio.resolve()),
         "--output-path", str(raw_path.resolve()), "--device", selected.device,
         "--language", context.config.source_language,
         *(["--initial-prompt", selected.initial_prompt] if selected.initial_prompt else [])],
        check_cancel=context.check_cancel,
    )
    if result.returncode != 0:
        raise decode_worker_error(
            result.stderr,
            result.returncode,
            process_name="Whisper process",
            stage="asr",
        ) from RuntimeError(result.stderr)
    if not raw_path.is_file() or raw_path.stat().st_size == 0:
        raise ApiError(500, "STAGE_OUTPUT_MISSING", "Whisper did not write the raw transcription.", stage="asr")
    try:
        raw_result = json.loads(raw_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise _invalid("Whisper wrote invalid transcription JSON.") from exc
    transcript = normalize_asr_result(raw_result)
    context.check_cancel()
    transcript_path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
    progress(1.0, "Source transcription is ready")
    return Completed(output_files={"asr_raw": raw_path, "transcript": transcript_path})
