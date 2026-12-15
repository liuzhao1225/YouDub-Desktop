"""Export subtitles and dubbing, rendering a video when one is supplied."""

from __future__ import annotations

import functools
import json
import logging
import os
import platform
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import soundfile as sf

from ..config import ffmpeg_binary
from . import media
from .audio_segments import read_alignment
from .errors import ApiError
from .segments import Segment, Transcript, Translation, read_transcript, read_translation
from .sentence_split import split_sentence_by_punctuation
from .steps import Completed, StageContext

_LOGGER = logging.getLogger(__name__)

_VIDEO_ENCODER_CANDIDATES: dict[str, tuple[str, ...]] = {
    "Darwin": ("h264_videotoolbox",),
    "Windows": ("h264_nvenc", "h264_qsv", "h264_amf"),
    "Linux": ("h264_nvenc", "h264_qsv"),
}

_VIDEO_ENCODER_ARGS: dict[str, tuple[str, ...]] = {
    "h264_videotoolbox": ("-c:v", "h264_videotoolbox", "-q:v", "65"),
    "h264_nvenc": ("-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23", "-b:v", "0"),
    "h264_qsv": ("-c:v", "h264_qsv", "-preset", "fast", "-global_quality", "23"),
    "h264_amf": ("-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"),
    "libx264": ("-c:v", "libx264", "-preset", "fast", "-crf", "23"),
}


SUBTITLE_FONT_SIZES = {
    "zh": {"portrait": 12, "landscape": 24},
    "en": {"portrait": 9, "landscape": 18},
}
SUBTITLE_BREAK_PUNCTUATION = "，,；;：:。?？!！、.—"

_SUBTITLE_SEPARATORS = frozenset("，,；;：:。?？!！、")
_SUBTITLE_PAIRS = {"《": "》", "（": "）", "【": "】", "「": "」", "『": "』", "(": ")", "[": "]"}
_SUBTITLE_PUNCTUATION = frozenset(SUBTITLE_BREAK_PUNCTUATION)
_SUBTITLE_END_MARKS = _SUBTITLE_PUNCTUATION | frozenset("\"'”’」』》）】)]")
_DEFAULT_FONTS = {
    "Darwin": {"zh": "Hiragino Sans GB", "ja": "Hiragino Sans"},
    "Windows": {"zh": "Microsoft YaHei", "ja": "Yu Gothic"},
    "Linux": {"zh": "Noto Sans CJK SC", "ja": "Noto Sans CJK JP"},
}


def _subtitle_style(font: str, size: int, margin_v: int) -> str:
    return (
        f"FontName={font},"
        f"FontSize={size},"
        "PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,"
        "BorderStyle=1,"
        "Outline=2,"
        "Alignment=2,"
        f"MarginV={margin_v}"
    )


def _srt_time(ms: int) -> str:
    hours = ms // 3_600_000
    ms -= hours * 3_600_000
    minutes = ms // 60_000
    ms -= minutes * 60_000
    seconds = ms // 1000
    millis = ms - seconds * 1000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def subtitle_style_for_orientation(orientation: str, font: str, lang: str) -> str:
    sizes = SUBTITLE_FONT_SIZES.get(lang, SUBTITLE_FONT_SIZES["zh"])
    margin_v = 70 if orientation == "portrait" else 5
    return _subtitle_style(font, size=sizes[orientation], margin_v=margin_v)


def _invalid(message: str) -> ApiError:
    return ApiError(500, "INVALID_PROVIDER_RESULT", message, stage="export", action="retry")


def _input_file(context: StageContext, name: str) -> Path:
    path = context.input_files.get(name)
    if path is None or not path.is_file():
        raise ApiError(500, "INPUT_MISSING", f"The {name} input is missing.", stage="export", action="retry")
    return path


def _read_json(context: StageContext, name: str) -> dict[str, Any]:
    path = _input_file(context, name)
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise _invalid(f"The {name} input is not valid JSON.") from exc
    if not isinstance(result, dict):
        raise _invalid(f"The {name} input must be an object.")
    return result


def _subtitle_rows(transcript: Transcript, translation: Translation) -> list[tuple[Segment, str]]:
    translations = translation.match(transcript)
    return [(item, translations[item.id]) for item in transcript.segments]


def _write_srt(path: Path, rows: list[tuple[Segment, str]], *, translated: bool,
               language: str,
               aligned_cues: list[tuple[int, int, str]] | None = None) -> None:
    cues = []
    display = aligned_cues if aligned_cues is not None else [
        cue for segment, translation in rows
        for cue in _display_cues(translation if translated else segment.text, segment.start_ms, segment.end_ms, language)
    ]
    for start, end, part in display:
        # Keep complete cue text through alignment validation; hide only the
        # trailing separators in the exported subtitles and burned-in display.
        display_text = " ".join(part.split()).rstrip(SUBTITLE_BREAK_PUNCTUATION + "… ")
        if not display_text:
            raise _invalid("A subtitle fragment contains no text after removing trailing punctuation.")
        cues.append(f"{len(cues) + 1}\n{_srt_time(start)} --> {_srt_time(end)}\n{display_text}\n")
    path.write_text("\n".join(cues), encoding="utf-8", newline="\n")


def _validate_prepared_cues(cues: list[tuple[int, int, str]], rows: list[tuple[Segment, str]], duration_ms: int) -> None:
    """A replacement aligner may change display timing, while keeping all text."""
    previous_end = 0
    for start, end, text in cues:
        if (type(start) is not int or type(end) is not int or start < previous_end
                or end <= start or end > duration_ms or not isinstance(text, str) or not text.strip()):
            raise _invalid("Aligned subtitle cues must be ordered, nonempty and inside the source video.")
        previous_end = end
    expected = "".join("".join(text.split()) for _, text in rows)
    actual = "".join("".join(text.split()) for _, _, text in cues)
    if actual != expected:
        raise _invalid("Aligned subtitle cues do not preserve the complete translation.")


def _display_parts(text: str, language: str) -> list[str]:
    """Split subtitle display text without changing a translation/TTS unit."""
    if language == "zh":
        # The original splitter omits separators and normalizes whitespace.
        # Map its unchanged decisions back to source spans for Qwen and the
        # complete-translation check. No text or punctuation is discarded here.
        parts = split_sentence_by_punctuation(text)
        keep = lambda char: not char.isspace() and char not in _SUBTITLE_SEPARATORS
        offsets = [index for index, char in enumerate(text) if keep(char)]
        normalized = ["".join(char for char in part if keep(char)) for part in parts]
        if "".join(normalized) != "".join(text[index] for index in offsets):
            raise _invalid("Original subtitle splitting did not preserve the complete translation.")
        result, start, consumed = [], 0, 0
        for index, part in enumerate(normalized):
            consumed += len(part)
            end = len(text) if index == len(parts) - 1 else offsets[consumed]
            result.append(text[start:end])
            start = end
        return result
    stack, parts = [], []
    start = index = 0
    while index < len(text):
        char = text[index]
        if char in _SUBTITLE_PAIRS:
            stack.append(_SUBTITLE_PAIRS[char])
        elif stack and char == stack[-1]:
            stack.pop()
        elif not stack and char in _SUBTITLE_PUNCTUATION:
            # Keep decimal numbers and dotted words together.
            if char == "." and index + 1 < len(text) and text[index + 1].isalnum():
                index += 1
                continue
            end = index + 1
            while end < len(text) and text[end] in _SUBTITLE_END_MARKS:
                end += 1
            parts.append(text[start:end])
            start = end
            index = end - 1
        index += 1
    if start < len(text):
        if text[start:].strip():
            parts.append(text[start:])
        elif parts:
            parts[-1] += text[start:]
    # Merge tiny display fragments while preserving punctuation and source text.
    merged, pending = [], ""
    for part in parts:
        pending += part
        if sum(char.isalnum() for char in pending) >= 5:
            merged.append(pending)
            pending = ""
    if pending:
        if merged:
            merged[-1] += pending
        else:
            merged.append(pending)
    return merged


def _display_cues(text: str, start_ms: int, end_ms: int, language: str) -> list[tuple[int, int, str]]:
    """Estimate display timing inside a whole utterance's source/dubbed span.

    This follows youdub-backend's character-weighted subtitle timing. These
    estimates do not change source ASR timestamps or split the synthesized audio.
    """
    parts = _display_parts(text, language)
    duration = end_ms - start_ms
    if not parts or duration < len(parts):
        raise _invalid("The subtitle interval cannot contain its display fragments.")
    weights = [max(1, sum(char.isalnum() for char in part)) for part in parts]
    total = sum(weights)
    result, elapsed, start = [], 0, start_ms
    for index, (part, weight) in enumerate(zip(parts, weights, strict=True)):
        elapsed += weight
        remaining = len(parts) - index - 1
        end = end_ms if not remaining else min(end_ms - remaining, max(start + 1, start_ms + round(duration * elapsed / total)))
        result.append((start, end, part))
        start = end
    return result


def _font(language: str) -> str:
    font = os.getenv("YOUDUB_SUBTITLE_FONT", "").strip() or _DEFAULT_FONTS.get(platform.system(), {}).get(
        language, "sans-serif",
    )
    if any(character in font for character in "'\\,:;[]=\n\r"):
        raise ApiError(422, "INVALID_CONFIG", "YOUDUB_SUBTITLE_FONT must be a plain font family name.",
                       field="YOUDUB_SUBTITLE_FONT", stage="export")
    return font


@functools.lru_cache(maxsize=8)
def _available_video_encoders(ffmpeg_exec: str) -> frozenset[str]:
    """Query FFmpeg's compiled-in H.264 video encoders once per binary path."""
    try:
        proc = subprocess.run(
            [ffmpeg_exec, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    if proc.returncode != 0:
        return frozenset()
    encoders: set[str] = set()
    in_table = False
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not in_table:
            if stripped.startswith("------"):
                in_table = True
            continue
        parts = stripped.split()
        if len(parts) >= 2 and parts[0].startswith("V"):
            encoders.add(parts[1])
    return frozenset(encoders)


def _select_video_encoders(ffmpeg_exec: str) -> list[str]:
    """Return an ordered list of H.264 encoders to attempt, ending with libx264."""
    override = os.getenv("YOUDUB_VIDEO_ENCODER", "").strip().lower()
    if override in {"cpu", "libx264"}:
        return ["libx264"]
    if override and override != "auto":
        if override not in _VIDEO_ENCODER_ARGS:
            raise ApiError(
                422,
                "INVALID_CONFIG",
                f"Unsupported YOUDUB_VIDEO_ENCODER value: {override}.",
                field="YOUDUB_VIDEO_ENCODER",
                stage="export",
            )
        return [override, "libx264"]
    available = _available_video_encoders(ffmpeg_exec)
    candidates = [
        name for name in _VIDEO_ENCODER_CANDIDATES.get(platform.system(), ())
        if name in available
    ]
    return [*candidates, "libx264"]


def _build_export_command(
    ffmpeg_exec: str,
    *,
    video: Path,
    audio: Path | None,
    subtitle_style: str | None,
    subtitle_filename: str = "translated.srt",
    encoder: str,
    final_video: Path,
) -> list[str]:
    command = [
        ffmpeg_exec, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-xerror",
        "-i", str(video.resolve()),
    ]
    if audio is not None:
        command.extend(["-i", str(audio.resolve())])
    if subtitle_style is not None:
        command.extend(["-vf", f"subtitles=filename={subtitle_filename}:force_style='{subtitle_style}'"])
    command.extend(["-map", "0:v:0", "-map", "1:a:0" if audio is not None else "0:a:0"])
    if encoder == "copy":
        command.extend(["-c:v", "copy"])
    else:
        command.extend([*_VIDEO_ENCODER_ARGS[encoder], "-pix_fmt", "yuv420p"])
    command.extend([
        "-c:a", "aac", "-movflags", "+faststart",
        str(final_video.resolve()),
    ])
    return command


def run(context: StageContext, progress: Callable[[float | None, str], None], *,
        output_dir: Path, prepared_cues: list[tuple[int, int, str]] | None = None,
        burn_subtitles: bool | None = None) -> Completed:
    include_subtitles = context.config.output_mode in {"subtitles", "both"}
    include_dubbing = context.config.output_mode in {"dubbing", "both"}
    should_burn_subtitles = include_subtitles and (True if burn_subtitles is None else burn_subtitles)
    context.check_cancel()
    video = _input_file(context, "video") if "video" in context.input_files else None
    info = _read_json(context, "media_info")
    transcript = read_transcript(_input_file(context, "transcript"), stage="export")
    unmatched = transcript.unmatched_segment_ids()
    if unmatched:
        preview = ", ".join(unmatched[:5])
        suffix = f" (+{len(unmatched) - 5} more)" if len(unmatched) > 5 else ""
        raise ApiError(
            422,
            "UNMATCHED_SOURCE_SUBTITLES",
            f"Transcript contains {len(unmatched)} unmatched source subtitle segment(s) ({preview}{suffix}); "
            "review and resolve them before export.",
            stage="export",
        )
    translation = (
        read_translation(_input_file(context, "translation"), transcript, stage="export")
        if "translation" in context.input_files
        else None
    )
    if translation is not None and translation.target_language != context.config.target_language:
        raise _invalid("Translation language does not match the task configuration.")
    if translation is None and prepared_cues is not None:
        raise _invalid("Aligned subtitles require a translation input.")
    required_fields = ("duration_ms", "width", "height") if video is not None else ("duration_ms",)
    for key in required_fields:
        if type(info.get(key)) is not int or info[key] <= 0:
            raise _invalid(f"Source media {key} is invalid.")
    rows = _subtitle_rows(transcript, translation) if translation is not None else [(item, "") for item in transcript.segments]
    output = output_dir
    output.mkdir(parents=True, exist_ok=True)
    source_srt, translated_srt = output / "source.srt", output / "translated.srt"
    outputs: dict[str, Path] = {}
    translated_rows = rows
    progress(0.0, "Preparing output media")
    if include_dubbing:
        alignment = read_alignment(_input_file(context, "alignment"), transcript, info["duration_ms"])
        aligned = alignment.match(transcript, info["duration_ms"])
        mixed_audio = _input_file(context, "mixed_audio")
        try:
            audio_info = sf.info(mixed_audio)
        except (OSError, RuntimeError) as exc:
            raise _invalid("The mixed WAV file could not be read.") from exc
        if (audio_info.format not in {"WAV", "WAVEX"}
                or audio_info.frames != round(info["duration_ms"] * audio_info.samplerate / 1000)):
            raise _invalid("The final WAV must cover exactly the source video duration.")
        final_audio = output / "audio.wav"
        if not final_audio.exists() or not final_audio.samefile(mixed_audio):
            final_audio.unlink(missing_ok=True)
            try:
                os.link(mixed_audio, final_audio)
            except OSError:
                shutil.copyfile(mixed_audio, final_audio)
        context.check_cancel()
        outputs["audio"] = final_audio
        if translation is not None:
            translated_rows = [(segment.model_copy(update={
                "start_ms": aligned[segment.id].dubbed_start_ms, "end_ms": aligned[segment.id].dubbed_end_ms,
            }), text) for segment, text in rows]
    if include_subtitles:
        if translation is not None and prepared_cues is not None:
            _validate_prepared_cues(prepared_cues, translated_rows, info["duration_ms"])
        _write_srt(source_srt, rows, translated=False, language=transcript.detected_language)
        outputs["source_subtitles"] = source_srt
        if translation is not None:
            _write_srt(translated_srt, translated_rows, translated=True,
                       language=translation.target_language, aligned_cues=prepared_cues)
            outputs["translated_subtitles"] = translated_srt
    if video is None:
        progress(1.0, "Output media is ready")
        return Completed(output_files=outputs)

    final_video = output / "video.mp4"
    ffmpeg_exec = ffmpeg_binary()
    subtitle_style: str | None = None
    subtitle_filename = "translated.srt" if translation is not None else "source.srt"
    if should_burn_subtitles:
        burn_language = translation.target_language if translation is not None else transcript.detected_language
        orientation = "portrait" if info["height"] > info["width"] else "landscape"
        subtitle_style = subtitle_style_for_orientation(
            orientation,
            _font(burn_language),
            burn_language,
        )

    def _can_stream_copy_video() -> bool:
        if subtitle_style is not None or os.getenv("YOUDUB_VIDEO_ENCODER", "").strip().lower() not in {"", "auto"}:
            return False
        if str(info.get("video_codec") or "").lower() != "h264":
            return False
        try:
            probe = media._probe(video, check_cancel=context.check_cancel)
        except ApiError:
            return False
        streams = probe.get("streams")
        if not isinstance(streams, list):
            return False
        first_video = next(
            (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"
             and (s.get("disposition") or {}).get("attached_pic") != 1),
            None,
        )
        if first_video is None:
            return False
        if str(first_video.get("codec_name") or "").lower() != "h264":
            return False
        if first_video.get("pix_fmt") != "yuv420p":
            return False
        try:
            return media._stream_start_ms(first_video) == 0
        except ApiError:
            return False

    def encoder_candidates() -> Iterator[str]:
        if _can_stream_copy_video():
            yield "copy"
        yield from _select_video_encoders(ffmpeg_exec)

    progress(None, "Rendering output video")
    last_result: subprocess.CompletedProcess[str] | None = None
    for index, encoder in enumerate(encoder_candidates()):
        context.check_cancel()
        command = _build_export_command(
            ffmpeg_exec,
            video=video,
            audio=outputs["audio"] if include_dubbing else None,
            subtitle_style=subtitle_style,
            subtitle_filename=subtitle_filename,
            encoder=encoder,
            final_video=final_video,
        )
        try:
            result = media._run_media(command, check_cancel=context.check_cancel, cwd=output.resolve())
        except FileNotFoundError as exc:
            raise ApiError(503, "RUNTIME_UNAVAILABLE", "ffmpeg is unavailable.", stage="export") from exc
        last_result = result
        if result.returncode == 0 and final_video.is_file() and final_video.stat().st_size > 0:
            if index > 0:
                _LOGGER.info("Video export succeeded with fallback encoder %s", encoder)
            break
        final_video.unlink(missing_ok=True)
        _LOGGER.warning("Video export with %s failed (exit %s)", encoder, result.returncode)
    if last_result is None or last_result.returncode != 0:
        code = last_result.returncode if last_result is not None else -1
        raise ApiError(500, "INTERNAL_ERROR", f"FFmpeg video export failed (exit {code}).",
                       stage="export", action="retry")
    if not final_video.is_file() or final_video.stat().st_size == 0:
        raise ApiError(500, "STAGE_OUTPUT_MISSING", "The output video was not produced.",
                       stage="export", action="retry")
    outputs["video"] = final_video
    progress(1.0, "Output media is ready")
    return Completed(output_files=outputs)
