"""Stage 3 (Optional): Upload and schedule vertical clips via Postiz Public API v1."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from pipeline.clipper import GeneratedClip
from pipeline.config import PipelineConfig
from pipeline.downloader import DownloadedVideo

logger = logging.getLogger(__name__)


class PostizClient:
    """Thin client for Postiz's /public/v1 REST API."""

    def __init__(self, base_url: str, api_key: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = requests.Session()
        # PublicAuthMiddleware reads raw API key from Authorization header.
        self.session.headers.update({"Authorization": api_key})

    def list_integrations(self) -> list[dict[str, Any]]:
        resp = self.session.get(f"{self.base_url}/integrations", timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def upload_media(self, file_path: Path) -> dict[str, Any]:
        with file_path.open("rb") as fh:
            files = {"file": (file_path.name, fh, "video/mp4")}
            resp = self.session.post(
                f"{self.base_url}/upload",
                files=files,
                timeout=self.timeout,
            )
        resp.raise_for_status()
        return resp.json()

    def create_post(
        self,
        integration_ids: list[str],
        caption: str,
        media: dict[str, Any],
        post_type: str = "draft",
        scheduled_at: datetime | None = None,
    ) -> Any:
        when = scheduled_at or datetime.now(timezone.utc)
        iso_date = when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        media_ref = {
            "id": media["id"],
            "path": media["path"],
        }
        posts_payload = [
            {
                "integration": {"id": integration_id},
                "value": [{"content": caption, "image": [media_ref]}],
                "settings": {},
            }
            for integration_id in integration_ids
        ]
        body = {
            "type": post_type,
            "shortLink": False,
            "date": iso_date,
            "tags": [],
            "posts": posts_payload,
        }
        resp = self.session.post(
            f"{self.base_url}/posts",
            json=body,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()


def _build_caption(video: DownloadedVideo, clip: GeneratedClip) -> str:
    snippet = " ".join(clip.text.split())
    if len(snippet) > 180:
        snippet = snippet[:177].rstrip() + "..."
    if snippet:
        return f"{snippet}\n\n#shorts #clips"
    return f"{video.title} (Clip {clip.index})\n\n#shorts #clips"


def publish_clips_to_postiz(
    video: DownloadedVideo,
    clips: list[GeneratedClip],
    config: PipelineConfig,
    schedule_start: datetime | None = None,
) -> list[dict[str, Any]]:
    """Upload clips to Postiz and create draft/scheduled posts."""
    if not config.postiz_api_key:
        logger.info("POSTIZ_API_KEY not configured; skipping Postiz upload.")
        return []

    client = PostizClient(config.postiz_base_url, config.postiz_api_key)
    integration_ids = list(config.postiz_integration_ids)
    if not integration_ids:
        integrations = client.list_integrations()
        integration_ids = [item["id"] for item in integrations if not item.get("disabled")]

    if not integration_ids:
        raise RuntimeError(
            "No active Postiz integrations found. Connect channels in Postiz or set POSTIZ_INTEGRATION_IDS."
        )

    base_time = schedule_start or (datetime.now(timezone.utc) + timedelta(hours=1))
    created: list[dict[str, Any]] = []

    for idx, clip in enumerate(clips):
        logger.info("Uploading %s to Postiz...", clip.clip_path.name)
        media = client.upload_media(clip.clip_path)
        scheduled_at = base_time + timedelta(hours=idx * config.postiz_schedule_gap_hours)
        caption = _build_caption(video, clip)
        result = client.create_post(
            integration_ids=integration_ids,
            caption=caption,
            media=media,
            post_type=config.postiz_post_type,
            scheduled_at=scheduled_at,
        )
        created.append(
            {
                "clip_index": clip.index,
                "media": media,
                "post_type": config.postiz_post_type,
                "scheduled_at": scheduled_at.isoformat(),
                "response": result,
            }
        )

    return created
