"""CLI entrypoint wiring YT-DLP -> ClipsAI -> (Optional) Postiz."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from pipeline.config import PipelineConfig, ensure_bin_on_path

# Ensure local bin/ (ffmpeg, ffprobe) is on PATH before importing clipsai/yt_dlp.
ensure_bin_on_path()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automated Shorts pipeline: YT-DLP -> ClipsAI -> Postiz"
    )
    parser.add_argument(
        "url",
        nargs="?",
        help="YouTube, Twitch, or any yt-dlp supported URL",
    )
    parser.add_argument(
        "--input",
        type=Path,
        help="Use a local video file instead of downloading via yt-dlp",
    )
    parser.add_argument(
        "--max-clips",
        type=int,
        help="Maximum number of vertical clips to export (default from .env or 5)",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        help="Minimum clip length in seconds (default: 15)",
    )
    parser.add_argument(
        "--max-duration",
        type=int,
        help="Maximum clip length in seconds (default: 60)",
    )
    parser.add_argument(
        "--whisper-model",
        help="WhisperX model size (tiny, base, small, medium, large-v2)",
    )
    parser.add_argument(
        "--language",
        help="Optional ISO 639-1 language code (e.g. en, hi)",
    )
    parser.add_argument(
        "--resize-mode",
        choices=["auto", "clipsai", "center", "none"],
        help="9:16 reframing mode (auto uses ClipsAI speaker tracking if HF_TOKEN/PYANNOTE_AUTH_TOKEN is set, else FFmpeg center 9:16 crop)",
    )
    parser.add_argument(
        "--postiz-upload",
        action="store_true",
        help="Upload generated clips to Postiz (requires POSTIZ_API_KEY in .env)",
    )
    parser.add_argument(
        "--skip-postiz",
        action="store_true",
        help="Skip Postiz upload even if POSTIZ_API_KEY is set",
    )
    parser.add_argument(
        "--postiz-type",
        choices=["draft", "schedule", "now"],
        help="Postiz post mode when uploading (default: draft)",
    )
    parser.add_argument(
        "--schedule-start",
        help="Optional ISO-8601 UTC start time for scheduled Postiz posts (e.g. 2026-12-04T10:00:00Z)",
    )
    parser.add_argument(
        "--list-postiz-channels",
        action="store_true",
        help="List connected Postiz integration IDs and exit",
    )
    parser.add_argument(
        "--push-cloudflare",
        action="store_true",
        help="Upload generated vertical clips and manifest.json to your 24/7 Cloudflare Worker + R2 gallery",
    )
    parser.add_argument(
        "--cookies-file",
        type=Path,
        help="Path to a Netscape-format cookies.txt file for yt-dlp authentication",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    config = PipelineConfig.from_env()
    if args.max_clips is not None:
        config.max_clips = args.max_clips
    if args.min_duration is not None:
        config.min_clip_duration = args.min_duration
    if args.max_duration is not None:
        config.max_clip_duration = args.max_duration
    if args.whisper_model:
        config.whisper_model = args.whisper_model
    if args.language:
        config.language = args.language
    if args.resize_mode:
        config.resize_mode = args.resize_mode
    if args.postiz_type:
        config.postiz_post_type = args.postiz_type
    if args.cookies_file:
        config.cookies_file = args.cookies_file

    if args.list_postiz_channels:
        if not config.postiz_api_key:
            print("Set POSTIZ_API_KEY in .env first.", file=sys.stderr)
            return 1
        from pipeline.postiz_client import PostizClient

        client = PostizClient(config.postiz_base_url, config.postiz_api_key)
        print(json.dumps(client.list_integrations(), indent=2))
        return 0

    if not args.url and not args.input:
        print("Provide a video URL or --input path/to/video.mp4. Run with --help for options.", file=sys.stderr)
        return 2

    from pipeline.clipper import generate_clips
    from pipeline.downloader import download_video, load_local_video
    from pipeline.postiz_client import publish_clips_to_postiz

    # Stage 1: YT-DLP (or local file)
    if args.input:
        video = load_local_video(args.input)
    else:
        video = download_video(
            url=args.url,
            downloads_dir=config.downloads_dir,
            max_height=config.max_video_height,
            cookies_from_browser=config.cookies_from_browser,
            cookies_file=config.cookies_file,
        )

    # Stage 2: ClipsAI (Transcribe -> Find Clips -> Trim -> 9:16 Reframe)
    clips = generate_clips(video=video, config=config)
    if not clips:
        print("No clips generated.")
        return 0

    # Stage 3: Postiz (Optional)
    postiz_posts = []
    should_upload = bool(config.postiz_api_key) and not args.skip_postiz
    if args.postiz_upload:
        if not config.postiz_api_key:
            print("--postiz-upload requested, but POSTIZ_API_KEY is missing in .env.", file=sys.stderr)
            return 1
        should_upload = True

    if should_upload:
        schedule_start = None
        if args.schedule_start:
            schedule_start = datetime.fromisoformat(args.schedule_start.replace("Z", "+00:00")).astimezone(timezone.utc)
        postiz_posts = publish_clips_to_postiz(
            video=video,
            clips=clips,
            config=config,
            schedule_start=schedule_start,
        )
    else:
        logging.info("Postiz upload skipped (local vertical clips saved to %s).", config.output_dir / video.video_id)

    manifest_path = config.output_dir / video.video_id / "manifest.json"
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

    if args.push_cloudflare:
        if not config.cloudflare_worker_url or not config.cloudflare_sync_key:
            print(
                "--push-cloudflare requested, but CLOUDFLARE_WORKER_URL / CLOUDFLARE_SYNC_KEY are missing in .env.",
                file=sys.stderr,
            )
            return 1
        from pipeline.r2_sync import sync_video_to_cloudflare

        sync_res = sync_video_to_cloudflare(
            worker_url=config.cloudflare_worker_url,
            sync_key=config.cloudflare_sync_key,
            output_video_dir=config.output_dir / video.video_id,
        )
        print(f"Synced to Cloudflare R2: {sync_res['gallery_url']}")

    print(f"\nDone! Generated {len(clips)} vertical clip(s):")
    for clip in clips:
        print(f"  [{clip.index}] {clip.clip_path} ({clip.duration:.1f}s, {clip.resize_method})")
    print(f"Manifest: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
