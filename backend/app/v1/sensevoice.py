"""Optional CPU-only SenseVoice Small transcription in the existing stage worker."""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np

from ..config import ffmpeg_binary
from ..paths import data_directory
from .audio import audio_info
from .errors import ApiError
from .media import run_media
from .segments import normalize_asr_result
from .steps import Completed, StageContext

RATE = 16000
MODEL = "SenseVoiceSmall-int8"
LANGUAGES = {"zh", "yue", "en", "ja", "ko"}


def timed_words(text: str, tokens: list[str], times: list[float], start: float, end: float) -> list[dict] | None:
    """CTC supplies token onsets, not forced word boundaries. Keep the text verbatim."""
    if not tokens or len(tokens) != len(times) or "".join(tokens).strip() != text:
        return None
    if any(not math.isfinite(t) or t < 0 or t >= end - start for t in times):
        return None
    if any(a > b for a, b in zip(times, times[1:])):
        return None

    words = []
    spaces = ""
    for token, onset in zip(tokens, times):
        if not token.strip():
            spaces += token
            continue
        piece = spaces + token
        spaces = ""
        # Merge English subwords and split digits. Keep CJK tokens separate and
        # attach punctuation to the preceding word for sentence segmentation.
        if words and (not any(c.isalnum() for c in piece) or (
            piece[0].isascii() and piece[0].isalnum() and
            words[-1]["word"][-1].isascii() and words[-1]["word"][-1].isalnum()
        )):
            words[-1]["word"] += piece
            continue
        at = round(start + onset, 3)
        if at >= end or (words and at <= words[-1]["start"]):
            return None
        if words:
            words[-1]["end"] = at
        words.append({"word": piece, "start": at, "end": end})
    return words or None


def _speech_ranges(audio, detector, window: int, check_cancel: Callable[[], None]) -> Iterator[tuple[int, int]]:
    """Feed complete VAD windows, including the last partial window, and retain source offsets."""
    def drain():
        while not detector.empty():
            speech = detector.front
            start = speech.start
            stop = min(start + len(speech.samples), audio.frames)
            detector.pop()
            if start < stop:
                yield start, stop

    for block in audio.blocks(blocksize=window, dtype="float32", fill_value=0):
        check_cancel()
        detector.accept_waveform(block)
        yield from drain()
    detector.flush()
    yield from drain()


def _padded(ranges: Iterator[tuple[int, int]], total: int) -> Iterator[tuple[int, int]]:
    """Leave 100 ms of context without duplicating speech or passing long silences to ASR."""
    left = 0
    current = next(ranges, None)
    while current:
        start, stop = current
        current = next(ranges, None)
        right = (stop + current[0]) // 2 if current else total
        begin, limit = max(left, start - RATE // 10), min(right, stop + RATE // 10)
        # Silero's maximum speech duration is soft on continuous speech.
        for pos in range(begin, limit, 30 * RATE):
            yield pos, min(pos + 30 * RATE, limit)
        left = right


def _decode(wav: Path, root: Path, language: str, check_cancel, progress) -> dict[str, Any]:
    import soundfile as sf
    try:
        import sherpa_onnx as sherpa
    except (ImportError, OSError) as exc:
        raise ApiError(503, "MODEL_NOT_READY", "Install the optional SenseVoice dependencies.", stage="asr") from exc

    config = sherpa.VadModelConfig()
    config.sample_rate = RATE
    config.silero_vad.model = str(root / "silero_vad.onnx")
    config.silero_vad.max_speech_duration = 20
    detector = sherpa.VoiceActivityDetector(config, buffer_size_in_seconds=60)
    recognizer = sherpa.OfflineRecognizer.from_sense_voice(
        model=str(root / "model.int8.onnx"), tokens=str(root / "tokens.txt"),
        num_threads=2, language=language, use_itn=True, provider="cpu",
    )
    segments = []
    spoken = Counter()
    with sf.SoundFile(wav) as audio, sf.SoundFile(wav) as source:
        ranges = _speech_ranges(audio, detector, config.silero_vad.window_size, check_cancel)
        for first, last in _padded(ranges, audio.frames):
            check_cancel()
            source.seek(first)
            stream = recognizer.create_stream()
            stream.accept_waveform(RATE, source.read(last - first, dtype="float32"))
            recognizer.decode_stream(stream)
            result = stream.result
            text = result.text.strip()
            if not any(c.isalnum() for c in text):
                continue
            lang = result.lang.removeprefix("<|").removesuffix("|>")
            if lang in LANGUAGES:
                spoken["zh" if lang == "yue" else lang] += last - first
            start, end = round(first / RATE, 3), round(last / RATE, 3)
            segment = {"text": text, "start": start, "end": end}
            words = timed_words(text, result.tokens, result.timestamps, start, end)
            if words:
                segment["words"] = words
            segments.append(segment)
            progress(last / audio.frames, "Transcribing speech with SenseVoice")

    if not segments:
        raise ApiError(422, "NO_SPEECH", "SenseVoice found no speech. Check the audio track.", stage="asr")
    if language == "auto":
        if not spoken:
            raise ApiError(422, "UNSUPPORTED_LANGUAGE", "Select the source language for SenseVoice.", stage="asr")
        language = spoken.most_common(1)[0][0]
    return {"language": "zh" if language == "yue" else language, "segments": segments,
            "text": " ".join(s["text"] for s in segments)}


def run(context: StageContext, progress: Callable[[float | None, str], None]) -> Completed:
    context.check_cancel()
    selected = context.config.asr
    if selected.model != MODEL or selected.device != "cpu":
        raise ApiError(422, "INVALID_CONFIG", "Select SenseVoice Small INT8 on CPU.", stage="asr", field="asr")
    language = context.config.source_language
    if language != "auto" and language not in LANGUAGES:
        raise ApiError(422, "UNSUPPORTED_LANGUAGE", "Unsupported SenseVoice source language.", stage="asr")
    configured = os.getenv("YOUDUB_SENSEVOICE_MODELS_DIR", "").strip()
    root = Path(configured).expanduser().resolve() if configured else data_directory() / "models" / "sensevoice"
    for name in ("model.int8.onnx", "tokens.txt", "silero_vad.onnx"):
        if not (root / name).is_file() or not (root / name).stat().st_size:
            raise ApiError(503, "MODEL_NOT_READY", f"Download SenseVoice in Settings. Missing {name}.", stage="asr")
    audio = context.input_files.get("vocals") or context.input_files.get("source_audio")
    if audio is None:
        raise ApiError(500, "INPUT_MISSING", "Missing SenseVoice input audio.", stage="asr")
    info = audio_info(audio, stage="asr")
    context.work_dir.mkdir(parents=True, exist_ok=True)
    progress(None, "Preparing audio for SenseVoice")
    with tempfile.TemporaryDirectory(dir=context.work_dir) as tmp:
        wav = audio
        if info.samplerate != RATE or info.channels != 1:
            wav = Path(tmp) / "mono.wav"
            status = run_media([
                ffmpeg_binary(), "-nostdin", "-v", "error", "-xerror", "-i", str(audio.resolve()),
                "-vn", "-ar", str(RATE), "-ac", "1", "-c:a", "pcm_s16le", str(wav),
            ], check_cancel=context.check_cancel)
            if status.returncode:
                raise ApiError(422, "INVALID_MEDIA", "Cannot convert the SenseVoice input to mono WAV.", stage="asr")
        raw = _decode(wav, root, language, context.check_cancel, progress)
    context.check_cancel()
    paths = {"asr_raw": context.work_dir / "asr_raw.json", "transcript": context.work_dir / "transcript.json"}
    paths["asr_raw"].write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    paths["transcript"].write_text(json.dumps(normalize_asr_result(raw), ensure_ascii=False), encoding="utf-8")
    progress(1.0, "Source transcription is ready")
    return Completed(output_files=paths)
