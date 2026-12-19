"""End-to-end FastAPI tests: setup, workflows, DAG review/correction, rerun, log tail, SSE, auth."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import wave
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.app.process_utils import STDERR_TAIL_BYTES
from backend.app.server.api import create_app
from backend.app.server.errors import AppError


def _make_client(tmp_path, *, auth_token: str = ""):
    app = create_app(config_dir=tmp_path / "cfg", auth_token=auth_token)
    return app, TestClient(app)


def test_setup_auth_and_seeded_workflows(tmp_path):
    app, client = _make_client(tmp_path, auth_token="secret-tok")
    with client:
        assert client.get("/api/health").json()["ok"] is True
        assert client.get("/api/settings").status_code == 401

        headers = {"Authorization": "Bearer secret-tok"}
        setup = client.get("/api/setup", headers=headers).json()
        assert setup["phase"] == "installation"

        workspace = tmp_path / "data"
        ready = client.post(
            "/api/setup",
            headers=headers,
            json={"action": "configure", "path": str(workspace)},
        ).json()
        assert ready["phase"] == "ready"

        node_types = client.get("/api/node-types", headers=headers).json()["items"]
        transcribe = next(n for n in node_types if n["type"] == "youdub.transcribe")
        assert transcribe["provider"]["models"][0]["id"] == "large-v3-turbo"

        docs = client.get("/api/workflow-documents", headers=headers).json()["items"]
        assert {d["id"] for d in docs} == {
            "youdub.subtitles", "youdub.dubbing", "youdub.subtitles-dubbing",
            "youdub.audio-subtitles", "youdub.audio-dubbing",
        }
        for doc in docs:
            validation = client.post(
                "/api/workflow-documents/validate", headers=headers, json={"document": doc["document"]},
            ).json()
            assert validation == {"valid": True, "diagnostics": []}, doc["id"]
        sub_doc = next(d["document"] for d in docs if d["id"] == "youdub.subtitles")
        assert next(n for n in sub_doc["nodes"] if n["id"] == "recognize")["provider"]["model"] == "large-v3-turbo"


def test_builtin_templates_default_to_auto_continue(tmp_path):
    """Built-in templates run straight through; manual review is an explicit opt-in."""
    _, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        docs = client.get("/api/workflow-documents").json()["items"]
        assert docs
        for item in docs:
            assert all(node["autoContinue"] is True for node in item["document"]["nodes"]), item["id"]
        for template_id in ("youdub.subtitles", "youdub.subtitles-dubbing", "youdub.audio-subtitles"):
            doc = next(d["document"] for d in docs if d["id"] == template_id)
            reviewable = [n for n in doc["nodes"] if n["id"] in {"recognize", "translate"}]
            assert len(reviewable) == 2, template_id
            assert all(n["autoContinue"] is True for n in reviewable), template_id


def _use_audio_download(doc):
    doc["inputs"] = []
    doc["nodes"].insert(0, {
        "id": "download", "type": "youdub.downloadAudio", "typeVersion": "1.0.0",
        "provider": {"id": "youdub.download"}, "config": {}, "autoContinue": True,
    })
    for edge in doc["edges"]:
        if edge["source"] == {"nodeId": "$inputs", "portId": "audio"}:
            edge["source"]["nodeId"] = "download"


def test_audio_download_port_contracts(tmp_path):
    _, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        catalog = {n["type"]: n for n in client.get("/api/node-types").json()["items"]}
        for node_type, expected_outputs in (
            ("youdub.download", [("video", "video/mp4/v1"), ("cover", "image/jpeg/v1")]),
            ("youdub.downloadAudio", [("audio", "audio/file/v1")]),
        ):
            node = catalog[node_type]
            assert node["providerId"] == node["provider"]["id"] == "youdub.download"
            assert [(p["name"], p["schemaId"]) for p in node["outputs"]] == expected_outputs

        doc = client.get("/api/workflow-documents/youdub.audio-subtitles").json()["document"]
        _use_audio_download(doc)
        validate = "/api/workflow-documents/validate"
        assert client.post(validate, json={"document": doc}).json() == {"valid": True, "diagnostics": []}
        doc["edges"].append({
            "id": "invalid", "source": {"nodeId": "download", "portId": "audio"},
            "target": {"nodeId": "export", "portId": "video"},
        })
        result = client.post(validate, json={"document": doc}).json()
        assert result["valid"] is False
        assert [(d["edgeId"], d["code"]) for d in result["diagnostics"]] == [("invalid", "INCOMPATIBLE_PORTS")]


def test_workflow_validation_rejects_cycle(tmp_path):
    _, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        cyclic_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "cyclic",
            "title": "Cyclic",
            "nodes": [
                {"id": "s1", "type": "youdub.separate", "typeVersion": "1.0.0", "provider": {"id": "demucs", "model": "htdemucs"}, "config": {}, "autoContinue": True},
                {"id": "s2", "type": "youdub.separate", "typeVersion": "1.0.0", "provider": {"id": "demucs", "model": "htdemucs"}, "config": {}, "autoContinue": True},
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "s1", "portId": "vocals"}, "target": {"nodeId": "s2", "portId": "sourceAudio"}},
                {"id": "e2", "source": {"nodeId": "s2", "portId": "vocals"}, "target": {"nodeId": "s1", "portId": "sourceAudio"}},
            ],
            "inputs": [],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp = client.post("/api/workflow-documents/validate", json={"document": cyclic_doc}).json()
        assert resp["valid"] is False
        assert any(d["code"] == "CYCLE_DETECTED" for d in resp["diagnostics"])


def test_dag_pause_correction_approve_rerun_and_log_tail(monkeypatch, tmp_path):
    app, client = _make_client(tmp_path)
    with client:
        data_dir = tmp_path / "data"
        client.post("/api/setup", json={"action": "configure", "path": str(data_dir)})
        client.put(
            "/api/llm/providers/openai",
            json={
                "name": "DeepSeek",
                "protocol": "openai",
                "preset": "deepseek",
                "base_url": "https://api.deepseek.com/v1",
                "default_model": "deepseek-chat",
                "models": ["deepseek-chat"],
                "enabled": True,
                "api_key": "sk-test-key",
            },
        )

        # Mock heavy local subprocess and LLM translation for fast hermetic DAG verification
        async def fake_subprocess(task_id: str, node_id: str, spec: dict):
            wdir = Path(spec["workDir"])
            wdir.mkdir(parents=True, exist_ok=True)
            op = spec["operation"]
            if op == "media.prepare/v1":
                audio = wdir / "sourceAudio.wav"
                audio.write_bytes(b"RIFF0000")
                return {
                    "ok": True,
                    "artifacts": {"sourceAudio": str(audio)},
                    "outputs": {"mediaInfo": {"duration_ms": 2000, "width": 320, "height": 180, "frame_rate": 25}},
                }
            if op == "speech.transcribe/v1":
                return {
                    "ok": True,
                    "artifacts": {},
                    "outputs": {
                        "transcript": {
                            "detected_language": "en",
                            "segments": [{"id": "segment-000001", "start_ms": 0, "end_ms": 1500, "text": "Original text."}],
                        }
                    },
                }
            if op == "media.export/v1":
                out_dir = wdir / "export_out"
                out_dir.mkdir(parents=True, exist_ok=True)
                v = out_dir / "video.mp4"
                s1 = out_dir / "source.srt"
                s2 = out_dir / "translated.srt"
                v.write_bytes(b"mp4-bytes")
                s1.write_text("1\n00:00:00,000 --> 00:00:01,500\nFixed source\n", encoding="utf-8")
                s2.write_text("1\n00:00:00,000 --> 00:00:01,500\n你好世界\n", encoding="utf-8")
                return {"ok": True, "artifacts": {"video": str(v), "sourceSubtitles": str(s1), "translatedSubtitles": str(s2)}, "outputs": {}}
            raise AssertionError(f"Unexpected op: {op}")

        async def fake_translate(transcript, **_kwargs):
            return {
                "source_language": transcript["detected_language"],
                "target_language": "zh",
                "segments": [{"segment_id": s["id"], "text": "你好世界。"} for s in transcript["segments"]],
            }

        monkeypatch.setattr(app.state.runner, "_run_stage_subprocess", fake_subprocess)
        monkeypatch.setattr("backend.app.server.dag.translate_transcript", fake_translate)

        doc = client.get("/api/workflow-documents/youdub.subtitles").json()["document"]
        for node in doc["nodes"]:
            if node["id"] in {"recognize", "translate"}:
                node["autoContinue"] = False  # opt in to manual review (UI: 人工校对)
        req_payload = {
            "id": "task-1",
            "workflowId": "youdub.graph",
            "workflowVersion": "1.0.0",
            "graphDocument": doc,
            "config": {},
        }
        created = client.post(
            "/api/tasks",
            data={"request": json.dumps(req_payload)},
            files={"input.video": ("sample.mp4", b"fake-mp4-data", "video/mp4")},
        )
        assert created.status_code == 200

        # Wait until DAG pauses at 'recognize' (manual review opted in via autoContinue: false)
        task = {}
        for _ in range(400):
            task = client.get("/api/tasks/task-1").json()
            if task["status"] == "paused":
                break
            time.sleep(0.005)
        assert task["status"] == "paused"
        assert next(s for s in task["steps"] if s["id"] == "recognize")["status"] == "awaiting_review"

        # Save manual transcript correction & continue
        detail = client.get("/api/tasks/task-1/nodes/recognize").json()
        corrected_transcript = detail["resultRevisions"][-1]["outputs"]["transcript"]
        corrected_transcript["segments"][0]["text"] = "Fixed source."
        res_corr = client.post(
            "/api/tasks/task-1/nodes/recognize/corrections",
            json={
                "actionId": "act-1",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
                "patch": {"transcript": corrected_transcript},
                "continue": True,
            },
        )
        assert res_corr.status_code == 200

        # Next node 'translate' also has autoContinue=false -> wait for pause
        for _ in range(400):
            task = client.get("/api/tasks/task-1").json()
            if task["status"] == "paused" and next(s for s in task["steps"] if s["id"] == "translate")["status"] == "awaiting_review":
                break
            time.sleep(0.005)
        assert task["status"] == "paused"

        t_detail = client.get("/api/tasks/task-1/nodes/translate").json()
        res_app = client.post(
            "/api/tasks/task-1/nodes/translate/approve",
            json={
                "actionId": "act-2",
                "expectedAttempt": t_detail["attempt"],
                "expectedTaskRevision": t_detail["taskRevision"],
                "expectedOutputRevision": t_detail["outputRevision"],
            },
        )
        assert res_app.status_code == 200

        for _ in range(400):
            task = client.get("/api/tasks/task-1").json()
            if task["status"] == "succeeded":
                break
            time.sleep(0.005)
        assert task["status"] == "succeeded"
        assert len(task["outputs"]) == 3
        assert client.get("/api/tasks/task-1/files/translated-subtitles").text.strip().endswith("你好世界")

        # Verify tail vs full log endpoints
        tail = client.get("/api/tasks/task-1/log?lines=2")
        assert len(tail.text.splitlines()) <= 2
        assert tail.headers["X-Log-Truncated"] == "true"
        full = client.get("/api/tasks/task-1/log?full=true")
        assert full.headers["X-Log-Truncated"] == "false"
        assert "Workflow finished successfully." in full.text

        # Verify rerun-preview & derived task reuses unchanged prepare + recognize + translate
        preview = client.post(
            "/api/tasks/task-1/rerun-preview",
            json={"graphDocument": doc, "expectedAttempt": task["attempt"], "expectedTaskRevision": task["revision"]},
        ).json()
        assert set(preview["reusedSteps"]) == {"prepare", "recognize", "translate", "export"}
        assert preview["dirtySteps"] == []


@pytest.mark.parametrize("template_id", ["youdub.audio-subtitles", "youdub.audio-dubbing"])
def test_audio_workflow_task(monkeypatch, tmp_path, template_id):
    from backend.app.server import stage_worker

    app, client = _make_client(tmp_path)
    runner = app.state.runner
    cover = Mock()
    monkeypatch.setattr(runner, "_maybe_extract_cover", cover)

    duration_ms = 1000
    buffer = BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(16000 * 2))
    wav_bytes = buffer.getvalue()
    source_url = "https://example.com/interview"
    is_download = template_id == "youdub.audio-subtitles"

    def download_audio(url, work_dir, **_kwargs):
        assert url == source_url
        path = work_dir / "interview.webm"
        path.write_bytes(b"downloaded audio")
        return path, {"title": "Interview"}

    monkeypatch.setattr(stage_worker, "download_audio", download_audio)
    segment = {"id": "one", "start_ms": 0, "end_ms": duration_ms, "text": "Hello"}

    async def translate(transcript, **_kwargs):
        assert transcript["segments"] == [segment]
        return {"source_language": "en", "target_language": "zh", "segments": [{"segment_id": "one", "text": "你好"}]}

    monkeypatch.setattr("backend.app.server.dag.translate_transcript", translate)

    async def run_stage(task_id, node_id, spec):
        inputs = spec["inputFiles"]
        op = spec["operation"]
        if op in {"audio.download/v1", "media.export/v1"}:
            return stage_worker.execute_spec(spec)
        if op == "media.prepare/v1":
            source = Path(inputs["video"])
            assert source.read_bytes() == (b"downloaded audio" if is_download else wav_bytes)
            prepared = Path(spec["workDir"]) / "source.wav"
            prepared.write_bytes(wav_bytes)
            return {"artifacts": {"sourceAudio": str(prepared)}, "outputs": {"mediaInfo": {"duration_ms": duration_ms}}}
        if op == "audio.separate/v1":
            return {"artifacts": {"vocals": inputs["sourceAudio"], "background": inputs["sourceAudio"]}}
        if op == "speech.transcribe/v1":
            return {"outputs": {"transcript": {"detected_language": "en", "segments": [segment]}}}
        if op == "speech.reference/v1":
            return {"outputs": {"references": {}}}
        if op == "speech.synthesize/v1":
            return {"outputs": {"speechAudio": {"segments": []}}}
        if op == "audio.mix/v1":
            timeline = {"segments": [{
                "segment_id": "one", "source_start_ms": 0, "source_end_ms": duration_ms,
                "dubbed_start_ms": 0, "dubbed_end_ms": duration_ms,
            }]}
            return {"artifacts": {"finalAudio": inputs["background"]}, "outputs": {"dubbedTimeline": timeline}}
        raise AssertionError(f"Unexpected stage {op}")

    monkeypatch.setattr(runner, "_run_stage_subprocess", run_stage)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = client.get(f"/api/workflow-documents/{template_id}").json()["document"]
        payload = {"graphDocument": doc}
        if is_download:
            _use_audio_download(doc)
            for node in doc["nodes"]:
                node["autoContinue"] = True
            payload.update(sourceName=source_url, nodeRuntimeInputs={"download": {"url": source_url}})
            created = client.post("/api/tasks", json=payload)
        else:
            created = client.post("/api/tasks", data={"request": json.dumps(payload)},
                                  files={"input.audio": ("interview.wav", wav_bytes, "audio/wav")})
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        task_url = f"/api/tasks/{task_id}"
        deadline = time.monotonic() + 5
        while True:
            task = client.get(task_url).json()
            if task["status"] not in {"queued", "running"} or time.monotonic() >= deadline:
                break
            time.sleep(0.005)
        assert task["status"] == "succeeded", task
        cover.assert_not_called()
        export_dir = runner.task_dir(task_id) / "nodes" / "export" / "export_out"
        output_ids = {out["id"] for out in task["outputs"]}
        if is_download:
            assert task["sourceName"] == "Interview"
            path, artifact = runner.resolve_artifact_path(task_id, "download:audio")
            assert path.suffix == ".webm"
            assert artifact["schemaId"] == "audio/file/v1"
            assert output_ids == {"source-subtitles", "translated-subtitles"}
            assert {p.name for p in export_dir.iterdir()} == {"source.srt", "translated.srt"}
            assert "Hello" in client.get(f"{task_url}/files/source-subtitles").text
            assert "你好" in client.get(f"{task_url}/files/translated-subtitles").text
        else:
            assert output_ids == {"audio"}
            assert {p.name for p in export_dir.iterdir()} == {"audio.wav"}
            assert client.get(f"{task_url}/files/audio").content == wav_bytes


def test_stage_worker_export_port_mapping_keep_bg_false_and_japanese_alignment(monkeypatch, tmp_path):
    from backend.app.server.stage_worker import _base_task_config, execute_spec
    from backend.app.v1.steps import Completed

    # 1. hasDubbing=True + keepBackground=False must validate cleanly without raising ValueError
    mix_cfg = _base_task_config(
        {
            "operation": "audio.mix/v1",
            "config": {"keepBackground": False, "targetLanguage": "ja"},
            "provider": {"id": "youdub.media"},
            "hasDubbing": True,
            "hasSubtitles": True,
        }
    )
    assert mix_cfg.keep_background is False
    assert mix_cfg.separation is not None
    assert mix_cfg.subtitle_alignment is None

    # 2. subtitles.align/v1 with targetLanguage="ja" aligns cues onto dubbed timeline without Qwen3
    work_align = tmp_path / "align"
    work_align.mkdir()
    tr_path = work_align / "transcript.json"
    tl_path = work_align / "translation.json"
    dt_path = work_align / "dubbedTimeline.json"
    tr_path.write_text(
        json.dumps(
            {
                "detected_language": "en",
                "segments": [{"id": "segment-000001", "start_ms": 0, "end_ms": 2000, "text": "Hello world."}],
            }
        ),
        encoding="utf-8",
    )
    tl_path.write_text(
        json.dumps(
            {
                "source_language": "en",
                "target_language": "ja",
                "segments": [{"segment_id": "segment-000001", "text": "こんにちは、世界。"}],
            }
        ),
        encoding="utf-8",
    )
    dt_path.write_text(
        json.dumps(
            {
                "segments": [
                    {
                        "segment_id": "segment-000001",
                        "source_start_ms": 0,
                        "source_end_ms": 2000,
                        "dubbed_start_ms": 100,
                        "dubbed_end_ms": 1900,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    aligned_out = execute_spec(
        {
            "operation": "subtitles.align/v1",
            "workDir": str(work_align),
            "config": {"targetLanguage": "ja"},
            "provider": {"id": "qwen_forced_aligner", "model": "Qwen3-ForcedAligner-0.6B-hf", "device": "cpu"},
            "inputFiles": {
                "transcript": str(tr_path),
                "translation": str(tl_path),
                "dubbedTimeline": str(dt_path),
            },
            "hasDubbing": True,
            "hasSubtitles": True,
        }
    )
    cues = aligned_out["outputs"]["alignedSubtitles"]["cues"]
    assert len(cues) >= 1
    assert cues[0]["start_ms"] == 100
    assert cues[-1]["end_ms"] == 1900

    # 3. media.export/v1 maps snake_case output_files to workflow camelCase port IDs
    work_exp = tmp_path / "export"
    work_exp.mkdir()
    vid = work_exp / "in.mp4"
    aud = work_exp / "mixed.wav"
    mi = work_exp / "media.json"
    vid.write_bytes(b"mp4")
    aud.write_bytes(b"wav")
    mi.write_text(json.dumps({"duration_ms": 2000, "width": 320, "height": 180}), encoding="utf-8")

    def fake_export_run(_ctx, _progress, *, output_dir: Path, prepared_cues=None, burn_subtitles=None):
        output_dir.mkdir(parents=True, exist_ok=True)
        f_vid = output_dir / "video.mp4"
        f_aud = output_dir / "audio.wav"
        f_src = output_dir / "source.srt"
        f_tgt = output_dir / "translated.srt"
        for p in (f_vid, f_aud, f_src, f_tgt):
            p.write_text("ok", encoding="utf-8")
        return Completed(
            output_files={
                "video": f_vid,
                "audio": f_aud,
                "source_subtitles": f_src,
                "translated_subtitles": f_tgt,
            }
        )

    monkeypatch.setattr("backend.app.v1.export.run", fake_export_run)
    exp_out = execute_spec(
        {
            "operation": "media.export/v1",
            "workDir": str(work_exp),
            "config": {"targetLanguage": "ja", "renderSubtitles": True},
            "provider": {"id": "youdub.media"},
            "inputFiles": {
                "video": str(vid),
                "mediaInfo": str(mi),
                "transcript": str(tr_path),
                "translation": str(tl_path),
                "finalAudio": str(aud),
                "dubbedTimeline": str(dt_path),
            },
            "hasDubbing": True,
            "hasSubtitles": True,
        }
    )
    assert set(exp_out["artifacts"].keys()) == {"video", "audio", "sourceSubtitles", "translatedSubtitles"}

    # 4. Validate Japanese both_doc and check_document skipping Qwen3 requirement for targetLanguage="ja"
    app, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        both_doc = client.get("/api/workflow-documents/youdub.subtitles-dubbing").json()["document"]
        for n in both_doc["nodes"]:
            if "targetLanguage" in n.get("config", {}):
                n["config"]["targetLanguage"] = "ja"
        valid_res = client.post("/api/workflow-documents/validate", json={"document": both_doc}).json()
        assert valid_res["valid"] is True
        check_res = client.post("/api/resources/check", json={"document": both_doc}).json()
        assert all(m["id"] != "qwen" for m in check_res["models"])


def test_system_active_work_counts_all_active_tasks_and_prep(tmp_path):
    app, client = _make_client(tmp_path, auth_token="tok")
    with client:
        assert client.get("/api/system/active-work").status_code == 401
        headers = {"Authorization": "Bearer tok"}
        assert client.get("/api/system/active-work", headers=headers).json() == {
            "activeTasks": 0,
            "preparingResources": False,
        }

        client.post("/api/setup", headers=headers, json={"action": "configure", "path": str(tmp_path / "data")})
        for idx in range(25):
            app.state.db.create_task(
                {
                    "id": f"task-{idx}",
                    "status": "succeeded" if idx < 21 else ("queued", "running", "waiting", "cancelling")[idx - 21],
                    "sourceName": "clip.mp4",
                    "workflowId": "wf",
                    "workflowVersion": "1.0",
                    "graphSnapshot": {"nodes": [], "edges": []},
                }
            )
        assert client.get("/api/system/active-work", headers=headers).json() == {
            "activeTasks": 4,
            "preparingResources": False,
        }

        app.state.resources._state.status = "preparing"
        assert client.get("/api/system/active-work", headers=headers).json()["preparingResources"] is True


def test_parallel_dag_branches_execute_concurrently_and_cancel_sibling_on_failure(monkeypatch, tmp_path):

    app, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = client.get("/api/workflow-documents/youdub.dubbing").json()["document"]
        for n in doc["nodes"]:
            n["autoContinue"] = True
        # Remove downstream nodes past translate/reference so translate & reference are independent parallel leaves
        doc["nodes"] = [n for n in doc["nodes"] if n["id"] in {"prepare", "separate", "recognize", "translate", "reference"}]
        doc["edges"] = [e for e in doc["edges"] if e["target"]["nodeId"] in {"prepare", "separate", "recognize", "translate", "reference"}]
        doc["outputs"] = []

        active = 0
        max_active = 0
        both_started = asyncio.Event()
        sibling_cancelled = False
        fail_branch = False

        async def fake_subprocess(task_id: str, node_id: str, spec: dict):
            nonlocal active, max_active, sibling_cancelled
            wdir = Path(spec["workDir"])
            wdir.mkdir(parents=True, exist_ok=True)
            op = spec["operation"]
            if op == "media.prepare/v1":
                audio = wdir / "sourceAudio.wav"
                audio.write_bytes(b"RIFF0000")
                return {"ok": True, "artifacts": {"sourceAudio": str(audio)}, "outputs": {"mediaInfo": {"duration_ms": 1000}}}
            if op == "audio.separate/v1":
                v, bg = wdir / "v.wav", wdir / "bg.wav"
                v.write_bytes(b"v")
                bg.write_bytes(b"bg")
                return {"ok": True, "artifacts": {"vocals": str(v), "background": str(bg)}, "outputs": {}}
            if op == "speech.transcribe/v1":
                return {
                    "ok": True,
                    "artifacts": {},
                    "outputs": {"transcript": {"detected_language": "en", "segments": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "Hi"}]}},
                }
            if op == "speech.reference/v1":
                active += 1
                max_active = max(max_active, active)
                if active >= 2:
                    both_started.set()
                try:
                    await asyncio.wait_for(both_started.wait(), timeout=2.0)
                    if fail_branch:
                        await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    sibling_cancelled = True
                    raise
                finally:
                    active -= 1
                return {"ok": True, "artifacts": {}, "outputs": {"references": {}}}
            raise AssertionError(f"Unexpected op: {op}")

        async def fake_translate(transcript, **_kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                both_started.set()
            try:
                await asyncio.wait_for(both_started.wait(), timeout=2.0)
                if fail_branch:
                    raise AppError(502, "TRANSLATION_FAILED", "boom")
            finally:
                active -= 1
            return {"source_language": "en", "target_language": "zh", "segments": [{"segment_id": "s1", "text": "嗨"}]}

        monkeypatch.setattr(app.state.runner, "_run_stage_subprocess", fake_subprocess)
        monkeypatch.setattr("backend.app.server.dag.translate_transcript", fake_translate)

        # 1. Both independent branches ('translate' and 'reference') must overlap concurrently and succeed.
        res = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "par-ok", "graphDocument": doc})},
            files={"input.video": ("a.mp4", b"mp4", "video/mp4")},
        )
        assert res.status_code == 200
        for _ in range(400):
            task = client.get("/api/tasks/par-ok").json()
            if task["status"] not in {"queued", "running"}:
                break
            time.sleep(0.005)
        assert task["status"] == "succeeded", task
        assert max_active == 2

        # 2. Failure in one concurrent branch must cancel the sibling cleanly and mark the failing node.
        fail_branch = True
        both_started = asyncio.Event()
        res2 = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "par-fail", "graphDocument": doc})},
            files={"input.video": ("a.mp4", b"mp4", "video/mp4")},
        )
        assert res2.status_code == 200
        for _ in range(400):
            task2 = client.get("/api/tasks/par-fail").json()
            if task2["status"] not in {"queued", "running"}:
                break
            time.sleep(0.005)
        assert task2["status"] == "failed", task2
        assert task2["error"]["code"] == "TRANSLATION_FAILED"
        assert sibling_cancelled is True
        steps_by_id = {s["id"]: s["status"] for s in task2["steps"]}
        assert steps_by_id["translate"] == "failed"


def _assert_process_gone(pid):
    if os.name == "nt":
        listing = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        assert f'"{pid}"'.encode() not in listing
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def _install_process_tree(monkeypatch, app, marker):
    # Only replace the command. The actual scheduler owns both process pipes
    # and the process group. The grandchild reports readiness after exec.
    real_create = asyncio.create_subprocess_exec
    grandchild = (
        "import os, pathlib, signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getppid()} {os.getpid()}'); "
        "time.sleep(30)"
    )
    child = (
        "import subprocess, sys; "
        "subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
        "creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))"
    )

    async def launch(*args, **kwargs):
        return await real_create(sys.executable, "-c", child, grandchild, str(marker), **kwargs)

    monkeypatch.setattr(app.state.resources, "compute_python", lambda: sys.executable)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)


def test_parallel_review_approval_stale_cancel_and_real_subprocess_reap(monkeypatch, tmp_path):

    app, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = client.get("/api/workflow-documents/youdub.dubbing").json()["document"]
        # Keep prepare -> separate -> recognize -> (translate [review], reference [parallel]) -> synthesize
        keep_ids = {"prepare", "separate", "recognize", "translate", "reference", "synthesize"}
        doc["nodes"] = [n for n in doc["nodes"] if n["id"] in keep_ids]
        doc["edges"] = [e for e in doc["edges"] if e["target"]["nodeId"] in keep_ids]
        doc["outputs"] = []
        for n in doc["nodes"]:
            n["autoContinue"] = (n["id"] != "translate")

        ref_started = asyncio.Event()
        release_ref = asyncio.Event()
        synth_called = False
        mode = "approve_while_sibling_runs"

        async def fake_subprocess(task_id: str, node_id: str, spec: dict):
            nonlocal synth_called
            wdir = Path(spec["workDir"])
            wdir.mkdir(parents=True, exist_ok=True)
            op = spec["operation"]
            if op == "media.prepare/v1":
                audio = wdir / "sourceAudio.wav"
                audio.write_bytes(b"RIFF0000")
                return {"ok": True, "artifacts": {"sourceAudio": str(audio)}, "outputs": {"mediaInfo": {"duration_ms": 1000}}}
            if op == "audio.separate/v1":
                v, bg = wdir / "v.wav", wdir / "bg.wav"
                v.write_bytes(b"v")
                bg.write_bytes(b"bg")
                return {"ok": True, "artifacts": {"vocals": str(v), "background": str(bg)}, "outputs": {}}
            if op == "speech.transcribe/v1":
                return {"ok": True, "artifacts": {}, "outputs": {"transcript": {"detected_language": "en", "segments": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "Hi"}]}}}
            if op == "speech.reference/v1":
                ref_started.set()
                await asyncio.wait_for(release_ref.wait(), timeout=3.0)
                return {"ok": True, "artifacts": {}, "outputs": {"references": {}}}
            if op == "speech.synthesize/v1":
                synth_called = True
                return {"ok": True, "artifacts": {}, "outputs": {"speechAudio": {"segments": []}}}
            raise AssertionError(f"Unexpected op: {op}")

        async def fake_translate(transcript, **_kwargs):
            if mode == "real_subproc_fail":
                async with asyncio.timeout(5):
                    while not marker.exists() or not marker.stat().st_size:
                        await asyncio.sleep(0.01)
                raise AppError(502, "TRANSLATION_FAILED", "boom")
            return {"source_language": "en", "target_language": "zh", "segments": [{"segment_id": "s1", "text": "嗨"}]}

        orig_run_subproc = app.state.runner._run_stage_subprocess
        monkeypatch.setattr(app.state.runner, "_run_stage_subprocess", fake_subprocess)
        monkeypatch.setattr("backend.app.server.dag.translate_transcript", fake_translate)

        # 1. Approve 'translate' while sibling 'reference' is still running (and after a progress tick);
        # task must NOT wedge in 'paused' and must run downstream 'synthesize' to completion.
        res = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "par-review", "graphDocument": doc})},
            files={"input.video": ("a.mp4", b"mp4", "video/mp4")},
        )
        assert res.status_code == 200
        for _ in range(400):
            t = client.get("/api/tasks/par-review").json()
            if any(s["id"] == "translate" and s["status"] == "awaiting_review" for s in t["steps"]) and ref_started.is_set():
                break
            time.sleep(0.005)
        detail = client.get("/api/tasks/par-review/nodes/translate").json()
        # Simulate sibling progress tick before human approval & stale-revision cancel rejection
        app.state.runner._update_step_progress("par-review", "reference", 0.5, "Halfway")
        stale_cancel = client.post(
            "/api/tasks/par-review/cancel",
            json={"expectedAttempt": detail["attempt"], "expectedTaskRevision": detail["taskRevision"] + 999},
        )
        assert stale_cancel.status_code == 409
        approve = client.post(
            "/api/tasks/par-review/nodes/translate/approve",
            json={
                "actionId": "approve-1",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
            },
        )
        assert approve.status_code == 200, approve.text
        release_ref.set()
        for _ in range(400):
            t = client.get("/api/tasks/par-review").json()
            if t["status"] in {"succeeded", "paused", "failed", "cancelled"}:
                break
            time.sleep(0.005)
        assert t["status"] == "succeeded", t
        assert synth_called is True

        # 2. Cancelling a task with an awaiting_review step cancels that step and blocks late approval.
        ref_started = asyncio.Event()
        release_ref = asyncio.Event()
        res_c = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "par-cancel", "graphDocument": doc})},
            files={"input.video": ("a.mp4", b"mp4", "video/mp4")},
        )
        assert res_c.status_code == 200
        for _ in range(400):
            t = client.get("/api/tasks/par-cancel").json()
            if any(s["id"] == "translate" and s["status"] == "awaiting_review" for s in t["steps"]) and ref_started.is_set():
                break
            time.sleep(0.005)
        d_cancel = client.get("/api/tasks/par-cancel/nodes/translate").json()
        assert client.post("/api/tasks/par-cancel/cancel", json={"expectedAttempt": d_cancel["attempt"]}).status_code == 200
        for _ in range(400):
            t = client.get("/api/tasks/par-cancel").json()
            if t["status"] == "cancelled":
                break
            time.sleep(0.005)
        assert t["status"] == "cancelled"
        assert next(s for s in t["steps"] if s["id"] == "translate")["status"] == "cancelled"
        late_approve = client.post(
            "/api/tasks/par-cancel/nodes/translate/approve",
            json={
                "actionId": "late-1",
                "expectedAttempt": d_cancel["attempt"],
                "expectedTaskRevision": d_cancel["taskRevision"],
                "expectedOutputRevision": d_cancel["outputRevision"],
            },
        )
        assert late_approve.status_code == 409

        # 3. Real sleeping child subprocess is terminated promptly (no stdout-EOF hang) when sibling fails.
        marker = tmp_path / "child-pids"
        _install_process_tree(monkeypatch, app, marker)

        async def hybrid_subproc(task_id: str, node_id: str, spec: dict):
            if spec["operation"] == "speech.reference/v1":
                return await orig_run_subproc(task_id, node_id, spec)
            return await fake_subprocess(task_id, node_id, spec)

        mode = "real_subproc_fail"
        ref_started = asyncio.Event()
        monkeypatch.setattr(app.state.runner, "_run_stage_subprocess", hybrid_subproc)
        started_at = time.monotonic()
        res_f = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "par-subproc-fail", "graphDocument": doc})},
            files={"input.video": ("a.mp4", b"mp4", "video/mp4")},
        )
        assert res_f.status_code == 200
        while time.monotonic() - started_at < 5:
            t = client.get("/api/tasks/par-subproc-fail").json()
            if t["status"] == "failed":
                break
            time.sleep(0.005)
        assert t["status"] == "failed" and t["error"]["code"] == "TRANSLATION_FAILED"
        assert time.monotonic() - started_at < 5
        child, grandchild = map(int, marker.read_text().split())
        _assert_process_gone(child)
        _assert_process_gone(grandchild)


def test_upload_cover_extraction_cancel_retry_and_delete_races(monkeypatch, tmp_path):
    import threading

    import httpx


    app = create_app(config_dir=tmp_path / "cfg")
    runner = app.state.runner
    executed_tasks: list[str] = []
    published_events: list[tuple[str, dict]] = []

    orig_publish = app.state.events.publish

    def record_publish(event_type: str, payload: dict | None = None) -> None:
        published_events.append((event_type, dict(payload or {})))
        orig_publish(event_type, payload)

    monkeypatch.setattr(app.state.events, "publish", record_publish)

    async def fake_subprocess(task_id: str, node_id: str, spec: dict):
        executed_tasks.append(task_id)
        out = Path(spec["workDir"]) / "out.bin"
        out.write_bytes(b"ok")
        op = spec["operation"]
        if op == "media.prepare/v1":
            return {"artifacts": {"sourceAudio": str(out)}, "outputs": {"mediaInfo": {"duration_ms": 1000}}}
        if op == "speech.transcribe/v1":
            return {"outputs": {"transcript": {"detected_language": "en", "segments": [{"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "Hi"}]}}}
        if op == "media.export/v1":
            return {"artifacts": {"video": str(out), "sourceSubtitles": str(out), "translatedSubtitles": str(out)}}
        raise AssertionError(f"Unexpected stage {op}")

    async def fake_translate(transcript, **_kwargs):
        return {"source_language": "en", "target_language": "zh", "segments": [{"segment_id": "s1", "text": "你好"}]}

    monkeypatch.setattr(runner, "_run_stage_subprocess", fake_subprocess)
    monkeypatch.setattr("backend.app.server.dag.translate_transcript", fake_translate)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            setup = await client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
            assert setup.status_code == 200
            doc = (await client.get("/api/workflow-documents/youdub.subtitles")).json()["document"]
            for node in doc["nodes"]:
                node["autoContinue"] = True

            async def wait_terminal(tid: str) -> dict:
                for _ in range(400):
                    data = (await client.get(f"/api/tasks/{tid}")).json()
                    if data["status"] in {"succeeded", "failed", "cancelled"}:
                        return data
                    await asyncio.sleep(0.005)
                raise AssertionError(f"Task {tid} did not reach terminal status")

            async def wait_event(ev: threading.Event, *, timeout: float = 5.0) -> None:
                deadline = time.monotonic() + timeout
                while not ev.is_set():
                    if time.monotonic() >= deadline:
                        raise AssertionError("Timed out waiting for cover extraction gate")
                    await asyncio.sleep(0.005)

            def _install_gate(*, fail_extract: bool = False, cover_bytes: bytes = b"\xff\xd8\xff\xd9"):
                entered = threading.Event()
                release = threading.Event()

                def gated_extract(_video_path: Path, output_path: Path) -> None:
                    if not fail_extract:
                        output_path.write_bytes(cover_bytes)
                    entered.set()
                    assert release.wait(timeout=5.0)
                    if fail_extract:
                        raise AppError(422, "INVALID_MEDIA", "No decodable frame")

                monkeypatch.setattr(runner, "_extract_cover_frame", gated_extract)
                return entered, release

            # 1. Normal upload extracts cover and runs to completion.
            entered, release = _install_gate()
            release.set()
            normal = await client.post(
                "/api/tasks",
                data={"request": json.dumps({"id": "upload-normal", "graphDocument": doc})},
                files={"input.video": ("clip.mp4", b"mp4", "video/mp4")},
            )
            assert normal.status_code == 200, normal.text
            assert normal.json()["cover"]["url"].startswith("/api/tasks/upload-normal/cover")
            assert (await wait_terminal("upload-normal"))["status"] == "succeeded"

            # 2. Cancel after cover frame is written but before commit must not bump revision
            #    or spawn a runner, and a subsequent retry with cancel's revision must succeed.
            executed_tasks.clear()
            published_events.clear()
            entered, release = _install_gate()
            create_task = asyncio.create_task(
                client.post(
                    "/api/tasks",
                    data={"request": json.dumps({"id": "upload-cancel", "graphDocument": doc})},
                    files={"input.video": ("clip.mp4", b"mp4", "video/mp4")},
                )
            )
            await wait_event(entered)
            assert runner.has_active_runs() is True
            other_ws = str(tmp_path / "other-ws")
            assert (await client.patch("/api/settings", json={"data_dir": other_ws})).status_code == 409
            assert (await client.post("/api/setup", json={"action": "configure", "path": other_ws})).status_code == 409

            cancel_resp = await client.post("/api/tasks/upload-cancel/cancel", json={})
            assert cancel_resp.status_code == 200, cancel_resp.text
            cancelled = cancel_resp.json()
            assert cancelled["status"] == "cancelled"
            assert all(step["status"] == "cancelled" for step in cancelled["steps"])

            release.set()
            create_resp = await create_task
            assert create_resp.status_code == 200, create_resp.text
            assert create_resp.json()["status"] == "cancelled"
            assert create_resp.json()["revision"] == cancelled["revision"]
            assert create_resp.json().get("cover") is None
            await asyncio.sleep(0.05)

            after = (await client.get("/api/tasks/upload-cancel")).json()
            assert after["status"] == "cancelled"
            assert after["revision"] == cancelled["revision"]
            assert "upload-cancel" not in executed_tasks
            assert "upload-cancel" not in runner._active_runs
            assert runner.has_active_runs() is False
            cancel_statuses = [
                p["status"]
                for et, p in published_events
                if et == "task.updated" and p.get("taskId") == "upload-cancel"
            ]
            assert cancel_statuses == ["cancelled"]

            # 3. Manual retry after cancel-during-cover runs cleanly with optimistic revision check.
            retry_resp = await client.post(
                "/api/tasks/upload-cancel/retry",
                json={"expectedAttempt": cancelled["attempt"], "expectedTaskRevision": cancelled["revision"]},
            )
            assert retry_resp.status_code == 200, retry_resp.text
            assert (await wait_terminal("upload-cancel"))["status"] == "succeeded"
            assert "upload-cancel" in executed_tasks

            # 4. Cancel + immediate retry while cover extraction is STILL in flight must not emit
            #    a stale queued event or disrupt attempt 2.
            published_events.clear()
            entered, release = _install_gate()
            create_task = asyncio.create_task(
                client.post(
                    "/api/tasks",
                    data={"request": json.dumps({"id": "upload-cancel-retry", "graphDocument": doc})},
                    files={"input.video": ("clip.mp4", b"mp4", "video/mp4")},
                )
            )
            await wait_event(entered)
            assert (await client.post("/api/tasks/upload-cancel-retry/cancel", json={})).status_code == 200
            retry_in_flight = await client.post("/api/tasks/upload-cancel-retry/retry", json={})
            assert retry_in_flight.status_code == 200, retry_in_flight.text
            assert (await wait_terminal("upload-cancel-retry"))["status"] == "succeeded"

            release.set()
            late_create = await create_task
            assert late_create.status_code == 200, late_create.text
            assert late_create.json()["attempt"] == 2
            assert late_create.json()["status"] == "succeeded"
            retry_statuses = [
                p["status"]
                for et, p in published_events
                if et == "task.updated" and p.get("taskId") == "upload-cancel-retry"
            ]
            assert retry_statuses[-1] == "succeeded"
            assert retry_statuses.count("queued") == 1

            # 5. Cancel + delete while cover extraction is in flight (both success and failure paths)
            #    must not recreate task_dir/task.log or spawn a runner.
            for idx, fail_extract in enumerate((False, True)):
                tid = f"upload-cancel-delete-{idx}"
                entered, release = _install_gate(fail_extract=fail_extract)
                create_task = asyncio.create_task(
                    client.post(
                        "/api/tasks",
                        data={"request": json.dumps({"id": tid, "graphDocument": doc})},
                        files={"input.video": ("clip.mp4", b"mp4", "video/mp4")},
                    )
                )
                await wait_event(entered)
                assert (await client.post(f"/api/tasks/{tid}/cancel", json={})).status_code == 200
                assert (await client.delete(f"/api/tasks/{tid}")).status_code == 204
                release.set()
                del_create = await create_task
                assert del_create.status_code == 404
                assert not runner.task_dir(tid).exists()
                assert tid not in runner._active_runs
                assert tid not in runner._cancel_flags

            # 6. Cancel + delete + recreate with SAME task_id must isolate creation A from B:
            #    releasing A returns 404 and neither publishes A's cover nor spawns B's runner.
            executed_tasks.clear()
            entered_a = threading.Event()
            release_a = threading.Event()
            entered_b = threading.Event()
            release_b = threading.Event()
            cover_a = b"\xff\xd8AAA\xff\xd9"
            cover_b = b"\xff\xd8BBB\xff\xd9"
            calls = 0

            def dual_extract(_video_path: Path, output_path: Path) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    output_path.write_bytes(cover_a)
                    entered_a.set()
                    assert release_a.wait(timeout=5.0)
                else:
                    output_path.write_bytes(cover_b)
                    entered_b.set()
                    assert release_b.wait(timeout=5.0)

            monkeypatch.setattr(runner, "_extract_cover_frame", dual_extract)
            create_a = asyncio.create_task(
                client.post(
                    "/api/tasks",
                    data={"request": json.dumps({"id": "reuse-id", "sourceName": "video-A", "graphDocument": doc})},
                    files={"input.video": ("a.mp4", b"mp4-a", "video/mp4")},
                )
            )
            await wait_event(entered_a)
            assert (await client.post("/api/tasks/reuse-id/cancel", json={})).status_code == 200
            assert (await client.delete("/api/tasks/reuse-id")).status_code == 204

            create_b = asyncio.create_task(
                client.post(
                    "/api/tasks",
                    data={"request": json.dumps({"id": "reuse-id", "sourceName": "video-B", "graphDocument": doc})},
                    files={"input.video": ("b.mp4", b"mp4-b", "video/mp4")},
                )
            )
            await wait_event(entered_b)

            release_a.set()
            resp_a = await create_a
            assert resp_a.status_code == 404
            await asyncio.sleep(0.05)

            mid_b = (await client.get("/api/tasks/reuse-id")).json()
            assert mid_b["sourceName"] == "video-B"
            assert mid_b["status"] == "queued"
            assert mid_b.get("cover") is None
            assert "reuse-id" not in executed_tasks
            assert "reuse-id" not in runner._active_runs

            release_b.set()
            resp_b = await create_b
            assert resp_b.status_code == 200, resp_b.text
            assert resp_b.json()["sourceName"] == "video-B"
            assert resp_b.json()["cover"]["url"].startswith("/api/tasks/reuse-id/cover")
            cover_resp = await client.get(resp_b.json()["cover"]["url"])
            assert cover_resp.status_code == 200
            assert cover_resp.content == cover_b
            assert (await wait_terminal("reuse-id"))["status"] == "succeeded"

            # 7. Cancelled youdub.download fallback cover extraction must not delete a recreated
            #    same-ID task's registered cover artifact when the old thread finishes with an error.
            dl_doc = {
                "format": "youdub.workflow",
                "formatVersion": 1,
                "id": "dl-cover-race",
                "title": "Download cover race",
                "inputs": [],
                "nodes": [
                    {
                        "id": "fetch",
                        "type": "youdub.download",
                        "typeVersion": "1.0.0",
                        "label": "Download",
                        "provider": {"id": "youdub.download"},
                        "config": {},
                        "autoContinue": True,
                    }
                ],
                "edges": [],
                "outputs": [
                    {
                        "id": "cover",
                        "label": "Cover",
                        "kind": "artifact",
                        "schemaId": "image/jpeg/v1",
                        "required": True,
                        "source": {"nodeId": "fetch", "portId": "cover"},
                    }
                ],
            }
            dl_entered_a = threading.Event()
            dl_release_a = threading.Event()
            dl_cover_b = b"\xff\xd8DL-B\xff\xd9"
            dl_extract_calls = 0

            async def fake_download(task_id, node_id, spec):
                video = Path(spec["workDir"]) / "source.mp4"
                video.write_bytes(b"mp4")
                return {"artifacts": {"video": str(video)}, "outputs": {"metadata": {"title": "Video"}}}

            def dl_gated_extract(_video_path: Path, output_path: Path) -> None:
                nonlocal dl_extract_calls
                dl_extract_calls += 1
                if dl_extract_calls == 1:
                    dl_entered_a.set()
                    assert dl_release_a.wait(timeout=5.0)
                    raise AppError(422, "INVALID_MEDIA", "Late ffmpeg error from task A")
                output_path.write_bytes(dl_cover_b)

            monkeypatch.setattr(runner, "_run_stage_subprocess", fake_download)
            monkeypatch.setattr(runner, "_extract_cover_frame", dl_gated_extract)

            dl_payload = {
                "id": "dl-reuse",
                "graphDocument": dl_doc,
                "nodeRuntimeInputs": {"fetch": {"url": "https://example.com/v"}},
            }
            assert (await client.post("/api/tasks", json=dl_payload)).status_code == 200
            await wait_event(dl_entered_a)
            assert (await client.post("/api/tasks/dl-reuse/cancel", json={})).status_code == 200
            assert (await wait_terminal("dl-reuse"))["status"] == "cancelled"
            assert (await client.delete("/api/tasks/dl-reuse")).status_code == 204

            assert (await client.post("/api/tasks", json=dl_payload)).status_code == 200
            assert (await wait_terminal("dl-reuse"))["status"] == "succeeded"
            art_before = await client.get("/api/tasks/dl-reuse/artifacts/fetch:cover")
            assert art_before.status_code == 200 and art_before.content == dl_cover_b

            dl_release_a.set()
            await asyncio.sleep(0.05)
            art_after = await client.get("/api/tasks/dl-reuse/artifacts/fetch:cover")
            assert art_after.status_code == 200 and art_after.content == dl_cover_b

    asyncio.run(_run())


def test_import_translation_node_validation_and_end_to_end_review(tmp_path):
    app, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})

        catalog = {n["type"]: n for n in client.get("/api/node-types").json()["items"]}
        node_def = catalog["youdub.importTranslation"]
        assert node_def["providerId"] == "youdub.media"
        assert node_def["operation"] == "subtitles.importTranslation/v1"
        assert [(p["id"], p["required"]) for p in node_def["inputs"]] == [
            ("subtitles", True),
            ("transcript", True),
        ]
        assert [(p["name"], p["schemaId"]) for p in node_def["outputs"]] == [
            ("translation", "youdub.translation/v1"),
        ]
        assert node_def["corrections"] == {
            "outputPorts": ["translation"],
            "schemaIds": ["youdub.translation/v1"],
        }
        assert node_def["ui"] == {"quickFields": ["targetLanguage"]}

        # Replacing LLM translation in the dubbing template with importSubtitles + importTranslation
        # validates cleanly and requires no LLM provider.
        dubbing = client.get("/api/workflow-documents/youdub.dubbing").json()["document"]
        dubbing["inputs"].extend([
            {
                "id": "source-srt",
                "label": "原文字幕",
                "required": True,
                "kind": "artifact",
                "schemaId": "application/x-subrip/v1",
                "acceptedMimeTypes": ["application/x-subrip", "text/plain"],
            },
            {
                "id": "translated-srt",
                "label": "译文字幕",
                "required": True,
                "kind": "artifact",
                "schemaId": "application/x-subrip/v1",
                "acceptedMimeTypes": ["application/x-subrip", "text/plain"],
            },
        ])
        dubbing["nodes"] = [
            {
                "id": "recognize",
                "type": "youdub.importSubtitles",
                "typeVersion": "1.0.0",
                "provider": {"id": "youdub.media"},
                "config": {"sourceLanguage": "en"},
                "autoContinue": True,
            }
            if n["id"] == "recognize"
            else {
                "id": "translate",
                "type": "youdub.importTranslation",
                "typeVersion": "1.0.0",
                "provider": {"id": "youdub.media"},
                "config": {"targetLanguage": "zh"},
                "autoContinue": False,
            }
            if n["id"] == "translate"
            else n
            for n in dubbing["nodes"]
        ]
        dubbing["edges"] = [
            e for e in dubbing["edges"]
            if e["target"]["nodeId"] != "recognize"
        ]
        dubbing["edges"].extend([
            {"id": "src-srt-edge", "source": {"nodeId": "$inputs", "portId": "source-srt"}, "target": {"nodeId": "recognize", "portId": "subtitles"}},
            {"id": "tgt-srt-edge", "source": {"nodeId": "$inputs", "portId": "translated-srt"}, "target": {"nodeId": "translate", "portId": "subtitles"}},
        ])
        validation = client.post("/api/workflow-documents/validate", json={"document": dubbing}).json()
        assert validation == {"valid": True, "diagnostics": []}

        selections = app.state.resources.selections_for_document(dubbing)
        assert not any(sel.get("providerKind") == "llm" for sel in selections)

        # Missing transcript edge on importTranslation fails validation cleanly.
        broken = {
            **dubbing,
            "edges": [
                e for e in dubbing["edges"]
                if not (e["target"]["nodeId"] == "translate" and e["target"]["portId"] == "transcript")
            ],
        }
        broken_val = client.post("/api/workflow-documents/validate", json={"document": broken}).json()
        assert broken_val["valid"] is False
        assert any(
            d["code"] == "MISSING_REQUIRED_INPUT" and d.get("nodeId") == "translate" and d.get("portId") == "transcript"
            for d in broken_val["diagnostics"]
        )

        # End-to-end execution of paired SRT import + human-in-the-loop correction.
        pair_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "paired-srt-import",
            "title": "Paired SRT Import",
            "inputs": [
                {
                    "id": "source-srt",
                    "label": "原文字幕",
                    "required": True,
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "acceptedMimeTypes": ["application/x-subrip", "text/plain"],
                },
                {
                    "id": "translated-srt",
                    "label": "译文字幕",
                    "required": True,
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "acceptedMimeTypes": ["application/x-subrip", "text/plain"],
                },
            ],
            "nodes": [
                {
                    "id": "import_src",
                    "type": "youdub.importSubtitles",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.media"},
                    "config": {"sourceLanguage": "en"},
                    "autoContinue": True,
                },
                {
                    "id": "import_tgt",
                    "type": "youdub.importTranslation",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.media"},
                    "config": {"targetLanguage": "zh"},
                    "autoContinue": False,
                },
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "$inputs", "portId": "source-srt"}, "target": {"nodeId": "import_src", "portId": "subtitles"}},
                {"id": "e2", "source": {"nodeId": "$inputs", "portId": "translated-srt"}, "target": {"nodeId": "import_tgt", "portId": "subtitles"}},
                {"id": "e3", "source": {"nodeId": "import_src", "portId": "transcript"}, "target": {"nodeId": "import_tgt", "portId": "transcript"}},
            ],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }

        en_srt = (
            "1\n00:00:00,000 --> 00:00:01,500\nHello world.\n\n"
            "2\n00:00:01,800 --> 00:00:03,200\nGood morning.\n"
        )
        zh_srt = (
            "1\n00:00:00,000 --> 00:00:01,500\n你好，世界。\n\n"
            "2\n00:00:01,800 --> 00:00:03,200\n早上好。\n"
        )

        create_resp = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "srt-pair-ok", "graphDocument": pair_doc})},
            files={
                "input.source-srt": ("en.srt", en_srt.encode("utf-8"), "application/x-subrip"),
                "input.translated-srt": ("zh.srt", zh_srt.encode("utf-8"), "application/x-subrip"),
            },
        )
        assert create_resp.status_code == 200

        deadline = time.time() + 10
        task = None
        while time.time() < deadline:
            task = client.get("/api/tasks/srt-pair-ok").json()
            if task["status"] in {"paused", "succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task is not None and task["status"] == "paused"

        detail = client.get("/api/tasks/srt-pair-ok/nodes/import_tgt").json()
        assert detail["step"]["status"] == "awaiting_review"
        assert detail["inputs"]["transcript"]["detected_language"] == "en"
        translation = detail["step"]["outputs"]["translation"]
        assert translation == {
            "source_language": "en",
            "target_language": "zh",
            "segments": [
                {"segment_id": "segment-000001", "text": "你好，世界。"},
                {"segment_id": "segment-000002", "text": "早上好。"},
            ],
        }

        # Apply a human correction and approve to finish the task.
        patched = {
            **translation,
            "segments": [
                {"segment_id": "segment-000001", "text": "你好，世界！"},
                {"segment_id": "segment-000002", "text": "早上好。"},
            ],
        }
        corr_resp = client.post(
            "/api/tasks/srt-pair-ok/nodes/import_tgt/corrections",
            json={
                "actionId": "corr-1",
                "expectedAttempt": detail["attempt"],
                "expectedTaskRevision": detail["taskRevision"],
                "expectedOutputRevision": detail["outputRevision"],
                "patch": {"translation": patched},
                "continue": True,
            },
        )
        assert corr_resp.status_code == 200

        deadline = time.time() + 10
        while time.time() < deadline:
            task = client.get("/api/tasks/srt-pair-ok").json()
            if task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert task["status"] == "succeeded"

        final_detail = client.get("/api/tasks/srt-pair-ok/nodes/import_tgt").json()
        assert final_detail["step"]["outputs"]["translation"]["segments"][0]["text"] == "你好，世界！"

        # Mismatched cue count fails fast with INVALID_SUBTITLES.
        bad_zh_srt = "1\n00:00:00,000 --> 00:00:01,500\n只有一句。\n"
        bad_resp = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "srt-pair-mismatch", "graphDocument": pair_doc})},
            files={
                "input.source-srt": ("en.srt", en_srt.encode("utf-8"), "application/x-subrip"),
                "input.translated-srt": ("zh.srt", bad_zh_srt.encode("utf-8"), "application/x-subrip"),
            },
        )
        assert bad_resp.status_code == 200
        deadline = time.time() + 10
        bad_task = None
        while time.time() < deadline:
            bad_task = client.get("/api/tasks/srt-pair-mismatch").json()
            if bad_task["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.05)
        assert bad_task is not None and bad_task["status"] == "failed"
        tgt_step = next(s for s in bad_task["steps"] if s["id"] == "import_tgt")
        assert tgt_step["status"] == "failed"
        assert tgt_step["error"]["code"] == "INVALID_SUBTITLES"


def test_export_node_translation_input_is_optional_and_validated(tmp_path: Path):
    """Export node accepts workflows without translation and exports sourceSubtitles cleanly (#234)."""
    from backend.app.server.stage_worker import execute_spec

    app, client = _make_client(tmp_path)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        node_types = client.get("/api/node-types").json()["items"]
        export_def = next(nt for nt in node_types if nt["type"] == "youdub.export")
        translation_port = next(p for p in export_def["inputs"] if p["id"] == "translation")
        assert translation_port["required"] is False

        # Workflow: video -> prepare -> recognize -> export (no translation), outputting sourceSubtitles only
        doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "source-subtitles-only",
            "title": "Source Subtitles Only",
            "nodes": [
                {
                    "id": "prepare",
                    "type": "youdub.prepare",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.media"},
                    "config": {},
                    "autoContinue": True,
                },
                {
                    "id": "recognize",
                    "type": "youdub.transcribe",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"},
                    "config": {"sourceLanguage": "auto", "initialPrompt": ""},
                    "autoContinue": True,
                },
                {
                    "id": "export",
                    "type": "youdub.export",
                    "typeVersion": "1.0.0",
                    "provider": {"id": "youdub.media"},
                    "config": {"sourceLanguage": "auto", "targetLanguage": "zh", "renderSubtitles": False},
                    "autoContinue": True,
                },
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "$inputs", "portId": "video"}, "target": {"nodeId": "prepare", "portId": "video"}},
                {"id": "e2", "source": {"nodeId": "prepare", "portId": "sourceAudio"}, "target": {"nodeId": "recognize", "portId": "audio"}},
                {"id": "e3", "source": {"nodeId": "prepare", "portId": "mediaInfo"}, "target": {"nodeId": "recognize", "portId": "mediaInfo"}},
                {"id": "e4", "source": {"nodeId": "prepare", "portId": "mediaInfo"}, "target": {"nodeId": "export", "portId": "mediaInfo"}},
                {"id": "e5", "source": {"nodeId": "recognize", "portId": "transcript"}, "target": {"nodeId": "export", "portId": "transcript"}},
            ],
            "inputs": [{"id": "video", "label": "Video", "required": True, "kind": "artifact", "schemaId": "file/v1"}],
            "outputs": [
                {
                    "id": "source-subtitles",
                    "label": "Original subtitles",
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "required": True,
                    "source": {"nodeId": "export", "portId": "sourceSubtitles"},
                }
            ],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }

        res_ok = client.post("/api/workflow-documents/validate", json={"document": doc}).json()
        assert res_ok["valid"] is True

        # Required translatedSubtitles output without translation edge must fail validation fast.
        doc_bad_out = {
            **doc,
            "outputs": [
                *doc["outputs"],
                {
                    "id": "translated-subtitles",
                    "label": "Translated subtitles",
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "required": True,
                    "source": {"nodeId": "export", "portId": "translatedSubtitles"},
                },
            ],
        }
        res_bad = client.post("/api/workflow-documents/validate", json={"document": doc_bad_out}).json()
        assert res_bad["valid"] is False
        assert any(d["code"] == "MISSING_REQUIRED_INPUT" and d.get("portId") == "translation" for d in res_bad["diagnostics"])

        # Optional translatedSubtitles output without translation edge stays valid.
        doc_opt_out = {
            **doc,
            "outputs": [
                *doc["outputs"],
                {
                    "id": "translated-subtitles",
                    "label": "Translated subtitles",
                    "kind": "artifact",
                    "schemaId": "application/x-subrip/v1",
                    "required": False,
                    "source": {"nodeId": "export", "portId": "translatedSubtitles"},
                },
            ],
        }
        res_opt = client.post("/api/workflow-documents/validate", json={"document": doc_opt_out}).json()
        assert res_opt["valid"] is True

    # Stage worker executes media.export/v1 cleanly without translation input.
    work_exp = tmp_path / "export_no_tl"
    work_exp.mkdir()
    mi = work_exp / "media.json"
    tr = work_exp / "transcript.json"
    mi.write_text(json.dumps({"duration_ms": 2000, "width": 320, "height": 180}), encoding="utf-8")
    tr.write_text(
        json.dumps(
            {
                "detected_language": "en",
                "segments": [
                    {"id": "s1", "start_ms": 0, "end_ms": 1000, "text": "Hello world."},
                    {"id": "s2", "start_ms": 1100, "end_ms": 2000, "text": "Second line."},
                ],
            }
        ),
        encoding="utf-8",
    )
    out = execute_spec(
        {
            "operation": "media.export/v1",
            "workDir": str(work_exp),
            "config": {"targetLanguage": "zh", "renderSubtitles": False},
            "provider": {"id": "youdub.media"},
            "inputFiles": {"mediaInfo": str(mi), "transcript": str(tr)},
            "hasDubbing": False,
            "hasSubtitles": True,
        }
    )
    assert set(out["artifacts"].keys()) == {"sourceSubtitles"}
    srt_text = Path(out["artifacts"]["sourceSubtitles"]).read_text(encoding="utf-8")
    assert "Hello world" in srt_text
    assert "Second line" in srt_text


@pytest.mark.parametrize("exit_code,payload", [(0, {"ok": True}), (9, {"ok": True}), (0, {"ok": 1}), (0, None)])
def test_stage_drains_stderr_and_checks_exit_and_result(tmp_path, monkeypatch, exit_code, payload):
    app, _ = _make_client(tmp_path)
    runner = app.state.runner
    real_create = asyncio.create_subprocess_exec
    script = """
import pathlib, sys
sys.stderr.write('x' * (4 * 1024 * 1024) + 'tail-marker')
print('worker finished', flush=True)
pathlib.Path(sys.argv[1]).write_text(sys.argv[2])
sys.exit(int(sys.argv[3]))
"""

    async def launch(*args, **kwargs):
        return await real_create(sys.executable, "-c", script, args[-1], json.dumps(payload), str(exit_code), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(app.state.resources, "compute_python", lambda: sys.executable)
    monkeypatch.setattr(app.state.resources, "child_process_env", os.environ.copy)
    app.state.settings.configure_data_dir(str(tmp_path))
    stage = runner._run_stage_subprocess("task", "node", {"workDir": str(tmp_path)})
    if exit_code == 0 and payload and payload["ok"] is True:
        assert asyncio.run(asyncio.wait_for(stage, 5)) == payload
    else:
        with pytest.raises(AppError) as error:
            asyncio.run(asyncio.wait_for(stage, 5))
        assert error.value.code == "STAGE_FAILED"
        assert error.value.message.endswith("tail-marker")
        assert len(error.value.message) <= STDERR_TAIL_BYTES
    assert "worker finished" in runner.log_path("task").read_text()


def test_lifespan_reaps_stage_tree_before_closing_db(tmp_path, monkeypatch):
    app, client = _make_client(tmp_path)
    marker = tmp_path / "pids"
    _install_process_tree(monkeypatch, app, marker)
    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})
        doc = client.get("/api/workflow-documents/youdub.audio-subtitles").json()["document"]
        response = client.post("/api/tasks", data={"request": json.dumps({"graphDocument": doc})},
                               files={"input.audio": ("audio.wav", b"wav")})
        assert response.status_code == 200, response.text
        deadline = time.monotonic() + 5
        while not marker.exists() or not marker.stat().st_size:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        child, grandchild = map(int, marker.read_text().split())
    assert not app.state.db.ready
    assert not app.state.runner.has_active_runs()
    _assert_process_gone(child)
    _assert_process_gone(grandchild)


@pytest.fixture
def workspace(tmp_path):
    app, client = _make_client(tmp_path)
    with client:
        assert client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")}).is_success
        yield app.state.runner, client


def _seed_task(runner, graph, *, status="succeeded"):
    return runner.db.create_task({
        "id": "parent", "status": status, "sourceName": "clip", "workflowId": "wf", "workflowVersion": "1",
        "graphSnapshot": graph,
        "steps": [{"id": n["id"], "status": "awaiting_review" if status == "paused" else "completed"}
                  for n in graph["nodes"]],
    })


@pytest.mark.parametrize("endpoint", ["approve", "corrections"])
def test_review_failure_preserves_revision_result_and_action(workspace, endpoint, monkeypatch):
    runner, client = workspace
    db = runner.db
    graph = {"nodes": [{"id": "export"}], "edges": [],
             "outputs": [{"id": "video", "source": {"nodeId": "export", "portId": "video"}}]}
    task = _seed_task(runner, graph, status="paused")
    db.add_node_result("parent", "export", source="computed", outputs={})
    before = db.get_node_results("parent", "export")
    db.update_step_fields("parent", "export", progress=0.5, message="progress")
    assert db.get_task("parent")["revision"] == task["revision"]
    body = {"actionId": "review", "continue": True, "expectedTaskRevision": task["revision"]}
    url = f"/api/tasks/parent/nodes/export/{endpoint}"
    publish = Mock()
    monkeypatch.setattr(runner.events, "publish", publish)
    response = client.post(url, json=body)
    assert response.status_code == 500 and response.json()["error"]["code"] == "MISSING_OUTPUT"
    assert db.get_node_results("parent", "export") == before
    assert db.get_action("parent", "review") is None
    assert db.get_task("parent")["status"] == "paused"
    assert db.get_task("parent")["revision"] == task["revision"]
    publish.assert_not_called()
    video = runner.task_dir("parent") / "video.mp4"
    video.parent.mkdir()
    video.write_bytes(b"video")
    runner._register_node_artifacts("parent", "export", {"video": str(video)})
    # Exercise rollback even after the nested writes have actually reached SQLite.
    method = "mark_node_approved" if endpoint == "approve" else "add_node_result"
    write = getattr(db, method)

    def fail_after_write(*args, **kwargs):
        write(*args, **kwargs)
        raise AppError(500, "WRITE_FAILED", "Injected failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(db, method, fail_after_write)
        assert client.post(url, json=body).json()["error"]["code"] == "WRITE_FAILED"
    assert db.get_node_results("parent", "export") == before
    assert db.get_task("parent")["revision"] == task["revision"]
    assert db.get_action("parent", "review") is None
    publish.assert_not_called()
    assert client.post(url, json=body).json()["status"] == "succeeded"
    assert db.get_action("parent", "review")
    assert client.post(url, json=body).json()["revision"] == task["revision"] + 1


def test_submission_and_rerun_disk_failure_leave_no_task(workspace, monkeypatch):
    runner, client = workspace
    doc = client.get("/api/workflow-documents/youdub.audio-subtitles").json()["document"]
    request = {"id": "retryable", "graphDocument": doc}
    _seed_task(runner, doc)
    with monkeypatch.context() as scoped:
        scoped.setattr(runner, "_persist_artifact_index", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            client.post("/api/tasks", data={"request": json.dumps(request)}, files={"input.audio": ("a.wav", b"wav")})
        assert not runner.db.task_exists("retryable") and not runner.task_dir("retryable").exists()
        with pytest.raises(OSError, match="disk full"):
            client.post("/api/tasks/parent/rerun", json=request)
        assert not runner.db.task_exists("retryable") and not runner.task_dir("retryable").exists()
    monkeypatch.setattr(runner, "_spawn_runner", Mock())
    response = client.post("/api/tasks", data={"request": json.dumps(request)}, files={"input.audio": ("a.wav", b"wav")})
    assert response.status_code == 200 and response.json()["id"] == "retryable"
    assert runner.resolve_artifact_path("retryable", "input:audio")[0].read_bytes() == b"wav"


@pytest.mark.parametrize("endpoint", ["test", "models"])
def test_llm_probe_secret_origin_and_protocol_validation(workspace, monkeypatch, endpoint):
    _, client = workspace
    seen = []

    async def probe(cfg, key, **kwargs):
        seen.append(key)
        return {} if endpoint == "test" else []

    monkeypatch.setattr("backend.app.server.api.probe_connection" if endpoint == "test"
                        else "backend.app.server.api.discover_models", probe)
    url = "/api/llm/providers/example"
    assert client.put(url, json={"name": "Example", "protocol": "invalid"}).status_code == 422
    assert client.put(url, json={"name": "Example", "api_key": "fixture", "base_url": "https://example.org/v1"}).is_success
    assert client.post(f"{url}/{endpoint}", json={"protocol": "invalid"}).status_code == 422
    for base in ["https://example.org:443/v2", "https://other.example", "http://example.org", "https://example.org:44"]:
        assert client.post(f"{url}/{endpoint}", json={"base_url": base}).is_success
    assert client.post(f"{url}/{endpoint}", json={"base_url": "https://other.example", "api_key": "draft"}).is_success
    assert seen == ["fixture", "", "", "", "draft"]


def test_workspace_paths_and_discard_failures(workspace, tmp_path, monkeypatch):
    _, client = workspace
    staging = tmp_path / "data/uploads/valid"
    staging.mkdir()
    sentinel = staging / "keep"
    sentinel.write_text("keep")
    for component in ("%2E%2E", "%2E", "..%5Coutside"):
        assert client.delete(f"/api/imports/{component}").status_code == 422
    doc = client.get("/api/workflow-documents/youdub.audio-subtitles").json()["document"]
    response = client.post("/api/tasks", data={"request": json.dumps({"id": "../outside", "graphDocument": doc})},
                           files={"input.audio": ("a.wav", b"wav")})
    assert response.status_code == 422
    with monkeypatch.context() as scoped:
        scoped.setattr("backend.app.server.api.shutil.rmtree", Mock(side_effect=PermissionError("denied")))
        assert client.delete("/api/imports/valid").status_code == 500
    assert sentinel.read_text() == "keep"
    assert client.delete("/api/imports/valid").status_code == 204
    assert not staging.exists()
    assert client.delete("/api/imports/valid").status_code == 204


def test_disabled_translation_provider_is_rejected_at_execution(workspace, monkeypatch):
    runner, client = workspace
    assert client.put("/api/llm/providers/off", json={"name": "Off", "enabled": False}).is_success
    call = Mock(side_effect=AssertionError("disabled provider executed"))
    monkeypatch.setattr("backend.app.server.dag.translate_transcript", call)
    node = {"id": "translate", "type": "youdub.translate", "provider": {"id": "off"}, "typeVersion": "1.0.0"}
    with pytest.raises(AppError) as error:
        asyncio.run(runner._execute_node("task", {"nodes": [node], "edges": []}, node, {}))
    assert error.value.code == "PROVIDER_NOT_CONFIGURED"
    call.assert_not_called()


def test_real_reference_worker_and_derived_audio_survive_parent_deletion(workspace, monkeypatch):
    runner, client = workspace
    doc = client.get("/api/workflow-documents/youdub.dubbing").json()["document"]
    doc["nodes"] = [n for n in doc["nodes"] if n["id"] not in {"mix", "export"}]
    doc["edges"] = [e for e in doc["edges"] if e["target"]["nodeId"] not in {"mix", "export"}]
    doc["outputs"] = []
    _seed_task(runner, doc)
    parent = runner.task_dir("parent")
    parent.mkdir()
    vocals = parent / "vocals.wav"
    with wave.open(str(vocals), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", ""))
        audio.writeframes(b"\x01\x00" * 16000)
    transcript = {"detected_language": "en", "segments": [{"id": "s", "text": "Hello", "start_ms": 0, "end_ms": 1000}]}
    for nid, outputs in {
        "prepare": {},
        "separate": runner._register_node_artifacts("parent", "separate", {"vocals": str(vocals)}),
        "recognize": {"transcript": transcript},
        "translate": {"translation": {}},
    }.items():
        runner.db.add_node_result("parent", nid, source="computed", outputs=outputs, approved=True)
    monkeypatch.setattr(runner.resources, "compute_python", lambda: sys.executable)
    nodes = {n["id"]: n for n in doc["nodes"]}
    result = asyncio.run(runner._execute_node("parent", doc, nodes["reference"], {}))
    assert str(parent) not in json.dumps(result)
    ref_id = "reference:" + result["references"]["s"]["artifactId"]
    expected = runner.resolve_artifact_path("parent", ref_id)[0].read_bytes()
    runner.db.add_node_result("parent", "reference", source="computed", outputs=result, approved=True)
    monkeypatch.setattr(runner, "_spawn_runner", Mock())
    response = client.post("/api/tasks/parent/rerun", json={"id": "derived"})
    assert response.status_code == 200, response.text
    assert client.delete("/api/tasks/parent").status_code == 204
    assert not parent.exists()
    assert client.get(f"/api/tasks/derived/artifacts/{ref_id}").content == expected
    inputs = runner._collect_node_inputs_for_exec("derived", doc, "synthesize", {})
    ref_path = Path(json.loads(Path(inputs["references"]).read_text())["s"]["path"])
    assert ref_path.is_relative_to(runner.task_dir("derived"))
    assert ref_path.read_bytes() == expected


def test_branch_audio_is_resolved_by_edges_and_segment_id(workspace, monkeypatch):
    from backend.app.server.stage_worker import execute_spec
    from backend.app.v1 import forced_alignment

    runner, client = workspace
    graph = client.get("/api/workflow-documents/youdub.subtitles-dubbing").json()["document"]
    align = next(n for n in graph["nodes"] if n["type"] == "youdub.align")
    align["provider"]["device"] = "cpu"
    graph["nodes"][:0] = [{"id": "other-synth", "type": "youdub.synthesize"}, {"id": "other-mix", "type": "youdub.mix"}]
    _seed_task(runner, graph)
    folder = runner.task_dir("parent")
    folder.mkdir()
    for node, keys in {
        "other-synth": ["speech-000001", "speech-000002"],
        "other-mix": ["adjusted-0001", "adjusted-0002"],
        "synthesize": ["speech-000001", "speech-000002"],
        "mix": ["adjusted-0002"],
    }.items():
        paths = {}
        for key in keys:
            path = folder / f"{node}-{key}.wav"
            path.write_text(path.stem)
            paths[key] = str(path)
        runner._register_node_artifacts("parent", node, paths)
    for nid, outputs in {
        "recognize": {"transcript": {"detected_language": "en", "segments": [
            {"id": "a", "text": "A", "start_ms": 0, "end_ms": 100},
            {"id": "b", "text": "B", "start_ms": 100, "end_ms": 200},
        ]}},
        "translate": {"translation": {"source_language": "en", "target_language": "zh", "segments": [
            {"segment_id": "a", "text": "甲"}, {"segment_id": "b", "text": "乙"},
        ]}},
        "synthesize": {"speechAudio": {"segments": [
            {"id": "b", "artifactId": "speech-000001"}, {"id": "a", "artifactId": "speech-000002"},
        ]}},
        "mix": {"dubbedTimeline": {"segments": [
            {"segment_id": "a", "dubbed_start_ms": 20, "dubbed_end_ms": 105},
            {"segment_id": "b", "dubbed_start_ms": 105, "dubbed_end_ms": 200},
        ]}},
    }.items():
        runner.db.add_node_result("parent", nid, source="computed", outputs=outputs)

    def check_audio(ctx, rows, split, progress, *, audio_paths):
        assert [p.read_text() for p in audio_paths] == ["synthesize-speech-000002", "mix-adjusted-0002"]
        assert [row.start_ms for row, text in rows] == [20, 105]
        return [(20, 105, "甲"), (105, 200, "乙")]

    async def run_stage(task_id, node_id, spec):
        return execute_spec(spec)

    monkeypatch.setattr(forced_alignment, "align", check_audio)
    monkeypatch.setattr(runner, "_run_stage_subprocess", run_stage)
    result = asyncio.run(runner._execute_node("parent", graph, align, {}))
    assert len(result["alignedSubtitles"]["cues"]) == 2


def test_workspace_switch_rechecks_after_validation_and_during_upload(workspace, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from backend.app.server import api

    runner, client = workspace
    new_path = str(tmp_path / "other")
    started, release = Event(), Event()
    preparing = Event()

    def gate(*args):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(runner.resources, "validate_ffmpeg_path", gate)
    monkeypatch.setattr(runner.resources, "is_preparing", preparing.is_set)
    with ThreadPoolExecutor(max_workers=1) as pool:
        patch = pool.submit(client.patch, "/api/settings", json={"data_dir": new_path, "ffmpeg_path": "test"})
        assert started.wait(5)
        preparing.set()
        release.set()
        assert patch.result().status_code == 409
        assert client.post("/api/setup", json={"action": "configure", "path": new_path}).status_code == 409
        preparing.clear()
        started.clear()
        release.clear()
        save = api._save_upload

        def save_gated(upload, path):
            gate()
            save(upload, path)

        monkeypatch.setattr(api, "_save_upload", save_gated)
        upload = pool.submit(client.post, "/api/tasks", data={"request": "{}"}, files={"input.audio": ("a.wav", b"wav")})
        assert started.wait(5)
        try:
            assert client.patch("/api/settings", json={"data_dir": new_path}).status_code == 409
        finally:
            release.set()
        assert upload.result().status_code == 422
    assert runner.settings.data_path() == (tmp_path / "data").resolve()
    assert client.patch("/api/settings", json={"data_dir": new_path}).is_success
    assert runner.db.db_path == (tmp_path / "other/youdub.sqlite").resolve()


def test_workspace_switch_corrupt_sqlite_stays_atomic_and_switch_recovers_stale_tasks(workspace, tmp_path):
    from backend.app.server.db import Database

    runner, client = workspace
    orig_data = (tmp_path / "data").resolve()

    # 1. Switching to a directory with a corrupt sqlite file keeps both settings and DB on orig_data.
    corrupt_dir = tmp_path / "corrupt-ws"
    corrupt_dir.mkdir()
    (corrupt_dir / "youdub.sqlite").write_bytes(b"not a valid sqlite database")
    with pytest.raises(Exception):
        client.patch("/api/settings", json={"data_dir": str(corrupt_dir)})
    assert runner.settings.data_path() == orig_data
    assert runner.db.db_path == orig_data / "youdub.sqlite"

    # 2. Switching into a workspace containing a stale 'running' task recovers it to 'failed' so we can switch away.
    stale_dir = tmp_path / "stale-ws"
    stale_dir.mkdir()
    stale_db = Database(stale_dir / "youdub.sqlite")
    stale_db.create_task(
        {
            "id": "crashed-task",
            "status": "running",
            "sourceName": "video.mp4",
            "workflowId": "youdub.graph",
            "workflowVersion": "1",
            "graphSnapshot": {"nodes": [], "edges": []},
            "steps": [],
        }
    )
    stale_db.close()

    assert client.patch("/api/settings", json={"data_dir": str(stale_dir)}).status_code == 200
    assert runner.db.get_task("crashed-task")["status"] == "failed"
    assert client.patch("/api/settings", json={"data_dir": str(orig_data)}).status_code == 200


def test_workspace_switch_rolls_back_database_when_settings_save_fails(workspace, monkeypatch, tmp_path):
    runner, client = workspace
    orig_data = (tmp_path / "data").resolve()
    next_dir = (tmp_path / "next-ws").resolve()
    next_dir.mkdir()

    def failing_save():
        raise OSError("disk full")

    monkeypatch.setattr(runner.settings, "save", failing_save)
    with pytest.raises(OSError, match="disk full"):
        client.patch("/api/settings", json={"data_dir": str(next_dir)})
    assert runner.settings.data_path() == orig_data
    assert runner.db.db_path == orig_data / "youdub.sqlite"

    with pytest.raises(OSError, match="disk full"):
        client.post("/api/setup", json={"action": "configure", "path": str(next_dir)})
    assert runner.settings.data_path() == orig_data
    assert runner.db.db_path == orig_data / "youdub.sqlite"


def test_discard_import_blocks_in_flight_upload_and_cleans_leftover_dir(workspace, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from backend.app.server import api

    runner, client = workspace
    started, release = Event(), Event()
    real_save = api._save_upload

    def gated_save(upload, path):
        started.set()
        assert release.wait(5)
        real_save(upload, path)

    monkeypatch.setattr(api, "_save_upload", gated_save)
    with ThreadPoolExecutor(max_workers=1) as pool:
        upload = pool.submit(
            client.post,
            "/api/tasks",
            data={"request": json.dumps({"id": "sub-123"})},
            files={"input.audio": ("a.wav", b"wav")},
        )
        assert started.wait(5)
        try:
            assert client.delete("/api/imports/sub-123").status_code == 409
        finally:
            release.set()
        assert upload.result().status_code == 422

    leftover = (tmp_path / "data" / "uploads" / "sub-crashed" / "attempt-1")
    leftover.mkdir(parents=True)
    (leftover / "video.mp4").write_bytes(b"partial")
    assert client.delete("/api/imports/sub-crashed").status_code == 204
    assert not (tmp_path / "data" / "uploads" / "sub-crashed").exists()


def test_system_shutdown_endpoint_requires_token_and_invokes_callback(tmp_path):
    from fastapi.testclient import TestClient
    from backend.app.server.api import create_app

    # Without auth token configured, endpoint refuses shutdown.
    app_no_auth = create_app(config_dir=tmp_path / "cfg1", auth_token="")
    with TestClient(app_no_auth) as client:
        assert client.post("/api/system/shutdown").status_code == 403

    # With auth token configured, unauthenticated is 401 and authenticated triggers callback.
    called = []
    app_auth = create_app(config_dir=tmp_path / "cfg2", auth_token="secret-tok")
    app_auth.state.request_shutdown = lambda: called.append(True)
    with TestClient(app_auth) as client:
        assert client.post("/api/system/shutdown").status_code == 401
        resp = client.post("/api/system/shutdown", headers={"Authorization": "Bearer secret-tok"})
        assert resp.status_code == 202
        assert called == [True]
