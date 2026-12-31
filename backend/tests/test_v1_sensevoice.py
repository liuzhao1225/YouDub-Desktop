"""The lightweight recognizer is optional and uses YouDub's existing transcript contract."""

import math
from types import SimpleNamespace

import pytest

from backend.app.server import stage_worker, workflows
from backend.app.server.events import EventHub
from backend.app.server.resources import ResourceManager
from backend.app.server.settings import SettingsStore
from backend.app.v1 import asr
from backend.app.v1.errors import ApiError
from backend.app.v1.segments import Transcript, normalize_asr_result


def _spec():
    return {
        "operation": "speech.transcribe/v1",
        "provider": {"id": "sensevoice", "device": "auto"},
        "config": {"sourceLanguage": "auto"},
    }


def test_builtin_cpu_provider_and_optional_resources(tmp_path, monkeypatch):
    settings = SettingsStore(config_dir=tmp_path)
    resources = ResourceManager(settings, EventHub())
    monkeypatch.setenv("YOUDUB_SENSEVOICE_MODELS_DIR", str(tmp_path))
    definition, = [item for item in workflows.build_node_types(settings, resources)
                   if item["providerId"] == "sensevoice"]
    assert definition["type"] == "youdub.transcribe"
    assert definition["outputs"][0]["schemaId"] == "youdub.transcript/v1"
    assert "initialPrompt" not in definition["configSchema"]["properties"]
    model, = definition["provider"]["models"]
    assert model["devices"] == ["cpu"]
    assert model["source_languages"] == ["auto", "zh", "yue", "en", "ja", "ko"]
    assert not model["available"]
    assert "sensevoice" not in resources._dependency_groups(["all"])
    assert set(resources._dependency_groups(["sensevoice"])) == {"base", "media", "sensevoice"}
    assert "acceleration" not in resources._dependency_groups(["dependencies:sensevoice"])
    targets = ["dependencies", "sensevoice", "youdub.media", "youdub.download"]
    assert set(resources._dependency_groups(targets)) == {"base", "media", "download", "sensevoice"}
    assert "acceleration" in resources._dependency_groups(["sensevoice", "acceleration"])
    assert "acceleration" in resources._dependency_groups(["sensevoice", "whisper"])
    spec, _, files = resources._model_spec("sensevoice")
    assert spec["optional"] and spec["variant"] == model["id"]
    for item in files:
        assert not resources.is_model_ready("sensevoice")
        (tmp_path / item["path"]).write_bytes(b"test")
    assert resources.is_model_ready("sensevoice")
    config = stage_worker._base_task_config(_spec())
    assert config.asr.adapter == "sensevoice"
    assert config.asr.device == "cpu" and config.asr.model == model["id"]


def test_missing_model_does_not_run_whisper(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUDUB_SENSEVOICE_MODELS_DIR", str(tmp_path))
    ctx = SimpleNamespace(config=stage_worker._base_task_config(_spec()), check_cancel=lambda: None)
    with pytest.raises(ApiError, match="SenseVoice") as error:
        asr.run(ctx, lambda *_: None)
    assert error.value.code == "MODEL_NOT_READY"


@pytest.mark.parametrize("tokens, pieces", [
    (["The", " tri", "bal", " chief", "tain", " ", "5", "0", "."],
     ["The", " tribal", " chieftain", " 50."]),
    (["你", "好", "，", "世", "界", "！"], ["你", "好，", "世", "界！"]),
])
def test_token_offsets_survive_normalization(tokens, pieces):
    from backend.app.v1.sensevoice import timed_words

    text = "".join(tokens)
    words = timed_words(text, tokens, [0.1 * i for i in range(len(tokens))], 2.4, 3.25)
    assert [item["word"] for item in words] == pieces
    raw = {"language": "zh", "segments": [{"text": text, "start": 2.4, "end": 3.25, "words": words}]}
    result = Transcript.model_validate(normalize_asr_result(raw))
    timed = result.segments[0].words
    assert timed[0].start_ms == 2400 and timed[-1].end_ms == 3250
    assert all(a.start_ms < a.end_ms == b.start_ms for a, b in zip(timed, timed[1:]))


@pytest.mark.parametrize("times", [[], [0.1], [0.2, 0.1], [math.nan, 0.2], [-0.1, 0.2], [0.3, 1.1]])
def test_bad_timestamps_keep_segment_only(times):
    from backend.app.v1.sensevoice import timed_words

    assert timed_words("你好", ["你", "好"], times, 1.0, 2.0) is None
    assert timed_words("您好", ["你", "好"], [0.1, 0.3], 1.0, 2.0) is None


def test_padded_ranges_preserve_short_gaps_and_bound_continuous_speech():
    from backend.app.v1.sensevoice import RATE, _padded

    ranges = iter([(0, 16000), (17600, 32000), (48000, RATE * 68)])
    padded = list(_padded(ranges, total=RATE * 68))
    assert padded[:2] == [(0, 16800), (16800, 33600)]
    assert all(0 < b - a <= RATE * 30 for a, b in padded)
    assert all(a[1] <= b[0] for a, b in zip(padded, padded[1:]))
    assert padded[2][0] == 46400 and padded[-1][1] == RATE * 68


def test_partial_final_window_is_flushed_and_clipped_to_source(tmp_path):
    import numpy as np
    import soundfile as sf

    from backend.app.v1.sensevoice import _speech_ranges

    class Tail:
        frames = 0
        front = None

        def accept_waveform(self, block):
            self.frames += len(block)

        def flush(self):
            self.front = SimpleNamespace(start=512, samples=np.zeros(self.frames - 512))

        def empty(self):
            return self.front is None

        def pop(self):
            self.front = None

    wav = tmp_path / "tail.wav"
    sf.write(wav, np.zeros(900), 16000)
    detector = Tail()
    with sf.SoundFile(wav) as audio:
        assert list(_speech_ranges(audio, detector, 512, lambda: None)) == [(512, 900)]
    assert detector.frames == 1024
