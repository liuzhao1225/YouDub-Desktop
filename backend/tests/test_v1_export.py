from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from backend.app.config import ffmpeg_binary
from backend.app.v1 import export, media
from backend.app.v1.subtitles import format_srt_ms
from backend.app.v1.contracts import TaskConfig
from backend.app.v1.errors import ApiError, OperationCancelledError
from backend.app.v1.steps import StageContext


@pytest.fixture
def context(tmp_path):
    root = tmp_path / "中文 task's folder"
    work = root / "work"
    work.mkdir(parents=True)
    files = {name: work / f"{name}.json" for name in ("media_info", "transcript", "translation")}
    files["video"] = root / "source.mp4"
    files["video"].write_bytes(b"source-video")
    files["media_info"].write_text(json.dumps({"duration_ms": 1000, "width": 320, "height": 180}))
    files["transcript"].write_text(json.dumps({"detected_language": "en", "segments": [
        {"id": "first", "start_ms": 0, "end_ms": 400, "text": "  Hello,\nworld!  "},
        {"id": "last", "start_ms": 650, "end_ms": 1000, "text": "End of the clip."},
    ]}))
    # Deliberately reversed: joining translations must use IDs, not list order.
    files["translation"].write_text(json.dumps({"source_language": "en", "target_language": "zh", "segments": [
        {"segment_id": "last", "text": "结束了。"}, {"segment_id": "first", "text": "  你好，世界！  "},
    ]}))
    config = TaskConfig.model_validate({
        "source_language": "en", "target_language": "zh", "output_mode": "subtitles", "keep_background": False,
        "asr": {"adapter": "whisper", "model": "small", "device": "cpu"},
        "translation": {"adapter": "openai", "model": "test-model", "device": "remote"},
        "tts": None, "separation": None,
    })
    return StageContext(stage="export", config=config, input_files=files, work_dir=work)


def test_srt_splits_display_only_preserves_inputs_and_joins_translation_by_id(monkeypatch, context):
    original = {name: path.read_bytes() for name, path in context.input_files.items()}
    commands = []

    def render(command, **kwargs):
        commands.append((command, kwargs))
        Path(command[-1]).write_bytes(b"rendered-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", render)
    result = export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert result.output_files["source_subtitles"].read_text() == (
        "1\n00:00:00,000 --> 00:00:00,200\nHello\n\n"
        "2\n00:00:00,200 --> 00:00:00,400\nworld\n\n"
        "3\n00:00:00,650 --> 00:00:01,000\nEnd of the clip\n"
    )
    assert result.output_files["translated_subtitles"].read_text() == (
        "1\n00:00:00,000 --> 00:00:00,400\n你好，世界\n\n"
        "2\n00:00:00,650 --> 00:00:01,000\n结束了\n"
    )
    assert {name: path.read_bytes() for name, path in context.input_files.items()} == original
    command, options = commands[0]
    assert [command[index + 1] for index, value in enumerate(command) if value == "-map"] == ["0:v:0", "0:a:0"]
    assert "-shortest" not in command
    assert options["cwd"] == (context.work_dir / "output").resolve()
    assert "filename=translated.srt" in command[command.index("-vf") + 1]
    assert all(path.parent == context.work_dir / "output" for path in result.output_files.values())


@pytest.mark.parametrize("change", [
    lambda data: data["segments"].pop(),
    lambda data: data["segments"].append(data["segments"][0].copy()),
    lambda data: data["segments"][0].update(segment_id="unknown"),
    lambda data: data["segments"][0].update(text=" "),
    lambda data: data.update(target_language="en"),
])
def test_invalid_translation_is_rejected_before_rendering(monkeypatch, context, change):
    path = context.input_files["translation"]
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))
    monkeypatch.setattr(media, "run_media", lambda *args, **kwargs: pytest.fail("invalid input reached FFmpeg"))
    with pytest.raises(ApiError) as error:
        export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"


@pytest.mark.parametrize("mode", ["dubbing", "both"])
def test_dubbing_requires_mix_artifacts(context, mode):
    context = replace(context, config=context.config.model_copy(update={"output_mode": mode}))
    with pytest.raises(ApiError) as error:
        export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert error.value.content["error"]["code"] == "INPUT_MISSING"


@pytest.mark.parametrize("returncode,code", [(1, "INTERNAL_ERROR"), (0, "STAGE_OUTPUT_MISSING")])
def test_render_failure_is_not_reported_as_completion(monkeypatch, context, returncode, code):
    monkeypatch.setattr(media, "run_media", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, returncode, "", "private/path/source.mp4"))
    with pytest.raises(ApiError) as error:
        export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert error.value.content["error"]["code"] == code
    assert error.value.content["error"]["stage"] == "export"
    assert "private/path" not in str(error.value)


def test_cancelling_export_reaps_child_before_returning(context, cancelled_media_process):
    with pytest.raises(OperationCancelledError, match="The host cancelled this invocation") as error:
        export.run(replace(context, check_cancel=cancelled_media_process), lambda value, message: None, output_dir=context.work_dir / "output")
    assert error.value.code == "CANCELLED"


def test_font_family_is_platform_specific_and_configurable(monkeypatch):
    monkeypatch.delenv("YOUDUB_SUBTITLE_FONT", raising=False)
    for system, font in (("Windows", "Microsoft YaHei"), ("Darwin", "Hiragino Sans GB"), ("Linux", "Noto Sans CJK SC")):
        monkeypatch.setattr(export.platform, "system", lambda s=system: s)
        assert export._font("zh") == font
    monkeypatch.setenv("YOUDUB_SUBTITLE_FONT", "A Custom Font")
    assert export._font("zh") == "A Custom Font"


def add_dubbing(context: StageContext, mode: str) -> StageContext:
    audio = np.zeros((48000, 2))
    for start, end, frequency in ((0, 320, 660), (720, 980, 880)):
        tone = 0.2 * np.sin(2 * np.pi * frequency * np.arange((end - start) * 48) / 48000)
        audio[start * 48:end * 48] = tone[:, None]
    context.input_files["mixed_audio"] = context.work_dir / "mixed.wav"
    sf.write(context.input_files["mixed_audio"], audio, 48000, subtype="PCM_16")
    context.input_files["alignment"] = context.work_dir / "alignment.json"
    context.input_files["alignment"].write_text(json.dumps({"segments": [
        {"segment_id": "first", "source_start_ms": 0, "source_end_ms": 400,
         "dubbed_start_ms": 0, "dubbed_end_ms": 320},
        {"segment_id": "last", "source_start_ms": 650, "source_end_ms": 1000,
         "dubbed_start_ms": 720, "dubbed_end_ms": 980},
    ]}))
    return replace(context, config=context.config.model_copy(update={"output_mode": mode}))


@pytest.mark.parametrize("mode,source_end_ms", [("dubbing", 1000), ("both", 1018)])
def test_dubbing_outputs_use_the_final_wav_and_separate_subtitle_timelines(monkeypatch, context, mode, source_end_ms):
    context = add_dubbing(context, mode)
    for name, field in (("transcript", "end_ms"), ("alignment", "source_end_ms")):
        path = context.input_files[name]
        payload = json.loads(path.read_text())
        payload["segments"][-1][field] = source_end_ms
        path.write_text(json.dumps(payload))
    commands = []

    def render(command, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"rendered-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", render)
    result = export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    expected = {"video", "audio"} | ({"source_subtitles", "translated_subtitles"} if mode == "both" else set())
    assert set(result.output_files) == expected
    assert result.output_files["audio"].read_bytes() == context.input_files["mixed_audio"].read_bytes()
    command = commands[0]
    assert [command[index + 1] for index, value in enumerate(command) if value == "-map"] == ["0:v:0", "1:a:0"]
    assert str(result.output_files["audio"].resolve()) in command
    if mode == "both":
        assert f"00:00:00,650 --> {format_srt_ms(source_end_ms)}" in result.output_files["source_subtitles"].read_text()
        translated = result.output_files["translated_subtitles"].read_text()
        assert "00:00:00,000 --> 00:00:00,320\n你好，世界" in translated
        assert "00:00:00,720 --> 00:00:00,980\n结束了" in translated
        assert "-vf" in command
    else:
        assert "-vf" not in command
        assert not (result.output_files["video"].parent / "translated.srt").exists()


@pytest.mark.parametrize("bad_input", ["timeline", "audio_length"])
def test_dubbing_rejects_inconsistent_timeline_or_audio(context, bad_input):
    context = add_dubbing(context, "both")
    if bad_input == "timeline":
        path = context.input_files["alignment"]
        payload = json.loads(path.read_text())
        payload["segments"][0]["source_end_ms"] = 401
        path.write_text(json.dumps(payload))
    else:
        sf.write(context.input_files["mixed_audio"], np.zeros((47000, 2)), 48000)
    with pytest.raises(ApiError) as error:
        export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"


@pytest.mark.parametrize("language,text,expected", [
    ("zh", "这里介绍《第一章——第二章》，然后继续说明流程。",
     ["这里介绍《第一章——第二章》，", "然后继续说明流程。"]),
    ("zh", '这是一个完整句子！”接着说明另一个句子。',
     ['这是一个完整句子！”接着说明另一个句子。']),
    ("en", "Keep (one, two) and v1.2 with example.com. Then finish.",
     ["Keep (one, two) and v1.2 with example.com.", " Then finish."]),
    ("zh", "  请保留 （第一段，第二段）内容，  最后结束。  ",
     ["  请保留 （第一段，第二段）内容，  ", "最后结束。  "]),
])
def test_subtitle_display_parts_preserve_content_and_protected_punctuation(language, text, expected):
    assert export._display_parts(text, language) == expected
    assert "".join(expected) == text


def test_subtitle_hides_trailing_separators_after_alignment_without_changing_cues(tmp_path):
    cues = [(index * 100, (index + 1) * 100, text) for index, text in enumerate([
        "第一段文字，", "第二段文字、", "第三段文字——", "第四段文字？！", "仍保留内部，标点。",
        "Use v1.2.", "保留《第一章，第二章》。", "……",
    ])]
    original = list(cues)
    path = tmp_path / "translated.srt"
    # Punctuation-only cues cannot silently become empty SRT entries.
    with pytest.raises(ApiError, match="contains no text"):
        export._write_srt(path, [], translated=True, language="zh", aligned_cues=cues)
    export._write_srt(path, [], translated=True, language="zh", aligned_cues=cues[:-1])
    assert [block.splitlines()[2] for block in path.read_text().strip().split("\n\n")] == [
        "第一段文字", "第二段文字", "第三段文字", "第四段文字", "仍保留内部，标点", "Use v1.2", "保留《第一章，第二章》",
    ]
    assert cues == original


def test_complete_utterance_produces_multiple_cues_inside_its_final_dubbed_span(monkeypatch, context):
    context = add_dubbing(context, "both")
    path = context.input_files["translation"]
    payload = json.loads(path.read_text())
    payload["segments"][1]["text"] = "欢迎来到YouDub，今天测试视频翻译，保留完整连续配音。"
    path.write_text(json.dumps(payload, ensure_ascii=False))
    original = {name: path.read_bytes() for name, path in context.input_files.items()}

    def render(command, **kwargs):
        Path(command[-1]).write_bytes(b"rendered-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", render)
    result = export.run(context, lambda *args: None, output_dir=context.work_dir / "output")
    blocks = result.output_files["translated_subtitles"].read_text().strip().split("\n\n")
    assert [block.splitlines()[2] for block in blocks] == [
        "欢迎来到YouDub", "今天测试视频翻译", "保留完整连续配音", "结束了",
    ]
    times = [block.splitlines()[1].split(" --> ") for block in blocks]
    assert times[0][0] == "00:00:00,000"
    assert times[2][1] == "00:00:00,320"
    assert times[3] == ["00:00:00,720", "00:00:00,980"]
    assert all(start < end for start, end in times)
    assert times[0][1] == times[1][0] and times[1][1] == times[2][0]
    assert {name: path.read_bytes() for name, path in context.input_files.items()} == original


def test_qwen_export_changes_only_translated_cue_times_and_preserves_final_audio(monkeypatch, context):
    from backend.app.v1 import forced_alignment
    from backend.app.v1.contracts import ModelSelection

    context = add_dubbing(context, "both")
    # Tail scheduling may place this complete clip before its source ASR
    # start. Its subtitle must use that actual placement, including when
    # it falls before 650ms on the unchanged source subtitle timeline.
    path = context.input_files["alignment"]
    payload = json.loads(path.read_text())
    payload["segments"][1].update(dubbed_start_ms=500, dubbed_end_ms=760)
    path.write_text(json.dumps(payload))
    audio, rate = sf.read(context.input_files["mixed_audio"], always_2d=True)
    shifted = np.zeros_like(audio)
    shifted[:320 * 48] = audio[:320 * 48]
    shifted[500 * 48:760 * 48] = audio[720 * 48:980 * 48]
    sf.write(context.input_files["mixed_audio"], shifted, rate, subtype="PCM_16")
    context = replace(context, config=context.config.model_copy(update={
        "subtitle_alignment": ModelSelection(adapter="qwen_forced_aligner", model=forced_alignment.MODEL_NAME, device="cpu"),
    }))
    adjusted = context.work_dir / "adjusted"
    adjusted.mkdir()
    for index in (1, 2):
        (adjusted / f"{index:04d}.wav").write_bytes(f"complete-adjusted-speech-{index}".encode())
    original = {name: path.read_bytes() for name, path in context.input_files.items()}
    commands = []

    def infer_and_render(command, **kwargs):
        commands.append(command)
        if "--request-path" in command:
            request = json.loads(Path(command[command.index("--request-path") + 1]).read_text())
            assert [item["segment_id"] for item in request["clips"]] == ["first", "last"]
            assert [item["text"].strip() for item in request["clips"]] == ["你好，世界！", "结束了。"]
            assert [Path(item["audio_path"]) for item in request["clips"]] == [
                (adjusted / "0001.wav").resolve(), (adjusted / "0002.wav").resolve(),
            ]
            Path(command[command.index("--output-path") + 1]).write_text(json.dumps({"clips": [
                {"segment_id": "first", "words": [{"text": "你好世界", "start_time": 0.08, "end_time": 0.24}]},
                {"segment_id": "last", "words": [{"text": "结束了", "start_time": 0.08, "end_time": 0.16}]},
            ]}, ensure_ascii=False))
        else:
            Path(command[-1]).write_bytes(b"rendered-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(forced_alignment, "available_models", lambda: [forced_alignment.MODEL_NAME])
    monkeypatch.setattr(media, "run_media", infer_and_render)
    from backend.app.v1.segments import Transcript, Translation
    transcript = Transcript.model_validate_json(context.input_files["transcript"].read_text())
    translation = Translation.model_validate_json(context.input_files["translation"].read_text()).match(transcript)
    timeline = {item["segment_id"]: item for item in json.loads(context.input_files["alignment"].read_text())["segments"]}
    rows = [(segment.model_copy(update={"start_ms": timeline[segment.id]["dubbed_start_ms"],
                                       "end_ms": timeline[segment.id]["dubbed_end_ms"]}), translation[segment.id])
            for segment in transcript.segments]
    cues = forced_alignment.align(context, rows, export._display_parts, lambda *_: None,
                                  audio_paths=[adjusted / "0001.wav", adjusted / "0002.wav"])
    result = export.run(context, lambda *args: None, output_dir=context.work_dir / "output", prepared_cues=cues)

    assert len(commands) == 2
    assert result.output_files["translated_subtitles"].read_text() == (
        "1\n00:00:00,080 --> 00:00:00,240\n你好，世界\n\n"
        "2\n00:00:00,580 --> 00:00:00,660\n结束了\n"
    )
    assert result.output_files["source_subtitles"].read_text() == (
        "1\n00:00:00,000 --> 00:00:00,200\nHello\n\n"
        "2\n00:00:00,200 --> 00:00:00,400\nworld\n\n"
        "3\n00:00:00,650 --> 00:00:01,000\nEnd of the clip\n"
    )
    assert result.output_files["audio"].read_bytes() == original["mixed_audio"]
    assert {name: path.read_bytes() for name, path in context.input_files.items()} == original
    render = commands[-1]
    assert [render[index + 1] for index, value in enumerate(render) if value == "-map"] == ["0:v:0", "1:a:0"]
    assert str(result.output_files["audio"].resolve()) in render


@pytest.mark.parametrize("mode", ["dubbing", "both"])
def test_real_dubbing_export_uses_downloadable_final_wav_as_video_audio(context, mode):
    if not shutil.which(ffmpeg_binary()) or not shutil.which(media.ffprobe_binary()):
        pytest.skip("Local ffmpeg and ffprobe are required for the real export check")
    context = add_dubbing(context, mode)
    source = context.input_files["video"]
    subprocess.run([
        ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True, capture_output=True)
    context.input_files["media_info"].write_text(json.dumps(media.inspect_video(source, lambda: None)))
    result = export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert result.output_files["audio"].read_bytes() == context.input_files["mixed_audio"].read_bytes()
    decoded = subprocess.run([
        ffmpeg_binary(), "-v", "error", "-i", str(result.output_files["video"]), "-map", "0:a:0",
        "-ar", "48000", "-ac", "1", "-f", "f32le", "-",
    ], check=True, capture_output=True).stdout
    decoded_samples = np.frombuffer(decoded, dtype="<f4")
    samples = decoded_samples[3840:13440]
    expected, rate = sf.read(result.output_files["audio"], always_2d=True)
    assert len(decoded_samples) >= len(expected)
    assert np.corrcoef(decoded_samples[:len(expected)], expected[:, 0])[0, 1] > 0.95
    assert np.corrcoef(samples, expected[3840:13440, 0])[0, 1] > 0.95
    spectrum = np.abs(np.fft.rfft(samples))
    frequency = np.fft.rfftfreq(len(samples), 1 / rate)[np.argmax(spectrum)]
    assert frequency == pytest.approx(660, abs=2)
    assert media.inspect_video(result.output_files["video"], context.check_cancel)["duration_ms"] == pytest.approx(1000, abs=40)
    frame = subprocess.run([
        ffmpeg_binary(), "-v", "error", "-ss", "0.92", "-i", str(result.output_files["video"]),
        "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ], check=True, capture_output=True).stdout
    assert len(frame) == 320 * 180
    if mode == "both":
        assert sum(frame) > 200
    else:
        assert sum(frame) == 0


def test_real_export_preserves_video_tail_and_first_audio_and_burns_tail_subtitle(context):
    source_end_ms = 1018
    if not shutil.which(ffmpeg_binary()) or not shutil.which(media.ffprobe_binary()):
        pytest.skip("Local ffmpeg and ffprobe are required for the real export check")
    source = context.input_files["video"]
    transcript_path = context.input_files["transcript"]
    transcript = json.loads(transcript_path.read_text())
    transcript["segments"][-1]["end_ms"] = source_end_ms
    transcript_path.write_text(json.dumps(transcript))
    subprocess.run([
        ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25:d=1",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.056",
        "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1.056",
        "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True, capture_output=True)
    digest = hashlib.sha256(source.read_bytes()).digest()
    result = export.run(context, lambda value, message: None, output_dir=context.work_dir / "output")
    assert f"00:00:00,650 --> {format_srt_ms(source_end_ms)}" in result.output_files["source_subtitles"].read_text()
    assert f"00:00:00,650 --> {format_srt_ms(source_end_ms)}" in result.output_files["translated_subtitles"].read_text()
    video = result.output_files["video"]
    output_info = json.loads(subprocess.run([
        media.ffprobe_binary(), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video),
    ], check=True, capture_output=True, text=True).stdout)
    assert [stream["codec_name"] for stream in output_info["streams"]] == ["h264", "aac"]
    assert float(output_info["streams"][0]["duration"]) == pytest.approx(1.0, abs=0.04)
    assert hashlib.sha256(source.read_bytes()).digest() == digest

    def audio_samples(path):
        raw = subprocess.run([
            ffmpeg_binary(), "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1",
            "-ar", "16000", "-f", "f32le", "-",
        ], check=True, capture_output=True).stdout
        return np.frombuffer(raw, dtype="<f4")

    for path in (source, video):
        samples = audio_samples(path)[1600:14400]
        spectrum = np.abs(np.fft.rfft(samples))
        frequency = np.fft.rfftfreq(len(samples), d=1 / 16000)[np.argmax(spectrum)]
        assert frequency == pytest.approx(440, abs=2)

    def final_frame(path):
        return subprocess.run([
            ffmpeg_binary(), "-v", "error", "-ss", "0.92", "-i", str(path), "-frames:v", "1",
            "-pix_fmt", "gray", "-f", "rawvideo", "-",
        ], check=True, capture_output=True).stdout

    source_frame, output_frame = final_frame(source), final_frame(video)
    assert len(source_frame) == len(output_frame) == 320 * 180
    # A nonempty last frame with changed pixels proves the last cue was burned
    # through the end of the clip, beyond merely writing a valid SRT file.
    assert sum(output_frame) > sum(source_frame) + 200
    assert f"{format_srt_ms(source_end_ms)}\n结束了" in result.output_files["translated_subtitles"].read_text()


@pytest.mark.parametrize("cues", [
    [(80, 240, "你好，世界！"), (800, 1100, "结束了。")],
    [(240, 80, "你好，世界！"), (800, 880, "结束了。")],
    [(80, 840, "你好，世界！"), (800, 880, "结束了。")],
    [(80, 240, "你好，世界！")],
    [(80, 240, "替换了内容。"), (800, 880, "结束了。")],
])
def test_external_aligned_cues_must_preserve_full_translation_and_video_timeline(monkeypatch, context, cues):
    context = add_dubbing(context, "both")
    monkeypatch.setattr(media, "run_media", lambda *_args, **_kwargs: pytest.fail("invalid cues must not render"))
    with pytest.raises(ApiError) as error:
        export.run(context, lambda *_: None, output_dir=context.work_dir / "output", prepared_cues=cues)
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"
    assert not (context.work_dir / "output" / "video.mp4").exists()


@pytest.fixture
def audio_only_context(context, monkeypatch):
    del context.input_files["video"]
    context.input_files["media_info"].write_text(json.dumps({"duration_ms": 1000, "audio_codec": "aac"}))
    monkeypatch.setattr(media, "run_media", lambda *args, **kwargs: pytest.fail("Audio-only export invoked FFmpeg"))
    return context


@pytest.mark.parametrize("mode", ["subtitles", "dubbing", "both"])
def test_audio_only_export_produces_requested_files(audio_only_context, mode):
    context = audio_only_context
    if mode in {"dubbing", "both"}:
        context = add_dubbing(context, mode)
    output = context.work_dir / "output"
    progress = []
    result = export.run(context, lambda *event: progress.append(event), output_dir=output)
    assert progress[-1] == (1.0, "Output media is ready")
    expected = {}
    if mode in {"dubbing", "both"}:
        expected["audio"] = output / "audio.wav"
        assert expected["audio"].read_bytes() == context.input_files["mixed_audio"].read_bytes()
    if mode in {"subtitles", "both"}:
        expected.update(source_subtitles=output / "source.srt", translated_subtitles=output / "translated.srt")
        assert expected["source_subtitles"].read_text() == (
            "1\n00:00:00,000 --> 00:00:00,200\nHello\n\n"
            "2\n00:00:00,200 --> 00:00:00,400\nworld\n\n"
            "3\n00:00:00,650 --> 00:00:01,000\nEnd of the clip\n"
        )
        first_end, last_start, last_end = (320, 720, 980) if mode == "both" else (400, 650, 1000)
        assert expected["translated_subtitles"].read_text() == (
            f"1\n00:00:00,000 --> {format_srt_ms(first_end)}\n你好，世界\n\n"
            f"2\n{format_srt_ms(last_start)} --> {format_srt_ms(last_end)}\n结束了\n"
        )
    assert result.output_files == expected
    assert set(output.iterdir()) == set(expected.values())


@pytest.mark.parametrize("duration", [0, True])
def test_audio_only_export_requires_positive_integer_duration(audio_only_context, duration):
    context = audio_only_context
    context.input_files["media_info"].write_text(json.dumps({"duration_ms": duration}))
    with pytest.raises(ApiError, match="duration_ms is invalid"):
        export.run(context, lambda *_: None, output_dir=context.work_dir / "output")


def test_audio_only_export_checks_prepared_cues(audio_only_context):
    context = audio_only_context
    with pytest.raises(ApiError, match="preserve the complete translation"):
        export.run(context, lambda *_: None, output_dir=context.work_dir / "output", prepared_cues=[])


def test_supplied_missing_video_is_rejected(audio_only_context):
    context = audio_only_context
    context.input_files["video"] = context.work_dir / "missing.mp4"
    with pytest.raises(ApiError) as error:
        export.run(context, lambda *_: None, output_dir=context.work_dir / "output")
    assert error.value.content["error"]["code"] == "INPUT_MISSING"


def test_available_video_encoders_parses_ffmpeg_table(monkeypatch):
    export._available_video_encoders.cache_clear()
    sample = (
        "Encoders:\n"
        " V..... = Video\n"
        " ------\n"
        " V..... libx264              libx264 H.264\n"
        " V....D h264_nvenc           NVIDIA NVENC H.264 encoder\n"
        " V..... h264_videotoolbox    VideoToolbox H.264 Encoder\n"
        " A..... aac                  AAC\n"
    )
    monkeypatch.setattr(
        export.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, sample, ""),
    )
    found = export._available_video_encoders("/fake/ffmpeg")
    assert {"libx264", "h264_nvenc", "h264_videotoolbox"} == found
    export._available_video_encoders.cache_clear()


@pytest.mark.parametrize(
    "system,available,expected",
    [
        ("Windows", frozenset({"h264_nvenc", "h264_qsv", "libx264"}), ["h264_nvenc", "h264_qsv", "libx264"]),
        ("Windows", frozenset({"libx264"}), ["libx264"]),
    ],
)
def test_select_video_encoders_prefers_platform_hardware_then_libx264(monkeypatch, system, available, expected):
    monkeypatch.delenv("YOUDUB_VIDEO_ENCODER", raising=False)
    monkeypatch.setattr(export.platform, "system", lambda: system)
    monkeypatch.setattr(export, "_available_video_encoders", lambda _exec: available)
    assert export._select_video_encoders("ffmpeg") == expected


def test_select_video_encoders_honors_env_override_and_rejects_unknown(monkeypatch):
    monkeypatch.setenv("YOUDUB_VIDEO_ENCODER", "cpu")
    assert export._select_video_encoders("ffmpeg") == ["libx264"]

    monkeypatch.setenv("YOUDUB_VIDEO_ENCODER", "h264_nvenc")
    assert export._select_video_encoders("ffmpeg") == ["h264_nvenc", "libx264"]

    monkeypatch.setenv("YOUDUB_VIDEO_ENCODER", "bogus_codec")
    with pytest.raises(ApiError) as error:
        export._select_video_encoders("ffmpeg")
    assert error.value.content["error"]["code"] == "INVALID_CONFIG"


def test_hardware_encoder_failure_cleans_partial_file_and_falls_back_to_libx264(monkeypatch, context):
    monkeypatch.setenv("YOUDUB_VIDEO_ENCODER", "h264_nvenc")
    attempts: list[list[str]] = []

    def fake_run_media(command, **kwargs):
        attempts.append(command)
        out = Path(command[-1])
        codec = command[command.index("-c:v") + 1]
        if codec == "h264_nvenc":
            out.write_bytes(b"corrupt-partial")
            return subprocess.CompletedProcess(command, 1, "", "Cannot load nvcuda.dll")
        assert not out.exists(), "partial file from failed hardware attempt must be removed before fallback"
        out.write_bytes(b"clean-cpu-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", fake_run_media)
    result = export.run(context, lambda *_: None, output_dir=context.work_dir / "output")
    assert [cmd[cmd.index("-c:v") + 1] for cmd in attempts] == ["h264_nvenc", "libx264"]
    assert result.output_files["video"].read_bytes() == b"clean-cpu-video"


def test_hardware_encoder_cancellation_does_not_fall_back_to_cpu(monkeypatch, context):
    monkeypatch.setenv("YOUDUB_VIDEO_ENCODER", "h264_nvenc")
    attempts: list[str] = []

    def fake_run_media(command, **kwargs):
        attempts.append(command[command.index("-c:v") + 1])
        raise OperationCancelledError("export cancelled")

    monkeypatch.setattr(media, "run_media", fake_run_media)
    with pytest.raises(OperationCancelledError):
        export.run(context, lambda *_: None, output_dir=context.work_dir / "output")
    assert attempts == ["h264_nvenc"]


def test_real_dubbing_export_stream_copies_h264_and_transcodes_mpeg4(context):
    if not shutil.which(ffmpeg_binary()) or not shutil.which(media.ffprobe_binary()):
        pytest.skip("Local ffmpeg and ffprobe are required for the real export check")
    # 1. H.264 yuv420p input in dubbing-only mode must stream-copy identical video packets.
    context = add_dubbing(context, "dubbing")
    source = context.input_files["video"]
    subprocess.run([
        ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True, capture_output=True)
    context.input_files["media_info"].write_text(json.dumps(media.inspect_video(source, lambda: None)))
    src_hash = subprocess.run([
        ffmpeg_binary(), "-v", "error", "-i", str(source), "-map", "0:v:0", "-c", "copy", "-f", "hash", "-",
    ], check=True, capture_output=True, text=True).stdout.strip()
    out_h264 = export.run(context, lambda *_: None, output_dir=context.work_dir / "out_h264").output_files["video"]
    dst_hash = subprocess.run([
        ffmpeg_binary(), "-v", "error", "-i", str(out_h264), "-map", "0:v:0", "-c", "copy", "-f", "hash", "-",
    ], check=True, capture_output=True, text=True).stdout.strip()
    assert dst_hash == src_hash

    # 2. Non-H.264 (mpeg4 / mp4v) input must skip stream copy and transcode to playable h264 yuv420p.
    subprocess.run([
        ffmpeg_binary(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "1",
        "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source),
    ], check=True, capture_output=True)
    context.input_files["media_info"].write_text(json.dumps(media.inspect_video(source, lambda: None)))
    out_mpeg4 = export.run(context, lambda *_: None, output_dir=context.work_dir / "out_mpeg4").output_files["video"]
    probe = json.loads(subprocess.run([
        media.ffprobe_binary(), "-v", "error", "-show_streams", "-of", "json", str(out_mpeg4),
    ], check=True, capture_output=True, text=True).stdout)
    video_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert (video_stream["codec_name"], video_stream["pix_fmt"]) == ("h264", "yuv420p")


def test_export_without_translation_writes_source_subtitles_only_when_no_video(context):
    files = {k: v for k, v in context.input_files.items() if k not in {"translation", "video"}}
    ctx = replace(context, input_files=files)
    result = export.run(ctx, lambda *_: None, output_dir=ctx.work_dir / "out_source_only")
    assert set(result.output_files) == {"source_subtitles"}
    assert "Hello" in result.output_files["source_subtitles"].read_text(encoding="utf-8")
    assert not (ctx.work_dir / "out_source_only" / "translated.srt").exists()


def test_export_without_translation_burns_source_srt_or_skips_burn_when_disabled(monkeypatch, context):
    files = {k: v for k, v in context.input_files.items() if k != "translation"}
    ctx = replace(context, input_files=files)
    commands: list[list[str]] = []

    def fake_run_media(command, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"rendered-source-video")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(media, "run_media", fake_run_media)

    res_burn = export.run(ctx, lambda *_: None, output_dir=ctx.work_dir / "out_burn", burn_subtitles=True)
    assert set(res_burn.output_files) == {"source_subtitles", "video"}
    assert "filename=source.srt" in commands[0][commands[0].index("-vf") + 1]
    assert "FontSize=18" in commands[0][commands[0].index("-vf") + 1]

    res_no_burn = export.run(ctx, lambda *_: None, output_dir=ctx.work_dir / "out_no_burn", burn_subtitles=False)
    assert set(res_no_burn.output_files) == {"source_subtitles", "video"}
    assert "-vf" not in commands[1]


def test_export_without_translation_rejects_prepared_cues(context):
    files = {k: v for k, v in context.input_files.items() if k != "translation"}
    ctx = replace(context, input_files=files)
    with pytest.raises(ApiError) as error:
        export.run(
            ctx,
            lambda *_: None,
            output_dir=ctx.work_dir / "out_bad",
            prepared_cues=[(0, 400, "Hello")],
        )
    assert error.value.content["error"]["code"] == "INVALID_PROVIDER_RESULT"
