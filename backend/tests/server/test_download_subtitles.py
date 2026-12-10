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

    monkeypatch.setattr("backend.app.server.dag.download_subtitles", fake_download_subtitles)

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
