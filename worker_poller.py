"""Poll the 24/7 Cloudflare Worker R2 job queue and execute clipping jobs locally."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from pipeline.config import PipelineConfig, ensure_bin_on_path

ensure_bin_on_path()

logger = logging.getLogger(__name__)


def _auth_headers(sync_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {sync_key}"}


def fetch_queued_jobs(worker_url: str, sync_key: str, timeout: int = 30) -> list[dict[str, Any]]:
    """Fetch queued jobs from the Cloudflare Worker."""
    endpoint = f"{worker_url.rstrip('/')}/api/jobs"
    resp = requests.get(
        endpoint,
        params={"status": "queued"},
        headers=_auth_headers(sync_key),
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, list):
        return payload
    jobs = payload.get("jobs", [])
    return jobs if isinstance(jobs, list) else []


def claim_job(
    worker_url: str,
    sync_key: str,
    job_id: str,
    stage: str = "downloading",
    timeout: int = 30,
) -> bool:
    """Attempt to claim a queued job. Returns False if already claimed (409)."""
    endpoint = f"{worker_url.rstrip('/')}/api/jobs/{job_id}/claim"
    resp = requests.post(
        endpoint,
        json={"stage": stage},
        headers=_auth_headers(sync_key),
        timeout=timeout,
    )
    if resp.status_code == 409:
        logger.info("Job %s already claimed by another worker.", job_id)
        return False
    resp.raise_for_status()
    return True


def complete_job(
    worker_url: str,
    sync_key: str,
    job_id: str,
    status: str,
    stage: str,
    video_id: str | None = None,
    error: str | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Report final job state back to the Cloudflare Worker."""
    endpoint = f"{worker_url.rstrip('/')}/api/jobs/{job_id}/complete"
    body: dict[str, Any] = {
        "status": status,
        "stage": stage,
        "video_id": video_id,
        "error": error,
    }
    resp = requests.post(
        endpoint,
        json=body,
        headers=_auth_headers(sync_key),
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def trigger_postiz_publish(
    worker_url: str,
    sync_key: str,
    video_id: str,
    postiz_action: str,
    timeout: int = 120,
) -> dict[str, Any]:
    """Trigger the Worker's Postiz OAuth publisher after clips finish uploading."""
    endpoint = f"{worker_url.rstrip('/')}/api/videos/{video_id}/publish"
    resp = requests.post(
        endpoint,
        json={"postiz_type": postiz_action},
        headers=_auth_headers(sync_key),
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


def _job_config(base_config: PipelineConfig, job: dict[str, Any]) -> PipelineConfig:
    updates: dict[str, Any] = {}
    if job.get("max_clips") is not None:
        updates["max_clips"] = int(job["max_clips"])
    if job.get("min_duration") is not None:
        updates["min_clip_duration"] = int(job["min_duration"])
    if job.get("max_duration") is not None:
        updates["max_clip_duration"] = int(job["max_duration"])
    if job.get("whisper_model"):
        updates["whisper_model"] = str(job["whisper_model"])
    if job.get("resize_mode"):
        updates["resize_mode"] = str(job["resize_mode"])
    return replace(base_config, **updates)


def process_one_job(
    job: dict[str, Any],
    base_config: PipelineConfig,
    worker_url: str,
    sync_key: str,
) -> str | None:
    """Claim, execute, sync, and complete one queued job. Returns video_id if claimed."""
    job_id = str(job.get("job_id") or job.get("id") or "")
    url = str(job.get("url") or "").strip()
    if not job_id or not url:
        logger.warning("Skipping malformed job payload: %s", job)
        return None

    if not claim_job(worker_url, sync_key, job_id, stage="downloading"):
        return None

    job_cfg = _job_config(base_config, job)
    logger.info(
        "Processing job %s: url=%s max_clips=%d model=%s resize=%s",
        job_id,
        url,
        job_cfg.max_clips,
        job_cfg.whisper_model,
        job_cfg.resize_mode,
    )

    from pipeline.clipper import generate_clips
    from pipeline.downloader import download_video
    from pipeline.r2_sync import sync_video_to_cloudflare

    video_id: str | None = None
    try:
        video = download_video(
            url=url,
            downloads_dir=job_cfg.downloads_dir,
            max_height=job_cfg.max_video_height,
            cookies_from_browser=job_cfg.cookies_from_browser,
            cookies_file=job_cfg.cookies_file,
        )
        video_id = video.video_id

        clips = generate_clips(video=video, config=job_cfg)
        if not clips:
            raise RuntimeError("ClipsAI produced 0 clips matching the requested duration range.")

        out_video_dir = job_cfg.output_dir / video.video_id
        out_video_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = out_video_dir / "manifest.json"
        manifest = {
            "source": {
                "video_id": video.video_id,
                "title": video.title,
                "source_url": video.source_url,
                "video_path": str(video.video_path),
                "duration": video.duration,
                "uploader": video.uploader,
                "job_id": job_id,
                "processed_at": datetime.now(timezone.utc).isoformat(),
            },
            "clips": [clip.to_dict() for clip in clips],
            "postiz_posts": [],
        }
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

        sync_video_to_cloudflare(
            worker_url=worker_url,
            sync_key=sync_key,
            output_video_dir=out_video_dir,
        )

        postiz_action = str(job.get("postiz_action") or "none").lower()
        if postiz_action in ("draft", "schedule", "now"):
            try:
                publish_res = trigger_postiz_publish(worker_url, sync_key, video.video_id, postiz_action)
                logger.info("Published %s to Postiz (%s): %s", video.video_id, postiz_action, publish_res)
            except Exception as exc:
                logger.warning("Clips uploaded for %s, but Postiz publish (%s) failed: %s", video.video_id, postiz_action, exc)

        complete_job(
            worker_url=worker_url,
            sync_key=sync_key,
            job_id=job_id,
            status="completed",
            stage="done",
            video_id=video.video_id,
        )
        logger.info("Completed job %s -> video_id=%s (%d clips)", job_id, video.video_id, len(clips))
        return video.video_id
    except Exception as exc:
        logger.exception("Job %s failed: %s", job_id, exc)
        try:
            complete_job(
                worker_url=worker_url,
                sync_key=sync_key,
                job_id=job_id,
                status="failed",
                stage="error",
                video_id=video_id,
                error=str(exc),
            )
        except Exception as report_exc:
            logger.error("Failed to report error state for job %s: %s", job_id, report_exc)
        return None


def run_poll_cycle(config: PipelineConfig, worker_url: str, sync_key: str) -> int:
    """Fetch queued jobs once and process each claimed job. Returns processed count."""
    jobs = fetch_queued_jobs(worker_url, sync_key)
    processed = 0
    for job in jobs:
        if process_one_job(job, config, worker_url, sync_key):
            processed += 1
    return processed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cloudflare R2 queue poller for clipping-pipeline")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    parser.add_argument("--worker-url", help="Override CLOUDFLARE_WORKER_URL from .env")
    parser.add_argument("--sync-key", help="Override CLOUDFLARE_SYNC_KEY from .env")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    config = PipelineConfig.from_env()
    worker_url = (args.worker_url or config.cloudflare_worker_url or "").strip().rstrip("/")
    sync_key = (args.sync_key or config.cloudflare_sync_key or "").strip()
    if not worker_url or not sync_key:
        print("Set CLOUDFLARE_WORKER_URL and CLOUDFLARE_SYNC_KEY in .env first.", file=sys.stderr)
        return 1

    logger.info("Polling Cloudflare queue at %s/api/jobs (interval=%ds)", worker_url, args.interval)
    while True:
        try:
            count = run_poll_cycle(config, worker_url, sync_key)
            if count:
                logger.info("Poll cycle processed %d job(s).", count)
        except KeyboardInterrupt:
            logger.info("Poller stopped by user.")
            return 0
        except Exception as exc:
            logger.error("Poll cycle error: %s", exc)

        if args.once:
            return 0
        time.sleep(max(3, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
