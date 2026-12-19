"""Sentence-level Whisper resegmentation (#196) and SRT subtitle import."""

from __future__ import annotations

import re
from bisect import bisect_left
from typing import Any

import sentencex
from pydantic import ValidationError

from ..v1.segments import Transcript, Translation
from ..v1.subtitles import SRT_TIMESTAMP_RE, parse_timestamp_ms
from .errors import AppError

_MAX_DURATION_MS = 25_000
_CJK_MAX_CHARS = 220
_MAX_CHARS = 350
_MIN_PAUSE_MS = 350
_BREAK_PUNCTUATION = tuple(",，;；:：、—–…。.?？!！")
_CLOSING_PUNCTUATION = "\"'”’」』》）】)]"


def _normalize_sentencex_lang(language: str | None) -> str:
    if not language:
        return "en"
    code = language.strip().lower().replace("_", "-")
    primary = code.split("-", 1)[0]
    if primary in {"zh", "ja", "en", "ko", "fr", "de", "es", "it", "pt", "ru"}:
        return primary
    return "en"


def _strip_ws(text: str) -> str:
    return "".join(text.split())


def _bounds(words: list[dict[str, Any]]) -> tuple[int, int]:
    return min(w["start_ms"] for w in words), max(w["end_ms"] for w in words)


def _bucket_speaker(words: list[dict[str, Any]]) -> str | None:
    for word in words:
        speaker = word.get("speaker_id")
        if speaker is not None:
            return speaker
    return None


def _speakers_compatible(first: str | None, second: str | None) -> bool:
    return first is None or second is None or first == second


def _split_speaker_boundaries(buckets: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Never let a resegmented bucket span words from two distinct non-None speakers."""
    result: list[list[dict[str, Any]]] = []
    for bucket in buckets:
        current: list[dict[str, Any]] = []
        current_speaker: str | None = None
        for word in bucket:
            speaker = word.get("speaker_id")
            if current and not _speakers_compatible(current_speaker, speaker):
                result.append(current)
                current = [word]
                current_speaker = speaker
            else:
                current.append(word)
                if speaker is not None:
                    current_speaker = speaker
        if current:
            result.append(current)
    return result


def _split_long_bucket(words: list[dict[str, Any]], max_chars: int) -> list[list[dict[str, Any]]]:
    chunks = []
    start = 0
    while start < len(words):
        low, high = words[start]["start_ms"], words[start]["end_ms"]
        chars = 0
        stop = start
        while stop < len(words):
            word = words[stop]
            low, high = min(low, word["start_ms"]), max(high, word["end_ms"])
            chars += word["size"]
            if stop > start and (high - low > _MAX_DURATION_MS or chars > max_chars):
                break
            stop += 1

        if stop < len(words):
            # Prefer the last clause ending in the latter half of the fitting
            # window. Otherwise choose its longest pause, breaking ties late.
            middle = start + (stop - start + 1) // 2
            cut = next((i for i in range(stop, middle - 1, -1)
                        if words[i - 1]["text"].rstrip().rstrip(_CLOSING_PUNCTUATION).endswith(_BREAK_PUNCTUATION)), None)
            if cut is None:
                gap, i = max((words[i]["start_ms"] - words[i - 1]["end_ms"], i)
                             for i in range(start + 1, stop + 1))
                cut = i if gap >= _MIN_PAUSE_MS else stop
            stop = cut
        chunks.append(words[start:stop])
        start = stop
    return chunks


def _merge_zero_duration(buckets: list[list[dict[str, Any]]], max_chars: int) -> None:
    i = 0
    while i < len(buckets) and len(buckets) > 1:
        start, end = _bounds(buckets[i])
        if start == end:
            within_cap = []
            fallback = []
            speaker_i = _bucket_speaker(buckets[i])
            for j in (i - 1, i + 1):
                if 0 <= j < len(buckets) and _speakers_compatible(speaker_i, _bucket_speaker(buckets[j])):
                    low, high = _bounds(buckets[j])
                    gap = abs(start - high) if j < i else abs(low - end)
                    chars = sum(w["size"] for w in buckets[i]) + sum(w["size"] for w in buckets[j])
                    if max(end, high) - min(start, low) <= _MAX_DURATION_MS and chars <= max_chars:
                        within_cap.append((gap, j))
                    else:
                        fallback.append((gap, j))
            # Prefer a neighbor within the soft size cap, but never leave an
            # unmerged zero-duration cue that would force fabricating +1 ms past
            # the source audio end (unless neighbors belong to different speakers).
            candidates = within_cap or fallback
            if candidates:
                _, nearest = min(candidates)
                i = min(i, nearest)
                buckets[i].extend(buckets.pop(i + 1))
                continue
        i += 1


def resegment_whisper(raw_text: str, transcript: dict[str, Any]) -> dict[str, Any]:
    """Group timed words into sentences and bound long cues without cutting a word."""
    segments = transcript.get("segments")
    if not isinstance(segments, list) or not segments:
        return transcript

    lang = _normalize_sentencex_lang(transcript.get("detected_language"))
    cjk = lang in {"zh", "ja", "ko"}
    max_chars = _CJK_MAX_CHARS if cjk else _MAX_CHARS
    source_buckets = []
    original_word_timings_valid = True
    for seg in segments:
        words = seg.get("words") if isinstance(seg, dict) else None
        if not isinstance(words, list) or not words:
            return transcript
        bucket = []
        leading_space = ""
        for word in words:
            text = word.get("text")
            start_ms = word.get("start_ms")
            end_ms = word.get("end_ms")
            if not isinstance(text, str) or type(start_ms) is not int or type(end_ms) is not int:
                return transcript
            if not 0 <= start_ms <= end_ms:
                original_word_timings_valid = False
            if not text.strip():
                if bucket:
                    bucket[-1]["text"] += text
                    if not cjk:
                        bucket[-1]["size"] += len(text)
                else:
                    leading_space += text
                continue
            text = leading_space + text
            leading_space = ""
            bucket.append({
                "text": text,
                "size": len(_strip_ws(text)) if cjk else len(text),
                "start_ms": max(0, start_ms),
                "end_ms": max(0, start_ms, end_ms),
                "speaker_id": seg.get("speaker_id"),
            })
        if not bucket:
            return transcript
        source_buckets.append(bucket)

    all_words = [w for bucket in source_buckets for w in bucket]
    raw_compact = _strip_ws(raw_text)
    word_stream = _strip_ws("".join(w["text"] for w in all_words))
    buckets = source_buckets
    if raw_compact == word_stream:
        sentences = [_strip_ws(item) for item in sentencex.segment(lang, raw_text) if item.strip()]
        if len(sentences) > 1:
            # A sentence boundary inside a timed word snaps to the end of that word.
            word_ends = []
            offset = 0
            for word in all_words:
                offset += len(_strip_ws(word["text"]))
                word_ends.append(offset)
            buckets = []
            start = offset = 0
            for sentence in sentences[:-1]:
                offset += len(sentence)
                stop = bisect_left(word_ends, offset) + 1
                if start < stop <= len(all_words):
                    buckets.append(all_words[start:stop])
                    start = stop
            if start < len(all_words):
                buckets.append(all_words[start:])
            buckets = _split_speaker_boundaries(buckets)

    chunks = [chunk for bucket in buckets for chunk in _split_long_bucket(bucket, max_chars)]
    if buckets is source_buckets and len(chunks) == len(segments) and original_word_timings_valid:
        # Preserve existing cue bounds and IDs when no resegmentation is needed.
        if all(
            seg["start_ms"] >= 0
            and 0 < seg["end_ms"] - seg["start_ms"] <= _MAX_DURATION_MS
            and (i == 0 or segments[i - 1]["end_ms"] <= seg["start_ms"])
            and len(seg["words"]) == len(chunks[i])
            and seg["text"] == "".join(w["text"] for w in chunks[i])
            for i, seg in enumerate(segments)
        ):
            return transcript
    buckets = chunks
    _merge_zero_duration(buckets, max_chars)

    rebuilt: list[dict[str, Any]] = []
    prev_end = 0
    for bucket in buckets:
        raw_start, raw_end = _bounds(bucket)
        start_ms = max(prev_end, raw_start)
        bucket_words = [
            {"text": w["text"], "start_ms": w["start_ms"], "end_ms": w["end_ms"]}
            for w in bucket
        ]
        bucket_speaker = _bucket_speaker(bucket)
        prev_speaker = rebuilt[-1].get("speaker_id") if rebuilt else None
        if raw_end <= start_ms and rebuilt:
            if _speakers_compatible(prev_speaker, bucket_speaker):
                # Overlapping or clamped Whisper timestamps collapsed this bucket
                # against the preceding cue; attach it rather than overshooting audio end.
                rebuilt[-1]["text"] += "".join(w["text"] for w in bucket)
                rebuilt[-1]["words"].extend(bucket_words)
                rebuilt[-1]["end_ms"] = max(rebuilt[-1]["end_ms"], raw_end)
                if bucket_speaker is not None and prev_speaker is None:
                    rebuilt[-1]["speaker_id"] = bucket_speaker
                prev_end = rebuilt[-1]["end_ms"]
                continue
            # Preserve speaker separation without pushing end_ms past raw_end (audio end).
            prev_start = rebuilt[-1]["start_ms"]
            if raw_end - prev_start >= 2:
                if raw_start > prev_start and raw_start < raw_end:
                    split = raw_start
                else:
                    split = prev_start + (raw_end - prev_start) // 2
                rebuilt[-1]["end_ms"] = split
                start_ms = split
                end_ms = raw_end
            else:
                start_ms = min(raw_start, max(0, raw_end - 1)) if raw_end > 0 else 0
                end_ms = max(start_ms + 1, raw_end)
            prev_end = end_ms
        else:
            end_ms = max(start_ms + 1, raw_end)
            prev_end = end_ms

        seg_out: dict[str, Any] = {
            "id": f"segment-{len(rebuilt) + 1:06d}",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": "".join(w["text"] for w in bucket),
            "words": bucket_words,
        }
        if bucket_speaker is not None:
            seg_out["speaker_id"] = bucket_speaker
        rebuilt.append(seg_out)

    return {
        "detected_language": transcript["detected_language"],
        "segments": rebuilt,
    }


def parse_srt_transcript(content: str, *, language: str = "en") -> dict[str, Any]:
    """Parse an SRT subtitle file into a canonical Transcript JSON object."""
    blocks = re.split(r"\r?\n\s*\r?\n", content.strip().lstrip("\ufeff"))
    segments: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        timing_idx = 1 if (lines[0].strip().isdigit() and len(lines) > 1) else 0
        match = SRT_TIMESTAMP_RE.match(lines[timing_idx].strip())
        if match is None or timing_idx + 1 >= len(lines):
            raise AppError(422, "INVALID_SUBTITLES", f"Invalid SRT block near: {lines[0][:60]}")
        start_ms = parse_timestamp_ms(*match.groups()[:4])
        end_ms = parse_timestamp_ms(*match.groups()[4:])
        text = " ".join(line.strip() for line in lines[timing_idx + 1 :]).strip()
        if not text:
            raise AppError(422, "INVALID_SUBTITLES", "SRT cue contains empty text.")
        if end_ms <= start_ms:
            raise AppError(422, "INVALID_SUBTITLES", f"SRT cue has non-positive duration ({start_ms} -> {end_ms}).")
        segments.append(
            {
                "id": f"segment-{len(segments) + 1:06d}",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
            }
        )
    if not segments:
        raise AppError(422, "INVALID_SUBTITLES", "The uploaded SRT file contains no valid subtitle cues.")
    return {"detected_language": language, "segments": segments}


def parse_srt_translation(
    content: str,
    transcript: dict[str, Any],
    *,
    target_language: str = "zh",
) -> dict[str, Any]:
    """Parse a translated SRT file into a canonical Translation JSON object matched to transcript."""
    clean_target_language = str(target_language or "").strip()
    if not clean_target_language:
        raise AppError(422, "INVALID_SUBTITLES", "Target language must not be blank.")
    try:
        parsed_transcript = Transcript.model_validate(transcript)
    except ValidationError as exc:
        raise AppError(422, "INVALID_SUBTITLES", f"Invalid upstream transcript: {exc}") from exc
    imported = parse_srt_transcript(content, language=clean_target_language)
    cues = imported["segments"]
    source_segments = parsed_transcript.segments
    if len(cues) != len(source_segments):
        raise AppError(
            422,
            "INVALID_SUBTITLES",
            f"Translated SRT has {len(cues)} cues, which does not match the {len(source_segments)} transcript segments.",
        )
    result = {
        "source_language": parsed_transcript.detected_language,
        "target_language": clean_target_language,
        "segments": [
            {"segment_id": src.id, "text": cue["text"]}
            for src, cue in zip(source_segments, cues, strict=True)
        ],
    }
    try:
        Translation.model_validate(result).match(parsed_transcript)
    except (ValidationError, ValueError) as exc:
        raise AppError(422, "INVALID_SUBTITLES", f"Invalid translated subtitles: {exc}") from exc
    return result


def build_downloaded_subtitle_pair(
    source_cues: list[dict[str, Any]],
    target_cues: list[dict[str, Any]] | None,
    *,
    source_language: str,
    target_language: str = "",
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Convert downloaded subtitle cues into canonical Transcript and optional Translation objects.

    When target cues are present and their cue count and timing match source cues, pairs them 1:1.
    When YouTube's human-translated track uses different cue segmentation, aligns onto the
    target track's monotonic timeline and groups overlapping source cues so each translated
    sentence stays intact for dubbing and review. Any target cue without an overlapping source
    cue is explicitly marked ``source_unmatched=True`` with empty source text rather than copying
    target text back into the source transcript.
    """
    if not source_cues:
        raise AppError(422, "INVALID_SUBTITLES", "Downloaded source subtitles contain no valid cues.")
    clean_src_lang = str(source_language or "en").strip() or "en"
    if not target_cues:
        transcript = {
            "detected_language": clean_src_lang,
            "segments": [
                {
                    "id": f"segment-{idx:06d}",
                    "start_ms": int(cue["start_ms"]),
                    "end_ms": int(cue["end_ms"]),
                    "text": str(cue["text"]).strip(),
                }
                for idx, cue in enumerate(source_cues, start=1)
            ],
        }
        Transcript.model_validate(transcript)
        return transcript, None

    clean_tgt_lang = str(target_language or "").strip()
    if not clean_tgt_lang:
        raise AppError(422, "INVALID_SUBTITLES", "Target language must not be blank.")

    timelines_aligned = len(source_cues) == len(target_cues) and all(
        abs(int(src["start_ms"]) - int(tgt["start_ms"])) <= 500
        and abs(int(src["end_ms"]) - int(tgt["end_ms"])) <= 500
        for src, tgt in zip(source_cues, target_cues, strict=True)
    )

    if timelines_aligned:
        transcript = {
            "detected_language": clean_src_lang,
            "segments": [
                {
                    "id": f"segment-{idx:06d}",
                    "start_ms": int(src["start_ms"]),
                    "end_ms": int(src["end_ms"]),
                    "text": str(src["text"]).strip(),
                }
                for idx, src in enumerate(source_cues, start=1)
            ],
        }
        translation = {
            "source_language": clean_src_lang,
            "target_language": clean_tgt_lang,
            "segments": [
                {"segment_id": f"segment-{idx:06d}", "text": str(tgt["text"]).strip()}
                for idx, tgt in enumerate(target_cues, start=1)
            ],
        }
    else:
        transcript_segments: list[dict[str, Any]] = []
        translation_segments: list[dict[str, Any]] = []
        for idx, tgt in enumerate(target_cues, start=1):
            seg_id = f"segment-{idx:06d}"
            t_start, t_end = int(tgt["start_ms"]), int(tgt["end_ms"])
            overlapping: list[str] = []
            for src in source_cues:
                s_start, s_end = int(src["start_ms"]), int(src["end_ms"])
                overlap = min(t_end, s_end) - max(t_start, s_start)
                if overlap > 0:
                    overlapping.append(str(src["text"]).strip())
            source_text = " ".join(part for part in overlapping if part).strip()
            seg_out: dict[str, Any] = {
                "id": seg_id,
                "start_ms": t_start,
                "end_ms": t_end,
                "text": source_text,
            }
            if not source_text:
                seg_out["source_unmatched"] = True
            transcript_segments.append(seg_out)
            translation_segments.append({"segment_id": seg_id, "text": str(tgt["text"]).strip()})
        transcript = {"detected_language": clean_src_lang, "segments": transcript_segments}
        translation = {
            "source_language": clean_src_lang,
            "target_language": clean_tgt_lang,
            "segments": translation_segments,
        }

    parsed_tr = Transcript.model_validate(transcript)
    Translation.model_validate(translation).match(parsed_tr)
    return transcript, translation
