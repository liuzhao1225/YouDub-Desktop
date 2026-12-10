"""One offline Qwen3-ASR invocation in a cancellable subprocess.

Transcribes bounded silence-split audio chunks with Qwen3-ASR (transformers >= 5.17)
and optionally attaches word-level timestamps using Qwen3-ForcedAligner-0.6B-hf after
releasing the ASR model's memory so peak VRAM stays bounded on 8 GB GPUs.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import traceback
from collections import Counter
from pathlib import Path
from typing import Any


def _fail(code: str, message: str, field: str | None = None) -> int:
    print(json.dumps({"code": code, "message": message, "field": field}), file=sys.stderr)
    return 1


def _release_memory(device: str) -> None:
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is None:
        return
    backend = device.partition(":")[0]
    if backend == "cuda" and torch.cuda.is_available():
        torch.cuda.empty_cache()
    elif backend == "mps" and torch.backends.mps.is_available():
        torch.mps.empty_cache()


def _select_asr_dtype(torch, device: str):
    if device.startswith("cuda"):
        return torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    return torch.float32


def _infer_fallback_language(text: str) -> str:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    jp = sum(1 for ch in text if ("\u3040" <= ch <= "\u30ff"))
    if jp > 0 and jp >= cjk // 3:
        return "ja"
    if cjk >= max(2, len(text) // 6):
        return "zh"
    return "en"


def _can_run_forced_aligner(iso_language: str) -> bool:
    if iso_language in {"zh", "en", "fr", "de", "it", "pt", "ru", "es"}:
        return True
    if iso_language == "ja":
        from transformers.utils.import_utils import is_nagisa_available

        return bool(is_nagisa_available())
    if iso_language == "ko":
        from transformers.utils.import_utils import is_soynlp_available

        return bool(is_soynlp_available())
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--audio-path", type=Path, required=True)
    parser.add_argument("--output-path", type=Path, required=True)
    parser.add_argument("--device", required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--initial-prompt")
    parser.add_argument("--aligner-path", type=Path)
    options = parser.parse_args(argv)

    model_path = options.model_path.resolve()
    if not model_path.is_dir():
        return _fail("MODEL_NOT_READY", "The selected local Qwen3-ASR model directory is missing.", "asr.model")
    if not options.audio_path.is_file() or options.audio_path.stat().st_size == 0:
        return _fail("INPUT_MISSING", "The ASR input audio is missing or empty.")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

    from backend.app.v1.forced_alignment_process import mask_out_of_range_timestamp_logits
    from backend.app.v1.qwen_asr import (
        align_words_to_display_tokens,
        map_language_to_iso,
        split_audio_chunks,
    )

    try:
        import librosa
        import numpy as np
        import soundfile as sf
        import torch
        from transformers import (
            AutoModelForTokenClassification,
            AutoProcessor,
            Qwen3ASRForConditionalGeneration,
        )
    except ImportError as exc:
        return _fail(
            "MODEL_NOT_READY",
            f"Install transformers>=5.17, torch, librosa, and soundfile for Qwen3-ASR ({exc}).",
            "asr.model",
        )

    try:
        samples, rate = sf.read(str(options.audio_path.resolve()), dtype="float32", always_2d=True)
        if not samples.size or not np.isfinite(samples).all():
            return _fail("INPUT_MISSING", "The ASR input audio contains no valid samples.")
        mono = samples.mean(axis=1)
        if rate != 16000:
            mono = librosa.resample(mono, orig_sr=rate, target_sr=16000)
        mono = np.asarray(mono, dtype=np.float32)
    except Exception as exc:
        traceback.print_exc()
        return _fail("INPUT_MISSING", f"Failed to read ASR input audio ({type(exc).__name__}).")

    sample_rate = 16000
    chunks = split_audio_chunks(mono, sample_rate)
    if not chunks:
        return _fail("INPUT_MISSING", "The ASR input audio is empty.")

    forced_lang = None if options.language == "auto" else options.language
    prompt_text = options.initial_prompt.strip() if options.initial_prompt and options.initial_prompt.strip() else None

    try:
        processor = AutoProcessor.from_pretrained(str(model_path), local_files_only=True)
        dtype = _select_asr_dtype(torch, options.device)
        model = (
            Qwen3ASRForConditionalGeneration.from_pretrained(
                str(model_path),
                local_files_only=True,
                dtype=dtype,
            )
            .to(options.device)
            .eval()
        )
    except Exception as exc:
        traceback.print_exc()
        return _fail(
            "MODEL_NOT_READY",
            f"The local Qwen3-ASR model could not be loaded ({type(exc).__name__}: {exc}).",
            "asr.model",
        )

    print(json.dumps({"event": "loaded", "chunks": len(chunks)}), flush=True)

    chunk_results: list[dict[str, Any]] = []
    detected_languages: Counter[str] = Counter()

    try:
        with torch.inference_mode():
            for index, (start_idx, end_idx) in enumerate(chunks, start=1):
                chunk_audio = mono[start_idx:end_idx]
                inputs = processor.apply_transcription_request(
                    audio=chunk_audio,
                    language=forced_lang,
                    prompt=prompt_text,
                    return_tensors="pt",
                )
                inputs = inputs.to(options.device, dtype=model.dtype)
                input_len = int(inputs["input_ids"].shape[1])
                output_ids = model.generate(
                    **inputs,
                    max_new_tokens=1024,
                    do_sample=False,
                )
                generated = output_ids[0, input_len:]
                parsed = processor.decode(generated, return_format="parsed")
                text = str(parsed.get("transcription") or "").strip() if isinstance(parsed, dict) else str(parsed).strip()
                raw_lang = parsed.get("language") if isinstance(parsed, dict) else None
                iso_lang = map_language_to_iso(raw_lang) or (map_language_to_iso(forced_lang) if forced_lang else None)
                if text:
                    if iso_lang:
                        detected_languages[iso_lang] += len(text)
                    chunk_results.append(
                        {
                            "start_idx": start_idx,
                            "end_idx": end_idx,
                            "start_s": round(start_idx / sample_rate, 3),
                            "end_s": round(end_idx / sample_rate, 3),
                            "text": text,
                        }
                    )
                print(json.dumps({"event": "chunk", "done": index, "total": len(chunks)}), flush=True)
    except Exception as exc:
        traceback.print_exc()
        return _fail("INVALID_PROVIDER_RESULT", f"Qwen3-ASR transcription failed ({type(exc).__name__}: {exc}).")
    finally:
        del model
        del processor
        _release_memory(options.device)

    if not chunk_results:
        return _fail("INVALID_PROVIDER_RESULT", "Qwen3-ASR did not return any speech segments.")

    full_text = " ".join(item["text"] for item in chunk_results).strip()
    if forced_lang:
        final_lang = map_language_to_iso(forced_lang) or forced_lang
    elif detected_languages:
        final_lang = detected_languages.most_common(1)[0][0]
    else:
        final_lang = _infer_fallback_language(full_text)

    # Optionally align word timestamps using Qwen3-ForcedAligner after releasing ASR weights.
    aligner_path = options.aligner_path.resolve() if options.aligner_path else None
    if aligner_path and aligner_path.is_dir() and _can_run_forced_aligner(final_lang):
        print(json.dumps({"event": "aligning", "language": final_lang}), flush=True)
        aligner_model = None
        aligner_processor = None
        try:
            aligner_processor = AutoProcessor.from_pretrained(str(aligner_path), local_files_only=True)
            aligner_model = (
                AutoModelForTokenClassification.from_pretrained(
                    str(aligner_path),
                    local_files_only=True,
                    dtype=torch.float32,
                )
                .to(options.device)
                .eval()
            )
            with torch.inference_mode():
                for item in chunk_results:
                    chunk_audio = mono[item["start_idx"] : item["end_idx"]]
                    duration_ms = round((item["end_idx"] - item["start_idx"]) * 1000 / sample_rate)
                    if duration_ms <= 0 or duration_ms > 300_000:
                        continue
                    try:
                        a_inputs, word_lists = aligner_processor.prepare_forced_aligner_inputs(
                            audio=chunk_audio,
                            transcript=item["text"],
                            language=final_lang,
                            return_tensors="pt",
                        )
                        if not word_lists or not word_lists[0]:
                            continue
                        a_inputs = a_inputs.to(options.device, dtype=aligner_model.dtype)
                        a_out = aligner_model(**a_inputs)
                        step_ms = float(getattr(aligner_processor, "timestamp_segment_time", 80.0) or 80.0)
                        masked_logits = mask_out_of_range_timestamp_logits(
                            a_out.logits,
                            audio_duration_ms=float(duration_ms),
                            step_ms=step_ms,
                        )
                        aligned = aligner_processor.decode_forced_alignment(
                            masked_logits,
                            a_inputs["input_ids"],
                            word_lists,
                            aligner_model.config.timestamp_token_id,
                        )
                        words = align_words_to_display_tokens(
                            item["text"],
                            aligned[0],
                            chunk_start_ms=round(item["start_idx"] * 1000 / sample_rate),
                            chunk_duration_ms=duration_ms,
                        )
                        if words:
                            item["words"] = words
                            item["start_s"] = words[0]["start"]
                            item["end_s"] = max(words[-1]["end"], round(words[0]["start"] + 0.001, 3))
                    except Exception:
                        traceback.print_exc()
                        continue
        except Exception:
            traceback.print_exc()
        finally:
            if aligner_model is not None:
                del aligner_model
            if aligner_processor is not None:
                del aligner_processor
            _release_memory(options.device)

    segments = []
    for item in chunk_results:
        seg: dict[str, Any] = {
            "start": item["start_s"],
            "end": max(item["end_s"], round(item["start_s"] + 0.001, 3)),
            "text": item["text"],
        }
        if item.get("words"):
            seg["words"] = item["words"]
        segments.append(seg)

    payload = {
        "language": final_lang,
        "text": "".join(seg["text"] for seg in segments) if final_lang in {"zh", "ja", "ko"} else " ".join(seg["text"] for seg in segments),
        "segments": segments,
    }
    options.output_path.write_text(
        json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
