"""Configuration and environment helpers for the clipping pipeline."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT_DIR / "bin"


def ensure_bin_on_path() -> None:
    """Prepend the local bin directory (ffmpeg/ffprobe) to PATH and set local cache dirs."""
    if BIN_DIR.is_dir():
        bin_str = str(BIN_DIR)
        current_path = os.environ.get("PATH", "")
        parts = current_path.split(os.pathsep) if current_path else []
        if bin_str not in parts:
            os.environ["PATH"] = f"{bin_str}{os.pathsep}{current_path}" if current_path else bin_str
    if not os.environ.get("MPLCONFIGDIR"):
        mpl_dir = ROOT_DIR / "work" / ".mplconfig"
        mpl_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(mpl_dir)
    if not os.environ.get("NLTK_DATA"):
        nltk_dir = ROOT_DIR / "work" / "nltk_data"
        nltk_dir.mkdir(parents=True, exist_ok=True)
        os.environ["NLTK_DATA"] = str(nltk_dir)


def _detect_default_device() -> str:
    """Return 'cuda' only if PyTorch CUDA is usable, otherwise 'cpu'."""
    try:
        import torch

        if torch.cuda.is_available():
            major, minor = torch.cuda.get_device_capability(0)
            # Modern PyTorch wheels require compute capability >= 5.0 (Maxwell+)
            if (major, minor) >= (5, 0):
                return "cuda"
    except Exception:
        pass
    return "cpu"


@dataclass
class PipelineConfig:
    """Runtime settings for download, clipping, reframing, and Postiz upload."""

    downloads_dir: Path = ROOT_DIR / "downloads"
    work_dir: Path = ROOT_DIR / "work"
    output_dir: Path = ROOT_DIR / "output"

    # YT-DLP settings
    max_video_height: int = 1080
    cookies_from_browser: str | None = None
    cookies_file: Path | None = None

    # ClipsAI settings
    whisper_model: str = "tiny"
    device: str = "auto"
    precision: str = "auto"
    language: str | None = None
    min_clip_duration: int = 15
    max_clip_duration: int = 60
    max_clips: int = 5
    resize_mode: str = "auto"  # auto | clipsai | center | none
    pyannote_auth_token: str | None = None

    # Postiz settings (optional)
    postiz_base_url: str = "https://api.postiz.com/public/v1"
    postiz_api_key: str | None = None
    postiz_integration_ids: list[str] = field(default_factory=list)
    postiz_post_type: str = "draft"  # draft | schedule | now
    postiz_schedule_gap_hours: int = 6

    # Cloudflare 24/7 Worker + R2 gallery sync (optional)
    cloudflare_worker_url: str | None = None
    cloudflare_sync_key: str | None = None

    @classmethod
    def from_env(cls, detect_device: bool = True) -> "PipelineConfig":
        """Load configuration from .env and process environment variables."""
        load_dotenv(ROOT_DIR / ".env")
        ensure_bin_on_path()

        raw_ids = os.getenv("POSTIZ_INTEGRATION_IDS", "")
        integration_ids = [item.strip() for item in raw_ids.split(",") if item.strip()]

        device = os.getenv("PIPELINE_DEVICE", "auto").strip().lower()
        if device == "auto":
            device = _detect_default_device() if detect_device else "cpu"

        precision = os.getenv("WHISPER_PRECISION", "auto").strip().lower()
        if precision == "auto":
            precision = "float16" if device == "cuda" else "int8"

        hf_token = (
            os.getenv("PYANNOTE_AUTH_TOKEN")
            or os.getenv("HF_TOKEN")
            or None
        )

        return cls(
            downloads_dir=Path(os.getenv("DOWNLOADS_DIR", ROOT_DIR / "downloads")),
            work_dir=Path(os.getenv("WORK_DIR", ROOT_DIR / "work")),
            output_dir=Path(os.getenv("OUTPUT_DIR", ROOT_DIR / "output")),
            max_video_height=int(os.getenv("MAX_VIDEO_HEIGHT", "1080")),
            cookies_from_browser=os.getenv("YTDLP_COOKIES_FROM_BROWSER") or None,
            cookies_file=Path(raw_cf) if (raw_cf := (os.getenv("YTDLP_COOKIES_FILE") or "").strip()) else None,
            whisper_model=os.getenv("WHISPER_MODEL", "tiny"),
            device=device,
            precision=precision,
            language=os.getenv("TRANSCRIPT_LANGUAGE") or None,
            min_clip_duration=int(os.getenv("MIN_CLIP_DURATION", "15")),
            max_clip_duration=int(os.getenv("MAX_CLIP_DURATION", "60")),
            max_clips=int(os.getenv("MAX_CLIPS", "5")),
            resize_mode=os.getenv("RESIZE_MODE", "auto").strip().lower(),
            pyannote_auth_token=hf_token,
            postiz_base_url=os.getenv("POSTIZ_BASE_URL", "https://api.postiz.com/public/v1").rstrip("/"),
            postiz_api_key=os.getenv("POSTIZ_API_KEY") or None,
            postiz_integration_ids=integration_ids,
            postiz_post_type=os.getenv("POSTIZ_POST_TYPE", "draft").strip().lower(),
            postiz_schedule_gap_hours=int(os.getenv("POSTIZ_SCHEDULE_GAP_HOURS", "6")),
            cloudflare_worker_url=(os.getenv("CLOUDFLARE_WORKER_URL") or "").rstrip("/") or None,
            cloudflare_sync_key=os.getenv("CLOUDFLARE_SYNC_KEY") or None,
        )
