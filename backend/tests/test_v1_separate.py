from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import soundfile as sf

from backend.app.v1 import media, separate, separate_process
from backend.app.v1.contracts import TaskConfig
from backend.app.v1.errors import ApiError, OperationCancelledError
from backend.app.v1.steps import StageContext


@pytest.fixture
def separation_context(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    (models / separate.MODEL_FILES["htdemucs"]).write_bytes(b"explicit-mock-checkpoint")
    monkeypatch.setenv("YOUDUB_DEMUCS_MODELS_DIR", str(models))
    config = TaskConfig.model_validate({
        "source_language": "en", "target_language": "zh", "output_mode": "both", "keep_background": True,
        "asr": {"adapter": "whisper", "model": "tiny", "device": "cpu"},
        "translation": {"adapter": "openai", "model": "test", "device": "remote"},
        "tts": {"adapter": "voxcpm", "model": "VoxCPM2", "device": "cpu", "voice": {"mode": "source_clone"}},
        "separation": {"adapter": "demucs", "model": "htdemucs", "device": "cpu"},
    })
    return StageContext(stage="separate",
                        config=config, input_files={}, work_dir=tmp_path / "work")


@pytest.fixture
def context(separation_context, video):
    return replace(separation_context, input_files={"video": video})


def test_local_model_metadata_and_missing_asset_fail_before_extraction(separation_context, monkeypatch):
    assert separate.available_models() == ["htdemucs"]
    (separate.model_directory() / separate.MODEL_FILES["htdemucs"]).unlink()
    monkeypatch.setattr(media, "run_media", lambda *args, **kwargs: pytest.fail("must not start"))
    with pytest.raises(ApiError) as error:
        separate.run(separation_context, lambda *args: None)
    assert error.value.content["error"]["code"] == "MODEL_NOT_READY"


@pytest.mark.parametrize("bad_length", [False, True])
def test_original_stereo_extraction_and_separation_timeline_validation(context, monkeypatch, bad_length):
    real_run = media.run_media
    commands = []
    original_bytes = context.input_files["video"].read_bytes()

    def invoke(command, **kwargs):
        commands.append(command)
        if command[0] != sys.executable:
            return real_run(command, **kwargs)
        assert command[command.index("--device") + 1] == "cpu"
        assert Path(command[command.index("--model-path") + 1]).name == separate.MODEL_FILES["htdemucs"]
        source = Path(command[command.index("--audio-path") + 1])
        samples, rate = sf.read(source, always_2d=True)
        assert rate == 44100 and samples.shape[1] == 2
        for flag in ("--vocals-path", "--background-path"):
            sf.write(command[command.index(flag) + 1], samples[:-1] if bad_length else samples, rate, subtype="FLOAT")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", invoke)
    if bad_length:
        with pytest.raises(ApiError) as error:
            separate.run(context, lambda *args: None)
        assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"
    else:
        result = separate.run(context, lambda *args: None)
        assert set(result.output_files) == {"vocals", "background"}
        assert sf.info(result.output_files["vocals"]).frames == sf.info(context.work_dir / "separation/source.wav").frames
    assert context.input_files["video"].read_bytes() == original_bytes
    assert len(commands) == 2


def test_demucs_process_is_reaped_on_cancel(context, monkeypatch):
    real_run, real_popen = media.run_media, subprocess.Popen
    children = []

    def invoke(command, **kwargs):
        if command[0] != sys.executable:
            return real_run(command, **kwargs)

        def child(*args, **kw):
            process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
            children.append(process)
            return process

        with monkeypatch.context() as scoped:
            scoped.setattr(media.subprocess, "Popen", child)
            return real_run(command, **kwargs)

    def cancelled():
        if children:
            raise OperationCancelledError("CANCELLED", "The host cancelled this invocation.")

    monkeypatch.setattr(media, "run_media", invoke)
    with pytest.raises(OperationCancelledError, match="The host cancelled this invocation") as error:
        separate.run(replace(context, check_cancel=cancelled), lambda *args: None)
    assert error.value.code == "CANCELLED"
    assert children[0].poll() is not None


def test_child_rejects_invalid_weight_before_importing_demucs(separation_context, monkeypatch, capsys):
    context = separation_context
    monkeypatch.setitem(sys.modules, "demucs", None)
    args = []
    for name, path in {"model": separate.model_directory() / separate.MODEL_FILES["htdemucs"],
                       "audio": context.work_dir / "input.wav", "vocals": context.work_dir / "vocals.wav",
                       "background": context.work_dir / "background.wav"}.items():
        args.extend([f"--{name}-path", str(path)])
    assert separate_process.main([*args, "--device", "cpu"]) == 1
    assert "checksum is invalid" in capsys.readouterr().err


@pytest.mark.parametrize("fault", [None, "length", "channels", "rate", "worker"])
def test_normalized_audio_stage_skips_ffmpeg_and_validates_both_outputs(separation_context, monkeypatch, fault):
    from backend.app.server.stage_worker import _base_task_config, execute_spec

    root = separation_context.work_dir
    source = root.parent / "source.wav"
    sf.write(source, [[0.1, -0.1]] * 100, 44100)
    spec = {"operation": "audio.separate/v1", "workDir": str(root),
            "inputFiles": {"sourceAudio": str(source)}, "provider": {"device": "cpu"}}
    assert _base_task_config(spec).source_language == "auto"

    def run(command, **kwargs):
        assert command[0] == sys.executable
        assert Path(command[command.index("--audio-path") + 1]) == source.resolve()
        if fault == "worker":
            return subprocess.CompletedProcess(command, 1, "", 'log\n{"code":"MODEL_NOT_READY","message":"missing"}')
        for flag in ("--vocals-path", "--background-path"):
            issue = fault if flag == "--background-path" else None
            sf.write(command[command.index(flag) + 1],
                     [[0.1] if issue == "channels" else [0.1, -0.1]] * (99 if issue == "length" else 100),
                     48000 if issue == "rate" else 44100)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", run)
    if fault:
        with pytest.raises(ApiError) as exc:
            execute_spec(spec)
        assert exc.value.code == ("MODEL_NOT_READY" if fault == "worker" else "INVALID_PROVIDER_RESULT")
    else:
        assert set(execute_spec(spec)["artifacts"]) == {"vocals", "background"}


def test_separate_normalizes_non_44100_or_mono_source_audio_via_ffmpeg(monkeypatch, tmp_path):
    from backend.app.server.stage_worker import execute_spec

    monkeypatch.setenv("YOUDUB_DEMUCS_MODELS_DIR", str(tmp_path / "models"))
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / separate.MODEL_FILES["htdemucs"]).write_bytes(b"weights")
    mono_48k = tmp_path / "mono48k.wav"
    sf.write(mono_48k, [0.1] * 100, 48000)

    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if "-c:a" in command and "pcm_f32le" in command:
            sf.write(command[-1], [[0.1, -0.1]] * 100, 44100)
            return subprocess.CompletedProcess(command, 0, "", "")
        for flag in ("--vocals-path", "--background-path"):
            sf.write(command[command.index(flag) + 1], [[0.1, -0.1]] * 100, 44100)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", fake_run)
    spec = {
        "operation": "audio.separate/v1",
        "workDir": str(tmp_path / "work"),
        "provider": {"id": "demucs", "model": "htdemucs", "device": "cpu"},
        "inputFiles": {"sourceAudio": str(mono_48k)},
        "config": {"keepBackground": True},
        "hasDubbing": True,
    }
    result = execute_spec(spec)
    assert set(result["artifacts"]) == {"vocals", "background"}
    assert len(commands) == 2
    assert "-ar" in commands[0] and "44100" in commands[0] and "-ac" in commands[0] and "2" in commands[0]
