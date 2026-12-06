"""Sync generated vertical clips and manifest.json to the Cloudflare Worker/R2 gallery."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _upload_file(worker_url: str, sync_key: str, video_id: str, file_path: Path, timeout: int = 300) -> dict[str, Any]:
    target = f"{worker_url.rstrip('/')}/api/upload/{video_id}/{file_path.name}"
    size = file_path.stat().st_size
    content_type = "application/json; charset=utf-8" if file_path.suffix == ".json" else "video/mp4"
    headers = {
        "Authorization": f"Bearer {sync_key}",
        "Content-Length": str(size),
        "Content-Type": content_type,
    }
    with file_path.open("rb") as fh:
        resp = requests.put(target, data=fh, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def sync_video_to_cloudflare(
    worker_url: str,
    sync_key: str,
    output_video_dir: Path,
) -> dict[str, Any]:
    """Upload all clip_*.mp4 files and manifest.json in output/<video_id>/ to R2 via the Worker."""
    if not worker_url or not sync_key:
        raise ValueError("CLOUDFLARE_WORKER_URL and CLOUDFLARE_SYNC_KEY must be configured.")

    video_id = output_video_dir.name
    manifest_path = output_video_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")

    uploaded: list[dict[str, Any]] = []
    for clip_file in sorted(output_video_dir.glob("*.mp4")):
        logger.info("Uploading %s to Cloudflare R2...", clip_file.name)
        uploaded.append(_upload_file(worker_url, sync_key, video_id, clip_file))

    logger.info("Uploading manifest.json to Cloudflare R2...")
    uploaded.append(_upload_file(worker_url, sync_key, video_id, manifest_path))

    return {
        "video_id": video_id,
        "gallery_url": worker_url.rstrip("/"),
        "uploaded_files": uploaded,
    }
