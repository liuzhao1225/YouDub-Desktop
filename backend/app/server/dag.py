"""DAG workflow scheduler, human-review state machine, artifact registry, and rerun planner."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import mimetypes
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from PIL import Image

from ..paths import now_iso
from ..v1.segments import Transcript, Translation
from .cover_translate import translate_cover
from .db import Database
from .errors import AppError, TaskCancelledError
from .events import EventHub
from .llm import translate_transcript
from .resources import ResourceManager
from .settings import LLMProviderConfig, SettingsStore
from .video_download import download_audio, download_subtitles, download_video
from .whisper_resegment import build_downloaded_subtitle_pair, parse_srt_transcript, parse_srt_translation
from .workflows import build_node_types, validate_workflow_document

_DEFAULT_DOWNLOAD_VIDEO = download_video
_DEFAULT_DOWNLOAD_AUDIO = download_audio
_DEFAULT_DOWNLOAD_SUBTITLES = download_subtitles


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _normalize_runtime_input(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if v not in (None, "")}


def _verify_image_file(path: Path) -> None:
    with Image.open(path) as img:
        img.verify()


def _unmatched_transcript_ids(outputs: dict[str, Any] | None) -> list[str]:
    if not isinstance(outputs, dict):
        return []
    transcript = outputs.get("transcript")
    if not isinstance(transcript, dict):
        return []
    segments = transcript.get("segments")
    if not isinstance(segments, list):
        return []
    return [
        str(seg.get("id") or "")
        for seg in segments
        if isinstance(seg, dict) and seg.get("source_unmatched")
    ]


def _format_unmatched_ids(unmatched_ids: list[str]) -> str:
    preview = ", ".join(unmatched_ids[:5])
    suffix = f" (+{len(unmatched_ids) - 5} more)" if len(unmatched_ids) > 5 else ""
    return f"{preview}{suffix}"


def _node_has_downstream_transcript_consumer(graph: dict[str, Any], node_id: str) -> bool:
    return any(
        (edge.get("source") or {}).get("nodeId") == node_id
        and (edge.get("source") or {}).get("portId") == "transcript"
        for edge in (graph.get("edges") or [])
    )


def _normalize_correction_outputs(outputs: dict[str, Any]) -> dict[str, Any]:
    transcript = outputs.get("transcript")
    if not isinstance(transcript, dict) or not isinstance(transcript.get("segments"), list):
        return outputs
    changed = False
    next_segments: list[Any] = []
    for seg in transcript["segments"]:
        if (
            isinstance(seg, dict)
            and seg.get("source_unmatched")
            and isinstance(seg.get("text"), str)
            and seg["text"].strip()
        ):
            next_segments.append({k: v for k, v in seg.items() if k != "source_unmatched"})
            changed = True
        else:
            next_segments.append(seg)
    if not changed:
        return outputs
    return {**outputs, "transcript": {**transcript, "segments": next_segments}}


_GPU_OPERATIONS = frozenset(
    {
        "audio.separate/v1",
        "speech.transcribe/v1",
        "speech.synthesize/v1",
        "subtitles.align/v1",
    }
)


class TaskRunner:
    """Executes DAG workflow tasks, manages human-in-the-loop review, and supports reruns."""

    def __init__(
        self,
        db: Database,
        settings: SettingsStore,
        resources: ResourceManager,
        events: EventHub,
        *,
        llm_transport: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.resources = resources
        self.events = events
        self.llm_transport = llm_transport
        self._active_runs: dict[str, asyncio.Task[None]] = {}
        self._pending_starts: dict[str, dict[str, bool]] = {}
        self._active_procs: dict[str, set[asyncio.subprocess.Process]] = {}
        self._cancel_flags: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._wake_events: dict[str, asyncio.Event] = {}
        self._gpu_lock = asyncio.Semaphore(1)
        self._seeded_db_path: Path | None = None
        self._artifact_cache: dict[str, tuple[tuple[int, int, int] | None, dict[str, dict[str, Any]]]] = {}

    def _data_root(self) -> Path:
        root = self.settings.data_path()
        if root is None:
            raise AppError(503, "SETUP_REQUIRED", "Configure workspace data directory first.")
        return root

    def has_active_runs(self) -> bool:
        return bool(self._pending_starts) or any(not task.done() for task in self._active_runs.values())

    def task_dir(self, task_id: str) -> Path:
        return self._data_root() / "tasks" / task_id

    def log_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "task.log"

    def append_log(self, task_id: str, line: str) -> None:
        path = self.log_path(task_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = f"[{now_iso()}] {line.rstrip()}\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(entry)
        self.events.publish("task.log", {"taskId": task_id, "text": entry})

    def ensure_seeded_templates(self) -> None:
        if not self.db.ready:
            return
        db_path = self.db.db_path
        if db_path is not None and self._seeded_db_path == db_path:
            return
        from .workflows import builtin_workflow_templates

        for template in builtin_workflow_templates():
            self.db.seed_builtin_template(template)
        self._seeded_db_path = db_path

    def _node_types(self) -> list[dict[str, Any]]:
        return build_node_types(self.settings, self.resources)

    # ------------------------------------------------------------------
    # Task creation & lifecycle actions
    # ------------------------------------------------------------------

    def _check_not_cancelled(self, task_id: str) -> None:
        if task_id in self._cancel_flags:
            raise TaskCancelledError("Task cancelled by user.")

    def _save_input_artifacts(
        self,
        task_id: str,
        graph: dict[str, Any],
        uploaded_files: dict[str, Path],
    ) -> dict[str, dict[str, Any]]:
        tdir = self.task_dir(task_id)
        inp_dir = tdir / "inputs"
        inp_dir.mkdir(parents=True, exist_ok=True)
        artifacts: dict[str, dict[str, Any]] = {}
        for g_in in graph.get("inputs") or []:
            port_id = g_in["id"]
            src = uploaded_files.get(port_id)
            if src is not None and src.is_file():
                dst = inp_dir / f"{port_id}-{src.name}"
                if not (dst.exists() and dst.samefile(src)):
                    dst.unlink(missing_ok=True)
                    try:
                        os.link(src, dst)
                    except OSError:
                        shutil.copy2(src, dst)
                art_id = f"input:{port_id}"
                artifacts[art_id] = {
                    "id": art_id,
                    "schemaId": g_in.get("schemaId", "file/v1"),
                    "path": str(dst),
                    "name": src.name,
                    "mimeType": mimetypes.guess_type(src.name)[0] or "application/octet-stream",
                    "size": dst.stat().st_size,
                }
        self._persist_artifact_index(task_id, artifacts)
        return artifacts

    def _artifact_index_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "artifacts.json"

    def _load_artifact_index(self, task_id: str) -> dict[str, dict[str, Any]]:
        p = self._artifact_index_path(task_id)
        try:
            st = p.stat()
            sig: tuple[int, int, int] | None = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            self._artifact_cache.pop(task_id, None)
            return {}
        cached = self._artifact_cache.get(task_id)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        index = parsed if isinstance(parsed, dict) else {}
        self._artifact_cache[task_id] = (sig, index)
        return dict(index)

    def _persist_artifact_index(self, task_id: str, artifacts: dict[str, dict[str, Any]]) -> None:
        p = self._artifact_index_path(task_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = self._load_artifact_index(task_id)
        existing.update(artifacts)
        tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        try:
            st = p.stat()
            self._artifact_cache[task_id] = ((st.st_ino, st.st_mtime_ns, st.st_size), dict(existing))
        except OSError:
            self._artifact_cache.pop(task_id, None)

    def resolve_artifact_path(self, task_id: str, artifact_id: str) -> tuple[Path, dict[str, Any]]:
        index = self._load_artifact_index(task_id)
        entry = index.get(artifact_id)
        if not entry:
            raise AppError(404, "ARTIFACT_NOT_FOUND", f"Artifact {artifact_id!r} not found for task {task_id}.")
        p = Path(entry["path"]).resolve()
        if not p.is_file():
            raise AppError(404, "ARTIFACT_NOT_FOUND", f"Artifact file for {artifact_id!r} is missing on disk.")
        return p, entry

    def _make_initial_steps(self, graph: dict[str, Any], node_types: list[dict[str, Any]]) -> list[dict[str, Any]]:
        _, _, topo = validate_workflow_document(graph, node_types)
        node_map = {n["id"]: n for n in graph["nodes"]}
        def_map = {(d["type"], d["version"], d["providerId"]): d for d in node_types}
        steps: list[dict[str, Any]] = []
        for nid in topo:
            node = node_map[nid]
            pid = (node.get("provider") or {}).get("id", "")
            ndef = def_map.get((node["type"], node["typeVersion"], pid)) or next(
                (d for d in node_types if d["type"] == node["type"]), None
            )
            label = node.get("label") or (ndef["label"] if ndef else nid)
            steps.append(
                {
                    "id": nid,
                    "label": label,
                    "status": "pending",
                    "progress": None,
                    "providerId": pid,
                    "message": None,
                    "error": None,
                }
            )
        return steps

    async def start_task(
        self,
        *,
        task_id: str | None = None,
        graph_document: dict[str, Any],
        node_runtime_inputs: dict[str, Any] | None = None,
        uploaded_files: dict[str, Path] | None = None,
        source_name: str = "",
        document_revision: int | None = None,
        workflow_id: str = "youdub.graph",
        workflow_version: str = "1.0.0",
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        node_types = self._node_types()
        runtime_inputs = node_runtime_inputs or {}
        valid, diagnostics, _ = validate_workflow_document(graph_document, node_types, runtime_inputs)
        if not valid:
            raise AppError(422, "INVALID_GRAPH", diagnostics[0]["message"], details=diagnostics)

        tid = task_id or str(uuid.uuid4())
        # Idempotent return if submission with exact same task id already exists
        try:
            return self.db.get_task(tid)
        except AppError:
            pass

        files = uploaded_files or {}
        for gin in graph_document.get("inputs") or []:
            if gin.get("required") and gin["id"] not in files:
                raise AppError(422, "MISSING_INPUT_FILE", f"Required workflow input {gin['id']!r} was not uploaded.")

        resolved_source_name = source_name.strip() or (
            next((p.name for p in files.values()), "") or graph_document.get("title") or "Workflow task"
        )
        steps = self._make_initial_steps(graph_document, node_types)
        task = self.db.create_task(
            {
                "id": tid,
                "attempt": 1,
                "revision": 1,
                "status": "queued",
                "sourceName": resolved_source_name,
                "workflowId": workflow_id,
                "workflowVersion": workflow_version,
                "documentId": graph_document.get("id"),
                "documentRevision": document_revision,
                "documentTitle": graph_document.get("title"),
                "config": config or {},
                "graphSnapshot": graph_document,
                "nodeRuntimeInputs": runtime_inputs,
                "steps": steps,
                "outputs": [],
            }
        )
        artifacts = self._save_input_artifacts(tid, graph_document, files)
        # Extract thumbnail immediately if an input video was uploaded
        video_art = artifacts.get("input:video")
        if video_art:
            pending = {"cancelled": False, "deleted": False}
            self._pending_starts[tid] = pending
            try:
                cover_bytes, cover_error = await asyncio.to_thread(
                    self._maybe_extract_cover, Path(video_art["path"])
                )
                if pending["deleted"]:
                    raise AppError(404, "TASK_NOT_FOUND", f"Task {tid!r} does not exist.")
                if pending["cancelled"]:
                    return self.db.get_task(tid)
                task = self.db.get_task(tid)
                if task["status"] != "queued" or task["attempt"] != 1:
                    return task
                if cover_bytes is not None:
                    (self.task_dir(tid) / "cover.jpg").write_bytes(cover_bytes)
                    task = self.db.update_task(tid, cover_path="cover.jpg")
                elif cover_error:
                    self.append_log(tid, cover_error)
            finally:
                if self._pending_starts.get(tid) is pending:
                    self._pending_starts.pop(tid, None)

        self.append_log(tid, f"Task queued: {resolved_source_name}")
        self.events.publish("task.updated", {"taskId": tid, "status": "queued"})
        self._spawn_runner(tid)
        return task

    def _spawn_runner(self, task_id: str) -> None:
        existing = self._active_runs.get(task_id)
        if existing is not None and not existing.done():
            return
        self._cancel_flags.discard(task_id)
        self._cancel_events[task_id] = asyncio.Event()
        self._wake_events[task_id] = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._active_runs[task_id] = loop.create_task(self._execute_task(task_id))

    async def cancel_task(
        self,
        task_id: str,
        *,
        expected_attempt: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if task["status"] in {"succeeded", "cancelled", "failed"}:
            return task
        # Commit the version-checked transition before setting cancel flags so a 409 conflict cannot cancel the task.
        updated = self.db.update_task(
            task_id,
            status="cancelling",
            message="Cancelling task...",
            expected_attempt=expected_attempt,
            expected_revision=expected_revision,
        )
        pending = self._pending_starts.get(task_id)
        if pending is not None:
            pending["cancelled"] = True
        self._cancel_flags.add(task_id)
        cancel_event = self._cancel_events.get(task_id)
        if cancel_event is not None:
            cancel_event.set()
        self.append_log(task_id, "Cancellation requested by user.")
        for proc in list(self._active_procs.get(task_id) or ()):
            if proc.returncode is None:
                self._terminate_process_tree(proc)

        # If task was paused awaiting review (no runner running), transition directly to cancelled
        runner = self._active_runs.get(task_id)
        if runner is None or runner.done():
            steps = [
                {**s, "status": "cancelled" if s["status"] in {"pending", "awaiting_review"} else s["status"]}
                for s in updated["steps"]
            ]
            updated = self.db.update_task(task_id, status="cancelled", steps=steps, message="Cancelled")
            self._cancel_flags.discard(task_id)
        self.events.publish("task.updated", {"taskId": task_id, "status": updated["status"]})
        return updated

    async def retry_task(
        self,
        task_id: str,
        *,
        expected_attempt: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        if task["status"] not in {"failed", "cancelled"}:
            raise AppError(409, "INVALID_STATE", "Only failed or cancelled tasks can be continued.")
        steps = [
            {**s, "status": "pending", "error": None, "message": None}
            if s["status"] in {"failed", "cancelled", "running", "waiting"}
            else s
            for s in task["steps"]
        ]
        updated = self.db.update_task(
            task_id,
            status="queued",
            attempt=task["attempt"] + 1,
            steps=steps,
            error=None,
            message="Resuming task...",
            expected_attempt=expected_attempt,
            expected_revision=expected_revision,
        )
        self.append_log(task_id, f"Continuing task (attempt {updated['attempt']}).")
        self.events.publish("task.updated", {"taskId": task_id, "status": "queued"})
        self._spawn_runner(task_id)
        return updated

    def delete_task(self, task_id: str, *, expected_attempt: int | None = None) -> None:
        self.db.delete_task(task_id, expected_attempt=expected_attempt)
        pending = self._pending_starts.pop(task_id, None)
        if pending is not None:
            pending["deleted"] = True
        self._artifact_cache.pop(task_id, None)
        tdir = self.task_dir(task_id)
        if tdir.is_dir():
            shutil.rmtree(tdir, ignore_errors=True)
        self._cancel_flags.discard(task_id)
        self.events.publish("task.deleted", {"taskId": task_id})

    # ------------------------------------------------------------------
    # Human review & corrections
    # ------------------------------------------------------------------

    def get_node_detail(self, task_id: str, node_id: str) -> dict[str, Any]:
        task = self.db.get_task(task_id)
        graph = task["graphSnapshot"]
        node = next((n for n in graph["nodes"] if n["id"] == node_id), None)
        if node is None:
            raise AppError(404, "NODE_NOT_FOUND", f"Node {node_id!r} not found in task {task_id}.")
        step = next(s for s in task["steps"] if s["id"] == node_id)
        node_types = self._node_types()
        ndef = next(
            (d for d in node_types if d["type"] == node["type"] and d["providerId"] == (node.get("provider") or {}).get("id")),
            next((d for d in node_types if d["type"] == node["type"]), None),
        )
        revisions = self.db.get_node_results(task_id, node_id)
        latest = revisions[-1] if revisions else None
        approved = next((r["revision"] for r in reversed(revisions) if r.get("approved")), None)
        resolved_inputs = self._gather_node_inputs_for_detail(task_id, graph, node_id)
        source_video = self._find_task_video_artifact(task_id, graph, node_id)

        step_view = {**step, **({"outputs": latest["outputs"]} if latest else {})}
        return {
            "taskId": task_id,
            "nodeId": node_id,
            "taskRevision": task["revision"],
            "attempt": task["attempt"],
            "status": task["status"],
            "step": step_view,
            "spec": {
                "operation": ndef["operation"] if ndef else node["type"],
                "input": node.get("config") or {},
                "outputs": ndef.get("outputs", []) if ndef else [],
                "autoContinue": bool(node.get("autoContinue", True)),
            },
            "inputs": resolved_inputs,
            "sourceVideo": source_video,
            "resultRevisions": [
                {
                    "revision": r["revision"],
                    "parentRevision": r["parentRevision"],
                    "source": r["source"],
                    "actionId": r["actionId"],
                    "outputs": r["outputs"],
                    "createdAt": r["createdAt"],
                }
                for r in revisions
            ],
            "outputRevision": latest["revision"] if latest else 0,
            "approvedRevision": approved,
        }

    def _find_task_video_artifact(
        self, task_id: str, graph: dict[str, Any], node_id: str | None = None
    ) -> dict[str, Any] | None:
        artifacts = self._load_artifact_index(task_id)
        video_exts = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi"}

        def _is_video(entry: dict[str, Any] | None) -> bool:
            if not isinstance(entry, dict) or not entry.get("path"):
                return False
            path = Path(entry["path"])
            if not path.is_file():
                return False
            mime = str(entry.get("mimeType") or "").lower()
            schema = str(entry.get("schemaId") or "").lower()
            suffix = Path(str(entry.get("name") or path.name)).suffix.lower()
            return mime.startswith("video/") or schema.startswith("video/") or suffix in video_exts

        candidates: list[dict[str, Any] | None] = []
        if node_id:
            # Prefer video artifacts reachable upstream from the inspected node.
            edges = graph.get("edges") or []
            incoming_by_target: dict[str, list[dict[str, Any]]] = {}
            for edge in edges:
                tgt_nid = (edge.get("target") or {}).get("nodeId")
                if tgt_nid:
                    incoming_by_target.setdefault(tgt_nid, []).append(edge)
            visited = {node_id}
            queue: deque[str] = deque([node_id])
            while queue:
                current = queue.popleft()
                for edge in incoming_by_target.get(current, ()):
                    src = edge.get("source") or {}
                    src_nid, src_port = src.get("nodeId"), src.get("portId")
                    if not src_nid or not src_port:
                        continue
                    art_key = f"input:{src_port}" if src_nid == "$inputs" else f"{src_nid}:{src_port}"
                    candidates.append(artifacts.get(art_key))
                    if src_nid != "$inputs" and src_nid not in visited:
                        visited.add(src_nid)
                        queue.append(src_nid)

        candidates.append(artifacts.get("input:video"))
        for node in graph.get("nodes") or []:
            if node.get("type") == "youdub.download":
                candidates.append(artifacts.get(f"{node['id']}:video"))
        for art_id, entry in artifacts.items():
            if art_id.startswith("input:") and art_id != "input:video":
                candidates.append(entry)

        for art in candidates:
            if _is_video(art):
                assert art is not None
                return {
                    "$artifact": art["id"],
                    "id": art["id"],
                    "name": art["name"],
                    "schemaId": art["schemaId"],
                }
        return None

    def _gather_node_inputs_for_detail(self, task_id: str, graph: dict[str, Any], node_id: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        artifacts = self._load_artifact_index(task_id)
        incoming = [edge for edge in (graph.get("edges") or []) if edge["target"]["nodeId"] == node_id]
        upstream_ids = [edge["source"]["nodeId"] for edge in incoming if edge["source"]["nodeId"] != "$inputs"]
        latest_outputs = self.db.get_latest_node_outputs(task_id, upstream_ids)
        for edge in incoming:
            port_id = edge["target"]["portId"]
            src_nid = edge["source"]["nodeId"]
            src_port = edge["source"]["portId"]
            if src_nid == "$inputs":
                art = artifacts.get(f"input:{src_port}")
                if art:
                    result[port_id] = {"$artifact": art["id"], "id": art["id"], "name": art["name"], "schemaId": art["schemaId"]}
            else:
                outputs = latest_outputs.get(src_nid)
                if outputs is not None and src_port in outputs:
                    result[port_id] = outputs[src_port]
        return result

    def _validate_correction_patch(
        self,
        task_id: str,
        graph: dict[str, Any],
        node_id: str,
        merged_outputs: dict[str, Any],
    ) -> None:
        parsed_transcript: Transcript | None = None
        if "transcript" in merged_outputs and merged_outputs["transcript"] is not None:
            try:
                parsed_transcript = Transcript.model_validate(merged_outputs["transcript"])
            except Exception as exc:
                raise AppError(422, "INVALID_CORRECTION", f"Invalid transcript correction: {exc}") from exc
        if "translation" in merged_outputs and merged_outputs["translation"] is not None:
            try:
                translation = Translation.model_validate(merged_outputs["translation"])
            except Exception as exc:
                raise AppError(422, "INVALID_CORRECTION", f"Invalid translation correction: {exc}") from exc
            if parsed_transcript is not None:
                try:
                    translation.match(parsed_transcript)
                except Exception as exc:
                    raise AppError(422, "INVALID_CORRECTION", f"Translation correction mismatch: {exc}") from exc
            else:
                inputs = self._gather_node_inputs_for_detail(task_id, graph, node_id)
                if isinstance(inputs.get("transcript"), dict):
                    try:
                        transcript = Transcript.model_validate(inputs["transcript"])
                        translation.match(transcript)
                    except Exception as exc:
                        raise AppError(422, "INVALID_CORRECTION", f"Translation correction mismatch: {exc}") from exc

    def _assert_can_continue_with_outputs(
        self,
        graph: dict[str, Any],
        node_id: str,
        outputs: dict[str, Any],
    ) -> None:
        unmatched_ids = _unmatched_transcript_ids(outputs)
        if unmatched_ids and _node_has_downstream_transcript_consumer(graph, node_id):
            raise AppError(
                422,
                "UNMATCHED_SOURCE_SUBTITLES",
                f"Cannot continue with {len(unmatched_ids)} unmatched source subtitle segment(s) "
                f"({_format_unmatched_ids(unmatched_ids)}). Fill in the missing source text or remove "
                "the unmatched row(s) before continuing.",
            )

    async def approve_node(self, task_id: str, node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        action_id = str(body.get("actionId") or "")
        if action_id and self.db.get_action(task_id, action_id):
            return self.db.get_task(task_id)

        task = self.db.get_task(task_id)
        self._assert_expected_revisions(task, task_id, node_id, body)
        revs = self.db.get_node_results(task_id, node_id)
        if not revs:
            raise AppError(409, "NO_RESULT", "Node has no computed output to approve.")
        latest_rev = int(body.get("expectedOutputRevision") or revs[-1]["revision"])
        target_rev = next((r for r in revs if r["revision"] == latest_rev), revs[-1])
        self._assert_can_continue_with_outputs(task["graphSnapshot"], node_id, target_rev["outputs"])
        self.db.mark_node_approved(task_id, node_id, latest_rev, action_id=action_id or None)
        return self._complete_node_review_and_resume(task, node_id)

    async def correct_node(self, task_id: str, node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        action_id = str(body.get("actionId") or "")
        if action_id and self.db.get_action(task_id, action_id):
            return self.db.get_task(task_id)

        task = self.db.get_task(task_id)
        self._assert_expected_revisions(task, task_id, node_id, body)
        revs = self.db.get_node_results(task_id, node_id)
        if not revs:
            raise AppError(409, "NO_RESULT", "Node has no result to correct.")
        parent_rev = revs[-1]["revision"]
        patch = body.get("patch") or {}
        merged = _normalize_correction_outputs({**revs[-1]["outputs"], **patch})
        self._validate_correction_patch(task_id, task["graphSnapshot"], node_id, merged)

        should_continue = bool(body.get("continue", False))
        if should_continue:
            self._assert_can_continue_with_outputs(task["graphSnapshot"], node_id, merged)
        self.db.add_node_result(
            task_id,
            node_id,
            source="correction",
            outputs=merged,
            parent_revision=parent_rev,
            action_id=action_id or None,
            approved=should_continue,
        )
        self.append_log(task_id, f"Saved manual correction on node '{node_id}'.")
        if should_continue:
            return self._complete_node_review_and_resume(task, node_id)

        updated = self.db.update_task(task_id)
        self.events.publish("task.updated", {"taskId": task_id, "status": updated["status"]})
        return updated

    def _assert_expected_revisions(
        self, task: dict[str, Any], task_id: str, node_id: str, body: dict[str, Any]
    ) -> None:
        if task["status"] not in {"paused", "running"}:
            raise AppError(409, "INVALID_STATE", "Task is no longer awaiting review.")
        if body.get("expectedAttempt") is not None and body["expectedAttempt"] != task["attempt"]:
            raise AppError(409, "CONFLICT", "Task attempt changed; reload before submitting.")
        # While parallel siblings are running, unrelated sibling step changes advance task.revision;
        # attempt + awaiting_review status + outputRevision still guard this node's optimistic concurrency.
        if (
            task["status"] != "running"
            and body.get("expectedTaskRevision") is not None
            and body["expectedTaskRevision"] != task["revision"]
        ):
            raise AppError(409, "CONFLICT", "Task state changed elsewhere; reload before submitting.")
        step = next((s for s in task["steps"] if s["id"] == node_id), None)
        if step is None:
            raise AppError(404, "NODE_NOT_FOUND", f"Node {node_id!r} not found.")
        if step["status"] != "awaiting_review":
            raise AppError(409, "NOT_AWAITING_REVIEW", "This node is not currently awaiting approval.")
        revs = self.db.get_node_results(task_id, node_id)
        current_rev = revs[-1]["revision"] if revs else 0
        if body.get("expectedOutputRevision") is not None and body["expectedOutputRevision"] != current_rev:
            raise AppError(409, "CONFLICT", "A newer node output exists; reload before submitting.")

    def _complete_node_review_and_resume(self, task: dict[str, Any], node_id: str) -> dict[str, Any]:
        task_id = task["id"]
        runner = self._active_runs.get(task_id)
        if runner is not None and not runner.done():
            # Active parallel scheduler owns task status; update only this step atomically and wake the loop.
            self.db.update_step_fields(
                task_id, node_id, status="completed", progress=1.0, message="Approved"
            )
            wake_event = self._wake_events.get(task_id)
            if wake_event is not None:
                wake_event.set()
            updated = self.db.get_task(task_id)
            self.events.publish("task.updated", {"taskId": task_id, "status": updated["status"]})
            return updated

        fresh = self.db.get_task(task_id)
        if fresh["status"] not in {"paused", "running"}:
            raise AppError(409, "INVALID_STATE", "Task is no longer awaiting review.")
        steps = [
            {**s, "status": "completed", "progress": 1.0, "message": "Approved"}
            if s["id"] == node_id
            else s
            for s in fresh["steps"]
        ]
        all_done = all(s["status"] == "completed" for s in steps)
        still_paused = any(s["status"] == "awaiting_review" for s in steps)
        if all_done:
            outputs = self._build_final_task_outputs(task_id, fresh["graphSnapshot"])
            updated = self.db.update_task(task_id, status="succeeded", steps=steps, outputs=outputs, message="Completed")
            self.append_log(task_id, "Task completed after review.")
        elif still_paused:
            updated = self.db.update_task(task_id, status="paused", steps=steps, message="Awaiting review")
        else:
            updated = self.db.update_task(task_id, status="running", steps=steps, message="Continuing workflow...")
            self._spawn_runner(task_id)
        self.events.publish("task.updated", {"taskId": task_id, "status": updated["status"]})
        return updated

    # ------------------------------------------------------------------
    # Rerun preview & derived tasks
    # ------------------------------------------------------------------

    def preview_rerun(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        source = self.db.get_task(task_id)
        if source["status"] not in {"succeeded", "failed", "cancelled"}:
            raise AppError(409, "TASK_NOT_TERMINAL", "Wait for the task to finish or cancel it before rerunning.")
        if body.get("expectedAttempt") is not None and body["expectedAttempt"] != source["attempt"]:
            raise AppError(409, "CONFLICT", "Source task attempt changed.")
        if body.get("expectedTaskRevision") is not None and body["expectedTaskRevision"] != source["revision"]:
            raise AppError(409, "CONFLICT", "Source task revision changed.")

        next_doc = body.get("graphDocument") or source["graphSnapshot"]
        node_types = self._node_types()
        runtime_inputs = body.get("nodeRuntimeInputs") if body.get("nodeRuntimeInputs") is not None else source.get("nodeRuntimeInputs", {})
        valid, diagnostics, topo = validate_workflow_document(next_doc, node_types, runtime_inputs)
        if not valid:
            raise AppError(422, "INVALID_GRAPH", diagnostics[0]["message"], details=diagnostics)

        corrections = body.get("corrections") or {}
        old_nodes = {n["id"]: n for n in source["graphSnapshot"]["nodes"]}
        old_edges_by_target: dict[str, dict[str, Any]] = {}
        for e in source["graphSnapshot"]["edges"]:
            old_edges_by_target.setdefault(e["target"]["nodeId"], {})[e["target"]["portId"]] = e["source"]
        new_nodes = {n["id"]: n for n in next_doc["nodes"]}
        new_edges_by_target: dict[str, dict[str, Any]] = {}
        for e in next_doc["edges"]:
            new_edges_by_target.setdefault(e["target"]["nodeId"], {})[e["target"]["portId"]] = e["source"]

        dirty_set: set[str] = set()
        reused: list[str] = []
        dirty: list[str] = []
        source_revisions: dict[str, int] = {}
        latest_revs = self.db.get_latest_node_revisions(task_id)
        completed_steps = {s["id"] for s in source["steps"] if s["status"] == "completed"}

        for nid in topo:
            new_node = new_nodes[nid]
            old_node = old_nodes.get(nid)
            latest_rev = latest_revs.get(nid)
            has_completed = latest_rev is not None and nid in completed_steps

            if nid in corrections and latest_rev is not None:
                # Applying a correction directly onto `nid` updates `nid`'s output revision
                # cleanly without recomputing `nid` itself; downstream nodes become dirty!
                reused.append(nid)
                source_revisions[nid] = latest_rev
                # Mark all dependents downstream as dirty
                for e in next_doc["edges"]:
                    if e["source"]["nodeId"] == nid:
                        dirty_set.add(e["target"]["nodeId"])
                continue

            upstream_dirty = any(
                e["source"]["nodeId"] in dirty_set
                for e in next_doc["edges"]
                if e["target"]["nodeId"] == nid and e["source"]["nodeId"] != "$inputs"
            )
            node_changed = (
                old_node is None
                or old_node.get("type") != new_node.get("type")
                or old_node.get("provider") != new_node.get("provider")
                or old_node.get("config") != new_node.get("config")
                or old_edges_by_target.get(nid, {}) != new_edges_by_target.get(nid, {})
                or _normalize_runtime_input(source.get("nodeRuntimeInputs", {}).get(nid))
                != _normalize_runtime_input(runtime_inputs.get(nid))
            )
            if nid in dirty_set or upstream_dirty or node_changed or not has_completed:
                dirty_set.add(nid)
                dirty.append(nid)
            else:
                reused.append(nid)
                source_revisions[nid] = latest_rev

        return {
            "reusedSteps": reused,
            "dirtySteps": dirty,
            "expectedAttempt": source["attempt"],
            "expectedTaskRevision": source["revision"],
            "sourceRevisions": source_revisions,
        }

    async def execute_rerun(self, source_task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        new_id = str(body.get("id") or uuid.uuid4())
        try:
            return self.db.get_task(new_id)
        except AppError:
            pass

        preview = self.preview_rerun(source_task_id, body)
        source = self.db.get_task(source_task_id)
        next_doc = body.get("graphDocument") or source["graphSnapshot"]
        runtime_inputs = body.get("nodeRuntimeInputs") if body.get("nodeRuntimeInputs") is not None else source.get("nodeRuntimeInputs", {})
        corrections = body.get("corrections") or {}

        node_types = self._node_types()
        steps = self._make_initial_steps(next_doc, node_types)
        reused_set = set(preview["reusedSteps"])
        for step in steps:
            if step["id"] in reused_set:
                step["status"] = "completed"
                step["progress"] = 1.0
                step["message"] = "Reused"

        reused_results: list[tuple[str, str, dict[str, Any]]] = []
        for nid in preview["reusedSteps"]:
            revs = self.db.get_node_results(source_task_id, nid)
            if not revs:
                continue
            outputs = copy.deepcopy(revs[-1]["outputs"])
            if nid in corrections:
                patch = corrections[nid].get("patch") or {}
                outputs = _normalize_correction_outputs({**outputs, **patch})
                self._validate_correction_patch(source_task_id, next_doc, nid, outputs)
                self._assert_can_continue_with_outputs(next_doc, nid, outputs)
                reused_results.append((nid, "correction", outputs))
            else:
                self._assert_can_continue_with_outputs(next_doc, nid, outputs)
                reused_results.append((nid, "computed", outputs))

        derived = self.db.create_task(
            {
                "id": new_id,
                "attempt": 1,
                "revision": 1,
                "status": "queued",
                "sourceName": source["sourceName"],
                "workflowId": next_doc.get("id", "youdub.graph"),
                "workflowVersion": "1.0.0",
                "documentId": next_doc.get("id"),
                "documentRevision": source.get("workflowSource", {}).get("documentRevision"),
                "documentTitle": next_doc.get("title"),
                "config": body.get("config") or {},
                "graphSnapshot": next_doc,
                "nodeRuntimeInputs": runtime_inputs,
                "steps": steps,
                "outputs": [],
            }
        )

        # Hardlink (zero extra disk blocks) or copy reused artifacts so deleting parent never breaks derived task
        src_artifacts = self._load_artifact_index(source_task_id)
        reused_dir = self.task_dir(new_id) / "reused"
        reused_dir.mkdir(parents=True, exist_ok=True)
        cloned_artifacts: dict[str, dict[str, Any]] = {}
        for art_id, entry in src_artifacts.items():
            owner_nid = art_id.split(":", 1)[0]
            if art_id.startswith("input:") or owner_nid in reused_set:
                src_p = Path(entry["path"])
                if src_p.is_file():
                    safe_name = f"{art_id.replace(':', '_')}-{src_p.name}"
                    dst_p = reused_dir / safe_name
                    if not dst_p.exists():
                        try:
                            os.link(src_p, dst_p)
                        except OSError:
                            shutil.copy2(src_p, dst_p)
                    cloned_artifacts[art_id] = {**entry, "path": str(dst_p)}
        self._persist_artifact_index(new_id, cloned_artifacts)
        if source.get("cover"):
            src_cover = self.task_dir(source_task_id) / "cover.jpg"
            if src_cover.is_file():
                dst_cover = self.task_dir(new_id) / "cover.jpg"
                dst_cover.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_cover, dst_cover)
                self.db.update_task(new_id, cover_path="cover.jpg")

        # Carry over reused node result revisions + apply correction patches cleanly
        for nid, result_source, outputs in reused_results:
            self.db.add_node_result(new_id, nid, source=result_source, outputs=outputs, approved=True)

        self.append_log(new_id, f"Derived task created from {source_task_id} (reused: {len(preview['reusedSteps'])}, rerun: {len(preview['dirtySteps'])}).")
        self.events.publish("task.updated", {"taskId": new_id, "status": "queued"})
        self._spawn_runner(new_id)
        return self.db.get_task(new_id)

    # ------------------------------------------------------------------
    # Internal execution engine
    # ------------------------------------------------------------------

    def _terminate_process_tree(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            pass

    async def _run_stage_subprocess(self, task_id: str, node_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        py = self.resources.compute_python()
        if not py:
            raise AppError(503, "PYTHON_NOT_READY", "Python compute runtime is not configured.")
        work_dir = Path(spec["workDir"])
        work_dir.mkdir(parents=True, exist_ok=True)
        spec_path = work_dir / "stage_spec.json"
        result_path = work_dir / "stage_result.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
        if result_path.exists():
            result_path.unlink()

        repo_root = Path(__file__).resolve().parents[3]
        env = self.resources.child_process_env()
        proc = await asyncio.create_subprocess_exec(
            py,
            "-m",
            "backend.app.server.stage_worker",
            str(spec_path),
            str(result_path),
            cwd=str(repo_root),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
        procs = self._active_procs.setdefault(task_id, set())
        procs.add(proc)
        cancel_event = self._cancel_events.setdefault(task_id, asyncio.Event())
        if task_id in self._cancel_flags:
            cancel_event.set()
        try:
            async def _read_stdout() -> None:
                assert proc.stdout is not None
                while line := await proc.stdout.readline():
                    self._check_not_cancelled(task_id)
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        evt = json.loads(text)
                        if evt.get("event") == "progress":
                            self._update_step_progress(task_id, node_id, evt.get("progress"), evt.get("message", ""))
                            self.append_log(task_id, f"[{node_id}] {evt.get('message', '')}")
                            continue
                    except ValueError:
                        pass
                    self.append_log(task_id, f"[{node_id}] {text}")

            async def _watch_cancel() -> None:
                await cancel_event.wait()
                if proc.returncode is None:
                    self._terminate_process_tree(proc)
                raise TaskCancelledError("Cancelled while running stage.")

            stdout_task = asyncio.create_task(_read_stdout())
            cancel_task = asyncio.create_task(_watch_cancel())
            wait_task = asyncio.create_task(proc.wait())
            try:
                done, _ = await asyncio.wait({wait_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
                if cancel_task in done and not wait_task.done():
                    wait_task.cancel()
                    try:
                        await wait_task
                    except asyncio.CancelledError:
                        pass
                    cancel_task.result()
                else:
                    await wait_task
            except (TaskCancelledError, asyncio.CancelledError):
                # Terminate the subprocess tree BEFORE draining/cancelling stdout so cancellation never hangs on EOF.
                if proc.returncode is None:
                    self._terminate_process_tree(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                stdout_task.cancel()
                raise
            finally:
                for bg in (wait_task, cancel_task):
                    if not bg.done():
                        bg.cancel()
                    try:
                        await bg
                    except (asyncio.CancelledError, TaskCancelledError):
                        pass
                try:
                    await stdout_task
                except (asyncio.CancelledError, TaskCancelledError):
                    pass

            self._check_not_cancelled(task_id)
            if not result_path.is_file():
                stderr_tail = ""
                if proc.stderr is not None:
                    stderr_tail = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()[-500:]
                raise AppError(502, "STAGE_FAILED", stderr_tail or f"Stage process exited with code {proc.returncode}.")
            result = json.loads(result_path.read_text(encoding="utf-8"))
            if not result.get("ok"):
                raise AppError(502, result.get("code", "STAGE_FAILED"), result.get("message", "Stage failed."))
            return result
        finally:
            procs.discard(proc)
            if not procs:
                self._active_procs.pop(task_id, None)

    def _update_step_status(
        self,
        task_id: str,
        node_id: str,
        *,
        status: str,
        progress: float | None = None,
        message: str | None = None,
        error: str | None = None,
    ) -> None:
        updated = self.db.update_step_fields(
            task_id,
            node_id,
            status=status,
            progress=progress if progress is not None else ...,
            message=message if message is not None else ...,
            error=error,
        )
        if updated is not None:
            self.events.publish("task.updated", {"taskId": task_id, "status": updated[0]})

    def _update_step_progress(self, task_id: str, node_id: str, progress: float | None, message: str) -> None:
        updated = self.db.update_step_fields(
            task_id,
            node_id,
            progress=progress,
            message=message,
        )
        if updated is not None:
            self.events.publish("task.updated", {"taskId": task_id, "status": updated[0]})

    def _extract_cover_frame(self, video_path: Path, output_path: Path) -> None:
        ff, _ = self.resources.resolve_ffmpeg()
        if not ff:
            raise AppError(422, "INVALID_MEDIA", "FFmpeg is required to extract a cover from video.")
        for timestamp in ("1", "0"):
            output_path.unlink(missing_ok=True)
            try:
                proc = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error", "-y", "-ss", timestamp, "-i", str(video_path),
                     "-vframes", "1", str(output_path)],
                    capture_output=True, timeout=15,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise AppError(422, "INVALID_MEDIA", f"Could not extract a video frame: {exc}") from exc
            if proc.returncode == 0 and output_path.is_file() and output_path.stat().st_size:
                return
        reason = proc.stderr.decode(errors="replace").strip() or "Video contains no decodable frame."
        raise AppError(422, "INVALID_MEDIA", f"Could not extract a video frame: {reason}")

    def _maybe_extract_cover(self, video_path: Path) -> tuple[bytes | None, str | None]:
        with tempfile.TemporaryDirectory(prefix="youdub-cover-") as tmp_dir:
            frame_path = Path(tmp_dir) / "cover.jpg"
            try:
                self._extract_cover_frame(video_path, frame_path)
            except AppError as exc:
                return None, exc.message
            return frame_path.read_bytes(), None

    def _register_node_artifacts(
        self, task_id: str, node_id: str, paths: dict[str, str], *, port_schemas: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        entries: dict[str, dict[str, Any]] = {}
        outputs: dict[str, Any] = {}
        for port_name, raw_path in paths.items():
            p = Path(raw_path).resolve()
            if not p.is_file():
                continue
            art_id = f"{node_id}:{port_name}"
            mime = mimetypes.guess_type(p.name)[0] or (
                "application/x-subrip" if p.suffix.lower() == ".srt" else "application/octet-stream"
            )
            if port_schemas is not None and port_name in port_schemas:
                schema_id = port_schemas[port_name]
            elif mime.startswith("video/"):
                schema_id = "video/mp4/v1"
            elif mime.startswith("audio/"):
                schema_id = "audio/wav/v1"
            elif p.suffix.lower() == ".srt":
                schema_id = "application/x-subrip/v1"
            elif mime.startswith("image/"):
                schema_id = {".png": "image/png/v1", ".jpg": "image/jpeg/v1", ".jpeg": "image/jpeg/v1"}.get(
                    p.suffix.lower(), "image/file/v1"
                )
            else:
                schema_id = "file/v1"
            entries[art_id] = {
                "id": art_id,
                "schemaId": schema_id,
                "path": str(p),
                "name": p.name,
                "mimeType": mime,
                "size": p.stat().st_size,
            }
            outputs[port_name] = {
                "$artifact": art_id,
                "id": art_id,
                "name": p.name,
                "mimeType": mime,
                "schemaId": schema_id,
                "size": p.stat().st_size,
            }
        self._persist_artifact_index(task_id, entries)
        return outputs

    def _build_final_task_outputs(self, task_id: str, graph: dict[str, Any]) -> list[dict[str, Any]]:
        artifacts = self._load_artifact_index(task_id)
        outputs: list[dict[str, Any]] = []
        for gout in graph.get("outputs") or []:
            src = gout.get("source") or {}
            src_nid, src_port = src.get("nodeId"), src.get("portId")
            art_id = f"input:{src_port}" if src_nid == "$inputs" else f"{src_nid}:{src_port}"
            entry = artifacts.get(art_id)
            if not entry:
                if gout.get("required", True):
                    raise AppError(500, "MISSING_OUTPUT", f"Required workflow output '{gout.get('id')}' was not produced.")
                continue
            out_id = gout["id"]
            # Map artifact lookup consistently
            outputs.append(
                {
                    "id": out_id,
                    "name": entry["name"],
                    "label": gout.get("label") or out_id,
                    "mimeType": entry["mimeType"],
                    "url": f"/api/tasks/{task_id}/files/{out_id}",
                    "size": entry["size"],
                    "artifactId": art_id,
                }
            )
        return outputs

    def _collect_node_inputs_for_exec(
        self, task_id: str, graph: dict[str, Any], node_id: str
    ) -> dict[str, str]:
        """Materialize file/JSON inputs for one node execution inside its work directory."""
        node_dir = self.task_dir(task_id) / "nodes" / node_id / "inputs"
        node_dir.mkdir(parents=True, exist_ok=True)
        artifacts = self._load_artifact_index(task_id)
        resolved: dict[str, str] = {}

        incoming = [edge for edge in (graph.get("edges") or []) if edge["target"]["nodeId"] == node_id]
        upstream_ids = [edge["source"]["nodeId"] for edge in incoming if edge["source"]["nodeId"] != "$inputs"]
        latest_by_node = self.db.get_latest_node_outputs(task_id, upstream_ids)
        for edge in incoming:
            port_id = edge["target"]["portId"]
            src_nid = edge["source"]["nodeId"]
            src_port = edge["source"]["portId"]
            if src_nid == "$inputs":
                entry = artifacts.get(f"input:{src_port}")
                if entry:
                    resolved[port_id] = entry["path"]
                continue

            latest_outputs = latest_by_node.get(src_nid)
            if latest_outputs is None:
                raise AppError(500, "MISSING_UPSTREAM", f"Missing upstream result from {src_nid}.")
            val = latest_outputs.get(src_port)
            if isinstance(val, dict) and "$artifact" in val:
                entry = artifacts.get(val["$artifact"])
                if entry:
                    resolved[port_id] = entry["path"]
            elif val is not None:
                json_file = node_dir / f"{port_id}.json"
                json_file.write_text(json.dumps(val, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                resolved[port_id] = str(json_file)
        return resolved

    async def _execute_node(
        self, task_id: str, graph: dict[str, Any], node: dict[str, Any],
        runtime_inputs: dict[str, Any], node_types: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        node_id = node["id"]
        ntype = node["type"]
        provider = node.get("provider") or {}
        cfg = node.get("config") or {}
        work_dir = self.task_dir(task_id) / "nodes" / node_id
        work_dir.mkdir(parents=True, exist_ok=True)
        in_files = self._collect_node_inputs_for_exec(task_id, graph, node_id)
        if "transcript" in in_files:
            try:
                raw_transcript = json.loads(Path(in_files["transcript"]).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_transcript = None
            unmatched_ids = _unmatched_transcript_ids({"transcript": raw_transcript})
            if unmatched_ids:
                raise AppError(
                    422,
                    "UNMATCHED_SOURCE_SUBTITLES",
                    f"Cannot run step '{node_id}' with {len(unmatched_ids)} unmatched source subtitle segment(s) "
                    f"({_format_unmatched_ids(unmatched_ids)}). Review and resolve them before continuing.",
                )

        resolved_types = node_types if node_types is not None else self._node_types()
        ndef = next(
            (
                d for d in resolved_types
                if d["type"] == ntype and d["providerId"] == provider.get("id") and d["version"] == node.get("typeVersion")
            ),
            next((d for d in resolved_types if d["type"] == ntype), None),
        )
        port_schemas = {p["name"]: p["schemaId"] for p in (ndef or {}).get("outputs", [])}
        operation = ndef["operation"] if ndef else ntype
        if ntype in {"youdub.download", "youdub.downloadAudio"}:
            is_audio = ntype == "youdub.downloadAudio"
            port = "audio" if is_audio else "video"
            download = download_audio if is_audio else download_video
            default_download = _DEFAULT_DOWNLOAD_AUDIO if is_audio else _DEFAULT_DOWNLOAD_VIDEO
            url = str((runtime_inputs.get(node_id) or {}).get("url") or "")
            proxy_port = int(cfg.get("proxyPort") or 0)
            self.append_log(task_id, f"[{node_id}] Downloading {port}: {url}")
            ff, _ = self.resources.resolve_ffmpeg()
            raw_host = (
                urllib.parse.urlparse(url if "://" in url else f"https://{url}").hostname or ""
            ).lower()
            is_youtube = (
                raw_host in {"youtu.be", "youtube.com", "youtube-nocookie.com"}
                or raw_host.endswith((".youtube.com", ".youtube-nocookie.com"))
                or ("://" not in url and "." not in url and "/" not in url and len(url.strip()) == 11)
            )
            cookies_text = (
                self.settings.secrets.get(self.settings.YOUTUBE_COOKIES_SECRET_KEY)
                if is_youtube
                else None
            )
            cookie_path: Path | None = None
            if cookies_text:
                work_dir.mkdir(parents=True, exist_ok=True)
                cookie_path = work_dir / ".cookies.txt"
                cookie_path.write_text(cookies_text.rstrip("\n") + "\n", encoding="utf-8")
                os.chmod(cookie_path, 0o600)
            try:
                if download is not default_download:
                    media_path, meta = await asyncio.to_thread(
                        download,
                        url,
                        work_dir,
                        proxy_port=proxy_port,
                        proxy_url=self.settings.config.proxy_url,
                        ffmpeg_location=ff,
                        cookiefile=str(cookie_path) if cookie_path else None,
                        check_cancel=lambda: self._check_not_cancelled(task_id),
                        progress=lambda ratio, msg: self._update_step_progress(task_id, node_id, ratio, msg),
                    )
                    downloaded_cover = meta.pop("coverPath", None) if not is_audio else None
                else:
                    dl_spec: dict[str, Any] = {
                        "operation": operation,
                        "workDir": str(work_dir),
                        "config": cfg,
                        "provider": provider,
                        "inputFiles": {},
                        "url": url,
                        "proxyUrl": self.settings.config.proxy_url,
                        "ffmpegLocation": ff,
                        "cookiefile": str(cookie_path) if cookie_path else None,
                    }
                    dl_result = await self._run_stage_subprocess(task_id, node_id, dl_spec)
                    media_path = Path(dl_result["artifacts"][port]).resolve()
                    downloaded_cover = dl_result["artifacts"].get("cover")
                    meta = dl_result.get("outputs", {}).get("metadata") or {}
            finally:
                if cookie_path is not None:
                    cookie_path.unlink(missing_ok=True)
            artifacts_to_register = {port: str(media_path)}
            if not is_audio:
                if downloaded_cover and Path(downloaded_cover).is_file():
                    cover_path = Path(downloaded_cover)
                    task_cover = self.task_dir(task_id) / "cover.jpg"
                    if cover_path.resolve() != task_cover.resolve():
                        shutil.copy2(cover_path, task_cover)
                    self.db.update_task(task_id, cover_path="cover.jpg")
                else:
                    cover_bytes, cover_error = await asyncio.to_thread(self._maybe_extract_cover, media_path)
                    self._check_not_cancelled(task_id)
                    if cover_bytes is not None:
                        cover_path = media_path.with_suffix(".cover.jpg")
                        cover_path.write_bytes(cover_bytes)
                        (self.task_dir(task_id) / "cover.jpg").write_bytes(cover_bytes)
                        self.db.update_task(task_id, cover_path="cover.jpg")
                    else:
                        cover_path = None
                        if cover_error:
                            self.append_log(task_id, cover_error)
                if cover_path is not None:
                    artifacts_to_register["cover"] = str(cover_path)
            title = str(meta.get("title") or "").strip()
            if title:
                cur_task = self.db.get_task(task_id)
                cur_name = str(cur_task.get("sourceName") or "").strip()
                doc_title = str(graph.get("title") or "").strip()
                if not cur_name or cur_name == doc_title or cur_name.startswith(("http://", "https://")):
                    self.db.update_task(task_id, source_name=title)
            outputs = self._register_node_artifacts(task_id, node_id, artifacts_to_register, port_schemas=port_schemas)
            outputs["metadata"] = meta
            return outputs

        if ntype == "youdub.downloadSubtitles":
            url = str((runtime_inputs.get(node_id) or {}).get("url") or "")
            proxy_port = int(cfg.get("proxyPort") or 0)
            source_lang = str(cfg.get("sourceLanguage") or "en").strip() or "en"
            target_lang = str(cfg.get("targetLanguage") or "none").strip()
            if target_lang.lower() == "none":
                target_lang = ""
            include_auto = bool(cfg.get("includeAutoSubtitles", False))
            self.append_log(task_id, f"[{node_id}] Downloading subtitles ({source_lang}{f' + {target_lang}' if target_lang else ''}): {url}")
            raw_host = (
                urllib.parse.urlparse(url if "://" in url else f"https://{url}").hostname or ""
            ).lower()
            is_youtube = (
                raw_host in {"youtu.be", "youtube.com", "youtube-nocookie.com"}
                or raw_host.endswith((".youtube.com", ".youtube-nocookie.com"))
                or ("://" not in url and "." not in url and "/" not in url and len(url.strip()) == 11)
            )
            cookies_text = (
                self.settings.secrets.get(self.settings.YOUTUBE_COOKIES_SECRET_KEY)
                if is_youtube
                else None
            )
            cookie_path: Path | None = None
            if cookies_text:
                work_dir.mkdir(parents=True, exist_ok=True)
                cookie_path = work_dir / ".cookies.txt"
                cookie_path.write_text(cookies_text.rstrip("\n") + "\n", encoding="utf-8")
                os.chmod(cookie_path, 0o600)
            try:
                if download_subtitles is not _DEFAULT_DOWNLOAD_SUBTITLES:
                    dl_subs = await asyncio.to_thread(
                        download_subtitles,
                        url,
                        work_dir,
                        source_language=source_lang,
                        target_language=target_lang,
                        include_auto=include_auto,
                        proxy_port=proxy_port,
                        proxy_url=self.settings.config.proxy_url,
                        cookiefile=str(cookie_path) if cookie_path else None,
                        check_cancel=lambda: self._check_not_cancelled(task_id),
                        progress=lambda ratio, msg: self._update_step_progress(task_id, node_id, ratio, msg),
                    )
                    source_cues = dl_subs["sourceCues"]
                    target_cues = dl_subs.get("targetCues")
                    meta = dl_subs.get("metadata") or {}
                    artifacts_to_register: dict[str, str] = {"sourceSubtitles": dl_subs["sourceSrtPath"]}
                    if dl_subs.get("translatedSrtPath"):
                        artifacts_to_register["translatedSubtitles"] = dl_subs["translatedSrtPath"]
                else:
                    dl_spec: dict[str, Any] = {
                        "operation": operation,
                        "workDir": str(work_dir),
                        "config": cfg,
                        "provider": provider,
                        "inputFiles": {},
                        "url": url,
                        "proxyUrl": self.settings.config.proxy_url,
                        "cookiefile": str(cookie_path) if cookie_path else None,
                    }
                    dl_result = await self._run_stage_subprocess(task_id, node_id, dl_spec)
                    dl_outputs = dl_result.get("outputs") or {}
                    dl_artifacts = dl_result.get("artifacts") or {}
                    source_cues = dl_outputs.get("sourceCues") or []
                    target_cues = dl_outputs.get("targetCues")
                    meta = dl_outputs.get("metadata") or {}
                    artifacts_to_register = {
                        k: str(Path(v).resolve())
                        for k, v in dl_artifacts.items()
                        if k in {"sourceSubtitles", "translatedSubtitles"} and v
                    }
            finally:
                if cookie_path is not None:
                    cookie_path.unlink(missing_ok=True)
            transcript, translation = build_downloaded_subtitle_pair(
                source_cues,
                target_cues,
                source_language=source_lang,
                target_language=target_lang,
            )
            title = str(meta.get("title") or "").strip()
            if title:
                cur_task = self.db.get_task(task_id)
                cur_name = str(cur_task.get("sourceName") or "").strip()
                doc_title = str(graph.get("title") or "").strip()
                if not cur_name or cur_name == doc_title or cur_name.startswith(("http://", "https://")):
                    self.db.update_task(task_id, source_name=title)
            outputs = self._register_node_artifacts(task_id, node_id, artifacts_to_register, port_schemas=port_schemas)
            outputs["transcript"] = transcript
            if translation is not None:
                outputs["translation"] = translation
            return outputs

        if ntype == "youdub.importSubtitles":
            srt_path = Path(in_files["subtitles"])
            transcript = parse_srt_transcript(
                srt_path.read_text(encoding="utf-8", errors="replace"),
                language=str(cfg.get("sourceLanguage") or "en"),
            )
            return {"transcript": transcript}

        if ntype == "youdub.importTranslation":
            srt_path = Path(in_files["subtitles"])
            transcript = json.loads(Path(in_files["transcript"]).read_text(encoding="utf-8"))
            translation = parse_srt_translation(
                srt_path.read_text(encoding="utf-8", errors="replace"),
                transcript,
                target_language=str(cfg.get("targetLanguage") or "zh"),
            )
            return {"translation": translation}

        if ntype == "youdub.translate":
            pid = str(provider.get("id") or "openai")
            llm_cfg = self.settings.get_provider(pid)
            if llm_cfg is None:
                raise AppError(422, "PROVIDER_NOT_CONFIGURED", f"Translation provider {pid!r} is not configured.")
            api_key = self.settings.secrets.get(llm_cfg.id)
            transcript = json.loads(Path(in_files["transcript"]).read_text(encoding="utf-8"))
            self.append_log(task_id, f"[{node_id}] Translating {len(transcript.get('segments', []))} segments via {llm_cfg.name}")
            translation = await translate_transcript(
                transcript,
                source_language=str(cfg.get("sourceLanguage") or "auto"),
                target_language=str(cfg.get("targetLanguage") or "zh"),
                provider=llm_cfg,
                api_key=api_key,
                checkpoint_root=self.task_dir(task_id),
                model=provider.get("model"),
                max_completion_tokens=cfg.get("maxCompletionTokens"),
                proxy_url=self.settings.config.proxy_url,
                on_progress=lambda ratio, msg: self._update_step_progress(task_id, node_id, ratio, msg),
                on_log=lambda msg: self.append_log(task_id, msg),
                check_cancel=lambda: self._check_not_cancelled(task_id),
            )
            return {"translation": translation}

        if ntype == "youdub.translateCover":
            pid = str(provider.get("id") or "volcengine")
            img_cfg = self.settings.get_image_provider(pid)
            if img_cfg is None or not img_cfg.enabled:
                raise AppError(422, "PROVIDER_NOT_CONFIGURED", f"Image provider {pid!r} is not configured.")
            api_key = self.settings.get_image_api_key(pid)
            cover_title = str((runtime_inputs.get(node_id) or {}).get("coverTitle") or cfg.get("coverTitle") or "").strip()
            if "cover" not in in_files:
                raise AppError(422, "INVALID_MEDIA", "The connected cover input has no media artifact.")
            source = next(
                edge["source"] for edge in graph["edges"]
                if edge["target"]["nodeId"] == node_id and edge["target"]["portId"] == "cover"
            )
            artifacts = self._load_artifact_index(task_id)
            src_entry = artifacts.get(
                f"input:{source['portId']}" if source["nodeId"] == "$inputs" else f"{source['nodeId']}:{source['portId']}"
            )
            source_schema = str((src_entry or {}).get("schemaId") or "")
            download_node = next(
                (n for n in graph["nodes"] if n["id"] == source["nodeId"] and n["type"] == "youdub.download"), None
            )
            source_path = Path(in_files["cover"])
            context = []
            if download_node:
                src_nid = download_node["id"]
                if source["portId"] == "video":
                    thumbnail = artifacts.get(f"{src_nid}:cover")
                    if thumbnail and Path(thumbnail["path"]).is_file():
                        source_path = Path(thumbnail["path"])
                        source_schema = str(thumbnail.get("schemaId") or "image/jpeg/v1")
                if not cover_title:
                    dl_outputs = self.db.get_latest_node_outputs(task_id, (src_nid,)).get(src_nid)
                    if dl_outputs:
                        title = dl_outputs.get("metadata", {}).get("title")
                        if title:
                            context.append(title)
            try:
                await asyncio.to_thread(_verify_image_file, source_path)
            except Image.DecompressionBombError as exc:
                raise AppError(422, "INVALID_MEDIA", f"Source image exceeds maximum safe dimensions: {exc}") from exc
            except (OSError, SyntaxError, ValueError) as exc:
                if source_schema.startswith("image/"):
                    raise AppError(422, "INVALID_MEDIA", f"The connected cover image could not be decoded: {exc}") from exc
                frame = work_dir / "source_frame.jpg"
                await asyncio.to_thread(self._extract_cover_frame, source_path, frame)
                source_path = frame
            if not cover_title and "translation" in in_files:
                translation = json.loads(Path(in_files["translation"]).read_text(encoding="utf-8"))
                context.extend(seg["text"] for seg in translation["segments"][:10])

            src_reg = self._register_node_artifacts(task_id, node_id, {"sourceCover": str(source_path)})
            output_path = work_dir / "translated_cover.jpg"
            cover_meta = await translate_cover(
                source_path, output_path, provider=img_cfg, api_key=api_key,
                model=provider.get("model"), proxy_url=self.settings.config.proxy_url,
                target_language=str(cfg.get("targetLanguage") or "zh"), cover_title=cover_title,
                context_excerpt=" ".join(context)[:400], custom_prompt=str(cfg.get("customPrompt") or ""),
                aspect_ratio=str(cfg.get("aspectRatio") or "16:9"), watermark=bool(cfg.get("watermark", False)),
                on_progress=lambda ratio, msg: self._update_step_progress(task_id, node_id, ratio, msg),
                on_log=lambda msg: self.append_log(task_id, msg),
                check_cancel=lambda: self._check_not_cancelled(task_id),
                transport=self.llm_transport,
            )
            source_art = src_reg.get("sourceCover")
            if source_art:
                cover_meta["sourceCover"] = {"id": source_art["id"], "schemaId": source_art["schemaId"]}
            task_cover = self.task_dir(task_id) / "cover.jpg"
            if not task_cover.is_file():
                shutil.copy2(output_path, task_cover)
                self.db.update_task(task_id, cover_path="cover.jpg")
            reg = self._register_node_artifacts(task_id, node_id, {"cover": str(output_path)}, port_schemas=port_schemas)
            return {**reg, "coverMeta": cover_meta}

        # All other stages execute cleanly in isolated ML/media child processes
        has_dubbing = any(
            n["type"] in {"youdub.synthesize", "youdub.mix"} for n in graph["nodes"]
        )
        has_subtitles = any(
            out.get("schemaId") == "application/x-subrip/v1"
            for out in (graph.get("outputs") or [])
        ) or any(
            n["type"] == "youdub.export" and n.get("config", {}).get("renderSubtitles")
            for n in graph["nodes"]
        )
        mix_node = next((n for n in graph["nodes"] if n["type"] == "youdub.mix"), None)
        synth_node = next((n for n in graph["nodes"] if n["type"] == "youdub.synthesize"), None)
        artifact_index = self._load_artifact_index(task_id)
        resolved_provider = dict(provider)
        if operation in _GPU_OPERATIONS and resolved_provider.get("device") in (None, "", "auto"):
            allow_mps = operation != "speech.transcribe/v1" or resolved_provider.get("id") == "qwen_asr"
            avail = [d["id"] for d in self.resources.detect_compute_devices() if d.get("available")]
            chosen: str | None = None
            if (
                operation == "speech.synthesize/v1"
                and resolved_provider.get("id") == "voxcpm"
                and "mlx" in avail
                and self.resources.is_model_ready("voxcpm_mlx")
            ):
                chosen = "mlx"
            if chosen is None:
                chosen = next((d for d in avail if d.startswith("cuda:")), None)
            if chosen is None and allow_mps and "mps" in avail:
                chosen = "mps"
            resolved_provider["device"] = chosen or "cpu"

        spec: dict[str, Any] = {
            "operation": operation,
            "workDir": str(work_dir),
            "config": cfg,
            "provider": resolved_provider,
            "inputFiles": in_files,
            "hasDubbing": has_dubbing,
            "hasSubtitles": has_subtitles,
        }
        if synth_node:
            prefix = f"{synth_node['id']}:speech-"
            speech_keys = sorted(k for k in artifact_index if k.startswith(prefix))
            if speech_keys:
                spec["speechClipPaths"] = [artifact_index[k]["path"] for k in speech_keys]
        if mix_node:
            spec["mixWorkDir"] = str(self.task_dir(task_id) / "nodes" / mix_node["id"])
            adj_prefix = f"{mix_node['id']}:adjusted-"
            adj_keys = sorted(k for k in artifact_index if k.startswith(adj_prefix))
            if adj_keys:
                spec["mixAdjustedPaths"] = [artifact_index[k]["path"] for k in adj_keys]

        if operation in _GPU_OPERATIONS:
            async with self._gpu_lock:
                result = await self._run_stage_subprocess(task_id, node_id, spec)
        else:
            result = await self._run_stage_subprocess(task_id, node_id, spec)

        outputs = dict(result.get("outputs") or {})
        outputs.update(self._register_node_artifacts(task_id, node_id, result.get("artifacts") or {}, port_schemas=port_schemas))
        if result.get("extraArtifacts"):
            self._register_node_artifacts(task_id, node_id, result["extraArtifacts"], port_schemas=port_schemas)
        # Also register individual synthesized speech segments as artifacts for inline audio playback
        if ntype == "youdub.synthesize" and isinstance(outputs.get("speechAudio"), dict):
            extra_paths = {}
            for seg in outputs["speechAudio"].get("segments", []):
                if seg.get("artifactPath"):
                    extra_paths[seg["artifactId"]] = seg["artifactPath"]
            reg = self._register_node_artifacts(task_id, node_id, extra_paths, port_schemas=port_schemas)
            for seg in outputs["speechAudio"].get("segments", []):
                art = reg.get(seg.get("artifactId"))
                if art:
                    seg["audio"] = {"id": art["id"], "schemaId": "audio/wav/v1"}
        return outputs

    async def _execute_task(self, task_id: str) -> None:
        in_flight: dict[asyncio.Task[tuple[str, dict[str, Any]]], str] = {}
        failed_nid: str | None = None
        cancel_event = self._cancel_events.setdefault(task_id, asyncio.Event())
        wake_event = self._wake_events.setdefault(task_id, asyncio.Event())
        if task_id in self._cancel_flags:
            cancel_event.set()
        try:
            task = self.db.update_task(task_id, status="running", message="Starting workflow...")
            self.events.publish("task.updated", {"taskId": task_id, "status": "running"})
            graph = task["graphSnapshot"]
            node_map = {n["id"]: n for n in graph["nodes"]}
            runtime_inputs = task.get("nodeRuntimeInputs") or {}
            node_types = self._node_types()
            _, _, topo = validate_workflow_document(graph, node_types, runtime_inputs)

            deps: dict[str, set[str]] = {nid: set() for nid in topo}
            for edge in graph.get("edges") or []:
                src_nid = (edge.get("source") or {}).get("nodeId")
                tgt_nid = (edge.get("target") or {}).get("nodeId")
                if src_nid and src_nid != "$inputs" and tgt_nid in deps:
                    deps[tgt_nid].add(src_nid)

            async def _run_node(nid: str) -> tuple[str, dict[str, Any]]:
                self._check_not_cancelled(task_id)
                self._update_step_status(task_id, nid, status="running", progress=None, message=f"Running {nid}...")
                self.append_log(task_id, f"Starting step: {nid} ({node_map[nid]['type']})")
                outputs = await self._execute_node(task_id, graph, node_map[nid], runtime_inputs, node_types)
                self._check_not_cancelled(task_id)
                return nid, outputs

            while True:
                self._check_not_cancelled(task_id)
                # Refresh authoritative step statuses from SQLite so concurrent approvals unblock downstream steps.
                current_steps = self.db.get_task(task_id)["steps"]
                step_states: dict[str, str] = {s["id"]: s["status"] for s in current_steps}
                active_nids = set(in_flight.values())
                for nid in active_nids:
                    step_states[nid] = "running"

                for nid in topo:
                    if step_states.get(nid) == "pending" and all(step_states.get(dep) == "completed" for dep in deps[nid]):
                        step_states[nid] = "running"
                        t = asyncio.create_task(_run_node(nid))
                        in_flight[t] = nid

                if not in_flight:
                    if any(status == "awaiting_review" for status in step_states.values()):
                        self.db.update_task(task_id, status="paused", message="Awaiting human review")
                        self.events.publish("task.updated", {"taskId": task_id, "status": "paused"})
                        return
                    break

                wake_event.clear()
                cancel_wait = asyncio.create_task(cancel_event.wait())
                wake_wait = asyncio.create_task(wake_event.wait())
                wait_set: set[asyncio.Task[Any]] = {*in_flight.keys(), cancel_wait, wake_wait}
                try:
                    done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in (cancel_wait, wake_wait):
                        if not waiter.done():
                            waiter.cancel()
                        try:
                            await waiter
                        except asyncio.CancelledError:
                            pass

                if cancel_wait in done or task_id in self._cancel_flags:
                    raise TaskCancelledError("Task cancelled by user.")

                # Persist all succeeded nodes in this batch before propagating any sibling failure.
                succeeded_nodes: list[tuple[str, dict[str, Any]]] = []
                first_failure: tuple[str, BaseException] | None = None
                for finished in done:
                    if finished not in in_flight:
                        continue
                    nid = in_flight.pop(finished)
                    try:
                        _, outputs = finished.result()
                    except BaseException as exc:
                        if first_failure is None:
                            first_failure = (nid, exc)
                        continue
                    succeeded_nodes.append((nid, outputs))

                for nid, outputs in succeeded_nodes:
                    self._check_not_cancelled(task_id)
                    node = node_map[nid]
                    unmatched_ids = _unmatched_transcript_ids(outputs)
                    auto_continue = bool(node.get("autoContinue", True)) and not unmatched_ids
                    self.db.add_node_result(
                        task_id,
                        nid,
                        source="computed",
                        outputs=outputs,
                        approved=auto_continue,
                    )
                    if not auto_continue:
                        review_msg = (
                            f"Unmatched source subtitles ({len(unmatched_ids)})"
                            if unmatched_ids
                            else "Awaiting review"
                        )
                        self._update_step_status(
                            task_id,
                            nid,
                            status="awaiting_review",
                            progress=1.0,
                            message=review_msg,
                        )
                        if unmatched_ids:
                            self.append_log(
                                task_id,
                                f"Paused at step '{nid}' for human review: {len(unmatched_ids)} translated cue(s) "
                                f"had no overlapping source subtitle ({_format_unmatched_ids(unmatched_ids)}).",
                            )
                        else:
                            self.append_log(task_id, f"Paused at step '{nid}' for human review.")
                    else:
                        self._update_step_status(task_id, nid, status="completed", progress=1.0, message="Done")
                        self.append_log(task_id, f"Completed step: {nid}")

                if first_failure is not None:
                    failed_nid, exc = first_failure
                    raise exc

            final_outputs = self._build_final_task_outputs(task_id, graph)
            self.db.update_task(task_id, status="succeeded", outputs=final_outputs, message="Completed")
            self.append_log(task_id, "Workflow finished successfully.")
            self.events.publish("task.updated", {"taskId": task_id, "status": "succeeded"})
        except TaskCancelledError:
            for sibling in list(in_flight):
                sibling.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
            task = self.db.get_task(task_id)
            steps = [
                {
                    **s,
                    "status": "cancelled"
                    if s["status"] in {"running", "waiting", "pending", "awaiting_review"}
                    else s["status"],
                }
                for s in task["steps"]
            ]
            self.db.update_task(task_id, status="cancelled", steps=steps, message="Cancelled")
            self.append_log(task_id, "Task cancelled.")
            self.events.publish("task.updated", {"taskId": task_id, "status": "cancelled"})
        except Exception as exc:
            for sibling in list(in_flight):
                sibling.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
            err_msg = exc.message if isinstance(exc, AppError) else str(exc)
            err_code = exc.code if isinstance(exc, AppError) else "TASK_FAILED"
            task = self.db.get_task(task_id)
            steps = [
                {**s, "status": "failed", "error": {"code": err_code, "message": err_msg}}
                if (failed_nid is not None and s["id"] == failed_nid)
                or (failed_nid is None and s["status"] in {"running", "waiting"})
                else ({**s, "status": "pending", "message": None, "progress": None} if s["status"] == "running" else s)
                for s in task["steps"]
            ]
            self.db.update_task(
                task_id,
                status="failed",
                steps=steps,
                message=err_msg,
                error={"code": err_code, "message": err_msg},
            )
            self.append_log(task_id, f"ERROR [{err_code}]: {err_msg}")
            self.events.publish("task.updated", {"taskId": task_id, "status": "failed"})
        finally:
            self._cancel_flags.discard(task_id)
            self._cancel_events.pop(task_id, None)
            self._wake_events.pop(task_id, None)
            self._active_runs.pop(task_id, None)
