"""Tests for sourceVideo discovery in node detail payloads (#233)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.server.api import create_app


def _make_client(tmp_path: Path):
    app = create_app(config_dir=tmp_path / "cfg")
    return app, TestClient(app)


def test_node_detail_exposes_uploaded_and_downloaded_source_video_and_omits_audio_only(tmp_path: Path, monkeypatch):
    app, client = _make_client(tmp_path)
    runner = app.state.runner

    async def fake_subprocess(task_id: str, node_id: str, spec: dict):
        op = spec["operation"]
        work_dir = Path(spec["workDir"])
        work_dir.mkdir(parents=True, exist_ok=True)
        if op == "media.prepare/v1":
            audio = work_dir / "source.wav"
            audio.write_bytes(b"RIFF" + b"\x00" * 40)
            return {
                "artifacts": {"sourceAudio": str(audio)},
                "outputs": {"mediaInfo": {"duration_ms": 4000, "width": 1280, "height": 720}},
            }
        if op == "speech.transcribe/v1":
            return {
                "artifacts": {},
                "outputs": {
                    "transcript": {
                        "detected_language": "en",
                        "segments": [{"id": "seg-1", "start_ms": 0, "end_ms": 4000, "text": "Hello world"}],
                    }
                },
            }
        raise AssertionError(f"Unexpected op: {op}")

    monkeypatch.setattr(runner, "_run_stage_subprocess", fake_subprocess)

    with client:
        client.post("/api/setup", json={"action": "configure", "path": str(tmp_path / "data")})

        # 1. Uploaded video workflow -> recognize node detail exposes sourceVideo = input:video
        video_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "upload-asr",
            "title": "Upload ASR",
            "nodes": [
                {"id": "prepare", "type": "youdub.prepare", "typeVersion": "1.0.0", "provider": {"id": "youdub.media"}, "config": {}, "autoContinue": True},
                {"id": "recognize", "type": "youdub.transcribe", "typeVersion": "1.0.0", "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"}, "config": {"sourceLanguage": "auto"}, "autoContinue": False},
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "$inputs", "portId": "video"}, "target": {"nodeId": "prepare", "portId": "video"}},
                {"id": "e2", "source": {"nodeId": "prepare", "portId": "sourceAudio"}, "target": {"nodeId": "recognize", "portId": "audio"}},
                {"id": "e3", "source": {"nodeId": "prepare", "portId": "mediaInfo"}, "target": {"nodeId": "recognize", "portId": "mediaInfo"}},
            ],
            "inputs": [{"id": "video", "label": "Video", "required": True, "kind": "artifact", "schemaId": "file/v1"}],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "vid-task", "graphDocument": video_doc})},
            files={"input.video": ("lecture.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        )
        assert resp.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline:
            t = client.get("/api/tasks/vid-task").json()
            if t["status"] == "paused":
                break
            time.sleep(0.05)
        detail = client.get("/api/tasks/vid-task/nodes/recognize").json()
        assert detail["sourceVideo"] is not None
        assert detail["sourceVideo"]["id"] == "input:video"
        assert detail["sourceVideo"]["name"].endswith("lecture.mp4")

        # 2. Downloaded video workflow -> recognize node detail exposes sourceVideo = download:video
        def fake_download(url: str, output_dir: Path, **kwargs):
            output_dir.mkdir(parents=True, exist_ok=True)
            v = output_dir / "downloaded.mp4"
            v.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            return v, {"title": "Demo Video", "url": url}

        monkeypatch.setattr("backend.app.server.dag.download_video", fake_download)
        dl_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "dl-asr",
            "title": "Download ASR",
            "nodes": [
                {"id": "download", "type": "youdub.download", "typeVersion": "1.0.0", "provider": {"id": "youdub.download"}, "config": {}, "autoContinue": True},
                {"id": "prepare", "type": "youdub.prepare", "typeVersion": "1.0.0", "provider": {"id": "youdub.media"}, "config": {}, "autoContinue": True},
                {"id": "recognize", "type": "youdub.transcribe", "typeVersion": "1.0.0", "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"}, "config": {"sourceLanguage": "auto"}, "autoContinue": False},
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "download", "portId": "video"}, "target": {"nodeId": "prepare", "portId": "video"}},
                {"id": "e2", "source": {"nodeId": "prepare", "portId": "sourceAudio"}, "target": {"nodeId": "recognize", "portId": "audio"}},
                {"id": "e3", "source": {"nodeId": "prepare", "portId": "mediaInfo"}, "target": {"nodeId": "recognize", "portId": "mediaInfo"}},
            ],
            "inputs": [],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp_dl = client.post(
            "/api/tasks",
            json={
                "id": "dl-task",
                "graphDocument": dl_doc,
                "nodeRuntimeInputs": {"download": {"url": "https://example.com/watch?v=1"}},
            },
        )
        assert resp_dl.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline:
            t = client.get("/api/tasks/dl-task").json()
            if t["status"] == "paused":
                break
            time.sleep(0.05)
        dl_detail = client.get("/api/tasks/dl-task/nodes/recognize").json()
        assert dl_detail["sourceVideo"] is not None
        assert dl_detail["sourceVideo"]["id"] == "download:video"
        assert dl_detail["sourceVideo"]["name"] == "downloaded.mp4"

        # 3. Audio-only workflow -> sourceVideo is None
        audio_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "audio-asr",
            "title": "Audio ASR",
            "nodes": [
                {"id": "prepare", "type": "youdub.prepare", "typeVersion": "1.0.0", "provider": {"id": "youdub.media"}, "config": {}, "autoContinue": True},
                {"id": "recognize", "type": "youdub.transcribe", "typeVersion": "1.0.0", "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"}, "config": {"sourceLanguage": "auto"}, "autoContinue": False},
            ],
            "edges": [
                {"id": "e1", "source": {"nodeId": "$inputs", "portId": "audio"}, "target": {"nodeId": "prepare", "portId": "video"}},
                {"id": "e2", "source": {"nodeId": "prepare", "portId": "sourceAudio"}, "target": {"nodeId": "recognize", "portId": "audio"}},
                {"id": "e3", "source": {"nodeId": "prepare", "portId": "mediaInfo"}, "target": {"nodeId": "recognize", "portId": "mediaInfo"}},
            ],
            "inputs": [{"id": "audio", "label": "Audio", "required": True, "kind": "artifact", "schemaId": "file/v1"}],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp_aud = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "aud-task", "graphDocument": audio_doc})},
            files={"input.audio": ("podcast.wav", b"RIFF" + b"\x00" * 40, "audio/wav")},
        )
        assert resp_aud.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline:
            t = client.get("/api/tasks/aud-task").json()
            if t["status"] == "paused":
                break
            time.sleep(0.05)
        aud_detail = client.get("/api/tasks/aud-task/nodes/recognize").json()
        assert aud_detail["sourceVideo"] is None

        # 4. Multi-branch workflow -> each transcribe node resolves its own upstream video
        multi_doc = {
            "format": "youdub.workflow",
            "formatVersion": 1,
            "id": "multi-vid",
            "title": "Two Videos",
            "nodes": [
                {"id": "prepare_a", "type": "youdub.prepare", "typeVersion": "1.0.0", "provider": {"id": "youdub.media"}, "config": {}, "autoContinue": True},
                {"id": "recognize_a", "type": "youdub.transcribe", "typeVersion": "1.0.0", "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"}, "config": {"sourceLanguage": "auto"}, "autoContinue": True},
                {"id": "prepare_b", "type": "youdub.prepare", "typeVersion": "1.0.0", "provider": {"id": "youdub.media"}, "config": {}, "autoContinue": True},
                {"id": "recognize_b", "type": "youdub.transcribe", "typeVersion": "1.0.0", "provider": {"id": "whisper", "model": "large-v3-turbo", "device": "cpu"}, "config": {"sourceLanguage": "auto"}, "autoContinue": False},
            ],
            "edges": [
                {"id": "ea1", "source": {"nodeId": "$inputs", "portId": "videoA"}, "target": {"nodeId": "prepare_a", "portId": "video"}},
                {"id": "ea2", "source": {"nodeId": "prepare_a", "portId": "sourceAudio"}, "target": {"nodeId": "recognize_a", "portId": "audio"}},
                {"id": "ea3", "source": {"nodeId": "prepare_a", "portId": "mediaInfo"}, "target": {"nodeId": "recognize_a", "portId": "mediaInfo"}},
                {"id": "eb1", "source": {"nodeId": "$inputs", "portId": "videoB"}, "target": {"nodeId": "prepare_b", "portId": "video"}},
                {"id": "eb2", "source": {"nodeId": "prepare_b", "portId": "sourceAudio"}, "target": {"nodeId": "recognize_b", "portId": "audio"}},
                {"id": "eb3", "source": {"nodeId": "prepare_b", "portId": "mediaInfo"}, "target": {"nodeId": "recognize_b", "portId": "mediaInfo"}},
            ],
            "inputs": [
                {"id": "videoA", "label": "Video A", "required": True, "kind": "artifact", "schemaId": "file/v1"},
                {"id": "videoB", "label": "Video B", "required": True, "kind": "artifact", "schemaId": "file/v1"},
            ],
            "outputs": [],
            "presentation": {"positions": {}, "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }
        resp_multi = client.post(
            "/api/tasks",
            data={"request": json.dumps({"id": "multi-task", "graphDocument": multi_doc})},
            files={
                "input.videoA": ("first.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
                "input.videoB": ("second.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
            },
        )
        assert resp_multi.status_code == 200
        deadline = time.time() + 10
        while time.time() < deadline:
            t = client.get("/api/tasks/multi-task").json()
            if t["status"] == "paused":
                break
            time.sleep(0.05)
        detail_a = client.get("/api/tasks/multi-task/nodes/recognize_a").json()
        detail_b = client.get("/api/tasks/multi-task/nodes/recognize_b").json()
        assert detail_a["sourceVideo"]["id"] == "input:videoA"
        assert detail_b["sourceVideo"]["id"] == "input:videoB"
