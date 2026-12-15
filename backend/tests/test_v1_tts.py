from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from backend.app.v1 import media, tts, tts_process
from backend.app.v1.audio import audio_info
from backend.app.v1.audio_segments import read_speech_clips
from backend.app.v1.contracts import TaskConfig
from backend.app.v1.errors import ApiError, OperationCancelledError
from backend.app.v1.segments import Transcript
from backend.app.v1.steps import StageContext


@pytest.mark.parametrize("format,subtype", [("WAV", "PCM_16"), ("WAVEX", "FLOAT")])
def test_audio_info_accepts_pcm_and_ffmpeg_extensible_wave(tmp_path, format, subtype):
    path = tmp_path / "adjusted.wav"
    sf.write(path, np.full((4800, 2), 0.1, dtype=np.float32), 48000, format=format, subtype=subtype)
    info = audio_info(path, stage="tts")
    assert (info.format, info.frames, info.samplerate, info.channels) == (format, 4800, 48000, 2)


def test_audio_info_rejects_non_wave_with_file_and_metadata_in_error(tmp_path):
    path = tmp_path / "wrong.wav"
    sf.write(path, np.full(4800, 0.1), 48000, format="FLAC")
    with pytest.raises(ApiError, match="wrong.wav.*format=FLAC") as error:
        audio_info(path, stage="tts")
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"


def prepare_references(context):
    transcript = Transcript.model_validate_json(context.input_files["transcript"].read_text())
    return tts.prepare_reference_audio(context, transcript, lambda *_: None)


@pytest.fixture
def context(tmp_path, monkeypatch):
    models = tmp_path / "VoxCPM2"
    models.mkdir()
    for name in ("tokenizer_config.json", "tokenizer.json", "model.safetensors", "audiovae.safetensors"):
        (models / name).write_bytes(b"test asset metadata")
    (models / "config.json").write_text('{"architecture":"voxcpm2"}')
    monkeypatch.setenv("YOUDUB_VOXCPM_MODEL_DIR", str(models))
    samples = np.arange(4 * 16000) / 16000
    source = tmp_path / "vocals.wav"
    sf.write(source, np.sin(2 * np.pi * 220 * samples) * (0.1 + samples * 0.03), 16000, subtype="PCM_16")
    transcript = {"detected_language": "en", "segments": [
        {"id": "one", "start_ms": 0, "end_ms": 1000, "text": "Original A1", "speaker_id": "speaker-a"},
        {"id": "two", "start_ms": 1000, "end_ms": 2000, "text": "Original B", "speaker_id": "speaker-b"},
        {"id": "three", "start_ms": 2000, "end_ms": 3500, "text": "Original A2", "speaker_id": "speaker-a"},
    ]}
    transcript_path, translation_path = tmp_path / "transcript.json", tmp_path / "translation.json"
    transcript_path.write_text(json.dumps(transcript))
    translation_path.write_text(json.dumps({"source_language": "en", "target_language": "zh", "segments": [
        {"segment_id": "three", "text": " 第三段。 "}, {"segment_id": "one", "text": " 第一段。\n"},
        {"segment_id": "two", "text": "第二段。"},
    ]}, ensure_ascii=False))
    config = TaskConfig.model_validate({
        "source_language": "en", "target_language": "zh", "output_mode": "both", "keep_background": False,
        "asr": {"adapter": "whisper", "model": "tiny", "device": "cpu"},
        "translation": {"adapter": "openai", "model": "test-model", "device": "remote"},
        "tts": {"adapter": "voxcpm", "model": "VoxCPM2", "device": "cpu", "voice": {"mode": "source_clone"}},
        "separation": {"adapter": "demucs", "model": "htdemucs", "device": "cpu"},
    })
    return StageContext(stage="tts", config=config,
                        input_files={"transcript": transcript_path, "translation": translation_path, "vocals": source},
                        work_dir=tmp_path / "work")


@pytest.fixture
def model_process(monkeypatch):
    real_run = media._run_media
    state = SimpleNamespace(commands=[], clips=[], output=True, invalid=False)

    def run(command, **kwargs):
        if len(command) < 2 or not command[1].endswith("tts_process.py"):
            return real_run(command, **kwargs)
        kwargs["check_cancel"]()
        state.commands.append(command)
        request_path = Path(command[command.index("--request-path") + 1])
        state.clips = json.loads(request_path.read_text())["clips"]
        for index, clip in enumerate(state.clips):
            if state.invalid:
                Path(clip["output_path"]).write_bytes(b"invalid WAV")
            elif state.output:
                rate = 24000 if index % 2 == 0 else 48000
                sf.write(clip["output_path"], np.full(rate // 4, 0.1), rate, subtype="PCM_16")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "_run_media", run)
    return state


def test_model_inventory_requires_local_nonempty_asset_groups_only(context, monkeypatch):
    monkeypatch.setitem(sys.modules, "voxcpm", None)
    assert tts.available_models() == ["VoxCPM2"]
    root = tts.model_directory()
    (root / "model.safetensors").rename(root / "pytorch_model.bin")
    (root / "audiovae.safetensors").rename(root / "audiovae.pth")
    (root / "tokenizer.json").rename(root / "tokenizer.model")
    assert tts.available_models() == ["VoxCPM2"]
    (root / "audiovae.pth").write_bytes(b"")
    assert tts.available_models() == []
    monkeypatch.delenv("YOUDUB_VOXCPM_MODEL_DIR")
    assert tts.model_directory().parts[-3:] == ("models", "voxcpm", "VoxCPM2")


def test_tts_preserves_source_and_translation_and_clones_each_corresponding_utterance(context, model_process):
    before = {name: context.input_files[name].read_bytes() for name in ("transcript", "translation")}
    progress = []
    prepared = tts.prepare_reference_audio(
        context, Transcript.model_validate_json(before["transcript"]),
        lambda value, message: progress.append((value, message, len(list((context.work_dir / "tts/references").glob("*.wav"))))),
    )
    assert [value for value, _, _ in progress] == [0, 1 / 3, 2 / 3, 1]
    assert [count for _, _, count in progress] == [0, 1, 2, 3]
    assert progress[-1][1] == "Prepared source reference 3/3"
    result = tts.run(context, lambda *args: None, prepared_references=prepared)
    assert {name: context.input_files[name].read_bytes() for name in before} == before
    clips = model_process.clips
    assert [clip["segment_id"] for clip in clips] == ["one", "two", "three"]
    assert [clip["text"] for clip in clips] == [" 第一段。\n", "第二段。", " 第三段。 "]
    assert [clip["reference_text"] for clip in clips] == ["Original A1", "Original B", "Original A2"]
    assert len({clip["reference_path"] for clip in clips}) == 3
    source, rate = sf.read(context.input_files["vocals"])
    for clip, (start_ms, end_ms) in zip(clips, [(0, 1000), (1000, 2000), (2000, 3500)], strict=True):
        reference, reference_rate = sf.read(clip["reference_path"])
        assert reference_rate == rate == 16000
        assert np.array_equal(reference, source[start_ms * rate // 1000:end_ms * rate // 1000])
    transcript = Transcript.model_validate_json(before["transcript"])
    payload = read_speech_clips(result.output_files["speech_clips"], transcript)
    assert [clip.path for clip in payload.clips] == ["tts/000001.wav", "tts/000002.wav", "tts/000003.wav"]
    assert [clip.sample_rate_hz for clip in payload.clips] == [24000, 48000, 24000]
    assert all(clip.duration_ms == 250 and clip.channels == 1 for clip in payload.clips)
    command = model_process.commands[0]
    assert command[command.index("--model-path") + 1] == str(tts.model_directory().resolve())
    assert command[command.index("--device") + 1] == "cpu"


def test_unknown_or_identical_speakers_still_use_each_utterances_own_audio_and_text(context, model_process):
    payload = json.loads(context.input_files["transcript"].read_text())
    payload["segments"][0].pop("speaker_id")
    payload["segments"][1]["speaker_id"] = "speaker-a"
    payload["segments"][2]["speaker_id"] = "speaker-a"
    context.input_files["transcript"].write_text(json.dumps(payload))
    prepared = prepare_references(context)
    assert set(prepared) == {"one", "two", "three"}
    tts.run(context, lambda *args: None, prepared_references=prepared)
    assert len({clip["reference_path"] for clip in model_process.clips}) == 3
    source, rate = sf.read(context.input_files["vocals"])
    for clip, segment in zip(model_process.clips, payload["segments"], strict=True):
        assert clip["reference_text"] == segment["text"]
        reference, reference_rate = sf.read(clip["reference_path"])
        assert reference_rate == rate
        assert np.array_equal(reference, source[segment["start_ms"] * rate // 1000:segment["end_ms"] * rate // 1000])


def test_reference_uses_the_complete_corresponding_utterance_without_word_timestamps(context, model_process):
    duration_ms = 13_040
    payload = json.loads(context.input_files["transcript"].read_text())
    payload["segments"][2].update(start_ms=2000, end_ms=2000 + duration_ms)
    context.input_files["transcript"].write_text(json.dumps(payload))
    sf.write(context.input_files["vocals"], np.full(16000 * 16, 0.1), 16000, subtype="PCM_16")
    tts.run(context, lambda *args: None, prepared_references=prepare_references(context))
    assert sf.info(model_process.clips[2]["reference_path"]).duration == duration_ms / 1000
    assert model_process.clips[2]["reference_text"] == "Original A2"

    # Tail utterance matching millisecond-rounded source duration (15,999 frames == 1,000 ms) must succeed.
    tail_transcript = {"detected_language": "en", "segments": [
        {"id": "tail", "start_ms": 0, "end_ms": 1000, "text": "Tail utterance"},
    ]}
    context.input_files["transcript"].write_text(json.dumps(tail_transcript))
    sf.write(context.input_files["vocals"], np.full(15_999, 0.1), 16000, subtype="PCM_16")
    prepared_tail = prepare_references(context)
    assert sf.info(prepared_tail["tail"]["path"]).frames == 15_999


@pytest.mark.parametrize("invalid", ["missing", "extra"])
def test_prepared_references_must_match_all_utterance_ids_before_inference(context, model_process, invalid):
    prepared = prepare_references(context)
    if invalid == "missing":
        prepared.pop("two")
    else:
        prepared["unrelated"] = prepared["one"]
    with pytest.raises(ApiError) as error:
        tts.run(context, lambda *args: None, prepared_references=prepared)
    assert error.value.content["error"]["code"] == "INVALID_MEDIA"
    assert "utterance IDs exactly" in error.value.content["error"]["message"]
    assert not model_process.commands
    assert not (context.work_dir / "tts" / "request.json").exists()


@pytest.fixture
def long_utterance_context(context):
    words = [{"start": 2 + index * 2, "end": 4 + index * 2, "word": text}
             for index, text in enumerate([" First,", " second,", " third,", " fourth,", " fifth,", " sixth."])]
    text = "".join(word["word"] for word in words)
    context.input_files["transcript"].write_text(json.dumps({"detected_language": "en", "segments": [
        {"id": "whole", "start_ms": 2000, "end_ms": 14_000, "text": text, "speaker_id": "speaker-a",
         "words": [{"text": w["word"], "start_ms": round(w["start"] * 1000), "end_ms": round(w["end"] * 1000)} for w in words]},
    ]}))
    context.input_files["translation"].write_text(json.dumps({
        "source_language": "en", "target_language": "zh", "segments": [
            {"segment_id": "whole", "text": "整句生成，连续表达，保留完整语气。"},
        ],
    }, ensure_ascii=False))
    samples = np.arange(16 * 16000) / 16000
    sf.write(context.input_files["vocals"], np.sin(2 * np.pi * 220 * samples) * 0.25,
             16000, subtype="PCM_16")
    return context


def test_long_utterance_keeps_its_complete_reference_even_with_word_timestamps(long_utterance_context, model_process):
    context = long_utterance_context
    payload = json.loads(context.input_files["transcript"].read_text())
    words = payload["segments"][0]["words"]
    words[0]["start_ms"] = 1800
    words[-1]["end_ms"] = 14300
    context.input_files["transcript"].write_text(json.dumps(payload))
    before = {name: context.input_files[name].read_bytes() for name in ("transcript", "translation")}
    result = tts.run(context, lambda *args: None, prepared_references=prepare_references(context))
    assert {name: context.input_files[name].read_bytes() for name in before} == before
    assert len(model_process.commands) == len(model_process.clips) == 1
    clip = model_process.clips[0]
    assert clip["segment_id"] == "whole"
    assert clip["text"] == "整句生成，连续表达，保留完整语气。"
    assert clip["reference_text"] == " First, second, third, fourth, fifth, sixth."
    reference, rate = sf.read(clip["reference_path"])
    source, _ = sf.read(context.input_files["vocals"])
    assert len(reference) == 12 * rate
    assert np.array_equal(reference, source[2 * rate:14 * rate])
    transcript = Transcript.model_validate_json(before["transcript"])
    assert [item.segment_id for item in read_speech_clips(result.output_files["speech_clips"], transcript).clips] == ["whole"]


@pytest.mark.parametrize("invalid", ["word-text", "word-reversed"])
def test_reference_rejects_inconsistent_word_metadata_when_present(long_utterance_context, model_process, invalid):
    from pydantic import ValidationError
    context = long_utterance_context
    raw = json.loads(context.input_files["transcript"].read_text())
    segment = raw["segments"][0]
    if invalid == "word-text":
        segment["words"][0]["text"] = " Unrelated,"
    else:
        segment["words"][1]["start_ms"] = 7000
    context.input_files["transcript"].write_text(json.dumps(raw))
    with pytest.raises(ValidationError):
        prepare_references(context)
    assert not model_process.commands
    assert not (context.work_dir / "tts").exists()


@pytest.mark.parametrize("invalid", ["preset", "missing-vocals", "wrong-target", "missing-translation-id"])
def test_invalid_inputs_are_rejected_before_any_inference(context, model_process, invalid):
    if invalid == "preset":
        config = context.config.model_dump(mode="json")
        config["tts"]["voice"] = {"mode": "preset", "id": "unavailable"}
        config["separation"] = None
        context = replace(context, config=TaskConfig.model_validate(config))
    elif invalid == "missing-vocals":
        context.input_files["vocals"].unlink()
    else:
        payload = json.loads(context.input_files["translation"].read_text())
        if invalid == "wrong-target":
            payload["target_language"] = "ja"
        else:
            payload["segments"].pop()
        context.input_files["translation"].write_text(json.dumps(payload))
    with pytest.raises(ApiError):
        if invalid == "missing-vocals":
            prepared = prepare_references(context)
        else:
            transcript = Transcript.model_validate_json(context.input_files["transcript"].read_text())
            prepared = {seg.id: {"path": context.input_files["vocals"], "text": seg.text} for seg in transcript.segments}
        tts.run(context, lambda *args: None, prepared_references=prepared)
    assert not model_process.commands
    assert not (context.work_dir / "speech_clips.json").exists()


@pytest.mark.parametrize("invalid", [False, True])
def test_missing_or_invalid_generated_wav_cannot_publish_clip_manifest(context, model_process, invalid):
    model_process.output = False
    model_process.invalid = invalid
    with pytest.raises(ApiError) as error:
        tts.run(context, lambda *args: None, prepared_references=prepare_references(context))
    assert error.value.content["error"]["code"] == ("INVALID_PROVIDER_RESULT" if invalid else "STAGE_OUTPUT_MISSING")
    assert not (context.work_dir / "speech_clips.json").exists()


def test_cancel_terminates_and_reaps_actual_tts_process(context, monkeypatch):
    real_popen = subprocess.Popen
    children = []
    checks = 0

    def popen(command, **kwargs):
        if len(command) > 1 and command[1].endswith("tts_process.py"):
            process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
            children.append(process)
            return process
        return real_popen(command, **kwargs)

    def cancel():
        nonlocal checks
        if children:
            checks += 1
            if checks == 2:
                raise OperationCancelledError("CANCELLED", "The host cancelled this invocation.")

    monkeypatch.setattr(media.subprocess, "Popen", popen)
    with pytest.raises(OperationCancelledError, match="The host cancelled this invocation") as error:
        tts.run(replace(context, check_cancel=cancel), lambda *args: None, prepared_references=prepare_references(replace(context, check_cancel=cancel)))
    assert error.value.code == "CANCELLED"
    assert len(children) == 1 and children[0].poll() is not None
    assert not (context.work_dir / "speech_clips.json").exists()


def child_request(context):
    clips = [{"segment_id": str(index), "text": text, "reference_path": str(context.input_files["vocals"]),
              "reference_text": " Source reference transcript.\n",
              "output_path": str(context.work_dir.parent / f"child-{index}.wav")}
             for index, text in enumerate([" 精确译文。\n", "Second exact text."])]
    path = context.work_dir.parent / "request.json"
    path.write_text(json.dumps({"clips": clips}, ensure_ascii=False))
    return clips, ["--model-path", str(tts.model_directory()), "--request-path", str(path), "--device", "cpu"]


def test_child_loads_local_model_once_and_calls_generate_once_per_exact_text(context, monkeypatch):
    from backend.app import config

    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    loaded, generated, configured = [], [], []
    monkeypatch.setattr(config, "configure_windows_ffmpeg_dll_directory", lambda: configured.append(True))

    def generate(**kwargs):
        generated.append(kwargs)
        return np.full(4800, 0.25)

    def load(*args, **kwargs):
        assert configured == [True]
        loaded.append((args, kwargs))
        return SimpleNamespace(tts_model=SimpleNamespace(sample_rate=48000), generate=generate)

    monkeypatch.setitem(sys.modules, "voxcpm", SimpleNamespace(VoxCPM=SimpleNamespace(from_pretrained=load)))
    clips, arguments = child_request(context)
    assert tts_process.main(arguments) == 0
    assert loaded == [((str(tts.model_directory().resolve()),), {
        "local_files_only": True, "load_denoiser": False, "optimize": False, "device": "cpu",
    })]
    assert generated == [{"text": clip["text"], "max_len": 1024,
                          "prompt_wav_path": clip["reference_path"], "prompt_text": clip["reference_text"],
                          "normalize": False, "denoise": False, "retry_badcase": False} for clip in clips]
    assert all(sf.info(clip["output_path"]).samplerate == 48000 for clip in clips)
    assert all(sf.info(clip["output_path"]).frames == 4800 for clip in clips)


def test_child_preserves_ffmpeg_dll_error_before_importing_model(context, monkeypatch):
    from backend.app import config

    original = RuntimeError("Failed to register the FFmpeg DLL directory: C:/YouDub/runtime/ffmpeg/bin")

    def configure():
        raise original

    monkeypatch.setattr(config, "configure_windows_ffmpeg_dll_directory", configure)
    monkeypatch.setitem(sys.modules, "voxcpm", None)
    clips, arguments = child_request(context)
    with pytest.raises(RuntimeError) as result:
        tts_process.main(arguments)
    assert result.value is original
    assert not any(Path(clip["output_path"]).exists() for clip in clips)


@pytest.fixture
def small_audio_vae():
    module = pytest.importorskip("voxcpm.modules.audiovae.audio_vae_v2")
    return module.AudioVAE(module.AudioVAEConfig(
        encoder_dim=4, encoder_rates=[2], decoder_dim=16, decoder_rates=[3, 2], latent_dim=4,
    )).eval()


def test_chunked_vae_matches_full_decode_across_boundaries_and_between_clips(small_audio_vae):
    import torch

    vae = small_audio_vae
    rng = torch.Generator().manual_seed(211)
    latent = torch.randn(1, 4, 137, generator=rng)
    next_clip = latent[..., 5:75]
    rate = torch.tensor([16000])
    with torch.inference_mode():
        expected = vae.decode(latent, rate)
        expected_next = vae.decode(next_clip)
        sizes = []
        vae.decoder.register_forward_pre_hook(lambda _, args: sizes.append(args[0].shape[-1]))
        tts_process._configure_audio_vae(SimpleNamespace(audio_vae=vae))
        actual = vae.decode(latent, rate)
        actual_next = vae.decode(next_clip)
        # A caller that already opened a stream owns its chunk sizes and state.
        with vae.streaming_decode() as stream:
            native = torch.cat([stream.decode_chunk(next_clip[..., :66]), stream.decode_chunk(next_clip[..., 66:])], -1)
    assert sizes == [64, 64, 9, 64, 6, 66, 4]
    # Compare all samples, including the prompt warm-up prefix that VoxCPM trims later.
    torch.testing.assert_close(actual, expected, atol=1e-5, rtol=1e-5)
    torch.testing.assert_close(actual_next, expected_next, atol=1e-5, rtol=1e-5)
    torch.testing.assert_close(native, expected_next, atol=1e-5, rtol=1e-5)


def test_offloaded_vae_routes_reference_to_cpu(small_audio_vae):
    import torch

    vae = small_audio_vae
    audio = torch.linspace(-0.5, 0.5, 128).reshape(1, -1)
    device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
    # Exercise the transfer boundary on CPU-only CI as well.
    source = audio.to(device) if device != "cpu" else SimpleNamespace(cpu=lambda: audio)
    with torch.inference_mode():
        expected = vae.encode(audio, 16000)
        vae.to(device)
        tts_process._configure_audio_vae(SimpleNamespace(audio_vae=vae))
        actual = vae.encode(source, 16000)
    assert next(vae.encoder.parameters()).device.type == actual.device.type == "cpu"
    assert next(vae.decoder.parameters()).device.type == device
    torch.testing.assert_close(actual, expected)


@pytest.mark.parametrize(("platform", "cuda_override", "alloc_override", "expected"), [
    ("win32", None, None, "max_split_size_mb:128"),
    ("linux", None, None, "expandable_segments:True"),
    ("linux", "backend:cudaMallocAsync", None, "backend:cudaMallocAsync"),
    ("linux", None, "expandable_segments:True", None),
    ("darwin", None, None, None),
])
def test_allocator_is_configured_before_model_import(context, monkeypatch, platform, cuda_override, alloc_override, expected):
    from backend.app import config

    _, args = child_request(context)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(config, "configure_windows_ffmpeg_dll_directory", lambda: None)
    monkeypatch.delenv("PYTORCH_CUDA_ALLOC_CONF", raising=False)
    monkeypatch.delenv("PYTORCH_ALLOC_CONF", raising=False)
    if cuda_override:
        monkeypatch.setenv("PYTORCH_CUDA_ALLOC_CONF", cuda_override)
    if alloc_override:
        monkeypatch.setenv("PYTORCH_ALLOC_CONF", alloc_override)
    original_import = builtins.__import__
    observed = []

    def observe_import(name, *args, **kwargs):
        if name in {"torch", "voxcpm"}:
            observed.append(os.getenv("PYTORCH_CUDA_ALLOC_CONF"))
            raise ImportError(name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", observe_import)
    assert tts_process.main(args) == 1
    assert observed == [expected]


@pytest.mark.parametrize("device", ["cuda:0", "mps"])
def test_cleanup_after_each_clip_including_failure(context, monkeypatch, capsys, device):
    calls = []
    accelerator = SimpleNamespace(is_available=lambda: True, empty_cache=lambda: calls.append("empty_cache"))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        cuda=accelerator, mps=accelerator, backends=SimpleNamespace(mps=accelerator)))
    monkeypatch.setattr(tts_process.gc, "collect", lambda: calls.append("collect"))
    clips, args = child_request(context)

    def generate(**kwargs):
        calls.append("generate")
        if kwargs["text"] == clips[1]["text"]:
            raise RuntimeError("out of memory while allocating 64 MiB")
        return np.zeros(100)

    model = SimpleNamespace(tts_model=SimpleNamespace(sample_rate=48000, device=device), generate=generate)
    monkeypatch.setitem(sys.modules, "voxcpm", SimpleNamespace(VoxCPM=SimpleNamespace(from_pretrained=lambda *a, **k: model)))
    assert tts_process.main(args) == 1
    assert calls == ["generate", "collect", "empty_cache"] * 2
    captured = capsys.readouterr()
    error = json.loads(captured.err.splitlines()[-1])
    assert error["code"] == "INVALID_PROVIDER_RESULT"
    assert "2/2 (segment_id=1)" in error["message"]
    assert "RuntimeError: out of memory while allocating 64 MiB" in error["message"]
    assert "Free GPU memory" in error["message"]
    assert [json.loads(line)["event"] for line in captured.out.splitlines()] == ["loaded", "clip"]


def test_sticky_cuda_cleanup_error_preserves_terminal_stderr_json(context, monkeypatch, capsys):
    def broken_empty_cache():
        raise RuntimeError("CUDA error: device-side assert triggered")

    accelerator = SimpleNamespace(is_available=lambda: True, empty_cache=broken_empty_cache)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        cuda=accelerator, mps=accelerator, backends=SimpleNamespace(mps=accelerator)))
    monkeypatch.setattr(tts_process.gc, "collect", lambda: None)
    _, args = child_request(context)

    def generate(**kwargs):
        raise RuntimeError("CUDA error: illegal memory access")

    model = SimpleNamespace(tts_model=SimpleNamespace(sample_rate=48000, device="cuda:0"), generate=generate)
    monkeypatch.setitem(sys.modules, "voxcpm", SimpleNamespace(VoxCPM=SimpleNamespace(from_pretrained=lambda *a, **k: model)))
    assert tts_process.main(args) == 1
    captured = capsys.readouterr()
    error = json.loads(captured.err.splitlines()[-1])
    assert error["code"] == "INVALID_PROVIDER_RESULT"
    assert "1/2 (segment_id=0)" in error["message"]
    assert "RuntimeError: CUDA error: illegal memory access" in error["message"]


def test_chunked_vae_restores_state_after_mid_decode_exception(small_audio_vae):
    import torch

    vae = small_audio_vae
    latent = torch.randn(1, 4, 80, generator=torch.Generator().manual_seed(7))
    with torch.inference_mode():
        expected = vae.decode(latent)
        tts_process._configure_audio_vae(SimpleNamespace(audio_vae=vae))
        hook_calls = 0

        def fail_second_chunk(_, _args):
            nonlocal hook_calls
            hook_calls += 1
            if hook_calls == 2:
                raise RuntimeError("simulated decode failure")

        handle = vae.decoder.register_forward_pre_hook(fail_second_chunk)
        try:
            with pytest.raises(RuntimeError, match="simulated decode failure"):
                vae.decode(latent)
        finally:
            handle.remove()
        recovered = vae.decode(latent)
    torch.testing.assert_close(recovered, expected, atol=1e-5, rtol=1e-5)


def test_long_reference_uses_bounded_audio_only_and_preserves_source(context):
    clips, _ = child_request(context)
    clip = clips[0]
    source = np.linspace(-0.5, 0.5, 20 * 16000, dtype=np.float32)
    sf.write(clip["reference_path"], source, 16000, subtype="FLOAT")
    paths = []

    def generate(**kwargs):
        assert "prompt_text" not in kwargs and "prompt_wav_path" not in kwargs
        paths.append(Path(kwargs["reference_wav_path"]))
        excerpt, rate = sf.read(paths[-1], dtype="float32")
        assert rate == 16000
        np.testing.assert_array_equal(excerpt, source[:15 * rate])
        assert kwargs["text"] == clip["text"] and kwargs["max_len"] == 1024
        return np.zeros(100)

    tts_process._generate_clip(SimpleNamespace(generate=generate), clip, 48000)
    assert sf.info(clip["reference_path"]).frames == len(source)
    assert len(paths) == 1 and not paths[0].exists()


def test_rerun_regenerates_and_replaces_only_after_complete_write(context, monkeypatch):
    clips, _ = child_request(context)
    clip = clips[0]
    output = Path(clip["output_path"])
    texts = []

    def generate(**kwargs):
        texts.append(kwargs["text"])
        return np.full(10, len(texts) / 4)

    model = SimpleNamespace(generate=generate)
    original_text = clip["text"]
    tts_process._generate_clip(model, clip, 48000)
    previous = output.read_bytes()
    clip["text"] = "Edited translation."

    def interrupted_write(path, *args, **kwargs):
        Path(path).write_bytes(b"partial")
        raise OSError("write interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(sf, "write", interrupted_write)
        with pytest.raises(OSError, match="write interrupted"):
            tts_process._generate_clip(model, clip, 48000)
    assert output.read_bytes() == previous
    assert not list(output.parent.glob(".voxcpm-*"))
    tts_process._generate_clip(model, clip, 48000)
    assert texts == [original_text, clip["text"], clip["text"]]
    np.testing.assert_array_equal(sf.read(output)[0], np.full(10, 0.75))


@pytest.mark.parametrize("reference_text", ["", 12])
def test_child_rejects_missing_reference_transcript_before_model_loading(context, monkeypatch, capsys, reference_text):
    loaded = []
    monkeypatch.setitem(sys.modules, "voxcpm", SimpleNamespace(VoxCPM=SimpleNamespace(
        from_pretrained=lambda *args, **kwargs: loaded.append(True))))
    clips, arguments = child_request(context)
    clips[0]["reference_text"] = reference_text
    request_path = Path(arguments[arguments.index("--request-path") + 1])
    request_path.write_text(json.dumps({"clips": clips}))
    assert tts_process.main(arguments) == 1
    assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["code"] == "INPUT_MISSING"
    assert not loaded
    assert not any(Path(clip["output_path"]).exists() for clip in clips)


@pytest.mark.parametrize("package", ["voxcpm", "soundfile"])
def test_child_missing_model_package_is_explicit(context, monkeypatch, capsys, package):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    monkeypatch.setitem(sys.modules, package, None)
    clips, arguments = child_request(context)
    assert tts_process.main(arguments) == 1
    assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["code"] == "MODEL_NOT_READY"
    assert not any(Path(clip["output_path"]).exists() for clip in clips)


@pytest.mark.parametrize("waveform", [
    np.array([]), np.array([float("nan")]), np.array([1.1]),
    np.array([-128], dtype=np.int8), np.zeros((2, 100)),
])
def test_child_invalid_model_output_is_not_retried(context, monkeypatch, capsys, waveform):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        return waveform

    monkeypatch.setitem(sys.modules, "voxcpm", SimpleNamespace(VoxCPM=SimpleNamespace(
        from_pretrained=lambda *args, **kwargs: SimpleNamespace(tts_model=SimpleNamespace(sample_rate=48000), generate=generate))))
    clips, arguments = child_request(context)
    assert tts_process.main(arguments) == 1
    assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["code"] == "INVALID_PROVIDER_RESULT"
    assert len(calls) == 1
    assert not any(Path(clip["output_path"]).exists() for clip in clips)


def test_child_streams_device_and_clip_progress_events(context, monkeypatch, capsys):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    monkeypatch.setitem(
        sys.modules,
        "voxcpm",
        SimpleNamespace(
            VoxCPM=SimpleNamespace(
                from_pretrained=lambda *args, **kwargs: SimpleNamespace(
                    tts_model=SimpleNamespace(sample_rate=48000, device="cuda:0"),
                    generate=lambda **g_kwargs: np.full(4800, 0.1),
                )
            )
        ),
    )
    _clips, arguments = child_request(context)
    assert tts_process.main(arguments) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[0] == {"event": "loaded", "device": "cuda:0", "total": 2}
    assert lines[1]["event"] == "clip" and lines[1]["done"] == 1 and lines[1]["total"] == 2
    assert lines[2]["event"] == "clip" and lines[2]["done"] == 2 and lines[2]["total"] == 2


def test_run_media_streams_stdout_lines_and_tts_reports_progress(context, monkeypatch):
    seen_lines: list[str] = []
    proc = media._run_media(
        [
            sys.executable,
            "-c",
            'import sys; print(\'{"event":"loaded","device":"cuda:0","total":2}\', flush=True); print(\'{"event":"clip","done":1,"total":2}\', flush=True)',
        ],
        check_cancel=lambda: None,
        on_stdout_line=seen_lines.append,
    )
    assert proc.returncode == 0
    assert len(seen_lines) == 2

    # Verify cancellation terminates and reaps the child when streaming stdout lines
    cancel_calls = 0

    def cancel_after_start():
        nonlocal cancel_calls
        cancel_calls += 1
        if cancel_calls >= 3:
            raise OperationCancelledError("CANCELLED", "Stopped while streaming.")

    with pytest.raises(OperationCancelledError):
        media._run_media(
            [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
            check_cancel=cancel_after_start,
            on_stdout_line=lambda _line: None,
        )

    updates: list[tuple[float | None, str]] = []

    def fake_run_media(command, **kwargs):
        request_path = Path(command[command.index("--request-path") + 1])
        clips = json.loads(request_path.read_text())["clips"]
        for clip in clips:
            sf.write(clip["output_path"], np.full(6000, 0.1), 24000, subtype="PCM_16")
        on_line = kwargs["on_stdout_line"]
        on_line('{"event": "loaded", "device": "cuda:0", "total": 2}')
        on_line('{"event": "clip", "done": 1, "total": 2, "segment_id": "segment-000001"}')
        on_line('{"event": "clip", "done": 2, "total": 2, "segment_id": "segment-000002"}')
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "_run_media", fake_run_media)
    transcript = Transcript.model_validate_json(context.input_files["transcript"].read_text())
    prepared = {segment.id: {"path": context.input_files["vocals"], "text": segment.text} for segment in transcript.segments}
    monkeypatch.setattr(tts, "available_models", lambda: ["VoxCPM2"])
    tts.run(context, lambda value, msg: updates.append((value, msg)), prepared_references=prepared)
    assert any("Loading VoxCPM2 on" in msg for _, msg in updates)
    assert any("VoxCPM2 ready on cuda:0" in msg for _, msg in updates)
    assert any("(1/2 clips)" in msg for _, msg in updates)
    assert any("(2/2 clips)" in msg for _, msg in updates)
    assert updates[-1][0] == 1.0


def test_mlx_model_inventory_and_tts_run_routes_to_mlx_directory(context, model_process, tmp_path, monkeypatch):
    mlx_dir = tmp_path / "VoxCPM2-8bit"
    mlx_dir.mkdir()
    for name in ("tokenizer_config.json", "tokenizer.json", "model.safetensors"):
        (mlx_dir / name).write_bytes(b"mlx weights")
    (mlx_dir / "config.json").write_text('{"architecture":"voxcpm2"}')
    monkeypatch.setenv("YOUDUB_VOXCPM_MLX_MODEL_DIR", str(mlx_dir))
    assert tts.available_mlx_models() == ["VoxCPM2"]

    mlx_config = context.config.model_copy(deep=True)
    mlx_config.tts.device = "mlx"
    mlx_context = replace(context, config=mlx_config)
    prepared = prepare_references(mlx_context)
    tts.run(mlx_context, lambda *args: None, prepared_references=prepared)
    command = model_process.commands[0]
    assert command[command.index("--model-path") + 1] == str(mlx_dir.resolve())
    assert command[command.index("--device") + 1] == "mlx"

    # Missing MLX model fails cleanly even when PyTorch model exists.
    (mlx_dir / "model.safetensors").unlink()
    assert tts.available_mlx_models() == []
    with pytest.raises(ApiError, match="MLX 8-bit"):
        tts.run(mlx_context, lambda *args: None, prepared_references=prepared)


def test_child_mlx_backend_enforces_short_and_long_reference_contract_and_clears_cache(context, tmp_path, monkeypatch, capsys):
    mlx_dir = tmp_path / "VoxCPM2-8bit"
    mlx_dir.mkdir()
    (mlx_dir / "config.json").write_text('{"architecture":"voxcpm2"}')

    short_ref = tmp_path / "short.wav"
    long_ref = tmp_path / "long.wav"
    sf.write(short_ref, np.full(16000 * 3, 0.1, dtype=np.float32), 16000, subtype="PCM_16")
    sf.write(long_ref, np.full(16000 * 20, 0.1, dtype=np.float32), 16000, subtype="PCM_16")
    out_short = tmp_path / "out_short.wav"
    out_long = tmp_path / "out_long.wav"
    req_path = tmp_path / "mlx_request.json"
    req_path.write_text(json.dumps({
        "clips": [
            {"segment_id": "s1", "text": "短参考句。", "reference_path": str(short_ref), "reference_text": "Short transcript", "output_path": str(out_short)},
            {"segment_id": "s2", "text": "长参考句。", "reference_path": str(long_ref), "reference_text": "Long transcript", "output_path": str(out_long)},
        ]
    }), encoding="utf-8")

    calls: list[dict] = []
    excerpt_durations: list[float] = []
    cleared = 0

    def fake_clear_cache():
        nonlocal cleared
        cleared += 1

    class FakeMlxModel:
        sample_rate = 48000

        def generate(self, **kwargs):
            calls.append(dict(kwargs))
            if "ref_audio" in kwargs:
                info = sf.info(kwargs["ref_audio"])
                excerpt_durations.append(info.frames / info.samplerate)
            # Include minor overshoot (1.02) on first clip to verify safe clipping to [-1, 1].
            val = 1.02 if len(calls) == 1 else 0.25
            yield SimpleNamespace(audio=np.full(4800, val, dtype=np.float32))

    fake_mx = SimpleNamespace(clear_cache=fake_clear_cache)
    fake_utils = SimpleNamespace(load_model=lambda path: FakeMlxModel())
    monkeypatch.setitem(sys.modules, "mlx", SimpleNamespace(core=fake_mx))
    monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)
    monkeypatch.setitem(sys.modules, "mlx_audio", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "mlx_audio.tts", SimpleNamespace(utils=fake_utils))
    monkeypatch.setitem(sys.modules, "mlx_audio.tts.utils", fake_utils)

    rc = tts_process.main(["--model-path", str(mlx_dir), "--request-path", str(req_path), "--device", "mlx"])
    assert rc == 0
    assert cleared == 2
    assert len(calls) == 2
    assert calls[0]["prompt_audio"] == str(short_ref)
    assert calls[0]["prompt_text"] == "Short transcript"
    assert "ref_audio" not in calls[0]
    assert calls[0]["max_tokens"] == tts_process._MAX_GENERATION_PATCHES
    assert "ref_audio" in calls[1]
    assert "prompt_audio" not in calls[1] and "prompt_text" not in calls[1]
    assert excerpt_durations == [15.0]

    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[0] == {"event": "loaded", "device": "mlx", "total": 2}
    assert lines[1]["event"] == "clip" and lines[1]["done"] == 1
    assert lines[2]["event"] == "clip" and lines[2]["done"] == 2
    assert sf.info(out_short).samplerate == 48000 and sf.info(out_long).samplerate == 48000


@pytest.mark.parametrize("bad_audio", [
    np.array([], dtype=np.float32),
    np.array([np.nan, 0.1], dtype=np.float32),
    np.full(4800, 2.5, dtype=np.float32),
])
def test_prepare_mlx_waveform_rejects_empty_nonfinite_or_divergent_audio(bad_audio):
    with pytest.raises(ValueError, match="empty or invalid"):
        tts_process._prepare_mlx_waveform(bad_audio)
