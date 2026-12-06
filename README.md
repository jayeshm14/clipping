# Automated Shorts Pipeline (`yt-dlp` → `ClipsAI` → `Postiz`)

End-to-end local pipeline in `e:\Projects\clipping-pipeline` combining:
1. **[yt-dlp](./repos/yt-dlp)** — downloads YouTube, Twitch, and other supported videos at up to 1080p MP4.
2. **[ClipsAI](./repos/clipsai)** — transcribes speech with WhisperX, detects clip segments with `ClipFinder`, trims clips with `MediaEditor`, and reframes to **9:16 vertical** (`1080x1920`).
3. **[Postiz](./repos/postiz-app)** *(optional)* — uploads and drafts/schedules clips to Shorts, Reels, TikTok, and X via Postiz Public API v1 (`/public/v1/upload` and `/public/v1/posts`).

---

## Quick Start

### 1. Run on a YouTube or Twitch URL (local vertical clips only)
```powershell
.\run.ps1 "https://www.youtube.com/watch?v=YOUR_VIDEO_ID"
```

### 2. Run on a local video file
```powershell
.\run.ps1 --input "C:\path\to\podcast.mp4" --max-clips 3 --min-duration 15 --max-duration 60
```

Outputs are saved to:
- `downloads/<video_id>/` — downloaded source video
- `work/<video_id>/transcript.json` — cached WhisperX transcript
- `output/<video_id>/clip_01.mp4`, `clip_02.mp4`, ... — ready-to-upload **9:16 vertical MP4s**
- `output/<video_id>/manifest.json` — timestamps, transcript excerpts, and file paths

---

## Configuration (`.env`)

Copy `.env.example` to `.env` (already pre-created) to customize defaults:

- **Speaker-tracking 9:16 reframing (optional):** Set `PYANNOTE_AUTH_TOKEN` (a Hugging Face token with access accepted at `https://huggingface.co/pyannote/speaker-diarization-3.1`). Without a token, the pipeline automatically uses an FFmpeg 9:16 center crop (`1080x1920`) so everything runs locally with zero API keys.
- **Postiz auto-posting (optional):** Set `POSTIZ_API_KEY` (from Postiz Cloud or a self-hosted `postiz-app` instance) and optionally `POSTIZ_INTEGRATION_IDS`. Run `.\run.ps1 --list-postiz-channels` to inspect your connected channel IDs.

---

## 24/7 Cloudflare Worker + R2 Gallery (Free Plan)

A standalone gallery, URL queue, & Postiz publisher Worker is deployed at **`https://clipping-pipeline.jayesh-sharma14.workers.dev`** backed by R2 bucket `clipping-pipeline-clips`:
- Source: [`cloudflare-worker/worker.js`](./cloudflare-worker/worker.js) & [`cloudflare-worker/cloudflare.config.ts`](./cloudflare-worker/cloudflare.config.ts)
- **Queue a YouTube URL straight from the Cloudflare web UI**:
  1. **100% Cloud via GitHub Actions** ([`.github/workflows/clip-to-cloudflare.yml`](./.github/workflows/clip-to-cloudflare.yml)):
     - Set GitHub repository secrets on `jayeshm14/clipping`: `CLOUDFLARE_WORKER_URL`, `CLOUDFLARE_SYNC_KEY`, optionally `PYANNOTE_AUTH_TOKEN`, and `YT_COOKIES` (Netscape `cookies.txt` export from a logged-in YouTube session — required when YouTube prompts GitHub runner IPs with "Sign in to confirm you’re not a bot").
     - Add a Cloudflare Worker secret named `GITHUB_TOKEN` (fine-grained GitHub PAT with `Actions: Read and write` for `jayeshm14/clipping`) so submitting a URL in the UI triggers GitHub Actions automatically.
  2. **Or poll the Cloudflare queue from your PC**:
     ```powershell
     .\run_worker.ps1
     ```
- Or run a URL manually and sync generated clips from your PC to R2:
  ```powershell
  .\run.ps1 "https://www.youtube.com/watch?v=YOUR_VIDEO_ID" --push-cloudflare
  ```

---

## Self-Hosted Web UI & Cloudflare Tunnel

### 1. Start the Clipping Dashboard + Cloudflare Quick Tunnel
```powershell
.\start_server.ps1 -Tunnel
```
This starts the FastAPI dashboard on `http://127.0.0.1:8000` and exposes it over HTTPS at a generated `https://<random>.trycloudflare.com` URL using `bin/cloudflared.exe`.

*(Tip: set `PIPELINE_ACCESS_KEY` in `.env` before exposing the dashboard publicly so job creation and Postiz publishing require the `X-Pipeline-Key` header.)*

### 2. Self-Host Postiz + Cloudflare Quick Tunnel (Requires Docker Desktop)
On Windows, install WSL2 + Docker Desktop first from an **Administrator PowerShell** (reboot if prompted):
```powershell
wsl --install
winget install -e --id Docker.DockerDesktop
```
Then start self-hosted Postiz (`http://localhost:4007`) + its Cloudflare Quick Tunnel:
```powershell
.\start_postiz.ps1 -Tunnel
```
Once Postiz is running, create your account, grab your API key from Postiz settings, and update `.env`:
```env
POSTIZ_BASE_URL=http://localhost:4007/api/public/v1
POSTIZ_API_KEY=your_postiz_api_key
```

---

## Project Layout

```text
clipping-pipeline/
├── repos/
│   ├── yt-dlp/       # Cloned yt-dlp repo (editable install in .venv)
│   ├── clipsai/      # Cloned ClipsAI repo