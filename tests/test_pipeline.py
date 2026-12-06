"""Integration and unit tests for the clipping pipeline."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from clipsai import Clip, Crops, Segment
from clipsai.diarize.pyannote import PyannoteDiarizer
from clipsai.media.audio_file import AudioFile
from pyannote.core import Annotation, Segment as PyannoteSegment

from pipeline.clipper import generate_clips
from pipeline.config import PipelineConfig, ensure_bin_on_path
from pipeline.downloader import load_local_video
from pipeline.postiz_client import PostizClient


def _make_sample_video(path: Path, duration_secs: int = 12) -> None:
    ensure_bin_on_path()
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=duration={duration_secs}:size=1280x720:rate=30",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={duration_secs}",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _probe_dimensions(video_path: Path) -> tuple[int, int]:
    ensure_bin_on_path()
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stream = json.loads(res.stdout)["streams"][0]
    return int(stream["width"]), int(stream["height"])


def test_generate_clips_produces_vertical_1080x1920_mp4(tmp_path: Path) -> None:
    src_video = tmp_path / "sample_source.mp4"
    _make_sample_video(src_video, duration_secs=12)

    cfg = PipelineConfig(
        downloads_dir=tmp_path / "downloads",
        work_dir=tmp_path / "work",
        output_dir=tmp_path / "output",
        min_clip_duration=5,
        max_clip_duration=15,
        max_clips=1,
        resize_mode="center",
        device="cpu",
        precision="int8",
    )
    video = load_local_video(src_video)

    fake_transcription = MagicMock()
    fake_transcription.text = "Hello world from the automated clipping pipeline test."

    fake_clip = Clip(start_time=1.0, end_time=7.0, start_char=0, end_char=53)

    with patch("pipeline.clipper._transcribe_with_cache", return_value=fake_transcription), patch(
        "pipeline.clipper.ClipFinder"
    ) as mock_finder:
        mock_finder.return_value.find_clips.return_value = [fake_clip]
        clips = generate_clips(video=video, config=cfg)

    assert len(clips) == 1
    assert clips[0].clip_path.is_file()
    assert clips[0].resize_method == "ffmpeg_center_9x16"
    assert _probe_dimensions(clips[0].clip_path) == (1080, 1920)


def test_postiz_client_payload_shape(tmp_path: Path) -> None:
    clip_file = tmp_path / "clip.mp4"
    clip_file.write_bytes(b"fake-mp4")

    client = PostizClient("https://api.postiz.com/public/v1", "test-api-key")
    assert client.session.headers["Authorization"] == "test-api-key"

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"id": "post_123"}

    with patch.object(client.session, "post", return_value=mock_resp) as mock_post:
        res = client.create_post(
            integration_ids=["yt_1", "ig_2"],
            caption="Test clip #shorts",
            media={"id": "media_1", "path": "https://cdn.example/clip.mp4"},
            post_type="draft",
        )

    assert res == {"id": "post_123"}
    _, kwargs = mock_post.call_args
    payload = kwargs["json"]
    assert payload["type"] == "draft"
    assert len(payload["posts"]) == 2
    assert payload["posts"][0]["integration"]["id"] == "yt_1"
    assert payload["posts"][0]["value"][0]["image"][0]["id"] == "media_1"


def test_pyannote_diarizer_v4_compat(tmp_path: Path) -> None:
    src_video = tmp_path / "speech_src.mp4"
    _make_sample_video(src_video, duration_secs=4)
    ensure_bin_on_path()
    wav_path = tmp_path / "sample.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src_video), "-acodec", "pcm_s16le", str(wav_path)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    ann = Annotation()
    ann[PyannoteSegment(0.0, 3.5)] = "SPEAKER_00"
    fake_output = MagicMock()
    fake_output.speaker_diarization = ann
    fake_pipeline = MagicMock(return_value=fake_output)
    fake_pipeline.to.return_value = fake_pipeline

    with patch(
        "clipsai.diarize.pyannote.Pipeline.from_pretrained",
        autospec=True,
        return_value=fake_pipeline,
    ) as mock_load:
        diarizer = PyannoteDiarizer(auth_token="hf_test_token", device="cpu")
        segments = diarizer.diarize(AudioFile(str(wav_path)), min_segment_duration=1.0)

    _, kwargs = mock_load.call_args
    assert kwargs == {"token": "hf_test_token"}
    pipeline_input = fake_pipeline.call_args[0][0]
    assert "waveform" in pipeline_input and "sample_rate" in pipeline_input
    assert len(segments) >= 1
    assert segments[0]["speakers"] == [0]


def test_clipsai_speaker_track_resize_accepts_audiovideo_file(tmp_path: Path) -> None:
    src_video = tmp_path / "speaker_src.mp4"
    _make_sample_video(src_video, duration_secs=8)

    cfg = PipelineConfig(
        downloads_dir=tmp_path / "downloads",
        work_dir=tmp_path / "work",
        output_dir=tmp_path / "output",
        min_clip_duration=4,
        max_clip_duration=10,
        max_clips=1,
        resize_mode="clipsai",
        pyannote_auth_token="hf_test_token",
        device="cpu",
        precision="int8",
    )
    video = load_local_video(src_video)

    fake_transcription = MagicMock()
    fake_transcription.text = "Speaker tracking resize test on an audio-video clip."
    fake_clip = Clip(start_time=0.5, end_time=4.5, start_char=0, end_char=50)
    fake_crops = Crops(
        original_width=1280,
        original_height=720,
        crop_width=405,
        crop_height=720,
        segments=[Segment(speakers=[0], x=200, y=0, start_time=0.0, end_time=4.0)],
    )

    with patch("pipeline.clipper._transcribe_with_cache", return_value=fake_transcription), patch(
        "pipeline.clipper.ClipFinder"
    ) as mock_finder, patch("pipeline.clipper.resize", return_value=fake_crops):
        mock_finder.return_value.find_clips.return_value = [fake_clip]
        clips = generate_clips(video=video, config=cfg)

    assert len(clips) == 1
    assert clips[0].resize_method == "clipsai_speaker_track"
    assert _probe_dimensions(clips[0].clip_path) == (1080, 1920)


def test_server_health_and_access_guard(monkeypatch) -> None:
    import pytest
    from fastapi import HTTPException
    import server

    h = server.health()
    assert h["status"] == "ok"
    assert h["ffmpeg"] is True
    assert h["cloudflared"] is True

    monkeypatch.setenv("PIPELINE_ACCESS_KEY", "secret-123")
    with pytest.raises(HTTPException) as exc:
        server._verify_access("wrong")
    assert exc.value.status_code == 401
    server._verify_access("secret-123")


def test_r2_sync_uploads_clips_and_manifest(tmp_path: Path) -> None:
    from pipeline.r2_sync import sync_video_to_cloudflare

    vid_dir = tmp_path / "demo_vid"
    vid_dir.mkdir()
    (vid_dir / "clip_01.mp4").write_bytes(b"mp4-bytes")
    (vid_dir / "manifest.json").write_text('{"source":{"video_id":"demo_vid"},"clips":[]}', encoding="utf-8")

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"ok": True}

    with patch("pipeline.r2_sync.requests.put", return_value=mock_resp) as mock_put:
        res = sync_video_to_cloudflare("https://example.workers.dev", "sync-secret", vid_dir)

    assert res["video_id"] == "demo_vid"
    assert mock_put.call_count == 2
    assert mock_put.call_args_list[0].args[0] == "https://example.workers.dev/api/upload/demo_vid/clip_01.mp4"
    assert mock_put.call_args_list[1].args[0] == "https://example.workers.dev/api/upload/demo_vid/manifest.json"
    assert mock_put.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer sync-secret"


def test_worker_poller_processes_and_completes_job(tmp_path: Path) -> None:
    import worker_poller
    from pipeline.clipper import GeneratedClip
    from pipeline.config import PipelineConfig
    from pipeline.downloader import DownloadedVideo

    cfg = PipelineConfig(
        downloads_dir=tmp_path / "downloads",
        work_dir=tmp_path / "work",
        output_dir=tmp_path / "output",
        whisper_model="tiny",
        device="cpu",
        precision="int8",
    )
    fake_video = DownloadedVideo(
        video_id="vid123",
        title="Sample Video",
        video_path=tmp_path / "source.mp4",
        source_url="https://www.youtube.com/watch?v=vid123",
        duration=120.0,
    )
    out_dir = cfg.output_dir / "vid123"
    out_dir.mkdir(parents=True)
    clip_file = out_dir / "clip_01.mp4"
    clip_file.write_bytes(b"mp4")
    fake_clip = GeneratedClip(
        index=1,
        clip_path=clip_file,
        raw_clip_path=tmp_path / "raw_01.mp4",
        start_time=0.0,
        end_time=20.0,
        duration=20.0,
        text="hello world",
        resize_method="ffmpeg_center_9x16",
    )

    queued = [
        {
            "job_id": "job_1",
            "url": "https://www.youtube.com/watch?v=vid123",
            "max_clips": 2,
            "min_duration": 10,
            "max_duration": 30,
            "whisper_model": "tiny",
            "resize_mode": "center",
            "postiz_action": "draft",
        }
    ]
    get_resp = MagicMock(status_code=200)
    get_resp.json.return_value = {"jobs": queued}
    post_resp = MagicMock(status_code=200)
    post_resp.json.return_value = {"ok": True}

    with patch("worker_poller.requests.get", return_value=get_resp), patch(
        "worker_poller.requests.post", return_value=post_resp
    ) as mock_post, patch("pipeline.downloader.download_video", return_value=fake_video), patch(
        "pipeline.clipper.generate_clips", return_value=[fake_clip]
    ) as mock_gen, patch(
        "pipeline.r2_sync.sync_video_to_cloudflare", return_value={"video_id": "vid123"}
    ) as mock_sync:
        count = worker_poller.run_poll_cycle(cfg, "https://example.workers.dev", "sync-secret")

    assert count == 1
    passed_cfg = mock_gen.call_args.kwargs["config"]
    assert passed_cfg.max_clips == 2
    assert passed_cfg.min_clip_duration == 10
    assert passed_cfg.max_clip_duration == 30
    assert passed_cfg.resize_mode == "center"
    assert (out_dir / "manifest.json").is_file()
    mock_sync.assert_called_once()

    urls = [call.args[0] for call in mock_post.call_args_list]
    assert urls == [
        "https://example.workers.dev/api/jobs/job_1/claim",
        "https://example.workers.dev/api/videos/vid123/publish",
        "https://example.workers.dev/api/jobs/job_1/complete",
    ]
    assert mock_post.call_args_list[2].kwargs["json"] == {
        "status": "completed",
        "stage": "done",
        "video_id": "vid123",
        "error": None,
    }


def test_worker_poller_conflict_and_failure_reporting(tmp_path: Path) -> None:
    import worker_poller
    from pipeline.config import PipelineConfig

    cfg = PipelineConfig(
        downloads_dir=tmp_path / "downloads",
        work_dir=tmp_path / "work",
        output_dir=tmp_path / "output",
        device="cpu",
        precision="int8",
    )

    conflict_resp = MagicMock(status_code=409)
    with patch("worker_poller.requests.post", return_value=conflict_resp):
        assert worker_poller.claim_job("https://example.workers.dev", "sync-secret", "job_busy") is False

    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"ok": True}
    with patch("worker_poller.requests.post", return_value=ok_resp) as mock_post, patch(
        "pipeline.downloader.download_video", side_effect=RuntimeError("yt-dlp boom")
    ):
        res = worker_poller.process_one_job(
            {"job_id": "job_fail", "url": "https://www.youtube.com/watch?v=bad"},
            cfg,
            "https://example.workers.dev",
            "sync-secret",
        )

    assert res is None
    assert mock_post.call_args_list[1].args[0] == "https://example.workers.dev/api/jobs/job_fail/complete"
    assert mock_post.call_args_list[1].kwargs["json"]["status"] == "failed"
    assert "yt-dlp boom" in mock_post.call_args_list[1].kwargs["json"]["error"]

