"""Isolated subprocess runner for heavy local media/ML stages.

Running Whisper, Demucs, VoxCPM2, Qwen3-ForcedAligner, and FFmpeg stages inside a
fresh child process guarantees GPU/MPS VRAM is released after each node finishes and
allows instant OS process-group termination on task cancellation.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from ..v1 import tts
from ..v1.contracts import TaskConfig
from ..v1.segments import read_transcript, read_translation
from ..v1.steps import StageContext
from .errors import AppError
from .video_download import download_audio, download_video


def _resolve_device(requested: str | None, *, allow_mps: bool, allow_mlx: bool = False) -> str:
    if requested and requested != "auto":
        return requested
    from ..accelerators import detect_devices, select_compute_device

    available = [d["id"] for d in detect_devices() if d.get("available")]
    return select_compute_device(available, requested, allow_mps=allow_mps, allow_mlx=allow_mlx)


def _progress(ratio: float | None, message: str) -> None:
    print(json.dumps({"event": "progress", "progress": ratio, "message": message}, ensure_ascii=False), flush=True)


def _noop_cancel() -> None:
    return None


def _base_task_config(spec: dict[str, Any]) -> TaskConfig:
    cfg = spec.get("config") or {}
    provider = spec.get("provider") or {}
    operation = spec["operation"]
    src_lang = str(cfg.get("sourceLanguage") or "auto")
    tgt_lang = str(cfg.get("targetLanguage") or "zh")
    if tgt_lang == "auto":
        tgt_lang = "zh"

    has_dubbing = operation == "audio.separate/v1" or bool(spec.get("hasDubbing"))
    has_subtitles = bool(spec.get("hasSubtitles", True))
    output_mode = "both" if (has_dubbing and has_subtitles) else "dubbing" if has_dubbing else "subtitles"

    asr_adapter = str(provider.get("id") or "whisper") if operation == "speech.transcribe/v1" else "whisper"
    asr_models = {"whisper": "tiny", "qwen_asr": "Qwen3-ASR-0.6B-hf", "sensevoice": "SenseVoiceSmall-int8"}
    if asr_adapter not in asr_models:
        asr_adapter = "whisper"
    default_asr_model = asr_models[asr_adapter]
    asr_model = str(provider.get("model") or default_asr_model) if operation == "speech.transcribe/v1" else "tiny"
    keep_bg = bool(cfg.get("keepBackground", True)) if has_dubbing else False
    voice_cfg = cfg.get("voice") if isinstance(cfg.get("voice"), dict) else {"mode": "source_clone"}
    need_sep = has_dubbing and (keep_bg or voice_cfg.get("mode") == "source_clone")

    use_aligner = output_mode == "both" and operation == "subtitles.align/v1" and tgt_lang in {"zh", "en"}
    requested = provider.get("device")
    asr_device = (
        _resolve_device(requested, allow_mps=(asr_adapter == "qwen_asr"))
        if operation == "speech.transcribe/v1" and asr_adapter != "sensevoice"
        else "cpu"
    )
    tts_device = "cpu"
    if has_dubbing and operation == "speech.synthesize/v1":
        tts_device = _resolve_device(requested, allow_mps=True, allow_mlx=bool(tts.available_mlx_models()))
    elif operation == "speech.reference/v1" and requested and requested != "auto":
        tts_device = requested
    sep_device = _resolve_device(requested, allow_mps=True) if need_sep and operation == "audio.separate/v1" else "cpu"
    align_device = _resolve_device(requested, allow_mps=True) if use_aligner else "cpu"

    payload: dict[str, Any] = {
        "source_language": src_lang,
        "target_language": tgt_lang,
        "output_mode": output_mode,
        "keep_background": keep_bg,
        "asr": {
            "adapter": asr_adapter,
            "model": asr_model,
            "device": asr_device,
            **({"initial_prompt": cfg["initialPrompt"]} if cfg.get("initialPrompt") else {}),
        },
        "translation": {"adapter": "openai", "model": "configured", "device": "remote"},
        "tts": (
            {"adapter": "voxcpm", "model": "VoxCPM2", "device": tts_device, "voice": voice_cfg}
            if has_dubbing
            else None
        ),
        "separation": (
            {"adapter": "demucs", "model": "htdemucs", "device": sep_device}
            if need_sep
            else None
        ),
        "subtitle_alignment": (
            {"adapter": "qwen_forced_aligner", "model": "Qwen3-ForcedAligner-0.6B-hf", "device": align_device}
            if use_aligner
            else None
        ),
    }
    return TaskConfig.model_validate(payload)


def execute_spec(spec: dict[str, Any]) -> dict[str, Any]:
    op = spec["operation"]
    work_dir = Path(spec["workDir"]).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_inputs: dict[str, str] = spec.get("inputFiles") or {}
    input_files = {k: Path(v).resolve() for k, v in raw_inputs.items() if v}
    cfg = spec.get("config") or {}

    if op in {"video.download/v1", "audio.download/v1"}:
        port = "audio" if op == "audio.download/v1" else "video"
        download = download_audio if port == "audio" else download_video
        url = str(spec.get("url") or "")
        proxy_port = int(cfg.get("proxyPort") or 0)
        proxy_url = str(spec.get("proxyUrl") or "")
        ffmpeg_loc = spec.get("ffmpegLocation")
        cookiefile = spec.get("cookiefile")
        media_path, meta = download(
            url,
            work_dir,
            proxy_port=proxy_port,
            proxy_url=proxy_url,
            ffmpeg_location=ffmpeg_loc,
            cookiefile=str(cookiefile) if cookiefile else None,
            check_cancel=_noop_cancel,
            progress=_progress,
        )
        artifacts = {port: str(media_path.resolve())}
        if op == "video.download/v1" and isinstance(meta, dict) and "coverPath" in meta:
            cover_path = meta.pop("coverPath")
            if cover_path and Path(cover_path).is_file():
                artifacts["cover"] = str(Path(cover_path).resolve())
        return {
            "artifacts": artifacts,
            "outputs": {"metadata": meta},
        }

    if op == "subtitles.download/v1":
        from .video_download import download_subtitles

        url = str(spec.get("url") or "")
        proxy_port = int(cfg.get("proxyPort") or 0)
        proxy_url = str(spec.get("proxyUrl") or "")
        cookiefile = spec.get("cookiefile")
        source_lang = str(cfg.get("sourceLanguage") or "en").strip() or "en"
        target_lang = str(cfg.get("targetLanguage") or "none").strip()
        if target_lang.lower() == "none":
            target_lang = ""
        include_auto = bool(cfg.get("includeAutoSubtitles", False))
        dl_subs = download_subtitles(
            url,
            work_dir,
            source_language=source_lang,
            target_language=target_lang,
            include_auto=include_auto,
            proxy_port=proxy_port,
            proxy_url=proxy_url,
            cookiefile=str(cookiefile) if cookiefile else None,
            check_cancel=_noop_cancel,
            progress=_progress,
        )
        artifacts = {"sourceSubtitles": str(Path(dl_subs["sourceSrtPath"]).resolve())}
        if dl_subs.get("translatedSrtPath"):
            artifacts["translatedSubtitles"] = str(Path(dl_subs["translatedSrtPath"]).resolve())
        return {
            "artifacts": artifacts,
            "outputs": {
                "sourceCues": dl_subs["sourceCues"],
                "targetCues": dl_subs.get("targetCues"),
                "metadata": dl_subs.get("metadata") or {},
            },
        }

    task_cfg = _base_task_config(spec)

    if op == "media.prepare/v1":
        from ..v1 import media

        info, source_audio, _ = media.prepare_media(
            input_files["video"], work_dir, _noop_cancel, _progress
        )
        return {
            "artifacts": {"sourceAudio": str(source_audio)},
            "outputs": {"mediaInfo": info},
        }

    if op == "audio.separate/v1":
        from ..v1 import separate

        ctx = StageContext(stage="separate", config=task_cfg, input_files=input_files, work_dir=work_dir, check_cancel=_noop_cancel)
        completed = separate.run(ctx, _progress)
        return {"artifacts": {k: str(v) for k, v in completed.output_files.items()}, "outputs": {}}

    if op == "speech.transcribe/v1":
        from ..v1 import asr

        from .whisper_resegment import resegment_whisper

        audio_path = input_files.get("audio") or input_files.get("vocals") or input_files.get("source_audio")
        ctx_files = {"source_audio": audio_path}
        if "mediaInfo" in input_files:
            ctx_files["media_info"] = input_files["mediaInfo"]
        ctx = StageContext(stage="asr", config=task_cfg, input_files=ctx_files, work_dir=work_dir, check_cancel=_noop_cancel)
        completed = asr.run(ctx, _progress)
        raw = json.loads(completed.output_files["asr_raw"].read_text(encoding="utf-8"))
        transcript = json.loads(completed.output_files["transcript"].read_text(encoding="utf-8"))
        resegmented = resegment_whisper(str(raw.get("text") or ""), transcript)
        return {"artifacts": {"asr_raw": str(completed.output_files["asr_raw"])}, "outputs": {"transcript": resegmented}}

    if op == "speech.reference/v1":
        vocals_path = input_files.get("audio") or input_files.get("vocals")
        transcript_path = input_files["transcript"]
        transcript_obj = read_transcript(transcript_path, stage="tts")
        ctx = StageContext(stage="tts", config=task_cfg, input_files={"vocals": vocals_path}, work_dir=work_dir, check_cancel=_noop_cancel)
        refs = tts.prepare_reference_audio(ctx, transcript_obj, _progress)
        references = {}
        artifacts = {}
        for index, (segment_id, ref) in enumerate(refs.items(), 1):
            key = f"reference-{index:06d}"
            artifacts[key] = str(ref["path"])
            references[segment_id] = {"artifactId": key, "text": ref["text"]}
        return {"extraArtifacts": artifacts, "outputs": {"references": references}}

    if op == "speech.synthesize/v1":
        refs_raw = json.loads(input_files["references"].read_text(encoding="utf-8"))
        prepared_refs = {k: {"path": Path(v["path"]), "text": v["text"]} for k, v in refs_raw.items()}
        ctx = StageContext(
            stage="tts",
            config=task_cfg,
            input_files={"transcript": input_files["transcript"], "translation": input_files["translation"]},
            work_dir=work_dir,
            check_cancel=_noop_cancel,
        )
        completed = tts.run(ctx, _progress, prepared_references=prepared_refs)
        clips_data = json.loads(completed.output_files["speech_clips"].read_text(encoding="utf-8"))
        segments = []
        artifacts = {}
        for idx, c in enumerate(clips_data["clips"], start=1):
            key = f"speech-{idx:06d}"
            artifacts[key] = str((work_dir / c["path"]).resolve())
            segments.append(
                {
                    "id": c["segment_id"],
                    "durationMs": c["duration_ms"],
                    "sampleRate": c["sample_rate_hz"],
                    "channels": c["channels"],
                    "artifactId": key,
                }
            )
        return {
            "artifacts": {"speech_clips": str(completed.output_files["speech_clips"])},
            "extraArtifacts": artifacts,
            "outputs": {"speechAudio": {"clips": clips_data["clips"], "segments": segments}},
        }

    if op == "audio.mix/v1":
        from ..v1 import mix

        speech_clips_json = work_dir / "speech_clips_input.json"
        speech_payload = json.loads(input_files["speechAudio"].read_text(encoding="utf-8"))
        clips_for_mix = []
        linked_dir = work_dir / "tts_linked"
        linked_dir.mkdir(parents=True, exist_ok=True)
        for idx, clip in enumerate(speech_payload["clips"]):
            src = Path(spec["speechClipPaths"][clip["segment_id"]])
            dst = linked_dir / f"{idx:06d}{src.suffix}"
            dst.unlink(missing_ok=True)
            try:
                dst.hardlink_to(src)
            except OSError:
                shutil.copy2(src, dst)
            clips_for_mix.append({**clip, "path": dst.relative_to(work_dir).as_posix()})
        speech_clips_json.write_text(json.dumps({"clips": clips_for_mix}, ensure_ascii=False), encoding="utf-8")

        mix_inputs = {
            "transcript": input_files["transcript"],
            "speech_clips": speech_clips_json,
            "media_info": input_files["mediaInfo"],
        }
        if "background" in input_files and bool(cfg.get("keepBackground", True)):
            mix_inputs["background"] = input_files["background"]
        else:
            task_cfg = task_cfg.model_copy(update={"keep_background": False})
        ctx = StageContext(stage="mix", config=task_cfg, input_files=mix_inputs, work_dir=work_dir, check_cancel=_noop_cancel)
        completed = mix.run(ctx, _progress)
        timeline = json.loads(completed.output_files["alignment"].read_text(encoding="utf-8"))
        extra_artifacts = {
            f"adjusted-{idx:04d}": str((work_dir / "adjusted" / f"{idx:04d}.wav").resolve())
            for idx in range(1, len(clips_for_mix) + 1)
            if (work_dir / "adjusted" / f"{idx:04d}.wav").is_file()
        }
        return {
            "artifacts": {"finalAudio": str(completed.output_files["mixed_audio"])},
            "extraArtifacts": extra_artifacts,
            "outputs": {"dubbedTimeline": timeline},
        }

    if op in {"subtitles.align/v1", "media.export/v1"}:
        from ..v1 import export

    if op == "subtitles.align/v1":
        transcript_obj = read_transcript(input_files["transcript"], stage="export")
        translation_obj = read_translation(input_files["translation"], transcript_obj, stage="export")
        translations = translation_obj.match(transcript_obj)
        timeline_json = json.loads(input_files["dubbedTimeline"].read_text(encoding="utf-8"))
        aligned_by_id = {seg["segment_id"]: seg for seg in timeline_json["segments"]}

        adjusted = spec.get("mixAdjustedPaths") or {}
        speech = spec.get("speechClipPaths") or {}
        mix_adjusted_paths: list[Path] = []
        rows = []
        for segment in transcript_obj.segments:
            a = aligned_by_id[segment.id]
            dub_seg = segment.model_copy(update={"start_ms": a["dubbed_start_ms"], "end_ms": a["dubbed_end_ms"]})
            rows.append((dub_seg, translations[segment.id]))
            if task_cfg.target_language in {"en", "zh"}:
                audio = adjusted.get(segment.id) or speech.get(segment.id)
                if not audio:
                    raise AppError(500, "MISSING_UPSTREAM", f"Missing alignment audio for {segment.id}.")
                mix_adjusted_paths.append(Path(audio))

        if task_cfg.target_language in {"en", "zh"}:
            from ..v1 import forced_alignment

            ctx = StageContext(stage="export", config=task_cfg, input_files={}, work_dir=work_dir, check_cancel=_noop_cancel)
            cues = forced_alignment.align(ctx, rows, export._display_parts, _progress, audio_paths=mix_adjusted_paths)
        else:
            _progress(0.5, f"Aligning {task_cfg.target_language} subtitle display intervals to dubbed timeline")
            cues = [
                cue
                for dub_seg, text in rows
                for cue in export._display_cues(text, dub_seg.start_ms, dub_seg.end_ms, task_cfg.target_language)
            ]
            _progress(1.0, "Aligned subtitle intervals are ready")
        return {
            "artifacts": {},
            "outputs": {"alignedSubtitles": {"cues": [{"start_ms": s, "end_ms": e, "text": t} for s, e, t in cues]}},
        }

    if op == "media.export/v1":
        has_dub = "finalAudio" in input_files and "dubbedTimeline" in input_files
        render_subs = bool(cfg.get("renderSubtitles", True))
        want_subs = render_subs or bool(spec.get("hasSubtitles", False))
        mode = "both" if (has_dub and want_subs) else "dubbing" if has_dub else "subtitles"
        task_cfg = task_cfg.model_copy(update={"output_mode": mode})
        exp_inputs: dict[str, Path] = {
            "media_info": input_files["mediaInfo"],
            "transcript": input_files["transcript"],
        }
        if "translation" in input_files:
            exp_inputs["translation"] = input_files["translation"]
        if "video" in input_files:
            exp_inputs["video"] = input_files["video"]
        if has_dub:
            exp_inputs["mixed_audio"] = input_files["finalAudio"]
            exp_inputs["alignment"] = input_files["dubbedTimeline"]
        prepared_cues: list[tuple[int, int, str]] | None = None
        if "alignedSubtitles" in input_files:
            raw_cues = json.loads(input_files["alignedSubtitles"].read_text(encoding="utf-8"))
            prepared_cues = [(c["start_ms"], c["end_ms"], c["text"]) for c in raw_cues["cues"]]
        out_dir = work_dir / "export_out"
        ctx = StageContext(stage="export", config=task_cfg, input_files=exp_inputs, work_dir=work_dir, check_cancel=_noop_cancel)
        completed = export.run(
            ctx,
            _progress,
            output_dir=out_dir,
            prepared_cues=prepared_cues,
            burn_subtitles=render_subs,
        )
        port_key_map = {
            "source_subtitles": "sourceSubtitles",
            "translated_subtitles": "translatedSubtitles",
        }
        return {
            "artifacts": {port_key_map.get(k, k): str(v) for k, v in completed.output_files.items()},
            "outputs": {},
        }

    raise AppError(400, "UNSUPPORTED_OPERATION", f"Unsupported worker operation: {op}")


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 2:
        print("Usage: python -m backend.app.server.stage_worker <spec.json> <result.json>", file=sys.stderr)
        return 2
    spec_path, result_path = Path(args[0]), Path(args[1])
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    try:
        output = execute_spec(spec)
        result_path.write_text(json.dumps({"ok": True, **output}, ensure_ascii=False), encoding="utf-8")
        return 0
    except Exception as exc:
        code, message = (exc.code, exc.message) if isinstance(exc, AppError) else ("STAGE_FAILED", f"{type(exc).__name__}: {exc}")
        result_path.write_text(
            json.dumps({"ok": False, "code": code, "message": message}, ensure_ascii=False),
            encoding="utf-8",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
