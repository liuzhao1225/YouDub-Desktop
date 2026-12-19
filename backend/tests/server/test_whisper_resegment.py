"""Tests for #196 SentenceX Whisper word-aligned resegmentation and SRT import."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.app.server.errors import AppError
from backend.app.server.whisper_resegment import parse_srt_transcript, parse_srt_translation, resegment_whisper
from backend.app.v1.segments import Transcript, Translation, normalize_asr_result


def test_resegment_whisper_splits_english_into_sentences_and_preserves_word_contract():
    raw = {
        "text": " Hello Dr. Smith! How are you doing today? Everything works.",
        "language": "en",
        "segments": [
            {
                "start": 0.0,
                "end": 4.2,
                "text": " Hello Dr. Smith! How are you doing today? Everything works.",
                "speaker_id": "spk-1",
                "words": [
                    {"start": 0.0, "end": 0.4, "word": " Hello"},
                    {"start": 0.45, "end": 0.7, "word": " Dr."},
                    {"start": 0.75, "end": 1.1, "word": " Smith!"},
                    {"start": 1.4, "end": 1.6, "word": " How"},
                    {"start": 1.6, "end": 1.8, "word": " are"},
                    {"start": 1.8, "end": 2.0, "word": " you"},
                    {"start": 2.0, "end": 2.4, "word": " doing"},
                    {"start": 2.4, "end": 2.9, "word": " today?"},
                    {"start": 3.2, "end": 3.7, "word": " Everything"},
                    {"start": 3.7, "end": 4.2, "word": " works."},
                ],
            }
        ],
    }
    normalized = normalize_asr_result(raw)
    resegmented = resegment_whisper(raw["text"], normalized)
    validated = Transcript.model_validate(resegmented)
    assert [s.text.strip() for s in validated.segments] == [
        "Hello Dr. Smith!",
        "How are you doing today?",
        "Everything works.",
    ]
    assert validated.segments[0].start_ms == 0
    assert validated.segments[0].end_ms == 1100
    assert validated.segments[1].start_ms == 1400
    assert validated.segments[2].end_ms == 4200
    assert all(s.speaker_id == "spk-1" for s in validated.segments)


def test_resegment_merges_zero_duration_sentence_into_nearest_neighbor():
    raw = {
        "text": " First sentence. Wait. Second sentence.",
        "language": "en",
        "segments": [
            {
                "start": 0.0,
                "end": 5.0,
                "text": " First sentence. Wait. Second sentence.",
                "words": [
                    {"start": 0.0, "end": 0.5, "word": " First"},
                    {"start": 0.5, "end": 1.0, "word": " sentence."},
                    {"start": 1.2, "end": 1.2, "word": " Wait."},  # zero duration closer to First
                    {"start": 3.5, "end": 4.2, "word": " Second"},
                    {"start": 4.2, "end": 5.0, "word": " sentence."},
                ],
            }
        ],
    }
    normalized = normalize_asr_result(raw)
    resegmented = resegment_whisper(raw["text"], normalized)
    validated = Transcript.model_validate(resegmented)
    assert len(validated.segments) == 2
    assert validated.segments[0].text.strip() == "First sentence. Wait."


def test_resegment_real_issue_184_fixtures():
    fixtures_dir = Path(__file__).resolve().parents[1] / "fixtures"
    for name in ("asr_issue_184.json", "asr_issue_184_english.json"):
        raw = json.loads((fixtures_dir / name).read_text(encoding="utf-8"))
        normalized = normalize_asr_result(raw)
        raw_text = raw.get("text") or "".join(s["text"] for s in raw["segments"])
        resegmented = resegment_whisper(raw_text, normalized)
        validated = Transcript.model_validate(resegmented)
        assert len(validated.segments) >= 1
        assert all(seg.end_ms > seg.start_ms for seg in validated.segments)


def _segment(words, segment_id="segment-000001"):
    return {
        "id": segment_id,
        "start_ms": words[0]["start_ms"],
        "end_ms": words[-1]["end_ms"],
        "text": "".join(w["text"] for w in words),
        "words": words,
        "speaker_id": "spk-1",
    }


@pytest.mark.parametrize("raw_form", ["unpunctuated", "different_punctuation", "two_sentences"])
def test_resegment_long_whisper_output_preserves_every_timed_word(raw_form):
    words = [
        {"text": " Repetition", "start_ms": 500 + i * 1000, "end_ms": 1500 + i * 1000}
        for i in range(1000)
    ]
    intro = _segment([{"text": "Intro.", "start_ms": 0, "end_ms": 500}])
    long_segment = _segment(words, "segment-000002")
    segments = {
        "unpunctuated": [long_segment],
        "different_punctuation": [intro, long_segment],
        "two_sentences": [_segment(intro["words"] + words)],
    }[raw_form]
    raw_text = "".join(s["text"] for s in segments)
    if raw_form == "different_punctuation":
        raw_text = raw_text.replace("Intro.", "Intro,")
    result = resegment_whisper(raw_text, {"detected_language": "en", "segments": segments})
    cues = Transcript.model_validate(result).segments
    assert len(cues) > len(segments)
    if raw_form != "unpunctuated":
        assert cues[0].text == "Intro."
    assert all(0 < cue.end_ms - cue.start_ms <= 25_000 and len(cue.text) <= 350 for cue in cues)
    assert all(a.end_ms <= b.start_ms for a, b in zip(cues, cues[1:]))
    assert all(cue.speaker_id == "spk-1" and cue.text == "".join(w.text for w in cue.words) for cue in cues)
    assert [w.model_dump() for cue in cues for w in cue.words] == [w for seg in segments for w in seg["words"]]


@pytest.mark.parametrize(("use_comma", "first_count"), [(True, 18), (False, 12)])
def test_resegment_prefers_clause_then_longest_pause(use_comma, first_count):
    words = [
        {"text": " word," if use_comma and i == 17 else " word",
         "start_ms": i * 1000, "end_ms": i * 1000 + {11: 300, 21: 500}.get(i, 1000)}
        for i in range(32)
    ]
    segment = _segment(words)
    cues = Transcript.model_validate(resegment_whisper(
        segment["text"], {"detected_language": "en", "segments": [segment]},
    )).segments
    assert [len(cue.words) for cue in cues] == [first_count, len(words) - first_count]


@pytest.mark.parametrize(("lang", "token", "limit"), [("zh-CN", " 字", 220), ("en", "a ", 350)])
def test_resegment_fast_speech_at_character_limit(lang, token, limit):
    words = [{"text": token, "start_ms": i, "end_ms": i + 1} for i in range(500)]
    segment = _segment(words)
    cues = Transcript.model_validate(resegment_whisper(
        segment["text"], {"detected_language": lang, "segments": [segment]},
    )).segments
    assert "".join(cue.text for cue in cues) == segment["text"]
    lengths = [len(cue.text.replace(" ", "") if lang == "zh-CN" else cue.text) for cue in cues]
    assert lengths[0] == limit and max(lengths) == limit


def test_resegment_merges_zero_duration_tail_without_overshooting_audio_end():
    words = [
        {"text": "unalterable", "start_ms": 0, "end_ms": 30_000},
        {"text": " end", "start_ms": 30_000, "end_ms": 30_000},
    ]
    segment = _segment(words)
    cues = Transcript.model_validate(resegment_whisper(
        segment["text"], {"detected_language": "en", "segments": [segment]},
    )).segments
    assert [(cue.start_ms, cue.end_ms) for cue in cues] == [(0, 30_000)]
    assert cues[0].text == "unalterable end"
    assert [w.model_dump() for cue in cues for w in cue.words] == words


def test_resegment_merges_trailing_zero_duration_sentence_past_soft_cap():
    words = [
        {"text": " Long", "start_ms": 0, "end_ms": 12_000},
        {"text": " sentence.", "start_ms": 12_000, "end_ms": 24_000},
        {"text": " Yeah.", "start_ms": 26_000, "end_ms": 26_000},
    ]
    segment = _segment(words)
    cues = Transcript.model_validate(resegment_whisper(
        segment["text"], {"detected_language": "en", "segments": [segment]},
    )).segments
    assert max(cue.end_ms for cue in cues) == 26_000
    assert [(cue.start_ms, cue.end_ms) for cue in cues] == [(0, 26_000)]
    assert [w.model_dump() for cue in cues for w in cue.words] == words


def test_resegment_merges_overlapping_tail_bucket_without_overshoot():
    words = [
        {"text": " First.", "start_ms": 0, "end_ms": 10_000},
        {"text": " Overlap.", "start_ms": 9_900, "end_ms": 10_000},
    ]
    segment = _segment(words)
    cues = Transcript.model_validate(resegment_whisper(
        segment["text"], {"detected_language": "en", "segments": [segment]},
    )).segments
    assert [(cue.start_ms, cue.end_ms) for cue in cues] == [(0, 10_000)]
    assert cues[0].text == " First. Overlap."
    assert [w.model_dump() for cue in cues for w in cue.words] == words


def test_parse_srt_transcript():
    srt = (
        "1\n"
        "00:00:00,500 --> 00:00:02,000\n"
        "Hello world\n\n"
        "2\n"
        "00:00:02,250 --> 00:00:04,500\n"
        "Second line\n"
    )
    transcript = parse_srt_transcript(srt, language="en")
    validated = Transcript.model_validate(transcript)
    assert len(validated.segments) == 2
    assert validated.segments[0].start_ms == 500
    assert validated.segments[1].end_ms == 4500


def test_parse_srt_translation_matches_transcript_ids_and_languages():
    transcript = {
        "detected_language": "en",
        "segments": [
            {"id": "seg-custom-1", "start_ms": 500, "end_ms": 2000, "text": "Hello world"},
            {"id": "seg-custom-2", "start_ms": 2250, "end_ms": 4500, "text": "Second line"},
        ],
    }
    zh_srt = (
        "\ufeff1\n"
        "00:00:00,500 --> 00:00:02,000\n"
        "你好世界\n\n"
        "2\n"
        "00:00:02,250 --> 00:00:04,500\n"
        "第二行\n"
    )
    translation = parse_srt_translation(zh_srt, transcript, target_language="zh")
    validated = Translation.model_validate(translation)
    matched = validated.match(Transcript.model_validate(transcript))
    assert validated.source_language == "en"
    assert validated.target_language == "zh"
    assert matched == {"seg-custom-1": "你好世界", "seg-custom-2": "第二行"}


def test_parse_srt_translation_rejects_mismatched_cue_count():
    transcript = {
        "detected_language": "en",
        "segments": [
            {"id": "segment-000001", "start_ms": 0, "end_ms": 1000, "text": "One"},
            {"id": "segment-000002", "start_ms": 1000, "end_ms": 2000, "text": "Two"},
        ],
    }
    zh_srt = "1\n00:00:00,000 --> 00:00:01,000\n第一句\n"
    with pytest.raises(AppError) as exc_info:
        parse_srt_translation(zh_srt, transcript, target_language="zh")
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INVALID_SUBTITLES"
    assert "1 cues" in exc_info.value.message
    assert "2 transcript segments" in exc_info.value.message


def test_parse_srt_translation_rejects_blank_target_language():
    transcript = {
        "detected_language": "en",
        "segments": [{"id": "segment-000001", "start_ms": 0, "end_ms": 1000, "text": "One"}],
    }
    zh_srt = "1\n00:00:00,000 --> 00:00:01,000\n第一句\n"
    with pytest.raises(AppError) as exc_info:
        parse_srt_translation(zh_srt, transcript, target_language="   ")
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "INVALID_SUBTITLES"


def test_resegment_never_merges_across_distinct_speakers():
    # 1. Sentence splitter sees "Hello world." as one sentence, but words belong to two speakers.
    transcript = {
        "detected_language": "en",
        "segments": [
            {
                "id": "segment-000001",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "Hello",
                "speaker_id": "spk-1",
                "words": [{"text": "Hello", "start_ms": 0, "end_ms": 1000}],
            },
            {
                "id": "segment-000002",
                "start_ms": 1100,
                "end_ms": 2200,
                "text": " world. Next sentence.",
                "speaker_id": "spk-2",
                "words": [
                    {"text": " world.", "start_ms": 1100, "end_ms": 1500},
                    {"text": " Next", "start_ms": 1600, "end_ms": 1900},
                    {"text": " sentence.", "start_ms": 1900, "end_ms": 2200},
                ],
            },
        ],
    }
    result = resegment_whisper("Hello world. Next sentence.", transcript)
    validated = Transcript.model_validate(result)
    assert [(s.speaker_id, s.text.strip()) for s in validated.segments] == [
        ("spk-1", "Hello"),
        ("spk-2", "world."),
        ("spk-2", "Next sentence."),
    ]

    # 2. Zero-duration and overlapping tail segments must also never merge across distinct speakers.
    overlap_transcript = {
        "detected_language": "en",
        "segments": [
            {
                "id": "segment-000001",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "First.",
                "speaker_id": "spk-1",
                "words": [{"text": "First.", "start_ms": 0, "end_ms": 1000}],
            },
            {
                "id": "segment-000002",
                "start_ms": 1000,
                "end_ms": 1000,
                "text": " Wait.",
                "speaker_id": "spk-2",
                "words": [{"text": " Wait.", "start_ms": 1000, "end_ms": 1000}],
            },
        ],
    }
    overlap_res = resegment_whisper("First. Wait.", overlap_transcript)
    overlap_validated = Transcript.model_validate(overlap_res)
    assert [(s.speaker_id, s.text.strip()) for s in overlap_validated.segments] == [
        ("spk-1", "First."),
        ("spk-2", "Wait."),
    ]
    assert overlap_validated.segments[-1].end_ms <= 1000

    # 3. Cross-speaker tail overlap (A 0..1000, B 900..1000) stays within audio duration (<= 1000).
    tail_overlap = {
        "detected_language": "en",
        "segments": [
            {
                "id": "segment-000001",
                "start_ms": 0,
                "end_ms": 1000,
                "text": "Speaker A.",
                "speaker_id": "spk-A",
                "words": [{"text": "Speaker A.", "start_ms": 0, "end_ms": 1000}],
            },
            {
                "id": "segment-000002",
                "start_ms": 900,
                "end_ms": 1000,
                "text": "Speaker B.",
                "speaker_id": "spk-B",
                "words": [{"text": "Speaker B.", "start_ms": 900, "end_ms": 1000}],
            },
        ],
    }
    tail_res = resegment_whisper("Speaker A. Speaker B.", tail_overlap)
    tail_validated = Transcript.model_validate(tail_res)
    assert [(s.speaker_id, s.start_ms, s.end_ms) for s in tail_validated.segments] == [
        ("spk-A", 0, 900),
        ("spk-B", 900, 1000),
    ]
