"""Generate a Task's speech clips with one local VoxCPM2 model instance."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

try:
    from .worker_protocol import emit_worker_error as _fail, release_torch_memory as _release_clip_memory
except ImportError:
    from worker_protocol import emit_worker_error as _fail, release_torch_memory as _release_clip_memory


_DECODE_FRAMES = 64
_REFERENCE_SECONDS = 15
# VoxCPM2 generates 6.25 patches per second and also applies its own text-length limit.
_MAX_GENERATION_PATCHES = 1024
_MLX_MAX_PEAK = 2.0


def _configure_audio_vae(tts_model) -> None:
    vae = getattr(tts_model, "audio_vae", None)
    if vae is None:
        return
    import torch

    # VoxCPM sends the padded reference to its LM device and immediately copies
    # the encoded result to CPU. Keep the fp32 encoder and its activations on CPU.
    vae.encoder.cpu()
    encode = vae.encode

    def encode_reference(audio_data, sample_rate):
        return encode(audio_data.cpu(), sample_rate)

    vae.encode = encode_reference
    decode = vae.decode
    native_stream = vae.streaming_decode

    @contextmanager
    def streaming_decode():
        # 2.0.3 patches causal convolutions in place. Its decode_chunk calls
        # vae.decode, so keep the native method inside an active stream.
        with native_stream() as decoder:
            vae.decode = decode
            try:
                yield decoder
            finally:
                vae.decode = decode_waveform

    def decode_waveform(z, sr_cond=None):
        if z.shape[-1] <= _DECODE_FRAMES:
            return decode(z, sr_cond).cpu()
        with streaming_decode():
            chunks = [decode(chunk, sr_cond).cpu() for chunk in z.split(_DECODE_FRAMES, dim=-1)]
        return torch.cat(chunks, dim=-1)

    vae.decode = decode_waveform
    vae.streaming_decode = streaming_decode


def _prepare_mlx_waveform(audio):
    import numpy as np

    waveform = np.asarray(audio, dtype=np.float32)
    if waveform.ndim != 1 or waveform.size == 0 or not np.isfinite(waveform).all():
        raise ValueError("VoxCPM2 returned an empty or invalid mono waveform")
    peak = float(np.max(np.abs(waveform)))
    if peak > _MLX_MAX_PEAK:
        raise ValueError("VoxCPM2 returned an empty or invalid mono waveform")
    if peak > 1.0:
        waveform = np.clip(waveform, -1.0, 1.0)
    return waveform


def _synthesize_clip(
    clip: dict,
    sample_rate: int,
    *,
    prefix: str,
    make_prompt: Callable[[str, str | None], dict[str, str]],
    generate_waveform: Callable[[dict[str, str]], Any],
) -> None:
    import soundfile as sf

    output = Path(clip["output_path"])
    with TemporaryDirectory(prefix=prefix, dir=output.parent) as scratch:
        with sf.SoundFile(clip["reference_path"]) as reference:
            limit = _REFERENCE_SECONDS * reference.samplerate
            if reference.frames <= limit:
                prompt = make_prompt(clip["reference_path"], clip["reference_text"])
            else:
                # An excerpt no longer matches the complete transcript. Use VoxCPM2's
                # isolated voice-cloning mode and read only the bounded excerpt.
                excerpt = Path(scratch) / "reference.wav"
                sf.write(excerpt, reference.read(limit, dtype="float32"), reference.samplerate, subtype="FLOAT")
                prompt = make_prompt(str(excerpt), None)
        waveform = generate_waveform(prompt)
        staged = Path(scratch) / "clip.wav"
        sf.write(staged, waveform, sample_rate, format="WAV", subtype="PCM_16")
        os.replace(staged, output)


def _generate_mlx_clip(model, clip: dict, sample_rate: int) -> None:
    def make_prompt(audio_path: str, prompt_text: str | None) -> dict[str, str]:
        if prompt_text is not None:
            return {"prompt_audio": audio_path, "prompt_text": prompt_text}
        return {"ref_audio": audio_path}

    def run_generate(prompt: dict[str, str]):
        result = next(model.generate(
            text=clip["text"], **prompt, max_tokens=_MAX_GENERATION_PATCHES,
            min_tokens=2, inference_timesteps=10, cfg_value=2.0,
        ))
        waveform = _prepare_mlx_waveform(result.audio)
        del result
        return waveform

    _synthesize_clip(
        clip,
        sample_rate,
        prefix=".voxcpm-mlx-",
        make_prompt=make_prompt,
        generate_waveform=run_generate,
    )


def _generate_clip(model, clip: dict, sample_rate: int) -> None:
    import numpy as np

    def make_prompt(audio_path: str, prompt_text: str | None) -> dict[str, str]:
        if prompt_text is not None:
            return {"prompt_wav_path": audio_path, "prompt_text": prompt_text}
        return {"reference_wav_path": audio_path}

    def run_generate(prompt: dict[str, str]):
        waveform = np.asarray(model.generate(
            text=clip["text"], **prompt, max_len=_MAX_GENERATION_PATCHES,
            normalize=False, denoise=False, retry_badcase=False,
        ))
        if (waveform.ndim != 1 or waveform.size == 0 or not np.isfinite(waveform).all()
                or waveform.min() < -1 or waveform.max() > 1):
            raise ValueError("VoxCPM2 returned an empty or invalid mono waveform")
        return waveform

    _synthesize_clip(
        clip,
        sample_rate,
        prefix=".voxcpm-",
        make_prompt=make_prompt,
        generate_waveform=run_generate,
    )


def _exception_detail(exc: Exception, device: str) -> str:
    detail = " ".join(str(exc).split())[:400]
    hint = ""
    if ((device.startswith("cuda") or device in {"mps", "mlx"})
            and (type(exc).__name__ == "OutOfMemoryError" or "out of memory" in detail.lower())):
        hint = " Free GPU memory or select the CPU device."
    return f"{type(exc).__name__}: {detail}{hint}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--request-path", type=Path, required=True)
    parser.add_argument("--device", required=True)
    options = parser.parse_args(argv)
    model_path = options.model_path.resolve()
    if not model_path.is_dir():
        return _fail("MODEL_NOT_READY", "The local VoxCPM2 model directory is missing.")
    try:
        config = json.loads((model_path / "config.json").read_text(encoding="utf-8"))
        if str(config.get("architecture", "")).lower() != "voxcpm2":
            raise ValueError("VoxCPM2 architecture is required")
    except (OSError, ValueError, AttributeError):
        return _fail("MODEL_NOT_READY", "The selected model is not a valid local VoxCPM2 model.")
    try:
        clips = json.loads(options.request_path.read_text(encoding="utf-8"))["clips"]
        if not isinstance(clips, list) or not clips:
            raise ValueError("Speech clips are required")
        ids = set()
        for clip in clips:
            if not isinstance(clip["text"], str) or not clip["text"].strip() or clip["segment_id"] in ids:
                raise ValueError("Invalid speech clip")
            ids.add(clip["segment_id"])
            if not Path(clip["reference_path"]).is_file():
                raise ValueError("Reference audio is missing")
            if not isinstance(clip["reference_text"], str) or not clip["reference_text"].strip():
                raise ValueError("Reference audio transcript is missing")
    except (OSError, ValueError, KeyError, TypeError):
        return _fail("INPUT_MISSING", "The speech generation request or reference audio is invalid.")

    # VoxCPM's tokenizer loader also stays offline when resolving optional files.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    is_mlx = options.device == "mlx"
    if not is_mlx:
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
        from backend.app.config import configure_windows_ffmpeg_dll_directory
        configure_windows_ffmpeg_dll_directory()
    if sys.platform in ("win32", "linux") and not os.environ.get("PYTORCH_ALLOC_CONF"):
        allocator = "max_split_size_mb:128" if sys.platform == "win32" else "expandable_segments:True"
        os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", allocator)
    if is_mlx:
        try:
            import soundfile  # noqa: F401
            from mlx_audio.tts.utils import load_model
        except ImportError:
            return _fail("MODEL_NOT_READY", "Install mlx-audio (>=0.6.11) and its audio dependencies in the backend environment.")
        try:
            model = load_model(model_path)
            sample_rate = int(model.sample_rate)
            if sample_rate <= 0:
                raise ValueError("Invalid model output sample rate")
        except Exception as exc:
            traceback.print_exc()
            return _fail("MODEL_NOT_READY", f"The local VoxCPM2 MLX model could not be loaded. {_exception_detail(exc, options.device)}")
        device_name = "mlx"
        generate_clip = _generate_mlx_clip
    else:
        try:
            # Check WAV I/O before loading model weights or emitting a ready event.
            import soundfile  # noqa: F401
            from voxcpm import VoxCPM
        except ImportError:
            return _fail("MODEL_NOT_READY", "Install VoxCPM2 and its audio dependencies in the backend environment.")
        try:
            model = VoxCPM.from_pretrained(
                str(model_path), local_files_only=True, load_denoiser=False, optimize=False, device=options.device,
            )
            _configure_audio_vae(model.tts_model)
            sample_rate = model.tts_model.sample_rate
            if type(sample_rate) is not int or sample_rate <= 0:
                raise ValueError("Invalid model output sample rate")
        except Exception as exc:
            traceback.print_exc()
            return _fail("MODEL_NOT_READY", f"The local VoxCPM2 model could not be loaded. {_exception_detail(exc, options.device)}")
        device_name = str(getattr(getattr(model, "tts_model", None), "device", None) or options.device)
        generate_clip = _generate_clip
    print(json.dumps({"event": "loaded", "device": device_name, "total": len(clips)}), flush=True)
    for index, clip in enumerate(clips, start=1):
        failure: str | None = None
        try:
            generate_clip(model, clip, sample_rate)
        except Exception as exc:
            traceback.print_exc()
            failure = (
                f"VoxCPM2 clip {index}/{len(clips)} (segment_id={clip['segment_id']}) failed. "
                f"{_exception_detail(exc, device_name)}"
            )
        if failure is not None:
            # Release device memory before printing the terminal stderr JSON line
            # so a sticky CUDA error or finalizer warning never clobbers the IPC payload.
            try:
                _release_clip_memory(device_name)
            except Exception:
                traceback.print_exc()
            return _fail("INVALID_PROVIDER_RESULT", failure)
        _release_clip_memory(device_name)
        print(
            json.dumps({"event": "clip", "done": index, "total": len(clips), "segment_id": clip["segment_id"]}),
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
