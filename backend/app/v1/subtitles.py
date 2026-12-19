"""Shared SRT subtitle formatting, timestamp parsing, and unmatched-segment guards."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from .errors import ApiError
from .segments import Transcript

SRT_TIMESTAMP_RE = re.compile(
    r"^(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2,}):(\d{2}):(\d{2})[,.](\d{3})(?:\s.*)?$"
)
SUBTITLE_TIMING_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{3})(?:\s+.*)?$"
)


def parse_timestamp_ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int:
    """Convert parsed HH:MM:SS,mmm (or MM:SS.mmm) groups to milliseconds."""
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def format_srt_ms(ms: int) -> str:
    """Format a millisecond timestamp as HH:MM:SS,mmm for SRT output."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def write_srt_cues(path: Path, cues: Iterable[tuple[int, int, str]]) -> Path:
    """Write ordered ``(start_ms, end_ms, text)`` cues to an UTF-8 LF SRT file."""
    blocks = [
        f"{index}\n{format_srt_ms(start_ms)} --> {format_srt_ms(end_ms)}\n{text}\n"
        for index, (start_ms, end_ms, text) in enumerate(cues, start=1)
    ]
    path.write_text("\n".join(blocks), encoding="utf-8", newline="\n")
    return path


def format_unmatched_segment_ids(unmatched_ids: list[str], *, limit: int = 5) -> str:
    """Format a compact human-readable preview of unmatched segment IDs."""
    preview = ", ".join(unmatched_ids[:limit])
    suffix = f" (+{len(unmatched_ids) - limit} more)" if len(unmatched_ids) > limit else ""
    return f"{preview}{suffix}"


def reject_unmatched_segments(transcript: Transcript, *, stage: str, action_label: str) -> None:
    """Fail fast when a transcript still contains unresolved ``source_unmatched`` cues."""
    unmatched = transcript.unmatched_segment_ids()
    if unmatched:
        formatted = format_unmatched_segment_ids(unmatched)
        raise ApiError(
            422,
            "UNMATCHED_SOURCE_SUBTITLES",
            f"Transcript contains {len(unmatched)} unmatched source subtitle segment(s) ({formatted}); "
            f"review and resolve them before {action_label}.",
            stage=stage,
        )
