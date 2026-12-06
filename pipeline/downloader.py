"""Stage 1: Download source videos using the local yt-dlp package."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp

logger = logging.getLogger(__name__)


@dataclass
class DownloadedVideo:
    """Metadata and local path for a source video."""

    video_id: str
    title: str
    video_path: Path
    source_url: str
    duration: float | None = None
    uploader: str | None = None
    description: str | None = None


def _sanitize_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_")
    return slug[:80] or "video"


def download_video(
    url: str,
    downloads_dir: Path,
    max_height: int = 1080,
    cookies_from_browser: str | None = None,
    cookies_file: Path | str | None = None,
) -> DownloadedVideo:
    """Download a video from YouTube, Twitch, or another yt-dlp supported URL."""
    downloads_dir.mkdir(parents=True, exist_ok=True)

    cookiefile_str: str | None = None
    if cookies_file:
        cf_path = Path(cookies_file)
        if not cf_path.is_file():
            raise FileNotFoundError(f"yt-dlp cookies file not found: {cf_path}")
        cookiefile_str = str(cf_path)
        logger.info("Using yt-dlp cookies file: %s", cf_path)

    # First extract info so we know the video_id and can skip re-downloading if cached.
    probe_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if cookies_from_browser:
        probe_opts["cookiesfrombrowser"] = (cookies_from_browser,)
    if cookiefile_str:
        probe_opts["cookiefile"] = cookiefile_str

    with yt_dlp.YoutubeDL(probe_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    video_id = _sanitize_slug(str(info.get("id") or info.get("display_id") or "video"))
    title = str(info.get("title") or video_id)
    target_dir = downloads_dir / video_id
    target_dir.mkdir(parents=True, exist_ok=True)

    format_selector = (
        f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]/best"
    )

    ydl_opts: dict[str, Any] = {
        "format": format_selector,
        "outtmpl": str(target_dir / "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "restrictfilenames": True,
        "quiet": False,
        "no_warnings": False,
    }
    if cookies_from_browser:
        ydl_opts["cookiesfrombrowser"] = (cookies_from_browser,)
    if cookiefile_str:
        ydl_opts["cookiefile"] = cookiefile_str

    logger.info("Downloading source video via yt-dlp: %s", title)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        result = ydl.extract_info(url, download=True)
        prepared = Path(ydl.prepare_filename(result))
        mp4_candidate = prepared.with_suffix(".mp4")
        video_path = mp4_candidate if mp4_candidate.exists() else prepared

    if not video_path.exists():
        matches = sorted(target_dir.glob("*.mp4")) or sorted(target_dir.iterdir())
        if not matches:
            raise FileNotFoundError(f"yt-dlp finished but no video file was found in {target_dir}")
        video_path = matches[0]

    return DownloadedVideo(
        video_id=video_id,
        title=title,
        video_path=video_path.resolve(),
        source_url=str(result.get("webpage_url") or url),
        duration=result.get("duration"),
        uploader=result.get("uploader"),
        description=result.get("description"),
    )


def load_local_video(video_path: Path) -> DownloadedVideo:
    """Wrap an already-downloaded local video file for downstream stages."""
    resolved = video_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Input video file not found: {resolved}")

    video_id = _sanitize_slug(resolved.stem)
    return DownloadedVideo(
        video_id=video_id,
        title=resolved.stem,
        video_path=resolved,
        source_url=str(resolved),
    )
