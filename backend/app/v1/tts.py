"""Clone each translated utterance from its corresponding source utterance."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from .audio_segments import SpeechClip, SpeechClips
from .audio import audio_info
from .errors import ApiError
from .segments import LANGUAGES, Transcript, read_transcript, read_translation
from .steps import Completed, StageContext
from ..paths import data_directory

def model_directory() -> Path:
    configured = os.getenv("YOUDUB_VOXCPM_MODEL_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else data_directory() / "models" / "voxcpm" / "VoxCPM2"


def mlx_model_directory() -> Path:
    configured = os.getenv("YOUDUB_VOXCPM_MLX_MODEL_DIR", "").strip()
    return Path(configured).expanduser().resolve() if configured else data_directory() / "models" / "voxcpm" / "VoxCPM2-8bit"


def available_models() -> list[str]:
    """Inspect only local asset metadata; never import or download a model."""
    root = model_directory()

    def present(name: str) -> bool:
        path = root / name
        return path.is_file() and path.stat().st_size > 0

    groups = (("config.json",), ("tokenizer_config.json",), ("tokenizer.json", "tokenizer.model"),
              ("model.safetensors", "pytorch_model.bin"), ("audiovae.safetensors", "audiovae.pth"))
    return ["VoxCPM2"] if all(any(present(name) for name in choices) for choices in groups) else []


def available_mlx_models() -> list[str]:
    """Inspect only local MLX 8-bit asset metadata; never import or download a model."""
    root = mlx_model_directory()

    def present(name: str) -> bool:
        path = root / name
        return path.is_file() and path.stat().st_size > 0

    groups = (("config.json",), ("tokenizer_config.json",), ("tokenizer.json", "tokenizer.model"),
              ("model.safetensors",))
    return ["VoxCPM2"] if all(any(present(name) for name in choices) for choices in groups) else []


def _reference_error(message: str) -> ApiError:
    return ApiError(422, "INVALID_MEDIA", message, field="tts.voice.mode", stage="tts")


def _reject_unmatched_segments(transcript: Transcript) -> None:
    unmatched = transcript.unmatched_segment_ids()
    if unmatched:
        preview = ", ".join(unmatched[:5])
        suffix = f" (+{len(unmatched) - 5} more)" if len(unmatched) > 5 else ""
        raise ApiError(
            422,
            "UNMATCHED_SOURCE_SUBTITLES",
            f"Transcript contains {len(unmatched)} unmatched source subtitle segment(s) ({preview}{suffix}); "
            "review and resolve them before dubbing.",
            stage="tts",
        )


def prepare_reference_audio(context: StageContext, transcript: Transcript, progress: Callable) -> dict:
    """Prepare cloning inputs independently of a speech model invocation."""
    from ..config import ffmpeg_binary
    from .media import _run_media

    _reject_unmatched_segments(transcript)
    vocals = context.input_files["vocals"]
    source_info = audio_info(vocals, stage=context.stage)
    source_duration_ms = round(source_info.frames * 1000 / source_info.samplerate)
    if any(segment.end_ms > source_duration_ms for segment in transcript.segments):
        raise ApiError(422, "INVALID_MEDIA", "A source utterance lies outside the separated vocals.", stage="tts")
    # Keep each utterance's complete audio and matching text, including imported
    # subtitles that have sentence timings without ASR word timings.
    references = transcript.segments
    output_dir = context.work_dir / "tts"
    reference_dir = output_dir / "references"
    reference_dir.mkdir(parents=True, exist_ok=True)
    prepared = {}
    progress(0.0, "Preparing source utterance references")
    context.check_cancel()
    import soundfile as sf

    rate = 16000
    with ExitStack() as stack:
        source = vocals
        if source_info.samplerate != rate or source_info.channels != 1:
            temp = stack.enter_context(TemporaryDirectory(dir=output_dir))
            source = Path(temp) / "reference.wav"
            try:
                result = _run_media(
                    [ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-xerror",
                     "-i", str(vocals.resolve()), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(rate),
                     "-c:a", "pcm_s16le", str(source.resolve())], check_cancel=context.check_cancel,
                )
            except FileNotFoundError as exc:
                raise ApiError(503, "RUNTIME_UNAVAILABLE", "ffmpeg is unavailable.", stage="tts") from exc
            if result.returncode != 0:
                raise ApiError(422, "INVALID_MEDIA", "The source utterance reference could not be extracted.", stage="tts")

        # One open PCM stream also bounds memory for long or sparsely annotated recordings.
        try:
            pcm = stack.enter_context(sf.SoundFile(source))
        except (sf.LibsndfileError, OSError) as exc:
            raise ApiError(422, "INVALID_MEDIA", "The source utterance reference could not be extracted.", stage="tts") from exc
        for index, reference in enumerate(references, start=1):
            context.check_cancel()
            duration_ms = reference.end_ms - reference.start_ms
            start = round(reference.start_ms * rate / 1000)
            count = round(duration_ms * rate / 1000)
            path = reference_dir / f"{index:06d}.wav"
            try:
                pcm.seek(start)
                if pcm.subtype in {"FLOAT", "DOUBLE"}:
                    import numpy as np

                    # libsndfile reads float WAVs as unscaled integers when asked for int16.
                    samples = pcm.read(count, dtype="float64")
                    samples = np.clip(np.rint(samples * 32768), -32768, 32767).astype("int16")
                else:
                    samples = pcm.read(count, dtype="int16")
                if len(samples) == 0 or round(len(samples) * 1000 / rate) != duration_ms:
                    raise ApiError(422, "INVALID_MEDIA", "The source reference does not cover the selected utterance interval.",
                                   stage="tts")
                sf.write(path, samples, rate, subtype="PCM_16")
            except (sf.LibsndfileError, OSError) as exc:
                raise ApiError(422, "INVALID_MEDIA", "The source utterance reference could not be extracted.", stage="tts") from exc
            prepared[reference.id] = {"path": path, "text": reference.text}
            progress(index / len(references), f"Prepared source reference {index}/{len(references)}")
    return prepared


def run(context: StageContext, progress: Callable[[float | None, str], None], *,
        prepared_references: dict) -> Completed:
    from .media import _run_media

    context.check_cancel()
    selection = context.config.tts
    if selection is None or selection.adapter != "voxcpm" or selection.model != "VoxCPM2" or selection.device == "remote":
        raise ApiError(422, "INVALID_CONFIG", "TTS requires the local VoxCPM2 model and a CPU/CUDA/ROCm/MPS/MLX device.",
                       field="tts", stage="tts")
    if selection.voice.mode != "source_clone":
        raise ApiError(422, "INVALID_CONFIG", "VoxCPM2 preset voice assets are not configured; select source_clone.",
                       field="tts.voice.mode", stage="tts")
    is_mlx = selection.device == "mlx"
    if not (available_mlx_models() if is_mlx else available_models()):
        message = (
            "The local VoxCPM2 MLX 8-bit model assets are missing or incomplete."
            if is_mlx
            else "The local VoxCPM2 model assets are missing or incomplete."
        )
        raise ApiError(503, "MODEL_NOT_READY", message, field="tts.model", stage="tts")
    selected_model_dir = mlx_model_directory() if is_mlx else model_directory()
    for name in ("transcript", "translation"):
        path = context.input_files.get(name)
        if path is None or not path.is_file() or path.stat().st_size == 0:
            raise ApiError(500, "INPUT_MISSING", f"The {name} input is missing or empty.", stage="tts")
    transcript = read_transcript(context.input_files["transcript"], stage="tts")
    _reject_unmatched_segments(transcript)
    translation = read_translation(context.input_files["translation"], transcript, stage="tts")
    if transcript.detected_language not in LANGUAGES or context.config.target_language not in LANGUAGES:
        raise ApiError(422, "UNSUPPORTED_LANGUAGE", "VoxCPM2 supports English, Chinese and Japanese in this pipeline.",
                       stage="tts", action="adjust_settings")
    if translation.target_language != context.config.target_language:
        raise ApiError(502, "INVALID_PROVIDER_RESULT", "The translation target language differs from the Task.", stage="tts")
    texts = translation.match(transcript)
    prepared = prepared_references
    if set(prepared) != {segment.id for segment in transcript.segments}:
        raise _reference_error("Prepared source references must match transcript utterance IDs exactly.")
    output_dir = context.work_dir / "tts"
    output_dir.mkdir(parents=True, exist_ok=True)
    clips = [{"segment_id": segment.id, "text": texts[segment.id],
              "reference_path": str(Path(prepared[segment.id]["path"]).resolve()),
              "reference_text": prepared[segment.id]["text"],
              "output_path": str((output_dir / f"{index:06d}.wav").resolve())}
             for index, segment in enumerate(transcript.segments, start=1)]
    request_path = output_dir / "request.json"
    request_path.write_text(json.dumps({"clips": clips}, ensure_ascii=False, indent=2), encoding="utf-8")
    total_clips = len(clips)
    progress(0.0, f"Loading VoxCPM2 on {selection.device} ({total_clips} clips)")

    def _on_tts_stdout(line: str) -> None:
        text = line.strip()
        if not text.startswith("{"):
            return
        try:
            payload = json.loads(text)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        event = payload.get("event")
        if event == "loaded":
            device = payload.get("device") or selection.device
            progress(0.05, f"VoxCPM2 ready on {device}; generating 0/{total_clips} clips")
        elif event == "clip":
            done = int(payload.get("done") or 0)
            total = max(int(payload.get("total") or total_clips), 1)
            frac = 0.05 + 0.9 * min(max(done / total, 0.0), 1.0)
            progress(frac, f"Generating speech with VoxCPM2 ({done}/{total} clips)")

    result = _run_media(
        [sys.executable, str(Path(__file__).with_name("tts_process.py")),
         "--model-path", str(selected_model_dir.resolve()), "--request-path", str(request_path.resolve()),
         "--device", selection.device],
        check_cancel=context.check_cancel,
        on_stdout_line=_on_tts_stdout,
    )
    if result.returncode != 0:
        try:
            error = json.loads(result.stderr.strip().splitlines()[-1])
        except (ValueError, IndexError):
            error = {}
        if (not isinstance(error, dict) or error.get("code") not in {"MODEL_NOT_READY", "INPUT_MISSING", "INVALID_PROVIDER_RESULT"}
                or not isinstance(error.get("message"), str)):
            error = {"code": "WORKER_EXITED", "message": f"VoxCPM2 process exited with code {result.returncode}."}
        status = 503 if error["code"] == "MODEL_NOT_READY" else 502
        raise ApiError(status, error["code"], error["message"], stage="tts",
                       action="adjust_settings" if status == 503 else "retry") from RuntimeError(result.stderr)
    measured = []
    for clip in clips:
        context.check_cancel()
        path = Path(clip["output_path"])
        info = audio_info(path, stage=context.stage)
        duration_ms = round(info.frames * 1000 / info.samplerate)
        if duration_ms <= 0:
            raise ApiError(502, "INVALID_PROVIDER_RESULT", "A generated speech clip has no measurable duration.", stage="tts")
        measured.append(SpeechClip(segment_id=clip["segment_id"], path=path.relative_to(context.work_dir.resolve()).as_posix(),
                                   duration_ms=duration_ms, sample_rate_hz=info.samplerate, channels=info.channels))
    payload = SpeechClips(clips=measured)
    payload.match(transcript)
    output = context.work_dir / "speech_clips.json"
    output.write_text(payload.model_dump_json(indent=2), encoding="utf-8")
    progress(1.0, "All source segments have generated speech")
    return Completed(output_files={"speech_clips": output})
