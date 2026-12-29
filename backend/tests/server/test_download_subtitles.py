"""Tests for YouTube/Bilibili subtitle download node and parser (#238)."""

from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.server.api import create_app
from backend.app.server.errors import AppError
from backend.app.server.video_download import (
    _select_subtitle_lang,
    download_subtitles,
    parse_subtitle_cues,
)
from backend.app.server.whisper_resegment import build_downloaded_subtitle_pair


def test_parse_subtitle_cues_cleans_webvtt_tags_rolling_duplicates_and_overlaps():
    vtt = (
        "WEBVTT\n"
        "Kind: captions\n"
        "Language: en\n\n"
        "NOTE editor comment\n\n"
        "00:00:00.500 --> 00:00:02.000 align:start position:0%\n"
        "<00:00:00.600><c>Hello</c> &amp; welcome\n\n"
        "00:00:01.800 --> 00:00:03.200\n"
        "Hello &amp; welcome\n\n"
        "00:00:03.000 --> 00:00:05.000\n"
        "Hello &amp; welcome to YouDub\n\n"
        "00:00:05.000 --> 00:00:06.500\n"
        "Hello &amp; welcome to YouDub today\n"
    )
    cues = parse_subtitle_cues(vtt)
    assert cues == [
        {"start_ms": 500, "end_ms": 3200, "text": "Hello & welcome"},
        {"start_ms": 3200, "end_ms": 5000, "text": "to YouDub"},
        {"start_ms": 5000, "end_ms": 6500, "text": "today"},
    ]


@pytest.mark.parametrize("cue_id", ["NOTE-1", "notebook", "style-2", "REGION-east", "webvtt-4"])
def test_parse_subtitle_cues_keeps_ids_starting_with_webvtt_keywords(cue_id):
    vtt = (
        "WEBVTT\n\n"
        "NOTE editor comment\n\n"
        f"{cue_id}\n"
        "00:01.250 --> 00:03.500\n"
        "First line\n\n"
        "00:04.000 --> 00:05.000\n"
        "Second line\n"
    )
    assert parse_subtitle_cues(vtt) == [
        {"start_ms": 1250, "end_ms": 3500, "text": "First line"},
        {"start_ms": 4000, "end_ms": 5000, "text": "Second line"},
    ]


def test_build_downloaded_subtitle_pair_checks_timing_for_equal_length_tracks():
    source_cues = [
        {"start_ms": 0, "end_ms": 1000, "text": "First part"},
        {"start_ms": 1000, "end_ms": 3000, "text": "Second longer part"},
    ]
    target_cues = [
        {"start_ms": 0, "end_ms": 2000, "text": "前半段合并翻译"},
        {"start_ms": 2000, "end_ms": 3000, "text": "最后收尾"},
    ]
    transcript, translation = build_downloaded_subtitle_pair(
        source_cues, target_cues, source_language="en", target_language="zh"
    )
    # Misaligned equal-length tracks keep target cue timing instead of discarding it.
    assert [(s["start_ms"], s["end_ms"]) for s in transcript["segments"]] == [(0, 2000), (2000, 3000)]
    assert transcript["segments"][0]["text"] == "First part Second longer part"
    assert translation is not None
    assert [s["text"] for s in translation["segments"]] == ["前半段合并翻译", "最后收尾"]


def test_select_subtitle_lang_prefers_canonical_variants():
    assert _select_subtitle_lang({"zh-Hant": [], "zh-Hans": []}, "zh") == "zh-Hans"
    assert _select_subtitle_lang({"zh-TW": []}, "zh") == "zh-TW"
    assert _select_subtitle_lang({"en-orig": [], "fr": []}, "en") == "en-orig"
    assert _select_subtitle_lang({"fr": []}, "ja") is None


def test_download_subtitles_manual_vs_auto_and_bilingual_tracks(tmp_path: Path, monkeypatch):
    vtt_en = "WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nHello world\n\n00:00:01.600 --> 00:00:03.000\nSecond sentence\n"
    vtt_zh = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n你好世界，第二句\n"

    def install_fake_ytdlp(info_dict: dict, files_by_lang: dict[str, tuple[str, str]]):
        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                if download:
                    out_dir = Path(self.opts["outtmpl"]).parent
                    for lang in self.opts.get("subtitleslangs") or []:
                        if lang in files_by_lang:
                            ext, content = files_by_lang[lang]
                            (out_dir / f"subs.{lang}.{ext}").write_text(content, encoding="utf-8")
                return info_dict

        fake_mod = types.ModuleType("yt_dlp")
        fake_mod.YoutubeDL = FakeYDL
        fake_utils = types.ModuleType("yt_dlp.utils")
        fake_utils.DownloadError = RuntimeError
        fake_mod.utils = fake_utils
        monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)
        monkeypatch.setitem(sys.modules, "yt_dlp.utils", fake_utils)

    # 1. Auto-only video fails fast when include_auto=False, succeeds when include_auto=True.
    install_fake_ytdlp(
        {"title": "Auto Clip", "duration": 3, "subtitles": {}, "automatic_captions": {"en": [{"ext": "vtt"}]}},
        {"en": ("vtt", vtt_en)},
    )
    with pytest.raises(AppError) as err:
        download_subtitles("https://www.youtube.com/watch?v=dQw4w9WgXcQ", tmp_path / "auto_off", source_language="en", include_auto=False)
    assert err.value.code == "SUBTITLES_NOT_FOUND"
    assert "auto-generated captions exist" in err.value.message

    res_auto = download_subtitles("https://www.youtube.com/watch?v=dQw4w9WgXcQ", tmp_path / "auto_on", source_language="en", include_auto=True)
    assert res_auto["sourceIsAuto"] is True
    assert len(res_auto["sourceCues"]) == 2
    assert Path(res_auto["sourceSrtPath"]).is_file()

    # 2. Bilingual manual tracks with different cue counts align cleanly onto target timeline.
    install_fake_ytdlp(
        {
            "title": "Bilingual Talk",
            "duration": 3,
            "subtitles": {"en-US": [{"ext": "vtt"}], "zh-Hans": [{"ext": "vtt"}]},
            "automatic_captions": {},
        },
        {"en-US": ("vtt", vtt_en), "zh-Hans": ("vtt", vtt_zh)},
    )
    res_bi = download_subtitles(
        "https://youtu.be/dQw4w9WgXcQ",
        tmp_path / "bilingual",
        source_language="en",
        target_language="zh",
    )
    assert res_bi["sourceLangCode"] == "en-US"
    assert res_bi["targetLangCode"] == "zh-Hans"
    transcript, translation = build_downloaded_subtitle_pair(
        res_bi["sourceCues"],
        res_bi["targetCues"],
        source_language="en",
        target_language="zh",
    )
    assert transcript["detected_language"] == "en"
    assert len(transcript["segments"]) == 1
    assert transcript["segments"][0]["text"] == "Hello world Second sentence"
    assert translation is not None
    assert translation["target_language"] == "zh"
    assert translation["segments"] == [{"segment_id": "segment-000001", "text": "你好世界，第二句"}]


def test_download_subtitles_node_validation_and_end_to_end_task(tmp_path: Path, monkeypatch):
    app = create_app(config_dir=tmp_path / "cfg")
    client = TestClient(app)

    def fake_download_subtitles(raw_url: str, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        src_srt = work_dir / "source.srt"
        tgt_srt = work_dir / "translated.srt"
        src_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello world\n", encoding="utf-8")
        tgt_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\n你好世界\n", encoding="utf-8")
        return {
            "sourceSrtPath": str(src_srt),
            "sourceCues": [{"start_ms": 0, "end_ms": 1500, "text": "Hello world"}],
            "sourceLangCode": "en",
            "sourceIsAuto": False,
            "translatedSrtPath": str(tgt_srt) if kwargs.get("target_language") else None,
            "targetCues": [{"start_ms": 0, "end_ms": 1500, "text": "你好世界"}] if kwargs.get("target_language") else None,
            "targetLangCode": "zh-Hans" if kwargs.get("target_language") else None,
            "targetIsAuto": False,
            "metadata": {"title": "YouTube Subtitled Video", "sourceUrl": raw_url, "duration": 2},
        }

    from backend.app.server.stage_worker import execute_spec

    monkeypatch.setattr("backend.app.server.video_download.download_subtitles", fake_download_subtitles)

    async def run_in_process(_task_id: str, _node_id: str, spec: dict):
        return execute_spec(spec)

    monkeypatch.setattr(app.state.runner, "_run_stage_subprocess", run_in_process)

    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        node_types = {nt["type"]: nt for nt in client.get("/api/node-types").json()["items"]}
        assert "youdub.downloadSubtitles" in node_types

        # Validation rejects requiring translatedSubtitles when targetLanguage == "none"
        bad_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "dl-subs-bad",
            "title": "Download Subs Bad",
            "nodes": [
                {
                    "id": "dl_subs",
                    "type": "youdub.downloadSubtitles",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.download"},
                    "config": {"sourceLanguage": "en", "targetLanguage": "none", "includeAutoSubtitles": False, "proxyPort": 0},
                    "autoContinue": True,
                }
            ],
            "edges": [],
            "inputs": [],
            "outputs": [
                {
                    "id": "translated-subtitles",
                    "label": "Translated subtitles",
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "required": True,
                    "source": {"nodeId": "dl_subs", "portId": "translatedSubtitles"},
                }
            ],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        v_bad = client.post("/api/workflow-documents/validate", json={"document": bad_doc}).json()
        assert v_bad["valid"] is False
        assert any(d["code"] == "INVALID_CONFIG" for d in v_bad["diagnostics"])

        # Valid bilingual subtitle download workflow completes and produces transcript, translation, and SRT outputs.
        ok_doc = {
            **bad_doc,
            "id": "dl-subs-ok",
            "nodes": [
                {
                    **bad_doc["nodes"][0],
                    "config": {"sourceLanguage": "en", "targetLanguage": "zh", "includeAutoSubtitles": False, "proxyPort": 0},
                }
            ],
            "outputs": [
                {
                    "id": "source-subtitles",
                    "label": "Original subtitles",
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "required": True,
                    "source": {"nodeId": "dl_subs", "portId": "sourceSubtitles"},
                },
                *bad_doc["outputs"],
            ],
        }
        v_ok = client.post("/api/workflow-documents/validate", json={"document": ok_doc}).json()
        assert v_ok["valid"] is True

        resp = client.post(
            "/api/tasks",
            json={
                "id": "dl-subs-task",
                "graphDocument": ok_doc,
                "nodeRuntimeInputs": {"dl_subs": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}},
            },
        )
        assert resp.status_code == 200

        deadline = time.time() + 10
        task = None
        while time.time() < deadline:
            task = client.get("/api/tasks/dl-subs-task").json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task is not None and task["status"] == "succeeded"
        assert task["sourceName"] == "YouTube Subtitled Video"
        assert {o["id"] for o in task["outputs"]} == {"source-subtitles", "translated-subtitles"}

        detail = client.get("/api/tasks/dl-subs-task/nodes/dl_subs").json()
        assert detail["step"]["outputs"]["transcript"]["segments"][0]["text"] == "Hello world"
        assert detail["step"]["outputs"]["translation"]["segments"][0]["text"] == "你好世界"


def test_download_subtitles_routes_through_managed_compute_subprocess_and_stage_worker(tmp_path: Path, monkeypatch):
    from backend.app.server.stage_worker import execute_spec

    app = create_app(config_dir=tmp_path / "cfg")
    runner = app.state.runner
    seen_specs: list[dict] = []

    async def fake_subprocess(task_id: str, node_id: str, spec: dict):
        seen_specs.append(spec)
        work_dir = Path(spec["workDir"])
        work_dir.mkdir(parents=True, exist_ok=True)
        src_srt = work_dir / "source.srt"
        src_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nSubprocess line\n", encoding="utf-8")
        return {
            "artifacts": {"sourceSubtitles": str(src_srt)},
            "outputs": {
                "sourceCues": [{"start_ms": 0, "end_ms": 1500, "text": "Subprocess line"}],
                "targetCues": None,
                "metadata": {"title": "Subprocess Video"},
            },
        }

    monkeypatch.setattr(runner, "_run_stage_subprocess", fake_subprocess)

    client = TestClient(app)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "dl-subs-subproc",
            "title": "Download Subs Subproc",
            "nodes": [
                {
                    "id": "dl_subs",
                    "type": "youdub.downloadSubtitles",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.download"},
                    "config": {"sourceLanguage": "en", "targetLanguage": "none", "includeAutoSubtitles": False, "proxyPort": 0},
                    "autoContinue": True,
                }
            ],
            "edges": [],
            "inputs": [],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp = client.post(
            "/api/tasks",
            json={
                "id": "dl-subs-subproc-task",
                "graphDocument": doc,
                "nodeRuntimeInputs": {"dl_subs": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}},
            },
        )
        assert resp.status_code == 200
        deadline = time.time() + 10
        task = None
        while time.time() < deadline:
            task = client.get("/api/tasks/dl-subs-subproc-task").json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task is not None and task["status"] == "succeeded"
        assert len(seen_specs) == 1
        assert seen_specs[0]["operation"] == "subtitles.download/v1"

    # Also verify stage_worker.execute_spec handles subtitles.download/v1 directly.
    worker_dir = tmp_path / "worker_subs"

    def fake_worker_dl(url, work_dir, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        src = work_dir / "source.srt"
        src.write_text("1\n00:00:00,000 --> 00:00:01,000\nWorker cue\n", encoding="utf-8")
        return {
            "sourceSrtPath": str(src),
            "sourceCues": [{"start_ms": 0, "end_ms": 1000, "text": "Worker cue"}],
            "translatedSrtPath": None,
            "targetCues": None,
            "metadata": {"title": "Worker Title"},
        }

    monkeypatch.setattr("backend.app.server.video_download.download_subtitles", fake_worker_dl)
    out = execute_spec(
        {
            "operation": "subtitles.download/v1",
            "workDir": str(worker_dir),
            "config": {"sourceLanguage": "en", "targetLanguage": "none", "includeAutoSubtitles": False, "proxyPort": 0},
            "provider": {"id": "youdub.download"},
            "inputFiles": {},
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "proxyUrl": "",
        }
    )
    assert set(out["artifacts"]) == {"sourceSubtitles"}
    assert out["outputs"]["sourceCues"] == [{"start_ms": 0, "end_ms": 1000, "text": "Worker cue"}]


def test_build_downloaded_subtitle_pair_contrast_unmatched_outro_standard_and_shifted_overlap():
    from pydantic import ValidationError

    from backend.app.v1.segments import Segment, Transcript

    # 1. Unmatched outro cue (no overlapping source cue): never copies Chinese text back into English source.
    outro_source = [
        {"start_ms": 0, "end_ms": 2000, "text": "Hello everyone."},
        {"start_ms": 2200, "end_ms": 4500, "text": "See you next time."},
    ]
    outro_target = [
        {"start_ms": 0, "end_ms": 2000, "text": "大家好。"},
        {"start_ms": 2200, "end_ms": 4500, "text": "下期再见。"},
        {"start_ms": 7000, "end_ms": 8500, "text": "感谢观看，记得点赞订阅！"},
    ]
    tr_unmatched, tl_unmatched = build_downloaded_subtitle_pair(
        outro_source, outro_target, source_language="en", target_language="zh"
    )
    assert tl_unmatched is not None
    assert [s["text"] for s in tl_unmatched["segments"]] == [
        "大家好。",
        "下期再见。",
        "感谢观看，记得点赞订阅！",
    ]
    assert tr_unmatched["segments"][0] == {
        "id": "segment-000001",
        "start_ms": 0,
        "end_ms": 2000,
        "text": "Hello everyone.",
    }
    assert tr_unmatched["segments"][1] == {
        "id": "segment-000002",
        "start_ms": 2200,
        "end_ms": 4500,
        "text": "See you next time.",
    }
    assert tr_unmatched["segments"][2] == {
        "id": "segment-000003",
        "start_ms": 7000,
        "end_ms": 8500,
        "text": "",
        "source_unmatched": True,
    }
    assert Transcript.model_validate(tr_unmatched).unmatched_segment_ids() == ["segment-000003"]

    # Contract enforces single source of truth for source_unmatched vs blank text.
    with pytest.raises(ValidationError):
        Segment.model_validate({"id": "seg-1", "start_ms": 0, "end_ms": 1000, "text": ""})
    with pytest.raises(ValidationError):
        Segment.model_validate(
            {"id": "seg-1", "start_ms": 0, "end_ms": 1000, "text": "Non-empty", "source_unmatched": True}
        )

    # 2. Standard 1:1 aligned subtitles: paired cleanly with zero unmatched segments.
    aligned_source = [
        {"start_ms": 0, "end_ms": 1500, "text": "Hello world."},
        {"start_ms": 1600, "end_ms": 3200, "text": "How are you?"},
    ]
    aligned_target = [
        {"start_ms": 100, "end_ms": 1550, "text": "你好世界。"},
        {"start_ms": 1650, "end_ms": 3250, "text": "你好吗？"},
    ]
    tr_aligned, tl_aligned = build_downloaded_subtitle_pair(
        aligned_source, aligned_target, source_language="en", target_language="zh"
    )
    assert tl_aligned is not None
    assert Transcript.model_validate(tr_aligned).unmatched_segment_ids() == []
    assert [(s["start_ms"], s["end_ms"], s["text"]) for s in tr_aligned["segments"]] == [
        (0, 1500, "Hello world."),
        (1600, 3200, "How are you?"),
    ]
    assert [s["text"] for s in tl_aligned["segments"]] == ["你好世界。", "你好吗？"]

    # 3. Time-shifted (>500ms) subtitles that still overlap: paired via overlap with zero unmatched segments.
    shifted_source = [
        {"start_ms": 0, "end_ms": 2200, "text": "Welcome back."},
        {"start_ms": 2600, "end_ms": 5000, "text": "Let us begin."},
    ]
    shifted_target = [
        {"start_ms": 800, "end_ms": 2400, "text": "欢迎回来。"},
        {"start_ms": 3400, "end_ms": 5800, "text": "让我们开始吧。"},
    ]
    tr_shifted, tl_shifted = build_downloaded_subtitle_pair(
        shifted_source, shifted_target, source_language="en", target_language="zh"
    )
    assert tl_shifted is not None
    assert Transcript.model_validate(tr_shifted).unmatched_segment_ids() == []
    assert [(s["start_ms"], s["end_ms"], s["text"]) for s in tr_shifted["segments"]] == [
        (800, 2400, "Welcome back."),
        (3400, 5800, "Let us begin."),
    ]
    assert [s["text"] for s in tl_shifted["segments"]] == ["欢迎回来。", "让我们开始吧。"]


def test_v1_tts_and_export_reject_unmatched_source_subtitles(tmp_path: Path, monkeypatch):
    from backend.app.v1 import export, tts
    from backend.app.v1.contracts import TaskConfig
    from backend.app.v1.errors import ApiError
    from backend.app.v1.segments import Transcript
    from backend.app.v1.steps import StageContext

    transcript_data = {
        "detected_language": "en",
        "segments": [
            {"id": "segment-000001", "start_ms": 0, "end_ms": 1500, "text": "Hello"},
            {"id": "segment-000002", "start_ms": 7000, "end_ms": 8500, "text": "", "source_unmatched": True},
        ],
    }
    translation_data = {
        "source_language": "en",
        "target_language": "zh",
        "segments": [
            {"segment_id": "segment-000001", "text": "你好"},
            {"segment_id": "segment-000002", "text": "片尾感谢观看"},
        ],
    }
    tr_path = tmp_path / "transcript.json"
    tl_path = tmp_path / "translation.json"
    info_path = tmp_path / "media_info.json"
    vocals_path = tmp_path / "vocals.wav"
    tr_path.write_text(json.dumps(transcript_data), encoding="utf-8")
    tl_path.write_text(json.dumps(translation_data), encoding="utf-8")
    info_path.write_text(json.dumps({"duration_ms": 9000}), encoding="utf-8")
    vocals_path.write_bytes(b"RIFF")

    cfg = TaskConfig.model_validate(
        {
            "source_language": "en",
            "target_language": "zh",
            "output_mode": "dubbing",
            "keep_background": False,
            "asr": {"adapter": "whisper", "model": "tiny", "device": "cpu"},
            "translation": {"adapter": "openai", "model": "configured", "device": "remote"},
            "tts": {"adapter": "voxcpm", "model": "VoxCPM2", "device": "cpu", "voice": {"mode": "source_clone"}},
            "separation": {"adapter": "demucs", "model": "htdemucs", "device": "cpu"},
        }
    )

    ref_ctx = StageContext(
        stage="tts",
        config=cfg,
        input_files={"vocals": vocals_path},
        work_dir=tmp_path / "ref_work",
        check_cancel=lambda: None,
    )
    with pytest.raises(ApiError) as ref_err:
        tts.prepare_reference_audio(ref_ctx, Transcript.model_validate(transcript_data), lambda *_: None)
    assert ref_err.value.content["error"]["code"] == "UNMATCHED_SOURCE_SUBTITLES"

    monkeypatch.setattr(tts, "available_models", lambda: ["VoxCPM2"])
    tts_ctx = StageContext(
        stage="tts",
        config=cfg,
        input_files={"transcript": tr_path, "translation": tl_path},
        work_dir=tmp_path / "tts_work",
        check_cancel=lambda: None,
    )
    with pytest.raises(ApiError) as tts_err:
        tts.run(tts_ctx, lambda *_: None, prepared_references={})
    assert tts_err.value.content["error"]["code"] == "UNMATCHED_SOURCE_SUBTITLES"

    exp_cfg = cfg.model_copy(update={"output_mode": "subtitles", "tts": None, "separation": None})
    exp_ctx = StageContext(
        stage="export",
        config=exp_cfg,
        input_files={"media_info": info_path, "transcript": tr_path, "translation": tl_path},
        work_dir=tmp_path / "exp_work",
        check_cancel=lambda: None,
    )
    with pytest.raises(ApiError) as exp_err:
        export.run(exp_ctx, lambda *_: None, output_dir=tmp_path / "exp_out")
    assert exp_err.value.content["error"]["code"] == "UNMATCHED_SOURCE_SUBTITLES"


def _make_dubbing_with_downloaded_subtitles_doc(doc_id: str) -> dict:
    return {
        "format": "youdub.workflow",
        "formatVersion": 1,
        "id": doc_id,
        "title": "Download Subtitles to Dubbing",
        "inputs": [
            {
                "id": "vocals",
                "label": "人声音频",
                "required": True,
                "kind": "artifact",
                "schemaId": "audio/wav/v1",
                "acceptedMimeTypes": ["audio/wav"],
            }
        ],
        "nodes": [
            {
                "id": "dl_subs",
                "type": "youdub.downloadSubtitles",
                "typeVersion": "1.0.0",
                "provider": {"id": "youdub.download"},
                "config": {"sourceLanguage": "en", "targetLanguage": "zh", "includeAutoSubtitles": False, "proxyPort": 0},
                "autoContinue": True,
            },
            {
                "id": "reference",
                "type": "youdub.reference",
                "typeVersion": "1.0.0",
                "provider": {"id": "youdub.media"},
                "config": {},
                "autoContinue": True,
            },
            {
                "id": "synthesize",
                "type": "youdub.synthesize",
                "typeVersion": "1.0.0",
                "provider": {"id": "voxcpm", "model": "VoxCPM2", "device": "cpu"},
                "config": {"targetLanguage": "zh", "voice": {"mode": "source_clone"}},
                "autoContinue": True,
            },
        ],
        "edges": [
            {"id": "e1", "source": {"nodeId": "dl_subs", "portId": "transcript"}, "target": {"nodeId": "reference", "portId": "transcript"}},
            {"id": "e2", "source": {"nodeId": "$inputs", "portId": "vocals"}, "target": {"nodeId": "reference", "portId": "audio"}},
            {"id": "e3", "source": {"nodeId": "dl_subs", "portId": "transcript"}, "target": {"nodeId": "synthesize", "portId": "transcript"}},
            {"id": "e4", "source": {"nodeId": "dl_subs", "portId": "translation"}, "target": {"nodeId": "synthesize", "portId": "translation"}},
            {"id": "e5", "source": {"nodeId": "reference", "portId": "references"}, "target": {"nodeId": "synthesize", "portId": "references"}},
        ],
        "outputs": [
            {
                "id": "source-subtitles",
                "label": "原文字幕",
                "kind": "artifact",
                "schemaId": "application/x-subrip/v1",
                "required": True,
                "source": {"nodeId": "dl_subs", "portId": "sourceSubtitles"},
            },
            {
                "id": "translated-subtitles",
                "label": "译文字幕",
                "kind": "artifact",
                "schemaId": "application/x-subrip/v1",
                "required": True,
                "source": {"nodeId": "dl_subs", "portId": "translatedSubtitles"},
            },
        ],
        "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
    }


def _wait_task(client: TestClient, task_id: str, terminal: set[str], timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    task: dict | None = None
    while time.time() < deadline:
        task = client.get(f"/api/tasks/{task_id}").json()
        if task["status"] in terminal:
            return task
        time.sleep(0.05)
    raise AssertionError(f"Task {task_id} did not reach {terminal}; last state={task}")


def test_download_subtitles_unmatched_outro_blocks_dubbing_until_resolved(tmp_path: Path, monkeypatch):
    app = create_app(config_dir=tmp_path / "cfg")
    runner = app.state.runner
    dub_ops: list[tuple[str, dict]] = []

    def fake_download_subtitles(raw_url: str, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        src_srt = work_dir / "source.srt"
        tgt_srt = work_dir / "translated.srt"
        src_srt.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nHello everyone.\n\n"
            "2\n00:00:02,200 --> 00:00:04,500\nSee you next time.\n",
            encoding="utf-8",
        )
        tgt_srt.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\n大家好。\n\n"
            "2\n00:00:02,200 --> 00:00:04,500\n下期再见。\n\n"
            "3\n00:00:07,000 --> 00:00:08,500\n感谢观看，记得点赞订阅！\n",
            encoding="utf-8",
        )
        return {
            "sourceSrtPath": str(src_srt),
            "sourceCues": [
                {"start_ms": 0, "end_ms": 2000, "text": "Hello everyone."},
                {"start_ms": 2200, "end_ms": 4500, "text": "See you next time."},
            ],
            "sourceLangCode": "en",
            "sourceIsAuto": False,
            "translatedSrtPath": str(tgt_srt),
            "targetCues": [
                {"start_ms": 0, "end_ms": 2000, "text": "大家好。"},
                {"start_ms": 2200, "end_ms": 4500, "text": "下期再见。"},
                {"start_ms": 7000, "end_ms": 8500, "text": "感谢观看，记得点赞订阅！"},
            ],
            "targetLangCode": "zh-Hans",
            "targetIsAuto": False,
            "metadata": {"title": "Outro Mismatch Video", "sourceUrl": raw_url, "duration": 9},
        }

    from backend.app.server.stage_worker import execute_spec

    async def fake_subprocess(task_id: str, node_id: str, spec: dict):
        if spec["operation"] == "subtitles.download/v1":
            return execute_spec(spec)
        tr = json.loads(Path(spec["inputFiles"]["transcript"]).read_text(encoding="utf-8"))
        dub_ops.append((spec["operation"], tr))
        if spec["operation"] == "speech.reference/v1":
            return {
                "artifacts": {},
                "outputs": {
                    "references": {
                        seg["id"]: {"path": str(Path(spec["workDir"]) / f"{seg['id']}.wav"), "text": seg["text"]}
                        for seg in tr["segments"]
                    }
                },
            }
        if spec["operation"] == "speech.synthesize/v1":
            work_dir = Path(spec["workDir"])
            work_dir.mkdir(parents=True, exist_ok=True)
            clip_path = work_dir / "000001.wav"
            clip_path.write_bytes(b"RIFF")
            return {
                "artifacts": {},
                "outputs": {
                    "speechAudio": {
                        "workDir": str(work_dir),
                        "clips": [
                            {
                                "segment_id": seg["id"],
                                "path": "000001.wav",
                                "duration_ms": 500,
                                "sample_rate_hz": 16000,
                                "channels": 1,
                            }
                            for seg in tr["segments"]
                        ],
                        "segments": [],
                    }
                },
            }
        raise AssertionError(f"Unexpected subprocess op: {spec['operation']}")

    monkeypatch.setattr("backend.app.server.video_download.download_subtitles", fake_download_subtitles)
    monkeypatch.setattr(runner, "_run_stage_subprocess", fake_subprocess)

    client = TestClient(app)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = _make_dubbing_with_downloaded_subtitles_doc("dl-subs-outro-guard")

        # Resolution path A: fill in missing English source text on unmatched outro row.
        resp = client.post(
            "/api/tasks",
            data={
                "request": json.dumps(
                    {
                        "id": "task-outro-fill",
                        "graphDocument": doc,
                        "nodeRuntimeInputs": {"dl_subs": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}},
                    }
                )
            },
            files={"input.vocals": ("vocals.wav", b"RIFF", "audio/wav")},
        )
        assert resp.status_code == 200
        paused = _wait_task(client, "task-outro-fill", {"paused", "succeeded", "failed"})
        assert paused["status"] == "paused"
        assert dub_ops == []

        detail = client.get("/api/tasks/task-outro-fill/nodes/dl_subs").json()
        assert detail["step"]["status"] == "awaiting_review"
        assert detail["step"]["message"] == "Unmatched source subtitles (1)"
        outputs = detail["step"]["outputs"]
        assert outputs["transcript"]["segments"][2] == {
            "id": "segment-000003",
            "start_ms": 7000,
            "end_ms": 8500,
            "text": "",
            "source_unmatched": True,
        }

        # Raw source.srt & translated.srt remain completely intact and downloadable.
        src_art = client.get(f"/api/tasks/task-outro-fill/artifacts/{outputs['sourceSubtitles']['id']}")
        tgt_art = client.get(f"/api/tasks/task-outro-fill/artifacts/{outputs['translatedSubtitles']['id']}")
        assert src_art.status_code == 200 and "See you next time." in src_art.text and "感谢观看" not in src_art.text
        assert tgt_art.status_code == 200 and "感谢观看，记得点赞订阅！" in tgt_art.text

        # Unconfirmed approve is rejected before dubbing.
        bad_approve = client.post(
            "/api/tasks/task-outro-fill/nodes/dl_subs/approve",
            json={
                "actionId": "approve-blocked",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
            },
        )
        assert bad_approve.status_code == 422
        assert bad_approve.json()["error"]["code"] == "UNMATCHED_SOURCE_SUBTITLES"
        assert dub_ops == []

        # Saving a draft correction (continue=False) while still unmatched is allowed, but continue=True is blocked.
        draft_tr = json.loads(json.dumps(outputs["transcript"]))
        draft_tr["segments"][0]["text"] = "Hello everyone!"
        bad_continue = client.post(
            "/api/tasks/task-outro-fill/nodes/dl_subs/corrections",
            json={
                "actionId": "continue-blocked",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
                "patch": {"transcript": draft_tr},
                "continue": True,
            },
        )
        assert bad_continue.status_code == 422
        assert bad_continue.json()["error"]["code"] == "UNMATCHED_SOURCE_SUBTITLES"

        save_draft = client.post(
            "/api/tasks/task-outro-fill/nodes/dl_subs/corrections",
            json={
                "actionId": "save-draft",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
                "patch": {"transcript": draft_tr},
                "continue": False,
            },
        )
        assert save_draft.status_code == 200
        assert dub_ops == []

        # Filling in English source text resolves source_unmatched and lets dubbing proceed cleanly.
        detail_v2 = client.get("/api/tasks/task-outro-fill/nodes/dl_subs").json()
        fixed_tr = json.loads(json.dumps(detail_v2["step"]["outputs"]["transcript"]))
        fixed_tr["segments"][2]["text"] = "Thanks for watching, please like and subscribe!"
        ok_fill = client.post(
            "/api/tasks/task-outro-fill/nodes/dl_subs/corrections",
            json={
                "actionId": "fix-and-continue",
                "expectedAttempt": detail_v2["attempt"],
                "expectedTaskRevision": detail_v2["taskRevision"],
                "expectedOutputRevision": detail_v2["outputRevision"],
                "patch": {"transcript": fixed_tr},
                "continue": True,
            },
        )
        assert ok_fill.status_code == 200
        done_a = _wait_task(client, "task-outro-fill", {"succeeded", "failed"})
        assert done_a["status"] == "succeeded"
        assert [op for op, _ in dub_ops] == ["speech.reference/v1", "speech.synthesize/v1"]
        assert dub_ops[0][1]["segments"][2]["text"] == "Thanks for watching, please like and subscribe!"
        assert "source_unmatched" not in dub_ops[0][1]["segments"][2]

        # Resolution path B: remove the unmatched outro row from both transcript and translation.
        dub_ops.clear()
        resp_b = client.post(
            "/api/tasks",
            data={
                "request": json.dumps(
                    {
                        "id": "task-outro-remove",
                        "graphDocument": doc,
                        "nodeRuntimeInputs": {"dl_subs": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}},
                    }
                )
            },
            files={"input.vocals": ("vocals.wav", b"RIFF", "audio/wav")},
        )
        assert resp_b.status_code == 200
        paused_b = _wait_task(client, "task-outro-remove", {"paused", "succeeded", "failed"})
        assert paused_b["status"] == "paused"
        detail_b = client.get("/api/tasks/task-outro-remove/nodes/dl_subs").json()
        tr_b = detail_b["step"]["outputs"]["transcript"]
        tl_b = detail_b["step"]["outputs"]["translation"]

        # Removing only from transcript without updating paired translation is rejected cleanly.
        mismatched = client.post(
            "/api/tasks/task-outro-remove/nodes/dl_subs/corrections",
            json={
                "actionId": "mismatch-remove",
                "expectedAttempt": detail_b["attempt"],
                "expectedTaskRevision": detail_b["taskRevision"],
                "expectedOutputRevision": detail_b["outputRevision"],
                "patch": {"transcript": {**tr_b, "segments": tr_b["segments"][:2]}},
                "continue": True,
            },
        )
        assert mismatched.status_code == 422
        assert mismatched.json()["error"]["code"] == "INVALID_CORRECTION"

        ok_remove = client.post(
            "/api/tasks/task-outro-remove/nodes/dl_subs/corrections",
            json={
                "actionId": "remove-and-continue",
                "expectedAttempt": detail_b["attempt"],
                "expectedTaskRevision": detail_b["taskRevision"],
                "expectedOutputRevision": detail_b["outputRevision"],
                "patch": {
                    "transcript": {**tr_b, "segments": tr_b["segments"][:2]},
                    "translation": {**tl_b, "segments": tl_b["segments"][:2]},
                },
                "continue": True,
            },
        )
        assert ok_remove.status_code == 200
        done_b = _wait_task(client, "task-outro-remove", {"succeeded", "failed"})
        assert done_b["status"] == "succeeded"
        assert [op for op, _ in dub_ops] == ["speech.reference/v1", "speech.synthesize/v1"]
        assert [seg["id"] for seg in dub_ops[0][1]["segments"]] == ["segment-000001", "segment-000002"]


@pytest.mark.parametrize(
    ("case_id", "source_cues", "target_cues", "expected_source_texts"),
    [
        (
            "standard-aligned",
            [
                {"start_ms": 0, "end_ms": 1500, "text": "Hello world."},
                {"start_ms": 1600, "end_ms": 3000, "text": "Second line."},
            ],
            [
                {"start_ms": 0, "end_ms": 1500, "text": "你好世界。"},
                {"start_ms": 1600, "end_ms": 3000, "text": "第二句。"},
            ],
            ["Hello world.", "Second line."],
        ),
        (
            "shifted-with-overlap",
            [
                {"start_ms": 0, "end_ms": 2200, "text": "Welcome back."},
                {"start_ms": 2600, "end_ms": 5000, "text": "Let us begin."},
            ],
            [
                {"start_ms": 800, "end_ms": 2400, "text": "欢迎回来。"},
                {"start_ms": 3400, "end_ms": 5800, "text": "让我们开始吧。"},
            ],
            ["Welcome back.", "Let us begin."],
        ),
    ],
)
def test_download_subtitles_aligned_and_shifted_overlap_auto_continue_to_dubbing(
    tmp_path: Path,
    monkeypatch,
    case_id: str,
    source_cues: list[dict],
    target_cues: list[dict],
    expected_source_texts: list[str],
):
    app = create_app(config_dir=tmp_path / "cfg")
    runner = app.state.runner
    dub_ops: list[tuple[str, dict]] = []

    def fake_download_subtitles(raw_url: str, work_dir: Path, **kwargs):
        work_dir.mkdir(parents=True, exist_ok=True)
        src_srt = work_dir / "source.srt"
        tgt_srt = work_dir / "translated.srt"
        src_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello\n", encoding="utf-8")
        tgt_srt.write_text("1\n00:00:00,000 --> 00:00:01,500\n你好\n", encoding="utf-8")
        return {
            "sourceSrtPath": str(src_srt),
            "sourceCues": source_cues,
            "sourceLangCode": "en",
            "sourceIsAuto": False,
            "translatedSrtPath": str(tgt_srt),
            "targetCues": target_cues,
            "targetLangCode": "zh-Hans",
            "targetIsAuto": False,
            "metadata": {"title": f"Video {case_id}", "sourceUrl": raw_url, "duration": 6},
        }

    from backend.app.server.stage_worker import execute_spec

    async def fake_subprocess(task_id: str, node_id: str, spec: dict):
        if spec["operation"] == "subtitles.download/v1":
            return execute_spec(spec)
        tr = json.loads(Path(spec["inputFiles"]["transcript"]).read_text(encoding="utf-8"))
        dub_ops.append((spec["operation"], tr))
        if spec["operation"] == "speech.reference/v1":
            return {
                "artifacts": {},
                "outputs": {
                    "references": {
                        seg["id"]: {"path": str(Path(spec["workDir"]) / f"{seg['id']}.wav"), "text": seg["text"]}
                        for seg in tr["segments"]
                    }
                },
            }
        if spec["operation"] == "speech.synthesize/v1":
            work_dir = Path(spec["workDir"])
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "000001.wav").write_bytes(b"RIFF")
            return {
                "artifacts": {},
                "outputs": {
                    "speechAudio": {
                        "workDir": str(work_dir),
                        "clips": [
                            {
                                "segment_id": seg["id"],
                                "path": "000001.wav",
                                "duration_ms": 500,
                                "sample_rate_hz": 16000,
                                "channels": 1,
                            }
                            for seg in tr["segments"]
                        ],
                        "segments": [],
                    }
                },
            }
        raise AssertionError(f"Unexpected subprocess op: {spec['operation']}")

    monkeypatch.setattr("backend.app.server.video_download.download_subtitles", fake_download_subtitles)
    monkeypatch.setattr(runner, "_run_stage_subprocess", fake_subprocess)

    client = TestClient(app)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = _make_dubbing_with_downloaded_subtitles_doc(f"dl-subs-{case_id}")
        resp = client.post(
            "/api/tasks",
            data={
                "request": json.dumps(
                    {
                        "id": f"task-{case_id}",
                        "graphDocument": doc,
                        "nodeRuntimeInputs": {"dl_subs": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}},
                    }
                )
            },
            files={"input.vocals": ("vocals.wav", b"RIFF", "audio/wav")},
        )
        assert resp.status_code == 200
        done = _wait_task(client, f"task-{case_id}", {"paused", "succeeded", "failed"})
        assert done["status"] == "succeeded"
        assert [op for op, _ in dub_ops] == ["speech.reference/v1", "speech.synthesize/v1"]
        assert [seg["text"] for seg in dub_ops[0][1]["segments"]] == expected_source_texts
        assert all("source_unmatched" not in seg for seg in dub_ops[0][1]["segments"])
