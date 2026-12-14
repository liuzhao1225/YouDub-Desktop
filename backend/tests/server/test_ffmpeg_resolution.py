from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.app.server.api import create_app
from backend.app.server.events import EventHub
from backend.app.server.resources import DownloadProgressState, ResourceManager
from backend.app.server.settings import SettingsStore


def _pair(directory, suffix=""):
    directory.mkdir(parents=True, exist_ok=True)
    paths = directory / f"ffmpeg{suffix}", directory / f"ffprobe{suffix}"
    for path in paths:
        path.touch()
    return tuple(str(path.resolve()) for path in paths)


@pytest.fixture
def manager(tmp_path, monkeypatch):
    settings = SettingsStore(config_dir=tmp_path / "cfg")
    settings.configure_data_dir(str(tmp_path / "data"))
    rm = ResourceManager(settings, EventHub())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setattr("backend.app.server.resources.shutil.which", lambda name: None)
    monkeypatch.setattr(rm, "_verify_executable", Mock(return_value=True))
    return rm


def test_macos_gui_search_without_path_and_legacy_precedence(manager, tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "darwin")
    assert manager._system_ffmpeg_dirs() == [Path(p) for p in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")]
    homebrew = tmp_path / "homebrew/bin"
    ports = tmp_path / "opt/local/bin"
    first = _pair(homebrew)
    second = _pair(ports)
    monkeypatch.setattr(manager, "_system_ffmpeg_dirs", lambda: [homebrew, ports])
    manager._verify_executable.side_effect = lambda path, args: args == ["-version"] and path != first[1]
    assert manager.resolve_ffmpeg_with_source() == (*second, "system")

    legacy = _pair(tmp_path / "Library/Application Support/YouDub/runtime/ffmpeg")
    manager.invalidate_probe_cache()
    assert manager.resolve_ffmpeg_with_source() == (*legacy, "managed")


def test_windows_gui_rejects_static_and_finds_shared_build(manager, tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("ProgramData", str(tmp_path / "ProgramData"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    links, scoop, chocolatey, standalone, program_files = manager._system_ffmpeg_dirs()
    assert links == tmp_path / "local/Microsoft/WinGet/Links"
    assert scoop == tmp_path / "scoop/shims"
    assert chocolatey == tmp_path / "ProgramData/chocolatey/bin"
    assert standalone == Path(r"C:\ffmpeg\bin")
    assert program_files == tmp_path / "Program Files/ffmpeg/bin"
    _pair(links, ".exe")
    shared = _pair(scoop, ".exe")
    (scoop / "avcodec-63.dll").touch()
    assert manager.resolve_ffmpeg_with_source() == (*shared, "system")
    assert manager._verify_executable.call_count == 2


def test_overrides_managed_path_and_missing(manager, tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    assert manager._system_ffmpeg_dirs() == [Path("/usr/local/bin"), Path("/usr/bin")]
    monkeypatch.setattr(manager, "_system_ffmpeg_dirs", lambda: [])
    assert manager.resolve_ffmpeg_with_source() == (None, None, "missing")
    system = _pair(tmp_path / "bin")
    monkeypatch.setattr("shutil.which", lambda name: str(tmp_path / "bin" / name))
    assert manager.resolve_ffmpeg_with_source() == (*system, "system")

    managed = _pair(tmp_path / "data/runtime/ffmpeg/bundle/bin")
    manager.invalidate_probe_cache()
    assert manager.resolve_ffmpeg_with_source() == (*managed, "managed")
    env = _pair(tmp_path / "env")
    monkeypatch.setenv("FFPROBE_PATH", env[1])
    assert manager.resolve_ffmpeg_with_source() == (*env, "custom")
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "env"))
    monkeypatch.setenv("FFPROBE_PATH", system[1])
    assert manager.resolve_ffmpeg_with_source() == (env[0], system[1], "custom")

    custom = _pair(tmp_path / "custom")
    manager.settings.update_general(ffmpeg_path=custom[0])
    assert manager.resolve_ffmpeg_with_source() == (*custom, "custom")
    child = manager.child_process_env()
    assert (child["FFMPEG_PATH"], child["FFPROBE_PATH"]) == custom
    assert child["PATH"].startswith(str(tmp_path / "custom"))


def test_settings_persist_validate_and_refresh_inventory(tmp_path, monkeypatch):
    app = create_app(config_dir=tmp_path / "cfg")
    rm = app.state.resources
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setenv("YOUDUB_PACKAGED", "1")
    monkeypatch.delenv("YOUDUB_COMPUTE_PYTHON", raising=False)
    monkeypatch.setattr(rm, "_verify_executable", lambda exe, args: args == ["-version"])
    custom = tmp_path / "custom path"
    pair = _pair(custom)
    with TestClient(app) as client:
        assert client.get("/api/settings").json()["ffmpeg_path"] == ""
        client.patch("/api/settings", json={"data_dir": str(tmp_path / "data")}).raise_for_status()
        rm._state.status = "failed"
        rm._state.error = "download failed"
        rm._state.environment["ffmpeg"] = DownloadProgressState(status="failed", error="download failed")
        managed = _pair(tmp_path / "data/runtime/ffmpeg")
        for path, source, binaries in [(str(custom), "custom", pair), (pair[0], "custom", pair), ("", "managed", managed)]:
            response = client.put("/api/settings", json={"ffmpeg_path": f" {path} "})
            assert response.json()["ffmpeg_path"] == path
            assert SettingsStore(config_dir=tmp_path / "cfg").config.ffmpeg_path == path
            inventory = client.get("/api/resources").json()
            assert inventory["ffmpegPath"] == path
            assert inventory["resources"]["error"] is None
            for entries in (inventory["environment"], inventory["entries"], inventory["resources"]["entries"]):
                row = next(item for item in entries if item["id"] == "ffmpeg")
                assert (row["source"], row["status"], row["detail"]) == (source, "ready", binaries[0])
            assert rm.resolve_ffmpeg() == binaries
            assert rm.compute_python() is None

        Path(pair[1]).unlink()
        response = client.patch("/api/settings", json={"ffmpeg_path": str(custom)})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_FFMPEG_PATH"
        assert client.get("/api/settings").json()["ffmpeg_path"] == ""
