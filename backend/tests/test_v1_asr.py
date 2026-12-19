from __future__ import annotations

import json
import subprocess
import sys
import wave
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.app.v1 import asr, asr_process, media
from backend.app.v1.contracts import TaskConfig
from backend.app.v1.errors import ApiError, OperationCancelledError
from backend.app.v1.steps import StageContext
from backend.app.v1.segments import Transcript, normalize_asr_result


@pytest.fixture
def raw_result():
    return {"text": " Hello.  World!", "language": "en", "segments": [
        {"id": 7, "start": 0.123, "end": 1.456, "text": " Hello. ", "speaker": "speaker-a",
         "words": [{"start": 0.123, "end": 1.456, "word": " Hello."}]},
        {"id": 8, "start": 2, "end": 2.99, "text": " World!", "temperature": 0,
         "words": [{"start": 2, "end": 2.99, "word": " World!"}]},
    ]}


@pytest.fixture
def context(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    (models / "small.pt").write_bytes(b"test-checkpoint")
    monkeypatch.setenv("YOUDUB_WHISPER_MODELS_DIR", str(models))
    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 16000 * 2 * 3)
    info = tmp_path / "media.json"
    info.write_text(json.dumps({"duration_ms": 3000}), encoding="utf-8")
    config = TaskConfig.model_validate({
        "source_language": "auto", "target_language": "zh", "output_mode": "subtitles", "keep_background": False,
        "asr": {"adapter": "whisper", "model": "small", "device": "cpu"},
        "translation": {"adapter": "openai", "model": "test-model", "device": "remote"},
        "tts": None, "separation": None,
    })
    return StageContext(stage="asr", config=config, input_files={"source_audio": source, "media_info": info},
                        work_dir=tmp_path / "asr")


def test_catalog_uses_only_known_nonempty_local_checkpoint_metadata(tmp_path, monkeypatch):
    monkeypatch.delenv("YOUDUB_WHISPER_MODELS_DIR", raising=False)
    assert asr.model_directory() == tmp_path / "desktop-runtime" / "models" / "whisper"
    assert asr.available_models() == []
    root = tmp_path / "installed-whisper"
    root.mkdir()
    (root / "small.pt").write_bytes(b"small")
    (root / "tiny.en.pt").write_bytes(b"english")
    (root / "large-v3-turbo.pt").write_bytes(b"turbo")
    (root / "base.pt").touch()
    (root / "medium.pt").mkdir()
    (root / "arbitrary.pt").write_bytes(b"other")
    monkeypatch.setenv("YOUDUB_WHISPER_MODELS_DIR", str(root))
    # A missing model package must not affect this filesystem-only inventory.
    monkeypatch.setitem(sys.modules, "whisper", None)
    assert asr.available_models() == ["tiny.en", "small", "large-v3-turbo"]


def test_normalization_preserves_words_order_and_detected_language(raw_result):
    before = deepcopy(raw_result)
    normalized = normalize_asr_result(raw_result)
    assert normalized == {"detected_language": "en", "segments": [
        {"id": "segment-000001", "start_ms": 123, "end_ms": 1456, "text": " Hello. ", "speaker_id": "speaker-a",
         "words": [{"text": " Hello.", "start_ms": 123, "end_ms": 1456}]},
        {"id": "segment-000002", "start_ms": 2000, "end_ms": 2990, "text": " World!",
         "words": [{"text": " World!", "start_ms": 2000, "end_ms": 2990}]},
    ]}
    assert raw_result == before
    assert normalize_asr_result(raw_result) == normalized


def word_result(words, *, speaker="narrator"):
    return {"language": "en", "segments": [{
        "start": words[0][0], "end": words[-1][1],
        "text": "".join(text for _, _, text in words), "speaker_id": speaker,
        "words": [{"start": start, "end": end, "word": text} for start, end, text in words],
    }]}


@pytest.mark.parametrize("fixture_name,expected_lang,expected_count,expected_starts", [
    ("asr_issue_184.json", "zh", 5, [0, 6480, 9880, 15480, 18680]),
    ("asr_issue_184_english.json", "en", 1, [2598580]),
])
def test_issue_184_fixtures_preserve_whisper_segments_and_words(fixture_name, expected_lang, expected_count, expected_starts):
    raw = json.loads((Path(__file__).parent / "fixtures" / fixture_name).read_text(encoding="utf-8"))
    before = deepcopy(raw)
    normalized = normalize_asr_result(raw)
    Transcript.model_validate(normalized)
    assert normalized["detected_language"] == expected_lang
    segments = normalized["segments"]
    assert len(segments) == len(raw["segments"]) == expected_count
    assert [segment["start_ms"] for segment in segments] == expected_starts
    for segment, source in zip(segments, raw["segments"]):
        assert segment["text"] == source["text"]
        assert segment["start_ms"] == round(source["start"] * 1000)
        assert segment["end_ms"] == round(source["end"] * 1000)
        assert segment["words"] == [
            {"text": word["word"], "start_ms": round(word["start"] * 1000),
             "end_ms": round(word["end"] * 1000)} for word in source["words"]
        ]
    assert raw == before


def test_words_outside_provider_segments_keep_original_timing():
    raw = word_result([(.2, .5, " First,"), (.8, 1.4, " second.")])
    raw["segments"][0].update(start=.3, end=1.2)
    before = deepcopy(raw)
    segment = normalize_asr_result(raw)["segments"][0]
    assert (segment["start_ms"], segment["end_ms"]) == (300, 1200)
    assert segment["text"] == raw["segments"][0]["text"]
    assert segment["speaker_id"] == "narrator"
    assert segment["words"] == [
        {"text": " First,", "start_ms": 200, "end_ms": 500},
        {"text": " second.", "start_ms": 800, "end_ms": 1400},
    ]
    assert raw == before


def test_adapter_preserves_word_timing_for_consumer_validation():
    raw = word_result([(.2, .5, " First,"), (1.4, .8, " second.")])
    raw["segments"][0].update(start=.3, end=1.2)
    before = deepcopy(raw)
    segment = normalize_asr_result(raw)["segments"][0]
    assert segment["words"][1] == {"text": " second.", "start_ms": 1400, "end_ms": 800}
    assert raw == before


@pytest.mark.parametrize("words", [None, [], [{"start": .3, "end": .7, "word": " Different"}]])
def test_provider_segments_preserve_absent_or_independent_words(words):
    seg = {"start": 0, "end": 2, "text": " One. Two."}
    if words is not None:
        seg["words"] = words
    raw = {"language": "en", "segments": [seg]}
    before = deepcopy(raw)
    segment = normalize_asr_result(raw)["segments"][0]
    assert segment["text"] == " One. Two."
    if words is None:
        assert "words" not in segment
    else:
        assert segment["words"] == [
            {"text": w["word"], "start_ms": round(w["start"] * 1000), "end_ms": round(w["end"] * 1000)} for w in words
        ]
    assert raw == before


@pytest.mark.parametrize("change", [
    lambda result: result.update(segments=[]),
    lambda result: result.pop("language"),
    lambda result: result["segments"][0].update(start="0.1"),
    lambda result: result["segments"][0].update(start=True),
    lambda result: result["segments"][0].update(start=-0.1),
    lambda result: result["segments"][0].update(end=float("nan")),
    lambda result: result["segments"][0].update(text=" \n"),
    lambda result: result["segments"][0].update(speaker_id=2),
])
def test_invalid_results_are_explicit_errors_without_retiming(raw_result, change):
    change(raw_result)
    with pytest.raises(ApiError) as error:
        normalize_asr_result(raw_result)
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"


def test_run_passes_config_checkpoint_and_vocals_and_keeps_full_raw_result(context, raw_result, monkeypatch):
    vocals = context.work_dir.parent / "vocals.wav"
    vocals.write_bytes(context.input_files["source_audio"].read_bytes())
    context = replace(context, input_files={**context.input_files, "vocals": vocals})
    commands = []

    def invoke(command, **kwargs):
        commands.append(command)
        assert kwargs["check_cancel"] is context.check_cancel
        output = Path(command[command.index("--output-path") + 1])
        output.write_text(json.dumps(raw_result), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("WHISPER_MODEL", "legacy-unselected-model")
    monkeypatch.setattr(media, "run_media", invoke)
    progress = []
    result = asr.run(context, lambda value, message: progress.append((value, message)))
    command = commands[0]
    assert command[0] == sys.executable
    assert command[command.index("--model-path") + 1] == str((asr.model_directory() / "small.pt").resolve())
    assert command[command.index("--audio-path") + 1] == str(vocals.resolve())
    assert command[command.index("--device") + 1] == "cpu"
    assert command[command.index("--language") + 1] == "auto"
    assert json.loads(result.output_files["asr_raw"].read_text()) == raw_result
    assert json.loads(result.output_files["transcript"].read_text()) == normalize_asr_result(raw_result)
    assert progress[-1][0] == 1


def test_run_preserves_provider_timestamps_past_media_end(context, monkeypatch):
    context.input_files["media_info"].write_text(json.dumps({"duration_ms": 2944}))
    raw = word_result([(2, 2.962, " Last.")])

    def invoke(command, **kwargs):
        Path(command[command.index("--output-path") + 1]).write_text(json.dumps(raw))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", invoke)
    result = asr.run(context, lambda *_: None)
    transcript = json.loads(result.output_files["transcript"].read_text())
    assert transcript["segments"][-1]["end_ms"] == 2962
    assert transcript["segments"][-1]["words"][-1]["end_ms"] == 2962
    assert json.loads(result.output_files["asr_raw"].read_text()) == raw


@pytest.mark.parametrize("missing", ["checkpoint", "source_audio"])
def test_run_rejects_missing_inputs_before_starting_model(context, monkeypatch, missing):
    path = asr.model_directory() / "small.pt" if missing == "checkpoint" else context.input_files[missing]
    path.unlink()
    monkeypatch.setattr(media, "run_media", lambda *args, **kwargs: pytest.fail("model must not start"))
    with pytest.raises(ApiError) as error:
        asr.run(context, lambda *args: None)
    assert error.value.content["error"]["code"] == ("MODEL_NOT_READY" if missing == "checkpoint" else "INPUT_MISSING")


@pytest.mark.parametrize("stderr,code", [
    ('{"code":"MODEL_NOT_READY","message":"Install openai-whisper.","field":"asr.model"}', "MODEL_NOT_READY"),
    ("unexpected process crash", "WORKER_EXITED"),
])
def test_run_propagates_child_failure_without_claiming_output(context, monkeypatch, stderr, code):
    monkeypatch.setattr(media, "run_media", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 1, "", stderr))
    with pytest.raises(ApiError) as error:
        asr.run(context, lambda *args: None)
    assert error.value.content["error"]["code"] == code
    assert not (context.work_dir / "transcript.json").exists()


def test_run_requires_child_output(context, monkeypatch):
    monkeypatch.setattr(media, "run_media", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 0, "", ""))
    with pytest.raises(ApiError) as error:
        asr.run(context, lambda *args: None)
    assert error.value.content["error"]["code"] == "STAGE_OUTPUT_MISSING"


def test_cancellation_reaps_asr_child_before_returning(context, cancelled_media_process):
    with pytest.raises(OperationCancelledError, match="The host cancelled this invocation") as error:
        asr.run(replace(context, check_cancel=cancelled_media_process), lambda *args: None)
    assert error.value.code == "CANCELLED"
    assert not (context.work_dir / "transcript.json").exists()


def child_arguments(context, *, device="cpu", language="auto"):
    return ["--model-path", str(asr.model_directory() / "small.pt"),
            "--audio-path", str(context.input_files["source_audio"]),
            "--output-path", str(context.work_dir.parent / "child.json"),
            "--device", device, "--language", language]


@pytest.mark.parametrize("device,language", [("cpu", "auto"), ("cuda:1", "ja")])
def test_child_uses_local_path_and_selected_device_language_without_downloading(context, raw_result, monkeypatch, device, language):
    calls = []

    def transcribe(path, **kwargs):
        calls.append(("transcribe", path, kwargs))
        return raw_result

    def load_model(name, **kwargs):
        calls.append(("load", name, kwargs))
        assert Path(name).is_absolute() and Path(name).is_file()
        return SimpleNamespace(transcribe=transcribe)

    monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=load_model))
    assert asr_process.main(child_arguments(context, device=device, language=language)) == 0
    assert calls[0] == ("load", str((asr.model_directory() / "small.pt").resolve()), {"device": device})
    assert calls[1][2] == {
        "language": None if language == "auto" else language,
        "task": "transcribe",
        "fp16": device.startswith("cuda:"),
        "word_timestamps": True,
        "condition_on_previous_text": False,
        "hallucination_silence_threshold": 2.0,
        "verbose": False,
    }
    assert json.loads((context.work_dir.parent / "child.json").read_text()) == raw_result


def test_child_missing_package_reports_model_not_ready(context, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "whisper", None)
    assert asr_process.main(child_arguments(context)) == 1
    error = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert error["code"] == "MODEL_NOT_READY"
    assert not (context.work_dir.parent / "child.json").exists()


def test_child_corrupt_checkpoint_is_not_deleted_retried_or_downloaded(context, monkeypatch, capsys):
    calls = []

    def load_model(name, **kwargs):
        calls.append(name)
        raise RuntimeError("invalid checkpoint")

    monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=load_model))
    checkpoint = asr.model_directory() / "small.pt"
    before = checkpoint.read_bytes()
    assert asr_process.main(child_arguments(context)) == 1
    assert checkpoint.read_bytes() == before
    assert len(calls) == 1
    captured = capsys.readouterr()
    assert "invalid checkpoint" in captured.err
    assert json.loads(captured.err.strip().splitlines()[-1])["code"] == "MODEL_NOT_READY"


@pytest.mark.parametrize("words", [[None], [{}], [{"word": " Hello."}], "invalid-words"])
def test_malformed_word_objects_report_provider_error(raw_result, words):
    raw_result["segments"][0]["words"] = words
    with pytest.raises(ApiError) as error:
        normalize_asr_result(raw_result)
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"
    assert error.value.status_code == 502


def test_whisper_cleared_empty_placeholder_segments_are_skipped(raw_result):
    expected_count = len(raw_result["segments"])
    raw_result["segments"].insert(
        0,
        {"start": 0.0, "end": 0.0, "text": "", "tokens": [], "words": []},
    )
    normalized = normalize_asr_result(raw_result)
    assert len(normalized["segments"]) == expected_count
    assert [seg["id"] for seg in normalized["segments"]] == [f"segment-{i:06d}" for i in range(1, expected_count + 1)]
    assert normalized["segments"][0]["text"] == raw_result["segments"][1]["text"]


def test_all_cleared_placeholder_segments_still_raise_invalid():
    result = {
        "language": "en",
        "segments": [{"start": 0.0, "end": 0.0, "text": "", "tokens": [], "words": []}],
    }
    with pytest.raises(ApiError) as error:
        normalize_asr_result(result)
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"
    assert error.value.status_code == 502


def test_task_hint_reaches_child_and_whisper_inference(context, raw_result, monkeypatch):
    context.config.asr.initial_prompt = "YouDub."
    commands = []

    def invoke(command, **kwargs):
        commands.append(command)
        Path(command[command.index("--output-path") + 1]).write_text(json.dumps(raw_result))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", invoke)
    result = asr.run(context, lambda *args: None)
    assert commands[0][commands[0].index("--initial-prompt") + 1] == "YouDub."
    assert json.loads(result.output_files["asr_raw"].read_text()) == raw_result

    options = {}

    def transcribe(path, **kwargs):
        options.update(kwargs)
        return raw_result

    monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=lambda *a, **kw: SimpleNamespace(transcribe=transcribe)))
    assert asr_process.main(child_arguments(context) + ["--initial-prompt", "YouDub."]) == 0
    assert options["initial_prompt"] == "YouDub."
    assert options["carry_initial_prompt"] is True
