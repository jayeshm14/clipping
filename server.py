"""Self-hosted FastAPI web dashboard & job server for the Shorts clipping pipeline."""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pipeline.config import PipelineConfig, ROOT_DIR, ensure_bin_on_path

ensure_bin_on_path()

logger = logging.getLogger("pipeline.server")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)

WEB_DIR = ROOT_DIR / "web"


def _verify_access(x_pipeline_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("PIPELINE_ACCESS_KEY", "").strip()
    if expected and x_pipeline_key != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Pipeline-Key")


@dataclass
class JobRecord:
    job_id: str
    url: str
    status: str = "queued"
    stage: str = "queued"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    video_id: str | None = None
    title: str | None = None
    error: str | None = None
    clips: list[dict[str, Any]] = field(default_factory=list)
    postiz_posts: list[dict[str, Any]] = field(default_factory=list)


class CreateJobRequest(BaseModel):
    url: str = Field(..., min_length=5, description="YouTube, Twitch, or yt-dlp supported URL")
    max_clips: int = Field(default=5, ge=1, le=20)
    min_duration: int = Field(default=15, ge=5, le=180)
    max_duration: int = Field(default=60, ge=10, le=300)
    whisper_model: str = Field(default="tiny")
    resize_mode: str = Field(default="auto")
    publish_to_postiz: bool = Field(default=False)
    postiz_type: str = Field(default="draft")


class PublishRequest(BaseModel):
    postiz_type: str = Field(default="draft")


_jobs: dict[str, JobRecord] = {}
_jobs_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=1)

app = FastAPI(title="Clipping Pipeline", version="1.0.0")


def _update_job(job_id: str, **updates: Any) -> None:
    with _jobs_lock:
        job = _jobs[job_id]
        for key, value in updates.items():
            setattr(job, key, value)
        job.updated_at = datetime.now(timezone.utc).isoformat()


def _run_job(job_id: str, req: CreateJobRequest) -> None:
    from pipeline.clipper import generate_clips
    from pipeline.downloader import download_video
    from pipeline.postiz_client import publish_clips_to_postiz

    try:
        config = PipelineConfig.from_env()
        config.max_clips = req.max_clips
        config.min_clip_duration = req.min_duration
        config.max_clip_duration = req.max_duration
        config.whisper_model = req.whisper_model
        config.resize_mode = req.resize_mode
        config.postiz_post_type = req.postiz_type

        _update_job(job_id, status="running", stage="downloading")
        video = download_video(
            url=req.url,
            downloads_dir=config.downloads_dir,
            max_height=config.max_video_height,
            cookies_from_browser=config.cookies_from_browser,
        )
        _update_job(job_id, video_id=video.video_id, title=video.title, stage="clipping")

        clips = generate_clips(video=video, config=config)

        postiz_posts: list[dict[str, Any]] = []
        if req.publish_to_postiz and clips:
            _update_job(job_id, stage="publishing")
            postiz_posts = publish_clips_to_postiz(video=video, clips=clips, config=config)

        manifest_dir = config.output_dir / video.video_id
        manifest_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = manifest_dir / "manifest.json"
        manifest = {
            "source": {
                "video_id": video.video_id,
                "title": video.title,
                "source_url": video.source_url,
                "video_path": str(video.video_path),
                "duration": video.duration,
                "uploader": video.uploader,
            },
            "clips": [clip.to_dict() for clip in clips],
            "postiz_posts": postiz_posts,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

        _update_job(
            job_id,
            status="completed",
            stage="done",
            clips=manifest["clips"],
            postiz_posts=postiz_posts,
        )
    except Exception as exc:
        logger.exception("Job %s failed", job_id)
        _update_job(job_id, status="failed", stage="error", error=str(exc))


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    config = PipelineConfig.from_env(detect_device=False)
    return {
        "status": "ok",
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "cloudflared": bool(shutil.which("cloudflared")),
        "postiz_base_url": config.postiz_base_url,
        "postiz_configured": bool(config.postiz_api_key),
        "pyannote_configured": bool(config.pyannote_auth_token),
        "access_protected": bool(os.getenv("PIPELINE_ACCESS_KEY", "").strip()),
    }


@app.get("/api/jobs")
def list_jobs() -> list[dict[str, Any]]:
    with _jobs_lock:
        return [asdict(j) for j in reversed(list(_jobs.values()))]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, Any]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return asdict(job)


@app.post("/api/jobs", dependencies=[Depends(_verify_access)])
def create_job(req: CreateJobRequest) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:10]
    record = JobRecord(job_id=job_id, url=req.url)
    with _jobs_lock:
        _jobs[job_id] = record
    _executor.submit(_run_job, job_id, req)
    return asdict(record)


@app.get("/api/videos")
def list_videos() -> list[dict[str, Any]]:
    config = PipelineConfig.from_env(detect_device=False)
    if not config.output_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for manifest_file in sorted(config.output_dir.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            vid = manifest_file.parent.name
            for clip in data.get("clips", []):
                filename = Path(clip["clip_path"]).name
                clip["media_url"] = f"/media/{vid}/{filename}"
            items.append(data)
        except Exception:
            continue
    return items


@app.get("/api/postiz/channels")
def list_postiz_channels() -> Any:
    from pipeline.postiz_client import PostizClient

    config = PipelineConfig.from_env()
    if not config.postiz_api_key:
        return {"configured": False, "channels": []}
    client = PostizClient(config.postiz_base_url, config.postiz_api_key)
    return {"configured": True, "channels": client.list_integrations()}


@app.post("/api/videos/{video_id}/publish", dependencies=[Depends(_verify_access)])
def publish_existing_video(video_id: str, req: PublishRequest) -> dict[str, Any]:
    from pipeline.clipper import GeneratedClip
    from pipeline.downloader import DownloadedVideo
    from pipeline.postiz_client import publish_clips_to_postiz

    config = PipelineConfig.from_env()
    if not config.postiz_api_key:
        raise HTTPException(status_code=400, detail="POSTIZ_API_KEY is not set in .env")

    manifest_path = config.output_dir / video_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Video manifest not found")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    src = data["source"]
    video = DownloadedVideo(
        video_id=src["video_id"],
        title=src["title"],
        video_path=Path(src["video_path"]),
        source_url=src["source_url"],
        duration=src.get("duration"),
        uploader=src.get("uploader"),
    )
    clips = [
        GeneratedClip(
            index=c["index"],
            clip_path=Path(c["clip_path"]),
            raw_clip_path=Path(c["raw_clip_path"]),
            start_time=c["start_time"],
            end_time=c["end_time"],
            duration=c["duration"],
            text=c["text"],
            resize_method=c["resize_method"],
        )
        for c in data.get("clips", [])
    ]
    config.postiz_post_type = req.postiz_type
    posts = publish_clips_to_postiz(video=video, clips=clips, config=config)
    data["postiz_posts"] = posts
    manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"published": len(posts), "postiz_posts": posts}


output_dir = PipelineConfig.from_env(detect_device=False).output_dir
output_dir.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(output_dir)), name="media")
