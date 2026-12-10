"""Safe YouTube/Bilibili URL validation and yt-dlp media downloads."""

from __future__ import annotations

import html
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from ..v1.errors import ApiError
from .errors import AppError

_ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "bilibili.com",
    "www.bilibili.com",
    "m.bilibili.com",
    "b23.tv",
}
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,32}$")
_THUMBNAIL_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
_TEMP_SUFFIXES = {".part", ".ytdl", ".temp"}
_BILIBILI_VIDEO_RE = re.compile(r"^/video/((?:BV[A-Za-z0-9]+|av\d+))/?$", re.IGNORECASE)
_SABR_OR_FORMAT_TOKENS = (
    "sabr-only",
    "sabr streaming",
    "po token",
    "only images are available",
    "no video formats found",
    "requested format is not available",
    "n challenge solving failed",
    "signature extraction failed",
)


def _is_youtube_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def _youtube_fallback_clients(*, has_cookies: bool) -> list[str]:
    """Choose yt-dlp fallback player clients that avoid YouTube SABR-only web experiments."""
    return ["tv_embedded", "web_safari", "web"] if has_cookies else ["android_vr", "tv_embedded", "web_safari"]


def _is_sabr_or_format_error(exc: Exception) -> bool:
    msg = (str(exc) or "").lower()
    return any(token in msg for token in _SABR_OR_FORMAT_TOKENS)


def _cleanup_partial_downloads(work_dir: Path) -> None:
    for item in list(work_dir.iterdir()):
        if item.is_file() and (item.name.startswith("source.") or item.name in {"cover.jpg", "cover.jpg.temp"}):
            item.unlink(missing_ok=True)


def _check_public_host(hostname: str) -> None:
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        addr = None
    if addr is not None:
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            raise AppError(422, "INVALID_VIDEO_URL", f"Private or loopback targets are not allowed: {hostname}")
        return
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        raw_ip = info[4][0]
        try:
            resolved = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if resolved.is_private or resolved.is_loopback or resolved.is_link_local or resolved.is_reserved:
            raise AppError(422, "INVALID_VIDEO_URL", f"Blocked redirect or target resolving to private IP: {hostname}")


def video_url(raw: str) -> str:
    """Validate and canonicalize a YouTube or Bilibili single-video URL."""
    text = raw.strip()
    if not text:
        raise AppError(422, "INVALID_VIDEO_URL", "Video URL cannot be empty.")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        raise AppError(422, "INVALID_VIDEO_URL", "Only clean HTTP/HTTPS YouTube or Bilibili URLs are supported.")
    if parsed.port is not None:
        raise AppError(422, "INVALID_VIDEO_URL", "Custom ports are not allowed on video URLs.")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in _ALLOWED_HOSTS:
        raise AppError(422, "INVALID_VIDEO_URL", f"Unsupported video host: {host or '<empty>'}")

    if host == "youtu.be":
        video_id = parsed.path.lstrip("/").split("/", 1)[0]
        if not _YOUTUBE_ID_RE.match(video_id):
            raise AppError(422, "INVALID_VIDEO_URL", "Invalid youtu.be video link.")
        return f"https://www.youtube.com/watch?v={video_id}"

    if host.endswith("youtube.com"):
        if parsed.path.startswith("/playlist"):
            raise AppError(422, "INVALID_VIDEO_URL", "Playlist URLs are not supported; paste a single video link.")
        if parsed.path.startswith("/shorts/"):
            video_id = parsed.path[len("/shorts/") :].split("/", 1)[0]
            if not _YOUTUBE_ID_RE.match(video_id):
                raise AppError(422, "INVALID_VIDEO_URL", "Invalid YouTube Shorts link.")
            return f"https://www.youtube.com/watch?v={video_id}"
        if parsed.path == "/watch":
            params = urllib.parse.parse_qs(parsed.query)
            video_id = (params.get("v") or [""])[0]
            if not _YOUTUBE_ID_RE.match(video_id):
                raise AppError(422, "INVALID_VIDEO_URL", "Invalid YouTube watch URL.")
            return f"https://www.youtube.com/watch?v={video_id}"
        raise AppError(422, "INVALID_VIDEO_URL", "Unsupported YouTube URL path.")

    if host == "b23.tv":
        code = parsed.path.lstrip("/").split("/", 1)[0]
        if not code:
            raise AppError(422, "INVALID_VIDEO_URL", "Invalid b23.tv short link.")
        return f"https://b23.tv/{code}"

    # Bilibili desktop / mobile video links
    path = parsed.path
    if not _BILIBILI_VIDEO_RE.match(path):
        raise AppError(422, "INVALID_VIDEO_URL", "Expected a Bilibili /video/BV... or /video/av... link.")
    params = urllib.parse.parse_qs(parsed.query)
    part = (params.get("p") or [None])[0]
    canonical = f"https://www.bilibili.com{path.rstrip('/')}/"
    if part and part.isdigit():
        canonical = f"{canonical}?p={part}"
    return canonical


class SafeRedirectHandler(HTTPRedirectHandler):
    """Prevents redirects to non-allowed or private-network hosts when resolving b23.tv links."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validated = video_url(newurl)
        host = urllib.parse.urlsplit(validated).hostname or ""
        _check_public_host(host)
        return super().redirect_request(req, fp, code, msg, headers, validated)


def _validate_proxy_port(proxy_port: Any) -> int:
    if proxy_port in (None, ""):
        return 0
    if isinstance(proxy_port, bool) or not isinstance(proxy_port, int):
        raise AppError(422, "INVALID_CONFIG", "proxyPort must be an integer between 0 and 65535.")
    if proxy_port < 0 or proxy_port > 65535:
        raise AppError(422, "INVALID_CONFIG", "proxyPort must be between 0 and 65535.")
    return proxy_port


def _resolve_proxy(*, proxy_port: Any = 0, proxy_url: str = "") -> str:
    port = _validate_proxy_port(proxy_port)
    if port > 0:
        return f"http://127.0.0.1:{port}"
    return proxy_url.strip()


def _resolve_short_link(url: str, proxy: str) -> str:
    if urllib.parse.urlsplit(url).hostname != "b23.tv":
        return url
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    opener = build_opener(ProxyHandler(proxies), SafeRedirectHandler())
    with opener.open(url, timeout=15) as response:
        resolved = getattr(response, "url", "") or url
    return video_url(resolved)


def _resolve_js_runtimes() -> dict[str, dict[str, str]]:
    """Discover JS runtimes (explicit YOUDUB_NODE_PATH first, then PATH fallback) for yt-dlp EJS."""
    runtimes: dict[str, dict[str, str]] = {}
    env_node = os.getenv("YOUDUB_NODE_PATH", "").strip()
    if env_node and Path(env_node).is_file():
        runtimes["node"] = {"path": str(Path(env_node).resolve())}
    for runtime_name, binary in (("deno", "deno"), ("node", "node"), ("bun", "bun"), ("quickjs", "qjs")):
        if runtime_name in runtimes:
            continue
        found = shutil.which(binary)
        if found and Path(found).is_file():
            runtimes[runtime_name] = {"path": str(Path(found).resolve())}
    return runtimes


def _classify_download_error(exc: Exception, *, has_cookies: bool) -> AppError | None:
    """Map recognizable yt-dlp DownloadError failures to actionable AppError codes while keeping raw text."""
    raw_msg = str(exc).strip() or "Video download failed."
    msg = raw_msg.lower()
    if any(
        token in msg
        for token in (
            "sign in to confirm you",
            "not a bot",
            "use --cookies",
            "confirm your age",
            "login required",
            "members-only",
            "cookies are no longer valid",
            "cookies have been rotated",
        )
    ):
        expired = has_cookies or "cookies are no longer valid" in msg or "cookies have been rotated" in msg
        return AppError(422, "YOUTUBE_COOKIES_EXPIRED" if expired else "YOUTUBE_COOKIES_REQUIRED", raw_msg)
    if any(token in msg for token in _SABR_OR_FORMAT_TOKENS):
        return AppError(502, "DOWNLOAD_NO_FORMATS", raw_msg)
    if any(
        token in msg
        for token in (
            "video unavailable",
            "this video is unavailable",
            "private video",
            "this video is private",
            "this video has been removed",
            "no longer available",
            "not available in your country",
            "not made this video available",
            "geo-restricted",
            "account associated with this video has been terminated",
        )
    ):
        return AppError(404, "VIDEO_UNAVAILABLE", raw_msg)
    if any(
        token in msg
        for token in (
            "unable to download webpage",
            "cannot connect to proxy",
            "proxy error",
            "timed out",
            "connection reset",
            "connection refused",
            "getaddrinfo",
            "name resolution",
            "ssl:",
            "http error 429",
            "too many requests",
        )
    ):
        return AppError(502, "DOWNLOAD_NETWORK_ERROR", raw_msg)
    return None


def download_video(
    raw_url: str,
    work_dir: Path,
    *,
    proxy_port: Any = 0,
    proxy_url: str = "",
    ffmpeg_location: str | None = None,
    cookiefile: str | None = None,
    check_cancel: Callable[[], None] | None = None,
    progress: Callable[[float | None, str], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Download a validated YouTube or Bilibili video using yt-dlp."""
    return _download_media(
        raw_url, work_dir, audio_only=False, proxy_port=proxy_port, proxy_url=proxy_url,
        ffmpeg_location=ffmpeg_location, cookiefile=cookiefile, check_cancel=check_cancel, progress=progress,
    )


def download_audio(
    raw_url: str,
    work_dir: Path,
    *,
    proxy_port: Any = 0,
    proxy_url: str = "",
    ffmpeg_location: str | None = None,
    cookiefile: str | None = None,
    check_cancel: Callable[[], None] | None = None,
    progress: Callable[[float | None, str], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Download the best available audio from a validated YouTube or Bilibili URL."""
    return _download_media(
        raw_url, work_dir, audio_only=True, proxy_port=proxy_port, proxy_url=proxy_url,
        ffmpeg_location=ffmpeg_location, cookiefile=cookiefile, check_cancel=check_cancel, progress=progress,
    )


def _find_downloaded_audio(candidate: Path, work_dir: Path) -> Path:
    def complete(path: Path) -> bool:
        return path.suffix not in _TEMP_SUFFIXES and path.is_file() and path.stat().st_size > 0

    if complete(candidate):
        return candidate
    for path in sorted(work_dir.glob("source.*")):
        if complete(path):
            return path
    raise AppError(502, "DOWNLOAD_FAILED", "yt-dlp did not produce a downloaded audio file.")


def _save_thumbnail(work_dir: Path, downloaded_path: Path, ffmpeg_exec: str) -> Path | None:
    cover = work_dir / "cover.jpg"
    temporary = work_dir / "cover.jpg.temp"
    for thumbnail in sorted(work_dir.glob("source.*")):
        if (
            thumbnail.suffix.lower() not in _THUMBNAIL_SUFFIXES
            or _TEMP_SUFFIXES.intersection(thumbnail.suffixes)
            or not thumbnail.is_file()
            or thumbnail.resolve() == downloaded_path.resolve()
        ):
            continue
        try:
            converted = False
            try:
                from PIL import Image, ImageOps

                with Image.open(thumbnail) as image:
                    ImageOps.exif_transpose(image).convert("RGB").save(temporary, format="JPEG", quality=95)
                converted = temporary.is_file() and temporary.stat().st_size > 0
            except Exception:
                converted = False
            if not converted:
                proc = subprocess.run(
                    [ffmpeg_exec, "-hide_banner", "-loglevel", "error", "-y", "-i", str(thumbnail), "-frames:v", "1", "-f", "mjpeg", str(temporary)],
                    capture_output=True,
                    timeout=15,
                )
                if proc.returncode != 0 or not temporary.is_file() or temporary.stat().st_size == 0:
                    continue
            os.replace(temporary, cover)
        except Exception:
            # A missing codec or unreadable thumbnail must not discard a completed video.
            continue
        finally:
            temporary.unlink(missing_ok=True)
            if thumbnail.resolve() != cover.resolve():
                thumbnail.unlink(missing_ok=True)
        return cover
    return None


def _download_media(
    raw_url: str,
    work_dir: Path,
    *,
    audio_only: bool,
    proxy_port: Any,
    proxy_url: str,
    ffmpeg_location: str | None,
    cookiefile: str | None,
    check_cancel: Callable[[], None] | None,
    progress: Callable[[float | None, str], None] | None,
) -> tuple[Path, dict[str, Any]]:
    import yt_dlp
    from ..config import ffmpeg_binary

    target_url = video_url(raw_url)
    proxy = _resolve_proxy(proxy_port=proxy_port, proxy_url=proxy_url)
    media_type = "audio" if audio_only else "video"

    def _cancel_guard() -> None:
        if check_cancel is not None:
            check_cancel()

    _cancel_guard()
    target_url = _resolve_short_link(target_url, proxy)

    work_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_exec = ffmpeg_location or ffmpeg_binary()
    ffmpeg_dir = str(Path(ffmpeg_exec).parent) if Path(ffmpeg_exec).is_file() else (shutil.which(ffmpeg_exec) and str(Path(shutil.which(ffmpeg_exec) or "").parent))

    def _hook(status: dict[str, Any]) -> None:
        _cancel_guard()
        if progress is None:
            return
        total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
        downloaded = status.get("downloaded_bytes") or 0
        ratio = min(0.99, downloaded / total) if total > 0 else None
        state = status.get("status", "")
        if state == "downloading":
            pct = f" ({ratio * 100:.1f}%)" if ratio is not None else ""
            progress(ratio, f"Downloading source {media_type}{pct}")
        elif state == "finished":
            progress(0.99, f"Finalizing downloaded {media_type}")

    options: dict[str, Any] = {
        "outtmpl": str(work_dir / "source.%(ext)s"),
        "format": "bestaudio/best" if audio_only else "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "noplaylist": True,
        "retries": 0,
        "ignoreerrors": False,
        "quiet": True,
        "no_warnings": True,
        "proxy": proxy,
        "progress_hooks": [_hook],
        "match_filter": lambda info_dict: (
            "Live streams are not supported" if info_dict.get("is_live") else None
        ),
    }
    if not audio_only:
        options["merge_output_format"] = "mp4"
        options["writethumbnail"] = True
    if ffmpeg_dir:
        options["ffmpeg_location"] = ffmpeg_dir
    if cookiefile:
        cookie_path = Path(cookiefile).resolve()
        if cookie_path.is_file():
            options["cookiefile"] = str(cookie_path)
    js_runtimes = _resolve_js_runtimes()
    if js_runtimes:
        options["js_runtimes"] = js_runtimes
    has_cookiefile = bool(options.get("cookiefile"))

    def _run_download(ydl_options: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
        with yt_dlp.YoutubeDL(ydl_options) as ydl:
            info = ydl.extract_info(target_url, download=True)
            if not isinstance(info, dict):
                raise ApiError(502, "UNSUPPORTED_MEDIA", "Live streams or empty responses are not supported.", stage="download")
            candidate = Path(ydl.prepare_filename(info))
            if audio_only:
                downloaded_path = _find_downloaded_audio(candidate, work_dir)
            else:
                mp4_candidate = candidate.with_suffix(".mp4")
                downloaded_path = mp4_candidate if mp4_candidate.is_file() else candidate
                if not downloaded_path.is_file() or downloaded_path.stat().st_size == 0:
                    matches = sorted(
                        path for path in work_dir.glob("source.*")
                        if path.suffix.lower() not in _THUMBNAIL_SUFFIXES
                        and not _TEMP_SUFFIXES.intersection(path.suffixes)
                        and path.is_file() and path.stat().st_size > 0
                    )
                    if not matches:
                        raise AppError(502, "DOWNLOAD_FAILED", "yt-dlp did not produce a downloaded video file.")
                    downloaded_path = matches[0]
            meta = {
                "title": info.get("title") or downloaded_path.stem,
                "sourceUrl": target_url,
                "duration": info.get("duration"),
            }
            if not audio_only:
                cover = _save_thumbnail(work_dir, downloaded_path, ffmpeg_exec)
                if cover is not None:
                    meta["coverPath"] = str(cover)
            return downloaded_path, meta

    try:
        try:
            return _run_download(options)
        except yt_dlp.utils.DownloadError as first_exc:
            if not (_is_youtube_url(target_url) and _is_sabr_or_format_error(first_exc)):
                raise
            _cancel_guard()
            _cleanup_partial_downloads(work_dir)
            fallback_options = {
                **options,
                "extractor_args": {"youtube": {"player_client": _youtube_fallback_clients(has_cookies=has_cookiefile)}},
            }
            if progress is not None:
                progress(None, f"Retrying source {media_type} download with fallback client")
            return _run_download(fallback_options)
    except BaseException as exc:
        # Never leave half-downloaded files when aborted or rejected cleanly.
        _cleanup_partial_downloads(work_dir)
        if isinstance(exc, yt_dlp.utils.RejectedVideoReached):
            raise AppError(422, "UNSUPPORTED_MEDIA", str(exc) or "Live streams are not supported.") from exc
        if isinstance(exc, yt_dlp.utils.DownloadError):
            classified = _classify_download_error(exc, has_cookies=has_cookiefile)
            if classified is not None:
                raise classified from exc
        raise


_SUBTITLE_LANG_PREFERENCES: dict[str, tuple[str, ...]] = {
    "zh": ("zh-Hans", "zh-CN", "zh-SG", "zh", "zh-Hant", "zh-TW", "zh-HK"),
    "en": ("en", "en-orig", "en-US", "en-GB"),
    "ja": ("ja", "ja-orig", "ja-JP"),
}
_SUBTITLE_TIMING_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[,.](\d{3})(?:\s+.*)?$"
)
_INLINE_TAG_RE = re.compile(r"<[^>]+>")


def _select_subtitle_lang(available: dict[str, Any] | None, preferred: str) -> str | None:
    """Pick the best matching subtitle track key for a canonical language code."""
    if not isinstance(available, dict) or not available:
        return None
    clean = preferred.strip()
    if not clean:
        return None
    by_lower = {str(key).lower(): str(key) for key in available.keys()}
    for candidate in _SUBTITLE_LANG_PREFERENCES.get(clean.lower(), (clean,)):
        matched = by_lower.get(candidate.lower())
        if matched is not None:
            return matched
    prefix = f"{clean.lower()}-"
    for key in sorted(available.keys(), key=str):
        if str(key).lower().startswith(prefix):
            return str(key)
    return None


def _subtitle_ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int:
    return ((int(hours or 0) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def _format_srt_ms(ms: int) -> str:
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_subtitle_cues(raw_text: str) -> list[dict[str, Any]]:
    """Parse SRT or WebVTT text into clean, monotonic, non-overlapping cues."""
    normalized = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", normalized.strip())
    raw_cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        head = lines[0].upper()
        if head.startswith("WEBVTT") or head.startswith("NOTE") or head.startswith("STYLE") or head.startswith("REGION"):
            continue
        timing_idx = next((idx for idx, line in enumerate(lines) if _SUBTITLE_TIMING_RE.match(line)), None)
        if timing_idx is None or timing_idx + 1 >= len(lines):
            continue
        match = _SUBTITLE_TIMING_RE.match(lines[timing_idx])
        assert match is not None
        start_ms = _subtitle_ms(*match.groups()[:4])
        end_ms = _subtitle_ms(*match.groups()[4:])
        if end_ms <= start_ms:
            continue
        cleaned_lines: list[str] = []
        for line in lines[timing_idx + 1 :]:
            text_line = html.unescape(_INLINE_TAG_RE.sub("", line)).strip()
            text_line = " ".join(text_line.split())
            if text_line and (not cleaned_lines or cleaned_lines[-1] != text_line):
                cleaned_lines.append(text_line)
        text = " ".join(cleaned_lines).strip()
        if not text:
            continue
        raw_cues.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})

    # Deduplicate rolling auto-caption lines against raw unmodified context and resolve overlaps cleanly.
    cues: list[dict[str, Any]] = []
    prev_raw_text = ""
    prev_raw_end_ms = 0
    for cue in raw_cues:
        raw_text = cue["text"]
        text = raw_text
        start_ms = cue["start_ms"]
        end_ms = cue["end_ms"]
        if cues:
            prev = cues[-1]
            # YouTube auto-captions often repeat or extend the previous raw caption across adjacent cues.
            if raw_text == prev_raw_text and start_ms <= prev_raw_end_ms + 150:
                prev["end_ms"] = max(prev["end_ms"], end_ms)
                prev_raw_end_ms = max(prev_raw_end_ms, end_ms)
                continue
            if prev_raw_text and raw_text.startswith(prev_raw_text + " ") and start_ms <= prev_raw_end_ms + 150:
                suffix = raw_text[len(prev_raw_text) :].strip()
                if suffix:
                    text = suffix
            if start_ms < prev["end_ms"]:
                start_ms = prev["end_ms"]
            if end_ms <= start_ms:
                prev_raw_text = raw_text
                prev_raw_end_ms = max(prev_raw_end_ms, end_ms)
                continue
        cues.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})
        prev_raw_text = raw_text
        prev_raw_end_ms = end_ms

    if not cues:
        raise AppError(422, "INVALID_SUBTITLES", "Downloaded subtitle track contains no valid cues.")
    return cues


def write_cues_as_srt(cues: list[dict[str, Any]], destination: Path) -> Path:
    blocks = [
        f"{index}\n{_format_srt_ms(cue['start_ms'])} --> {_format_srt_ms(cue['end_ms'])}\n{cue['text']}\n"
        for index, cue in enumerate(cues, start=1)
    ]
    destination.write_text("\n".join(blocks), encoding="utf-8", newline="\n")
    return destination


def _find_downloaded_subtitle_file(work_dir: Path, lang_code: str) -> Path | None:
    prefix = f"subs.{lang_code}."
    candidates = [
        path
        for path in sorted(work_dir.glob("subs.*"))
        if path.is_file()
        and path.stat().st_size > 0
        and path.suffix.lower() in {".srt", ".vtt"}
        and path.name.lower().startswith(prefix.lower())
    ]
    for preferred_ext in (".srt", ".vtt"):
        for path in candidates:
            if path.suffix.lower() == preferred_ext:
                return path
    return candidates[0] if candidates else None


def download_subtitles(
    raw_url: str,
    work_dir: Path,
    *,
    source_language: str = "en",
    target_language: str = "",
    include_auto: bool = False,
    proxy_port: Any = 0,
    proxy_url: str = "",
    cookiefile: str | None = None,
    check_cancel: Callable[[], None] | None = None,
    progress: Callable[[float | None, str], None] | None = None,
) -> dict[str, Any]:
    """Download original (and optional translated) subtitles from a validated YouTube/Bilibili URL."""
    import yt_dlp

    target_url = video_url(raw_url)
    proxy = _resolve_proxy(proxy_port=proxy_port, proxy_url=proxy_url)

    def _cancel_guard() -> None:
        if check_cancel is not None:
            check_cancel()

    _cancel_guard()
    target_url = _resolve_short_link(target_url, proxy)
    work_dir.mkdir(parents=True, exist_ok=True)

    base_opts: dict[str, Any] = {
        "outtmpl": str(work_dir / "subs.%(ext)s"),
        "skip_download": True,
        "noplaylist": True,
        "retries": 0,
        "ignoreerrors": False,
        "quiet": True,
        "no_warnings": True,
        "proxy": proxy,
    }
    if cookiefile:
        cookie_path = Path(cookiefile).resolve()
        if cookie_path.is_file():
            base_opts["cookiefile"] = str(cookie_path)
    js_runtimes = _resolve_js_runtimes()
    if js_runtimes:
        base_opts["js_runtimes"] = js_runtimes
    has_cookiefile = bool(base_opts.get("cookiefile"))

    clean_source = str(source_language or "en").strip()
    clean_target = str(target_language or "").strip()
    if clean_target.lower() == "none":
        clean_target = ""

    def _pick_track(info: dict[str, Any], lang: str, label: str) -> tuple[str, bool]:
        manual = info.get("subtitles") or {}
        auto = info.get("automatic_captions") or {}
        found = _select_subtitle_lang(manual, lang)
        if found is not None:
            return found, False
        if include_auto:
            found_auto = _select_subtitle_lang(auto, lang)
            if found_auto is not None:
                return found_auto, True
        manual_langs = sorted(manual.keys())[:10]
        auto_langs = sorted(auto.keys())[:10]
        hint_parts = []
        if manual_langs:
            hint_parts.append(f"available manual subtitles: {', '.join(manual_langs)}")
        if auto_langs and not include_auto:
            hint_parts.append("auto-generated captions exist (enable 'Include auto captions' to allow fallback)")
        hint = f" ({'; '.join(hint_parts)})" if hint_parts else " (no subtitles available on this video)"
        raise AppError(404, "SUBTITLES_NOT_FOUND", f"No {label} subtitles found for language {lang!r}{hint}.")

    try:
        if progress is not None:
            progress(0.1, "Checking available video subtitles")
        with yt_dlp.YoutubeDL(base_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
        if not isinstance(info, dict):
            raise AppError(502, "DOWNLOAD_FAILED", "Could not inspect subtitle tracks for this video.")
        _cancel_guard()

        src_code, src_is_auto = _pick_track(info, clean_source, "source")
        tgt_code: str | None = None
        tgt_is_auto = False
        if clean_target:
            tgt_code, tgt_is_auto = _pick_track(info, clean_target, "translated")

        requested_langs = [src_code]
        if tgt_code and tgt_code not in requested_langs:
            requested_langs.append(tgt_code)

        dl_opts = {
            **base_opts,
            "writesubtitles": (not src_is_auto) or (bool(tgt_code) and not tgt_is_auto),
            "writeautomaticsub": src_is_auto or tgt_is_auto,
            "subtitleslangs": requested_langs,
            "subtitlesformat": "srt/vtt/best",
        }
        if progress is not None:
            progress(0.4, f"Downloading subtitles ({', '.join(requested_langs)})")
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            ydl.extract_info(target_url, download=True)
        _cancel_guard()

        src_raw_path = _find_downloaded_subtitle_file(work_dir, src_code)
        if src_raw_path is None:
            raise AppError(502, "DOWNLOAD_FAILED", f"yt-dlp did not write source subtitle track {src_code!r}.")
        source_cues = parse_subtitle_cues(src_raw_path.read_text(encoding="utf-8", errors="replace"))
        source_srt = write_cues_as_srt(source_cues, work_dir / "source.srt")

        target_cues: list[dict[str, Any]] | None = None
        translated_srt: Path | None = None
        if tgt_code is not None:
            tgt_raw_path = _find_downloaded_subtitle_file(work_dir, tgt_code)
            if tgt_raw_path is None:
                raise AppError(502, "DOWNLOAD_FAILED", f"yt-dlp did not write translated subtitle track {tgt_code!r}.")
            target_cues = parse_subtitle_cues(tgt_raw_path.read_text(encoding="utf-8", errors="replace"))
            translated_srt = write_cues_as_srt(target_cues, work_dir / "translated.srt")

        if progress is not None:
            progress(1.0, "Subtitles are ready")
        return {
            "sourceSrtPath": str(source_srt),
            "sourceCues": source_cues,
            "sourceLangCode": src_code,
            "sourceIsAuto": src_is_auto,
            "translatedSrtPath": str(translated_srt) if translated_srt else None,
            "targetCues": target_cues,
            "targetLangCode": tgt_code,
            "targetIsAuto": tgt_is_auto,
            "metadata": {
                "title": info.get("title") or "",
                "sourceUrl": target_url,
                "duration": info.get("duration"),
            },
        }
    except yt_dlp.utils.DownloadError as exc:
        classified = _classify_download_error(exc, has_cookies=has_cookiefile)
        if classified is not None:
            raise classified from exc
        raise
