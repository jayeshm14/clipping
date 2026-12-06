"""Tests for yt-dlp cookies file configuration and downloader plumbing."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch


def test_download_video_passes_cookies_file(tmp_path: Path, monkeypatch) -> None:
    from pipeline.config import PipelineConfig
    from pipeline.downloader import download_video

    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    monkeypatch.setenv("YTDLP_COOKIES_FILE", str(cookies))
    cfg = PipelineConfig.from_env(detect_device=False)
    assert cfg.cookies_file == cookies

    captured_opts: list[dict] = []
    out_mp4 = tmp_path / "downloads" / "vid999" / "vid999.mp4"
    out_mp4.parent.mkdir(parents=True)
    out_mp4.write_bytes(b"mp4")

    class FakeYDL:
        def __init__(self, opts):
            captured_opts.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {"id": "vid999", "title": "Cookie Video", "webpage_url": url}

        def prepare_filename(self, result):
            return str(out_mp4)

    with patch("pipeline.downloader.yt_dlp.YoutubeDL", FakeYDL):
        video = download_video(
            "https://www.youtube.com/watch?v=vid999",
            tmp_path / "downloads",
            cookies_file=cfg.cookies_file,
        )

    assert video.video_id == "vid999"
    assert len(captured_opts) == 2
    assert captured_opts[0]["cookiefile"] == str(cookies)
    assert captured_opts[1]["cookiefile"] == str(cookies)
