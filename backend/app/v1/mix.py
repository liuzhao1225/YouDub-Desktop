"""Bounded speech timing on the unchanged video timeline.

The duration multiplier is base * local, where base is
clamp(0.99 * sum(source durations) / sum(TTS durations), 0.8, 1.2), and local
is clamp((source_end - scheduled_start) / (TTS_duration * base), 0.75, 1.25).
These are the production pipeline's bounds. FFmpeg atempo uses the reciprocal
multiplier. Scheduling always advances by actual output samples, never by the
estimated duration or the old source end. The final placement works backward
from the video end, borrowing preceding silence when the tail needs room.
No speech samples are trimmed or re-timed by that placement.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

import numpy as np
import soundfile as sf

from ..config import ffmpeg_binary
from . import media
from .audio_segments import AlignedSegment, Alignment, SpeechClip, read_speech_clips
from .errors import ApiError, OperationCancelledError
from .segments import Segment, read_transcript
from .steps import Completed, StageContext

SAMPLE_RATE = 48000
CHANNELS = 2
BACKGROUND_GAIN = 0.3


def _input_file(context: StageContext, name: str) -> Path:
    path = context.input_files.get(name)
    if path is None or not path.is_file():
        raise ApiError(500, "INPUT_MISSING", f"The {name} input is missing.", stage="mix", action="retry")
    return path


def _invalid(message: str) -> ApiError:
    return ApiError(500, "INVALID_PROVIDER_RESULT", message, stage="mix", action="retry")


def _clip_input(context: StageContext, clip: SpeechClip) -> tuple[Path, float]:
    path = (context.work_dir / clip.path).resolve()
    if Path(clip.path).is_absolute() or not path.is_relative_to(context.work_dir.resolve()) or not path.is_file():
        raise _invalid("A speech clip is missing or outside its work directory.")
    try:
        info = sf.info(path)
    except (OSError, RuntimeError) as exc:
        raise _invalid("A speech clip could not be read.") from exc
    if (info.frames <= 0 or info.samplerate != clip.sample_rate_hz or info.channels != clip.channels
            or round(info.frames * 1000 / info.samplerate) != clip.duration_ms):
        raise _invalid("Speech clip metadata differs from the actual audio.")
    return path, info.frames * 1000 / info.samplerate


def _ffmpeg_decode(context: StageContext, source: Path, destination: Path, duration_ratio: float) -> None:
    command = [ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-xerror",
               "-i", str(source.resolve()), "-map", "0:a:0", "-vn"]
    if duration_ratio != 1.0:
        command.extend(["-af", f"atempo={1 / duration_ratio:.12g}"])
    command.extend(["-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-c:a", "pcm_f32le", str(destination.resolve())])
    try:
        result = media._run_media(command, check_cancel=context.check_cancel)
    except FileNotFoundError as exc:
        raise ApiError(503, "RUNTIME_UNAVAILABLE", "ffmpeg is unavailable.", stage="mix") from exc
    if result.returncode != 0:
        raise ApiError(500, "INTERNAL_ERROR", f"FFmpeg audio processing failed (exit {result.returncode}).",
                       stage="mix", action="retry")


def _native_wav(source: Path, channels: tuple[int, ...]):
    try:
        info = sf.info(source)
    except (OSError, RuntimeError):
        return None  # FFmpeg also supports inputs that libsndfile cannot inspect.
    if (info.format not in {"WAV", "WAVEX"} or info.samplerate != SAMPLE_RATE or info.channels not in channels
            or info.subtype not in {"PCM_U8", "PCM_16", "PCM_24", "PCM_32", "FLOAT", "DOUBLE"}):
        return None
    if info.format == "WAVEX" and info.channels == 2:
        # Two extensible WAV channels can represent e.g. center + LFE instead of L/R.
        mask = re.search(r"Channel Mask\s*:\s*(0x[0-9a-fA-F]+)\b", info.extra_info)
        if mask is None or int(mask[1], 16) not in {0, 3}:
            return None
    return info


def _decode(context: StageContext, source: Path, destination: Path, *, duration_ratio: float = 1.0) -> np.ndarray:
    context.check_cancel()
    native = _native_wav(source, (1, 2)) if duration_ratio == 1.0 else None
    if native is None:
        _ffmpeg_decode(context, source, destination, duration_ratio)
    try:
        dtype = "float64" if native and native.channels == 1 and native.subtype == "DOUBLE" else "float32"
        samples, rate = sf.read(source if native else destination, dtype=dtype, always_2d=True)
        if native and native.channels == 1:
            # FFmpeg pans a mono center channel into L/R with equal power.
            samples *= 2 ** -0.5
            samples = np.repeat(samples.astype("float32", copy=False), CHANNELS, axis=1)
        if rate != SAMPLE_RATE or samples.shape[1] != CHANNELS or not len(samples) or not np.isfinite(samples).all():
            raise _invalid("Processed audio has invalid samples or format.")
        if native:
            sf.write(destination, samples, SAMPLE_RATE, subtype="FLOAT")
    except (OSError, RuntimeError) as exc:
        if native:
            raise ApiError(500, "INTERNAL_ERROR", "Audio processing failed.", stage="mix", action="retry") from exc
        raise _invalid("Processed audio is missing or invalid.") from exc
    return samples


def _adjusted_clips(context: StageContext, segments: list[Segment], inputs: dict[str, tuple[Path, float]],
                    adjusted: Path, base: float) -> Iterator[tuple[int, np.ndarray]]:
    def ratio(index: int, start: int) -> float:
        available_ms = segments[index].end_ms - start * 1000 / SAMPLE_RATE
        raw_ms = inputs[segments[index].id][1]
        return base * min(1.25, max(0.75, available_ms / (raw_ms * base)))

    def decode(ctx: StageContext, index: int, multiplier: float) -> np.ndarray:
        return _decode(ctx, inputs[segments[index].id][0], adjusted / f"{index + 1:04d}.wav", duration_ratio=multiplier)

    # Establish the first actual end before speculating. All callbacks stay on the calling thread.
    start = round(segments[0].start_ms * SAMPLE_RATE / 1000)
    samples = decode(context, 0, ratio(0, start))
    previous_end = start + len(samples)
    yield start, samples
    del samples
    if len(segments) == 1:
        return

    workers = min(len(segments) - 1, os.cpu_count() or 4, 8)
    stopped = Event()

    def check_stopped() -> None:
        if stopped.is_set():
            raise OperationCancelledError()

    worker_context = replace(context, check_cancel=check_stopped)
    pending = {}
    submitted = 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            for index in range(1, len(segments)):
                context.check_cancel()
                while submitted < min(index + workers, len(segments)):
                    predicted = round(segments[submitted].start_ms * SAMPLE_RATE / 1000)
                    if submitted == index:
                        predicted = max(predicted, previous_end)
                    multiplier = ratio(submitted, predicted)
                    pending[submitted] = multiplier, pool.submit(decode, worker_context, submitted, multiplier)
                    submitted += 1
                predicted_ratio, future = pending.pop(index)
                while not wait((future,), timeout=0.1).done:
                    context.check_cancel()
                context.check_cancel()
                start = max(round(segments[index].start_ms * SAMPLE_RATE / 1000), previous_end)
                actual_ratio = ratio(index, start)
                samples = future.result() if predicted_ratio == actual_ratio else decode(context, index, actual_ratio)
                previous_end = start + len(samples)
                yield start, samples
        finally:
            stopped.set()
            for _, future in pending.values():
                future.cancel()


def _add_background(context: StageContext, source: Path, final_audio: np.ndarray) -> None:
    with ExitStack() as stack:
        if _native_wav(source, (CHANNELS,)) is None:
            temp = stack.enter_context(TemporaryDirectory(dir=context.work_dir))
            decoded = Path(temp) / "background.wav"
            _ffmpeg_decode(context, source, decoded, 1.0)
            source = decoded
        with sf.SoundFile(source) as background:
            if not len(background) or background.channels != CHANNELS or background.samplerate != SAMPLE_RATE:
                raise _invalid("Processed audio has invalid samples or format.")
            offset = 0
            for block in background.blocks(blocksize=65536, dtype="float32", always_2d=True):
                context.check_cancel()
                if not np.isfinite(block).all():
                    raise _invalid("Processed audio has invalid samples or format.")
                target = final_audio[offset:offset + len(block)]
                block[:len(target)] *= BACKGROUND_GAIN
                target += block[:len(target)]
                offset += len(block)
    final_audio /= 1 + BACKGROUND_GAIN


def run(context: StageContext, progress: Callable[[float | None, str], None]) -> Completed:
    context.check_cancel()
    if context.config.output_mode == "subtitles":
        raise ApiError(422, "INVALID_CONFIG", "Subtitle-only tasks do not have a mixing step.", stage="mix")
    transcript = read_transcript(_input_file(context, "transcript"), stage="mix")
    clips = read_speech_clips(_input_file(context, "speech_clips"), transcript).match(transcript)
    try:
        info = json.loads(_input_file(context, "media_info").read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise _invalid("The source media information is invalid.") from exc
    duration = info.get("duration_ms") if isinstance(info, dict) else None
    if type(duration) is not int or duration <= 0:
        raise _invalid("The source video duration is invalid.")
    previous_source_end = 0
    inputs = {}
    for segment in transcript.segments:
        if segment.start_ms < previous_source_end:
            raise ApiError(422, "UNSUPPORTED_OVERLAPPING_SPEECH", "Source speech segments overlap.",
                           stage="mix", action="none")
        previous_source_end = segment.end_ms
        inputs[segment.id] = _clip_input(context, clips[segment.id])
    background = _input_file(context, "background") if context.config.keep_background else None
    context.work_dir.mkdir(parents=True, exist_ok=True)
    adjusted = context.work_dir / "adjusted"
    adjusted.mkdir(exist_ok=True)
    total_samples = round(duration * SAMPLE_RATE / 1000)
    final_audio = np.empty((total_samples, CHANNELS), dtype=np.float32)
    base = min(1.2, max(0.8, 0.99 * sum(segment.end_ms - segment.start_ms for segment in transcript.segments)
                        / sum(milliseconds for _, milliseconds in inputs.values())))
    # Pack speech into the output buffer first. Walking backwards can then move
    # clips right into their final slots, even when the tail borrows earlier silence.
    packed_end = 0
    planned = []
    with closing(_adjusted_clips(context, transcript.segments, inputs, adjusted, base)) as decoded:
        for index, (start, samples) in enumerate(decoded, 1):
            count = len(samples)
            if packed_end + count <= total_samples:
                final_audio[packed_end:packed_end + count] = samples
            packed_end += count
            planned.append((start, count))
            progress(index / (len(transcript.segments) + 1), f"Adjusted {index}/{len(transcript.segments)} speech clips")
    if packed_end > total_samples:
        raise ApiError(422, "AUDIO_EXCEEDS_VIDEO", "The complete dubbed speech does not fit the source video.",
                       stage="mix", action="adjust_settings")
    next_start = total_samples
    aligned = []
    for segment, (preferred, count) in zip(reversed(transcript.segments), reversed(planned), strict=True):
        context.check_cancel()
        start_sample = min(preferred, next_start - count)
        end_sample = start_sample + count
        packed_end -= count
        if start_sample != packed_end:
            # Flat contiguous slices let NumPy move overlapping intervals in place.
            source = final_audio[packed_end:packed_end + count].reshape(-1)
            final_audio[start_sample:end_sample].reshape(-1)[:] = source
        final_audio[end_sample:next_start] = 0
        next_start = start_sample
        aligned.append(AlignedSegment(
            segment_id=segment.id, source_start_ms=segment.start_ms, source_end_ms=segment.end_ms,
            dubbed_start_ms=round(start_sample * 1000 / SAMPLE_RATE), dubbed_end_ms=round(end_sample * 1000 / SAMPLE_RATE),
        ))
    final_audio[:next_start] = 0
    aligned.reverse()
    if background is not None:
        try:
            _add_background(context, background, final_audio)
        except sf.LibsndfileError as exc:
            raise _invalid("Processed audio is missing or invalid.") from exc
    context.check_cancel()
    if not (-1 <= final_audio.min() and final_audio.max() <= 1):
        raise _invalid("Mixed audio exceeds the supported sample amplitude.")
    alignment = Alignment(segments=aligned)
    alignment.match(transcript, duration)
    audio_path, alignment_path = context.work_dir / "mixed.wav", context.work_dir / "alignment.json"
    # An earlier export can hardlink this WAV. Publish a new inode on rerun.
    with TemporaryDirectory(dir=context.work_dir) as temp:
        mixed = Path(temp) / audio_path.name
        sf.write(mixed, final_audio, SAMPLE_RATE, subtype="PCM_16")
        mixed.replace(audio_path)
    alignment_path.write_text(alignment.model_dump_json(indent=2), encoding="utf-8")
    progress(1.0, "Mixed audio and dubbed timeline are ready")
    return Completed(output_files={"mixed_audio": audio_path, "alignment": alignment_path})
