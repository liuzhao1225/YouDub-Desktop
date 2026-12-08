"""Local Qwen3-ASR transcription with bounded silence chunking and optional Qwen3-ForcedAligner word timestamps."""

from __future__ import annotations

import json
import math
import os
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from .audio import audio_info
from .errors import ApiError
from .steps import Completed, StageContext
from ..paths import data_directory

MODEL_NAMES = (
    "Qwen3-ASR-0.6B-hf",
    "Qwen3-ASR-1.7B-hf",
)

REQUIRED_FILES = (
    "chat_template.jinja",
    "config.json",
    "generation_config.json",
    "model.safetensors",
    "processor_config.json",
    "tokenizer.json",
    "tokenizer_config.json",
)

# Map Qwen3-ASR output language names to ISO 639-1 codes used across YouDub.
LANGUAGE_NAME_TO_CODE: dict[str, str] = {
    "arabic": "ar",
    "cantonese": "zh",
    "chinese": "zh",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "filipino": "fil",
    "finnish": "fi",
    "french": "fr",
    "german": "de",
    "greek": "el",
    "hindi": "hi",
    "hungarian": "hu",
    "indonesian": "id",
    "italian": "it",
    "japanese": "ja",
    "korean": "ko",
    "macedonian": "mk",
    "malay": "ms",
    "persian": "fa",
    "polish": "pl",
    "portuguese": "pt",
    "romanian": "ro",
    "russian": "ru",
    "spanish": "es",
    "swedish": "sv",
    "thai": "th",
    "turkish": "tr",
    "vietnamese": "vi",
}


def model_directory() -> Path:
    configured = os.getenv("YOUDUB_QWEN_ASR_MODELS_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else data_directory() / "models" / "qwen3-asr"


def _has_required_files(root: Path) -> bool:
    return root.is_dir() and all((root / name).is_file() and (root / name).stat().st_size > 0 for name in REQUIRED_FILES)


def model_path(model_name: str) -> Path:
    root = model_directory()
    candidate = root / model_name
    if candidate.is_dir():
        return candidate
    if _has_required_files(root) and root.name == model_name:
        return root
    return candidate


def available_models() -> list[str]:
    """Report ready local Qwen3-ASR model directories without importing Torch or Transformers."""
    return [name for name in MODEL_NAMES if _has_required_files(model_path(name))]


def map_language_to_iso(language: str | None) -> str | None:
    if not language or not isinstance(language, str):
        return None
    cleaned = language.strip().lower()
    if not cleaned or cleaned == "none":
        return None
    if cleaned in LANGUAGE_NAME_TO_CODE:
        return LANGUAGE_NAME_TO_CODE[cleaned]
    if cleaned == "yue":
        return "zh"
    primary = cleaned.replace("_", "-").split("-", 1)[0]
    if primary in set(LANGUAGE_NAME_TO_CODE.values()):
        return primary
    return None


def split_audio_chunks(
    samples: np.ndarray,
    sample_rate: int,
    *,
    target_chunk_s: float = 25.0,
    max_chunk_s: float = 45.0,
    min_chunk_s: float = 3.0,
) -> list[tuple[int, int]]:
    """Split mono audio into contiguous, bounded chunks preferring low-energy silence pauses."""
    total = int(len(samples))
    if total <= 0:
        return []
    max_samples = max(1, int(round(max_chunk_s * sample_rate)))
    if total <= max_samples:
        return [(0, total)]

    target_samples = max(1, int(round(target_chunk_s * sample_rate)))
    min_samples = max(1, int(round(min_chunk_s * sample_rate)))
    hop = max(1, int(round(0.02 * sample_rate)))  # 20 ms analysis frames
    frame_count = max(1, (total + hop - 1) // hop)
    padded_len = frame_count * hop
    if padded_len > total:
        padded = np.pad(samples, (0, padded_len - total))
    else:
        padded = samples
    frames = padded.reshape(frame_count, hop)
    rms = np.sqrt(np.mean(frames.astype(np.float32) ** 2, axis=1))
    silence_threshold = max(1e-4, float(np.percentile(rms, 20)) * 2.5)

    chunks: list[tuple[int, int]] = []
    cursor = 0
    while cursor < total:
        remaining = total - cursor
        if remaining <= max_samples:
            chunks.append((cursor, total))
            break

        win_start = cursor + int(round(target_samples * 0.6))
        win_end = min(total, cursor + max_samples)
        if total - win_end < min_samples and total - min_samples > win_start:
            win_end = total - min_samples

        f_start = max(cursor // hop + 1, win_start // hop)
        f_end = min(frame_count - 1, max(f_start + 1, win_end // hop))
        window_rms = rms[f_start:f_end]
        if window_rms.size == 0:
            cut = min(total, cursor + target_samples)
        else:
            target_frame = min(f_end - 1, max(f_start, (cursor + target_samples) // hop))
            quiet_indices = np.flatnonzero(window_rms <= silence_threshold)
            if quiet_indices.size > 0:
                best_rel = int(quiet_indices[np.argmin(np.abs((f_start + quiet_indices) - target_frame))])
            else:
                best_rel = int(np.argmin(window_rms))
            cut = min(win_end, max(cursor + min_samples, (f_start + best_rel) * hop + hop // 2))

        if cut <= cursor:
            cut = min(total, cursor + target_samples)
        chunks.append((cursor, cut))
        cursor = cut

    return chunks


def _is_cjk_char(char: str) -> bool:
    codepoint = ord(char)
    return (
        (0x4E00 <= codepoint <= 0x9FFF)
        or (0x3400 <= codepoint <= 0x4DBF)
        or (0x20000 <= codepoint <= 0x2A6DF)
        or (0x2A700 <= codepoint <= 0x2B73F)
        or (0x2B740 <= codepoint <= 0x2B81F)
        or (0x2B820 <= codepoint <= 0x2CEAF)
        or (0xF900 <= codepoint <= 0xFAFF)
        or (0x2F800 <= codepoint <= 0x2FA1F)
    )


def _is_kept_char(char: str) -> bool:
    if char == "'":
        return True
    category = unicodedata.category(char)
    return category.startswith("L") or category.startswith("N") or _is_cjk_char(char)


def align_words_to_display_tokens(
    transcript_text: str,
    aligned_words: list[dict[str, Any]],
    *,
    chunk_start_ms: int,
    chunk_duration_ms: int,
) -> list[dict[str, Any]] | None:
    """Re-attach original punctuation and whitespace to Qwen3-ForcedAligner tokens.

    Preserves ``"".join(w["word"] for w in result) == transcript_text`` so downstream
    sentence resegmentation keeps exact punctuation and word boundaries.
    """
    if not transcript_text or not aligned_words or chunk_duration_ms <= 0:
        return None

    text_len = len(transcript_text)
    spans: list[tuple[int, int, float, float]] = []
    pos = 0
    for item in aligned_words:
        token = item.get("text")
        start_s = item.get("start_time")
        end_s = item.get("end_time")
        if (
            not isinstance(token, str)
            or not token
            or type(start_s) not in {int, float}
            or type(end_s) not in {int, float}
            or not math.isfinite(start_s)
            or not math.isfinite(end_s)
        ):
            return None

        token_fold = token.casefold()
        match_start = -1
        matched = 0
        scan = pos
        while scan < text_len and matched < len(token_fold):
            ch = transcript_text[scan]
            if not _is_kept_char(ch):
                scan += 1
                continue
            if ch.casefold() != token_fold[matched]:
                return None
            if match_start < 0:
                match_start = scan
            matched += 1
            scan += 1
        if matched != len(token_fold) or match_start < 0:
            return None
        spans.append((match_start, scan, float(start_s), float(end_s)))
        pos = scan

    # Ensure no kept characters were left unmatched at the tail.
    if any(_is_kept_char(ch) for ch in transcript_text[pos:]):
        return None

    chunk_end_s = (chunk_start_ms + chunk_duration_ms) / 1000.0
    chunk_start_s = chunk_start_ms / 1000.0
    result: list[dict[str, Any]] = []
    prev_end_s = chunk_start_s
    for idx, (match_start, match_end, rel_start_s, rel_end_s) in enumerate(spans):
        slice_start = 0 if idx == 0 else spans[idx - 1][1]
        slice_end = text_len if idx == len(spans) - 1 else match_end
        if idx < len(spans) - 1:
            # Attach trailing punctuation directly after this word (up to whitespace or next word)
            # so clause/sentence boundaries land on the word ending with punctuation.
            next_start = spans[idx + 1][0]
            tail = match_end
            while tail < next_start and not transcript_text[tail].isspace():
                tail += 1
            slice_end = tail
            if idx + 1 < len(spans):
                # Next word starts right after the punctuation we claimed.
                spans[idx] = (match_start, slice_end, rel_start_s, rel_end_s)

        abs_start = min(chunk_end_s, max(prev_end_s, chunk_start_s + max(0.0, rel_start_s)))
        abs_end = min(chunk_end_s, max(abs_start, chunk_start_s + max(0.0, rel_end_s)))
        prev_end_s = abs_end
        result.append(
            {
                "word": transcript_text[slice_start:slice_end],
                "start": round(abs_start, 3),
                "end": round(abs_end, 3),
            }
        )

    if "".join(item["word"] for item in result) != transcript_text:
        return None
    return result


def run(context: StageContext, progress: Callable[[float | None, str], None]) -> Completed:
    from . import asr, forced_alignment
    from .media import _run_media

    context.check_cancel()
    selected = context.config.asr
    if selected.adapter != "qwen_asr" or selected.device == "remote":
        raise ApiError(
            422,
            "INVALID_CONFIG",
            "Qwen3-ASR requires a local Qwen3-ASR model and compute device.",
            field="asr",
            stage="asr",
        )
    if selected.model not in MODEL_NAMES:
        raise ApiError(
            503,
            "MODEL_NOT_READY",
            f"Unsupported Qwen3-ASR model: {selected.model}.",
            field="asr.model",
            stage="asr",
        )
    resolved_model_dir = model_path(selected.model)
    if not _has_required_files(resolved_model_dir):
        raise ApiError(
            503,
            "MODEL_NOT_READY",
            f"The local Qwen3-ASR model ({selected.model}) is missing or incomplete.",
            field="asr.model",
            stage="asr",
            action="adjust_settings",
        )
    audio = context.input_files.get("vocals", context.input_files.get("source_audio"))
    if audio is None or not audio.is_file() or audio.stat().st_size == 0:
        raise ApiError(500, "INPUT_MISSING", "The ASR input audio is missing or empty.", stage="asr")
    audio_info(audio, stage="asr")

    context.work_dir.mkdir(parents=True, exist_ok=True)
    raw_path = context.work_dir / "asr_raw.json"
    transcript_path = context.work_dir / "transcript.json"

    cmd = [
        sys.executable,
        str(Path(__file__).with_name("qwen_asr_process.py")),
        "--model-path",
        str(resolved_model_dir.resolve()),
        "--audio-path",
        str(audio.resolve()),
        "--output-path",
        str(raw_path.resolve()),
        "--device",
        selected.device,
        "--language",
        context.config.source_language,
    ]
    if selected.initial_prompt:
        cmd.extend(["--initial-prompt", selected.initial_prompt])
    if forced_alignment.available_models():
        cmd.extend(["--aligner-path", str(forced_alignment.model_directory().resolve())])

    progress(0.0, f"Loading {selected.model} on {selected.device}")

    def _on_stdout_line(line: str) -> None:
        text = line.strip()
        if not text.startswith("{"):
            return
        try:
            payload = json.loads(text)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        event = payload.get("event")
        if event == "loaded":
            total = int(payload.get("chunks") or 1)
            progress(0.05, f"Transcribing with {selected.model} (0/{total} chunks)")
        elif event == "chunk":
            done = int(payload.get("done") or 0)
            total = max(int(payload.get("total") or 1), 1)
            progress(0.05 + 0.75 * min(max(done / total, 0.0), 1.0), f"Transcribing with {selected.model} ({done}/{total} chunks)")
        elif event == "aligning":
            progress(0.85, "Aligning word timestamps with Qwen3-ForcedAligner")

    result = _run_media(cmd, check_cancel=context.check_cancel, on_stdout_line=_on_stdout_line)
    if result.returncode != 0:
        try:
            error = json.loads(result.stderr.strip().splitlines()[-1])
        except (ValueError, IndexError):
            error = {}
        known = {"MODEL_NOT_READY", "INPUT_MISSING", "INVALID_PROVIDER_RESULT"}
        if not isinstance(error, dict) or error.get("code") not in known or not isinstance(error.get("message"), str):
            error = {"code": "WORKER_EXITED", "message": f"Qwen3-ASR process exited with code {result.returncode}."}
        status = 503 if error["code"] == "MODEL_NOT_READY" else 502
        raise ApiError(
            status,
            error["code"],
            error["message"],
            field=error.get("field"),
            stage="asr",
            action="adjust_settings" if status == 503 else "retry",
        ) from RuntimeError(result.stderr)

    if not raw_path.is_file() or raw_path.stat().st_size == 0:
        raise ApiError(500, "STAGE_OUTPUT_MISSING", "Qwen3-ASR did not write the raw transcription.", stage="asr")
    try:
        raw_result = json.loads(raw_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ApiError(502, "INVALID_PROVIDER_RESULT", "Qwen3-ASR wrote invalid transcription JSON.", stage="asr", action="retry") from exc

    transcript = asr.normalize_result(raw_result)
    context.check_cancel()
    transcript_path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")
    progress(1.0, "Source transcription is ready")
    return Completed(output_files={"asr_raw": raw_path, "transcript": transcript_path})
