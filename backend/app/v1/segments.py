"""Files passed between the transcription, translation and media steps."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import Field, ValidationError, field_validator, model_validator

from .data_contracts import Contract, NonEmptyString
from .errors import ApiError

LANGUAGES = ("en", "zh", "ja")


class TimedWord(Contract):
    text: NonEmptyString
    start_ms: Annotated[int, Field(ge=0)]
    end_ms: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.end_ms < self.start_ms or not self.text.strip():
            raise ValueError("Word timing or text is invalid")
        return self


class Segment(Contract):
    id: NonEmptyString
    start_ms: Annotated[int, Field(ge=0)]
    end_ms: Annotated[int, Field(gt=0)]
    text: str
    speaker_id: NonEmptyString | None = None
    words: list[TimedWord] | None = None
    source_unmatched: bool = False

    @model_validator(mode="after")
    def validate_interval(self) -> Self:
        if self.end_ms <= self.start_ms:
            raise ValueError("Segment end must follow its start")
        if self.source_unmatched:
            if self.text.strip():
                raise ValueError("Unmatched source segment must not have non-blank text")
            if self.words is not None:
                raise ValueError("Unmatched source segment must not have word timings")
            return self
        if not self.text.strip():
            raise ValueError("Segment text must not be blank")
        if self.words is not None:
            if not self.words or "".join(word.text for word in self.words).strip() != self.text.strip():
                raise ValueError("Word text must reproduce the complete utterance")
        return self


class Transcript(Contract):
    detected_language: NonEmptyString
    segments: Annotated[list[Segment], Field(min_length=1)]

    @field_validator("segments")
    @classmethod
    def unique_ids(cls, segments: list[Segment]) -> list[Segment]:
        if len({item.id for item in segments}) != len(segments):
            raise ValueError("Transcript segment IDs must be unique")
        return segments

    def unmatched_segment_ids(self) -> list[str]:
        return [item.id for item in self.segments if item.source_unmatched]


class TranslatedSegment(Contract):
    segment_id: NonEmptyString
    text: NonEmptyString

    @field_validator("text")
    @classmethod
    def nonblank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Translated text must not be blank")
        return value


class Translation(Contract):
    source_language: NonEmptyString
    target_language: NonEmptyString
    segments: Annotated[list[TranslatedSegment], Field(min_length=1)]

    def match(self, transcript: Transcript) -> dict[str, str]:
        ids = [item.segment_id for item in self.segments]
        if len(set(ids)) != len(ids) or set(ids) != {item.id for item in transcript.segments}:
            raise ValueError("Each original segment must have exactly one translation")
        if self.source_language != transcript.detected_language:
            raise ValueError("Translation source language differs from the transcript")
        return {item.segment_id: item.text for item in self.segments}


def read_transcript(path: Path, *, stage: str) -> Transcript:
    try:
        return Transcript.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        raise ApiError(500, "INVALID_PROVIDER_RESULT", "The transcription file is missing or invalid.", stage=stage) from exc


def read_translation(path: Path, transcript: Transcript, *, stage: str) -> Translation:
    try:
        result = Translation.model_validate_json(path.read_bytes())
        result.match(transcript)
        return result
    except (OSError, ValueError) as exc:
        raise ApiError(500, "INVALID_PROVIDER_RESULT", "The translation file does not match the original segments.", stage=stage) from exc


def _invalid_asr(message: str) -> ApiError:
    return ApiError(502, "INVALID_PROVIDER_RESULT", message, stage="asr", action="retry")


def _seconds_to_milliseconds(value: Any) -> int:
    try:
        valid = type(value) in {int, float} and math.isfinite(value) and value >= 0
        if valid:
            return round(value * 1000)
    except (OverflowError, ValueError):
        pass
    raise _invalid_asr("Whisper returned an invalid segment timestamp.")


def normalize_asr_result(result: Any) -> dict[str, Any]:
    """Adapt ASR provider field names and time units without rewriting the model's output."""
    if not isinstance(result, dict):
        raise _invalid_asr("Whisper did not return a transcription object.")
    language = result.get("language")
    if not isinstance(language, str) or not language.strip():
        raise _invalid_asr("Whisper did not return the detected source language.")
    raw_segments = result.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        raise _invalid_asr("Whisper did not return any speech segments.")
    segments = []
    for raw in raw_segments:
        if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
            raise _invalid_asr("Whisper returned an empty or invalid speech segment.")
        start_ms, end_ms = _seconds_to_milliseconds(raw.get("start")), _seconds_to_milliseconds(raw.get("end"))
        if not raw["text"].strip():
            # openai-whisper clears instantaneous or blank segments in-place (text="", tokens=[], words=[])
            # while leaving them in segments; skip those empty placeholders.
            raw_words, raw_tokens = raw.get("words"), raw.get("tokens")
            if (raw_words is None or raw_words == []) and (raw_tokens is None or raw_tokens == []):
                continue
            raise _invalid_asr("Whisper returned an empty or invalid speech segment.")
        speaker = raw.get("speaker_id", raw.get("speaker"))
        if speaker is not None:
            if not isinstance(speaker, str) or not speaker.strip():
                raise _invalid_asr("Whisper returned an invalid speaker identifier.")
        segment: dict[str, Any] = {
            "id": f"segment-{len(segments) + 1:06d}",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": raw["text"],
        }
        if speaker is not None:
            segment["speaker_id"] = speaker
        if raw.get("words") is not None:
            if not isinstance(raw["words"], list):
                raise _invalid_asr("Whisper returned invalid word timestamps.")
            try:
                segment["words"] = [
                    {
                        "text": word["word"],
                        "start_ms": _seconds_to_milliseconds(word["start"]),
                        "end_ms": _seconds_to_milliseconds(word["end"]),
                    }
                    for word in raw["words"]
                ]
            except (KeyError, TypeError) as exc:
                raise _invalid_asr("Whisper returned invalid word timestamps.") from exc
        segments.append(segment)
    if not segments:
        raise _invalid_asr("Whisper did not return any speech segments.")
    return {"detected_language": language, "segments": segments}
