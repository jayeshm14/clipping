"""Stage 2: Detect viral moments, trim clips, and reframe to 9:16 vertical via ClipsAI."""

from __future__ import annotations

import inspect
import logging
import os
import subprocess
import uuid
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from clipsai import ClipFinder, MediaEditor, Transcriber, Transcription, resize
from clipsai.filesys.json_file import JSONFile

from pipeline.config import PipelineConfig
from pipeline.downloader import DownloadedVideo

logger = logging.getLogger(__name__)


def apply_pyannote_v4_compat() -> None:
    """Ensure upstream clipsai works with pyannote.audio 4.x without torchcodec."""
    from pyannote.audio import Pipeline
    import clipsai.diarize.pyannote as pyannote_mod

    if getattr(pyannote_mod.PyannoteDiarizer, "_pyannote_v4_compat_applied", False):
        return
    if "use_auth_token" in inspect.signature(Pipeline.from_pretrained).parameters:
        pyannote_mod.PyannoteDiarizer._pyannote_v4_compat_applied = True
        return

    import numpy as np
    import torch
    from clipsai.utils.pytorch import assert_compute_device_available, get_compute_device

    def _patched_init(self: Any, auth_token: str, device: str | None = None) -> None:
        if device is None:
            device = get_compute_device()
        assert_compute_device_available(device)
        self.pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            token=auth_token,
        ).to(torch.device(device))

    def _patched_diarize(
        self: Any,
        audio_file: Any,
        min_segment_duration: float = 1.5,
        time_precision: int = 6,
    ) -> list[dict[str, Any]]:
        created_wav = not audio_file.has_file_extension("wav")
        if not created_wav:
            wav_file = audio_file
        else:
            wav_file_path = os.path.join(
                audio_file.get_parent_dir_path(),
                f"{audio_file.get_filename_without_extension()}{uuid.uuid4().hex}.wav",
            )
            wav_file = audio_file.extract_audio(
                extracted_audio_file_path=wav_file_path,
                audio_codec="pcm_s16le",
                overwrite=False,
            )

        try:
            with wave.open(wav_file.path, "rb") as wf:
                sample_rate = wf.getframerate()
                num_channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                raw_frames = wf.readframes(wf.getnframes())

            if sample_width == 2:
                audio_np = np.frombuffer(raw_frames, dtype=np.int16).astype(np.float32) / 32768.0
            elif sample_width == 4:
                audio_np = np.frombuffer(raw_frames, dtype=np.int32).astype(np.float32) / 2147483648.0
            else:
                audio_np = np.frombuffer(raw_frames, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0

            waveform = torch.from_numpy(audio_np.reshape(-1, num_channels).T.copy())
            pyannote_output = self.pipeline({"waveform": waveform, "sample_rate": sample_rate})
            pyannote_segments = getattr(pyannote_output, "speaker_diarization", pyannote_output)
            return self._adjust_segments(
                pyannote_segments=pyannote_segments,
                min_segment_duration=min_segment_duration,
                duration=audio_file.get_duration(),
                time_precision=time_precision,
            )
        finally:
            if created_wav:
                wav_file.delete()

    pyannote_mod.PyannoteDiarizer.__init__ = _patched_init
    pyannote_mod.PyannoteDiarizer.diarize = _patched_diarize
    pyannote_mod.PyannoteDiarizer._pyannote_v4_compat_applied = True


@dataclass
class GeneratedClip:
    """Output metadata for one generated vertical short clip."""

    index: int
    clip_path: Path
    raw_clip_path: Path
    start_time: float
    end_time: float
    duration: float
    text: str
    resize_method: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["clip_path"] = str(self.clip_path)
        data["raw_clip_path"] = str(self.raw_clip_path)
        return data


def _center_crop_vertical(input_video: Path, output_video: Path) -> None:
    """Fallback 9:16 vertical crop + 1080x1920 scale using FFmpeg."""
    output_video.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        "crop='min(iw,ih*9/16)':'min(ih,iw*16/9)':"
        "'(iw-min(iw,ih*9/16))/2':'(ih-min(ih,iw*16/9))/2',"
        "scale=1080:1920:flags=lanczos"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_video),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(output_video),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _scale_to_1080x1920(input_video: Path, output_video: Path) -> None:
    """Normalize ClipsAI-resized clip dimensions to 1080x1920 for Shorts/Reels."""
    output_video.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_video),
        "-vf",
        "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(output_video),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _transcribe_with_cache(
    video_path: Path,
    cache_path: Path,
    config: PipelineConfig,
) -> Transcription:
    if cache_path.is_file():
        logger.info("Using cached transcript: %s", cache_path)
        return Transcription(JSONFile(str(cache_path)))

    logger.info(
        "Transcribing with WhisperX (model=%s, device=%s, precision=%s)...",
        config.whisper_model,
        config.device,
        config.precision,
    )
    transcriber = Transcriber(
        model_size=config.whisper_model,
        device=config.device,
        precision=config.precision,
    )
    transcription = transcriber.transcribe(
        audio_file_path=str(video_path),
        iso6391_lang_code=config.language,
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    transcription.store_as_json_file(str(cache_path))
    return transcription


def generate_clips(
    video: DownloadedVideo,
    config: PipelineConfig,
) -> list[GeneratedClip]:
    """Transcribe source video, find best clips, trim them, and reframe to 9:16."""
    work_video_dir = config.work_dir / video.video_id
    raw_clips_dir = work_video_dir / "raw_clips"
    resized_tmp_dir = work_video_dir / "resized_tmp"
    out_video_dir = config.output_dir / video.video_id
    for directory in (work_video_dir, raw_clips_dir, resized_tmp_dir, out_video_dir):
        directory.mkdir(parents=True, exist_ok=True)

    transcript_path = work_video_dir / "transcript.json"
    transcription = _transcribe_with_cache(video.video_path, transcript_path, config)

    clipfinder = ClipFinder(
        device=config.device,
        min_clip_duration=config.min_clip_duration,
        max_clip_duration=config.max_clip_duration,
    )
    candidates = clipfinder.find_clips(transcription=transcription)
    if not candidates:
        logger.warning("ClipsAI found no clips matching %s-%ss.", config.min_clip_duration, config.max_clip_duration)
        return []

    # Filter to valid positive durations within max_clip_duration and keep top N.
    valid_clips = [
        c
        for c in candidates
        if (c.end_time - c.start_time) >= max(5.0, float(config.min_clip_duration) * 0.8)
        and (c.end_time - c.start_time) <= float(config.max_clip_duration) + 2.0
    ]
    if not valid_clips:
        valid_clips = candidates

    selected = valid_clips[: config.max_clips]
    logger.info("Found %d candidate clips; processing %d clip(s).", len(candidates), len(selected))

    editor = MediaEditor()
    source_media = editor.instantiate_as_temporal_media_file(str(video.video_path))
    full_text = transcription.text or ""

    results: list[GeneratedClip] = []
    for idx, clip in enumerate(selected, start=1):
        start_time = round(float(clip.start_time), 3)
        end_time = round(float(clip.end_time), 3)
        duration = round(end_time - start_time, 3)

        raw_path = raw_clips_dir / f"clip_{idx:02d}_raw.mp4"
        final_path = out_video_dir / f"clip_{idx:02d}.mp4"

        logger.info("Trimming clip %d/%d: %.2fs -> %.2fs (%.1fs)", idx, len(selected), start_time, end_time, duration)
        trimmed = editor.trim(
            media_file=source_media,
            start_time=start_time,
            end_time=end_time,
            trimmed_media_file_path=str(raw_path),
            overwrite=True,
            video_codec="libx264",
            audio_codec="aac",
            crf="20",
            preset="veryfast",
        )
        if trimmed is None or not raw_path.exists():
            raise RuntimeError(f"MediaEditor.trim failed for clip {idx} ({start_time}s-{end_time}s)")

        resize_method = config.resize_mode
        if resize_method == "none":
            final_path.write_bytes(raw_path.read_bytes())
        elif resize_method in ("auto", "clipsai") and config.pyannote_auth_token:
            try:
                apply_pyannote_v4_compat()
                logger.info("Reframing clip %d with ClipsAI speaker-tracking (9:16)...", idx)
                crops = resize(
                    video_file_path=str(raw_path),
                    pyannote_auth_token=config.pyannote_auth_token,
                    aspect_ratio=(9, 16),
                    device=config.device,
                )
                pre_scale_path = resized_tmp_dir / f"clip_{idx:02d}_crops.mp4"
                raw_media_file = editor.instantiate_as_temporal_media_file(str(raw_path))
                resized_file = editor.resize_video(
                    original_video_file=raw_media_file,
                    resized_video_file_path=str(pre_scale_path),
                    width=crops.crop_width,
                    height=crops.crop_height,
                    segments=crops.to_dict()["segments"],
                    overwrite=True,
                )
                if resized_file is None or not pre_scale_path.exists():
                    raise RuntimeError("MediaEditor.resize_video returned None")
                _scale_to_1080x1920(pre_scale_path, final_path)
                resize_method = "clipsai_speaker_track"
            except Exception as exc:
                if resize_method == "clipsai":
                    raise
                logger.warning("ClipsAI speaker-track resize failed (%s); falling back to 9:16 center crop.", exc)
                _center_crop_vertical(raw_path, final_path)
                resize_method = "ffmpeg_center_9x16"
        else:
            if resize_method == "clipsai" and not config.pyannote_auth_token:
                raise RuntimeError("RESIZE_MODE=clipsai requires PYANNOTE_AUTH_TOKEN or HF_TOKEN in .env")
            logger.info("Reframing clip %d to 9:16 vertical (1080x1920 center crop)...", idx)
            _center_crop_vertical(raw_path, final_path)
            resize_method = "ffmpeg_center_9x16"

        excerpt = full_text[clip.start_char : clip.end_char].strip()
        results.append(
            GeneratedClip(
                index=idx,
                clip_path=final_path.resolve(),
                raw_clip_path=raw_path.resolve(),
                start_time=start_time,
                end_time=end_time,
                duration=duration,
                text=excerpt,
                resize_method=resize_method,
            )
        )

    return results
