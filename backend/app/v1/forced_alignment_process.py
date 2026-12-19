"""Isolated local Qwen timestamp inference; generates no speech or new text."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
from typing import Any


def mask_out_of_range_timestamp_logits(logits, *, audio_duration_ms: float, step_ms: float = 80.0):
    """Mask timestamp classes beyond the clip's audio span before argmax/LIS decoding.

    Qwen3-ForcedAligner predicts unconstrained 80 ms timestamp classes up to 300 s;
    an unmasked stray logit beyond the clip end can survive LIS monotonicity repair
    and produce word timestamps outside the dubbed audio clip.
    """
    num_classes = logits.shape[-1]
    if num_classes <= 1 or step_ms <= 0:
        return logits
    # Subtract 1 ms before ceiling so a 1 ms rounding delta between WAV samples and
    # integer segment duration still stays strictly within the 80 ms grid tolerance.
    max_class = min(num_classes - 1, max(0, math.ceil(max(0.0, audio_duration_ms - 1.0) / step_ms)))
    if max_class + 1 >= num_classes:
        return logits
    masked = logits.clone()
    masked[..., max_class + 1 :] = float("-inf")
    return masked


def load_forced_aligner(model_path: Path, device: str):
    """Load Qwen3-ForcedAligner processor and model strictly from local files."""
    import torch
    from transformers import AutoModelForTokenClassification, AutoProcessor

    processor = AutoProcessor.from_pretrained(str(model_path), local_files_only=True)
    model = (
        AutoModelForTokenClassification.from_pretrained(
            str(model_path), local_files_only=True, dtype=torch.float32,
        )
        .to(device)
        .eval()
    )
    return processor, model


def align_audio_chunk(
    processor: Any,
    model: Any,
    *,
    audio: Any,
    transcript: str,
    language: str,
    device: str,
    audio_duration_ms: float,
) -> list[dict[str, Any]]:
    """Run masked Qwen3-ForcedAligner decoding on a 16 kHz mono audio array."""
    inputs, words = processor.prepare_forced_aligner_inputs(
        audio=audio, transcript=transcript, language=language, return_tensors="pt",
    )
    if not words or not words[0]:
        return []
    inputs = inputs.to(device, dtype=model.dtype)
    output = model(**inputs)
    step_ms = float(getattr(processor, "timestamp_segment_time", 80.0) or 80.0)
    masked_logits = mask_out_of_range_timestamp_logits(
        output.logits,
        audio_duration_ms=audio_duration_ms,
        step_ms=step_ms,
    )
    aligned = processor.decode_forced_alignment(
        masked_logits, inputs["input_ids"], words, model.config.timestamp_token_id,
    )
    return aligned[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--request-path", type=Path, required=True)
    parser.add_argument("--output-path", type=Path, required=True)
    parser.add_argument("--device", required=True)
    options = parser.parse_args()
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import librosa
    import numpy as np
    import soundfile as sf
    import torch

    request = json.loads(options.request_path.read_text(encoding="utf-8"))
    processor, model = load_forced_aligner(options.model_path, options.device)
    results = []
    with torch.inference_mode():
        for clip in request["clips"]:
            samples, rate = sf.read(clip["audio_path"], dtype="float32", always_2d=True)
            if not samples.size or not np.isfinite(samples).all() or len(samples) / rate > 300:
                raise ValueError("Invalid or over-five-minute alignment audio")
            audio = librosa.resample(samples.mean(axis=1), orig_sr=rate, target_sr=16000)
            audio_duration_ms = len(samples) * 1000.0 / rate
            aligned_words = align_audio_chunk(
                processor,
                model,
                audio=audio,
                transcript=clip["text"],
                language=request["language"],
                device=options.device,
                audio_duration_ms=audio_duration_ms,
            )
            results.append({"segment_id": clip["segment_id"], "words": aligned_words})
    options.output_path.write_text(
        json.dumps({"model": "Qwen3-ForcedAligner-0.6B-hf", "clips": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
