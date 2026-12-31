"""Tests for local Qwen3-ASR transcription, silence chunking, forced-aligner word mapping, and server integration."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from backend.app.server.events import EventHub
from backend.app.server.resources import ResourceManager
from backend.app.server.settings import SettingsStore
from backend.app.server.stage_worker import _base_task_config
from backend.app.server.whisper_resegment import resegment_whisper
from backend.app.server.workflows import build_node_types
from backend.app.v1 import asr, qwen_asr
from backend.app.v1.contracts import TaskConfig
from backend.app.v1.errors import ApiError
from backend.app.v1.segments import normalize_asr_result
from backend.app.v1.steps import StageContext


def _touch_qwen_asr_model(root: Path, variant: str = "Qwen3-ASR-0.6B-hf") -> Path:
    model_dir = root / variant
    model_dir.mkdir(parents=True, exist_ok=True)
    for name in qwen_asr.REQUIRED_FILES:
        (model_dir / name).write_text("stub", encoding="utf-8")
    return model_dir


def test_split_audio_chunks_short_and_silence_boundaries():
    sr = 16000
    short = np.ones(sr * 10, dtype=np.float32) * 0.1
    assert qwen_asr.split_audio_chunks(short, sr) == [(0, sr * 10)]

    # 80 s signal with clear silence pauses around 24 s and 49 s.
    audio = np.ones(sr * 80, dtype=np.float32) * 0.2
    audio[sr * 23 : sr * 25] = 0.0
    audio[sr * 48 : sr * 50] = 0.0
    chunks = qwen_asr.split_audio_chunks(audio, sr, target_chunk_s=25.0, max_chunk_s=45.0)
    assert len(chunks) == 3
    assert chunks[0][0] == 0
    assert chunks[-1][1] == sr * 80
    # Cuts should land inside the 23..25 s and 48..50 s silence windows.
    assert 23 * sr <= chunks[0][1] <= 25 * sr + 320
    assert 48 * sr <= chunks[1][1] <= 50 * sr + 320
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert prev[1] == nxt[0]
        assert prev[1] - prev[0] <= sr * 45


def test_map_language_to_iso():
    assert qwen_asr.map_language_to_iso("Chinese") == "zh"
    assert qwen_asr.map_language_to_iso("Cantonese") == "zh"
    assert qwen_asr.map_language_to_iso("English") == "en"
    assert qwen_asr.map_language_to_iso("Japanese") == "ja"
    assert qwen_asr.map_language_to_iso("zh-CN") == "zh"
    assert qwen_asr.map_language_to_iso("None") is None
    assert qwen_asr.map_language_to_iso("") is None


def test_align_words_to_display_tokens_preserves_punctuation_and_resegments():
    text = "你好，世界！Welcome to YouDub."
    aligned = [
        {"text": "你", "start_time": 0.10, "end_time": 0.25},
        {"text": "好", "start_time": 0.25, "end_time": 0.45},
        {"text": "世", "start_time": 0.50, "end_time": 0.70},
        {"text": "界", "start_time": 0.70, "end_time": 0.95},
        {"text": "Welcome", "start_time": 1.10, "end_time": 1.50},
        {"text": "to", "start_time": 1.50, "end_time": 1.65},
        {"text": "YouDub", "start_time": 1.65, "end_time": 2.10},
    ]
    words = qwen_asr.align_words_to_display_tokens(
        text,
        aligned,
        chunk_start_ms=10_000,
        chunk_duration_ms=2_500,
    )
    assert words is not None
    assert "".join(w["word"] for w in words) == text
    assert words[1]["word"] == "好，"
    assert words[3]["word"] == "界！"
    assert words[0]["start"] == 10.1
    assert words[-1]["end"] == 12.1

    normalized = normalize_asr_result(
        {
            "language": "zh",
            "text": text,
            "segments": [{"start": 10.1, "end": 12.1, "text": text, "words": words}],
        }
    )
    resegmented = resegment_whisper(text, normalized)
    assert len(resegmented["segments"]) == 2
    assert resegmented["segments"][0]["text"] == "你好，世界！"
    assert resegmented["segments"][1]["text"] == "Welcome to YouDub."


def test_align_words_to_display_tokens_returns_none_on_mismatch():
    assert qwen_asr.align_words_to_display_tokens(
        "Hello world.",
        [{"text": "Goodbye", "start_time": 0.0, "end_time": 0.5}],
        chunk_start_ms=0,
        chunk_duration_ms=1000,
    ) is None


def test_asr_dispatches_to_qwen_asr_and_normalizes_output(monkeypatch, tmp_path):
    models_root = tmp_path / "models" / "qwen3-asr"
    _touch_qwen_asr_model(models_root, "Qwen3-ASR-0.6B-hf")
    monkeypatch.setenv("YOUDUB_QWEN_ASR_MODELS_DIR", str(models_root))
    monkeypatch.setattr("backend.app.v1.forced_alignment.available_models", lambda: [])

    wav_path = tmp_path / "vocals.wav"
    sf.write(wav_path, np.zeros(16000, dtype=np.float32), 16000)

    seen_cmd: list[str] = []

    def fake_run_media(cmd, *, check_cancel, on_stdout_line=None):
        seen_cmd.extend(cmd)
        out_path = Path(cmd[cmd.index("--output-path") + 1])
        out_path.write_text(
            json.dumps(
                {
                    "language": "zh",
                    "text": "大家好，欢迎使用。",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "大家好，欢迎使用。"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        if on_stdout_line:
            on_stdout_line(json.dumps({"event": "loaded", "chunks": 1}))
            on_stdout_line(json.dumps({"event": "chunk", "done": 1, "total": 1}))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("backend.app.v1.media.run_media", fake_run_media)

    cfg = TaskConfig.model_validate(
        {
            "source_language": "auto",
            "target_language": "en",
            "output_mode": "subtitles",
            "keep_background": False,
            "asr": {"adapter": "qwen_asr", "model": "Qwen3-ASR-0.6B-hf", "device": "cpu", "initial_prompt": "YouDub"},
            "translation": {"adapter": "openai", "model": "gpt-4o", "device": "remote"},
            "tts": None,
            "separation": None,
        }
    )
    progress_events: list[tuple[float | None, str]] = []
    ctx = StageContext(
        stage="asr",
        config=cfg,
        input_files={"source_audio": wav_path},
        work_dir=tmp_path / "work",
        check_cancel=lambda: None,
    )
    completed = asr.run(ctx, lambda ratio, msg: progress_events.append((ratio, msg)))
    assert "qwen_asr_process.py" in seen_cmd[1]
    assert "--initial-prompt" in seen_cmd
    transcript = json.loads(completed.output_files["transcript"].read_text(encoding="utf-8"))
    assert transcript["detected_language"] == "zh"
    assert transcript["segments"][0]["text"] == "大家好，欢迎使用。"
    assert progress_events[-1][0] == 1.0


def test_qwen_asr_rejects_missing_weights(monkeypatch, tmp_path):
    monkeypatch.setenv("YOUDUB_QWEN_ASR_MODELS_DIR", str(tmp_path / "empty"))
    wav_path = tmp_path / "vocals.wav"
    sf.write(wav_path, np.zeros(8000, dtype=np.float32), 16000)
    cfg = TaskConfig.model_validate(
        {
            "source_language": "zh",
            "target_language": "en",
            "output_mode": "subtitles",
            "keep_background": False,
            "asr": {"adapter": "qwen_asr", "model": "Qwen3-ASR-0.6B-hf", "device": "cpu"},
            "translation": {"adapter": "openai", "model": "gpt-4o", "device": "remote"},
            "tts": None,
            "separation": None,
        }
    )
    ctx = StageContext(stage="asr", config=cfg, input_files={"source_audio": wav_path}, work_dir=tmp_path / "w", check_cancel=lambda: None)
    with pytest.raises(ApiError) as exc:
        asr.run(ctx, lambda *_: None)
    assert exc.value.content["error"]["code"] == "MODEL_NOT_READY"


def test_stage_worker_allows_mps_for_qwen_asr_only(monkeypatch):
    monkeypatch.setattr(
        "backend.app.accelerators.detect_devices",
        lambda: [
            {"id": "mps", "name": "Apple MPS", "backend": "mps", "available": True, "unavailable_reason": None},
            {"id": "cpu", "name": "CPU", "backend": "cpu", "available": True, "unavailable_reason": None},
        ],
    )
    qwen_cfg = _base_task_config(
        {
            "operation": "speech.transcribe/v1",
            "provider": {"id": "qwen_asr", "model": "Qwen3-ASR-0.6B-hf", "device": "auto"},
            "config": {"sourceLanguage": "auto", "targetLanguage": "en"},
        }
    )
    assert qwen_cfg.asr.adapter == "qwen_asr"
    assert qwen_cfg.asr.model == "Qwen3-ASR-0.6B-hf"
    assert qwen_cfg.asr.device == "mps"

    whisper_cfg = _base_task_config(
        {
            "operation": "speech.transcribe/v1",
            "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "auto"},
            "config": {"sourceLanguage": "auto", "targetLanguage": "zh"},
        }
    )
    assert whisper_cfg.asr.adapter == "whisper"
    assert whisper_cfg.asr.device == "cpu"


def test_resources_and_workflows_expose_optional_qwen_asr(monkeypatch, tmp_path):
    settings = SettingsStore(config_dir=tmp_path / "cfg")
    settings.configure_data_dir(str(tmp_path / "data"))
    rm = ResourceManager(settings, EventHub())
    monkeypatch.setattr(rm, "compute_python", lambda: "/venv/bin/python")
    monkeypatch.setattr(rm, "resolve_ffmpeg", lambda: ("/usr/bin/ffmpeg", "/usr/bin/ffprobe"))
    monkeypatch.setattr(
        rm,
        "_probe_python_env",
        lambda _py: {
            "torch": "2.8.0",
            "torchaudio": "2.8.0",
            "torchcodec": "0.7.0",
            "transformers": "5.17.0",
            "librosa": "0.11.0",
            "soundfile": "0.14.0",
            "numpy": "2.5.5",
        },
    )
    monkeypatch.setattr(
        rm,
        "detect_compute_devices",
        lambda: [
            {"id": "mps", "name": "Apple MPS", "backend": "mps", "available": True, "memory_gb": 32.0, "unavailable_reason": None},
            {"id": "cpu", "name": "CPU", "backend": "cpu", "available": True, "unavailable_reason": None},
        ],
    )

    # First-run setup_state excludes optional qwen_asr; inventory exposes it as optional with variants.
    setup = rm.setup_state()
    assert all(m["id"] != "qwen_asr" for m in setup["models"])

    inv = rm.inventory()
    qwen_entry = next(m for m in inv["models"] if m["id"] == "qwen_asr")
    assert qwen_entry["optional"] is True
    assert [v["id"] for v in inv["qwenAsrVariants"]] == ["Qwen3-ASR-0.6B-hf", "Qwen3-ASR-1.7B-hf"]
    assert inv["hardwareGuidance"]["tier"] == "recommended"
    assert inv["hardwareGuidance"]["memoryGb"] == 32.0

    # Workflow node catalog exposes all built-in providers for youdub.transcribe.
    node_types = build_node_types(settings, rm)
    transcribe_nodes = [n for n in node_types if n["type"] == "youdub.transcribe"]
    assert {n["providerId"] for n in transcribe_nodes} == {"whisper", "qwen_asr", "sensevoice"}
    qwen_node = next(n for n in transcribe_nodes if n["providerId"] == "qwen_asr")
    assert qwen_node["provider"]["available"] is False
    assert "mps" in qwen_node["provider"]["models"][0]["devices"]

    # Document check flags missing qwen_asr weights when a workflow explicitly selects qwen_asr.
    doc = {
        "nodes": [
            {
                "id": "transcribe",
                "type": "youdub.transcribe",
                "provider": {"id": "qwen_asr", "model": "Qwen3-ASR-0.6B-hf"},
                "config": {"sourceLanguage": "zh"},
            }
        ],
        "edges": [],
        "inputs": [],
    }
    checked_missing = rm.check_document(doc)
    assert checked_missing["status"] == "missing"
    assert checked_missing["requirements"][0]["downloadId"] == "qwen_asr:Qwen3-ASR-0.6B-hf"

    # Once local weights exist, both check_document and node catalog report ready.
    _touch_qwen_asr_model(tmp_path / "data" / "models" / "qwen3-asr", "Qwen3-ASR-0.6B-hf")
    checked_ready = rm.check_document(doc)
    assert checked_ready["status"] == "ready"
    qwen_node_ready = next(n for n in build_node_types(settings, rm) if n["providerId"] == "qwen_asr")
    assert qwen_node_ready["provider"]["available"] is True
    assert qwen_node_ready["provider"]["models"][0]["available"] is True
    assert qwen_node_ready["provider"]["models"][1]["available"] is False


def test_qwen_asr_surfaces_alignment_warning_progress_events(monkeypatch, tmp_path):
    models_root = tmp_path / "models" / "qwen3-asr"
    _touch_qwen_asr_model(models_root, "Qwen3-ASR-0.6B-hf")
    monkeypatch.setenv("YOUDUB_QWEN_ASR_MODELS_DIR", str(models_root))
    monkeypatch.setattr("backend.app.v1.forced_alignment.available_models", lambda: [])

    wav_path = tmp_path / "vocals.wav"
    sf.write(wav_path, np.zeros(16000, dtype=np.float32), 16000)

    def fake_run_media(cmd, *, check_cancel, on_stdout_line=None):
        out_path = Path(cmd[cmd.index("--output-path") + 1])
        out_path.write_text(
            json.dumps(
                {
                    "language": "en",
                    "text": "Hello world.",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "Hello world."}],
                    "alignment_warnings": [{"chunk": 1, "error": "RuntimeError: aligner mismatch"}],
                }
            ),
            encoding="utf-8",
        )
        if on_stdout_line:
            on_stdout_line(json.dumps({"event": "aligning", "language": "en"}))
            on_stdout_line(json.dumps({"event": "alignment_warning", "chunk": 1, "error": "RuntimeError: aligner mismatch"}))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("backend.app.v1.media.run_media", fake_run_media)
    cfg = TaskConfig.model_validate(
        {
            "source_language": "en",
            "target_language": "zh",
            "output_mode": "subtitles",
            "keep_background": False,
            "asr": {"adapter": "qwen_asr", "model": "Qwen3-ASR-0.6B-hf", "device": "cpu"},
            "translation": {"adapter": "openai", "model": "gpt-4o", "device": "remote"},
            "tts": None,
            "separation": None,
        }
    )
    events: list[tuple[float | None, str]] = []
    ctx = StageContext(
        stage="asr",
        config=cfg,
        input_files={"source_audio": wav_path},
        work_dir=tmp_path / "work",
        check_cancel=lambda: None,
    )
    asr.run(ctx, lambda ratio, msg: events.append((ratio, msg)))
    assert any("RuntimeError: aligner mismatch" in msg for _, msg in events)


def test_qwen_asr_process_emits_and_persists_alignment_warnings(monkeypatch, tmp_path, capsys):
    import sys
    from backend.app.v1 import forced_alignment_process, qwen_asr_process

    model_dir = tmp_path / "asr-model"
    model_dir.mkdir()
    aligner_dir = tmp_path / "aligner-model"
    aligner_dir.mkdir()
    audio_path = tmp_path / "audio.wav"
    out_path = tmp_path / "asr_raw.json"
    t = np.linspace(0.0, 1.0, 16000, endpoint=False, dtype=np.float32)
    sf.write(audio_path, 0.1 * np.sin(2 * np.pi * 440.0 * t), 16000)

    class _FakeNoGrad:
        def __enter__(self):
            return None

        def __exit__(self, *_args):
            return False

    class _FakeInputs(dict):
        def to(self, *_args, **_kwargs):
            return self

    class _FakeProcessor:
        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()

        def apply_transcription_request(self, **_kwargs):
            return _FakeInputs(input_ids=np.zeros((1, 2), dtype=np.int64))

        def decode(self, _generated, return_format=None):
            return {"transcription": "Hello world.", "language": "English"}

    class _FakeModel:
        dtype = "f32"

        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()

        def to(self, *_args, **_kwargs):
            return self

        def eval(self):
            return self

        def generate(self, **_kwargs):
            return np.zeros((1, 4), dtype=np.int64)

    fake_torch = SimpleNamespace(
        inference_mode=lambda: _FakeNoGrad(),
        bfloat16="bf16",
        float32="f32",
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
    )
    fake_transformers = SimpleNamespace(
        AutoProcessor=_FakeProcessor,
        Qwen3ASRForConditionalGeneration=_FakeModel,
    )
    monkeypatch.setitem(sys.modules, "librosa", SimpleNamespace(resample=lambda y, **_k: y))
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    monkeypatch.setattr(forced_alignment_process, "load_forced_aligner", lambda *_a, **_k: (object(), object()))
    monkeypatch.setattr(
        forced_alignment_process,
        "align_audio_chunk",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("aligner chunk mismatch")),
    )

    rc = qwen_asr_process.main(
        [
            "--model-path", str(model_dir),
            "--audio-path", str(audio_path),
            "--output-path", str(out_path),
            "--device", "cpu",
            "--language", "en",
            "--aligner-path", str(aligner_dir),
        ]
    )
    assert rc == 0
    stdout_events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip().startswith("{")]
    assert any(
        ev.get("event") == "alignment_warning" and "RuntimeError: aligner chunk mismatch" in str(ev.get("error"))
        for ev in stdout_events
    )
    persisted = json.loads(out_path.read_text(encoding="utf-8"))
    assert persisted["alignment_warnings"] == [{"chunk": 1, "error": "RuntimeError: aligner chunk mismatch"}]
