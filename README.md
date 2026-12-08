<img width="1348" height="627" alt="image" src="https://github.com/user-attachments/assets/b1b47873-f175-466a-bca8-39ec655808a3" />

<img width="1366" height="768" alt="image" src="https://github.com/user-attachments/assets/b1a183e8-d94c-404b-b0f9-d56e26b8c141" />

# YouTubeAgency

Private, single-owner, local-first YouTube Shorts automation platform running on Python 3.11+ and SQLite at zero recurring cost.

## Architecture Overview

- **Local-First HTTP Server & Dashboard**: Python 3.11 standard-library `ThreadingHTTPServer` bound strictly to `127.0.0.1:8000` with a vanilla HTML/JS/CSS dashboard (`dashboard/`).
- **SQLite Persistence**: Stores tasks, activity logs, source validation records, analysis runs, candidate moments, exported clips, clip metadata, and YouTube upload queue state in `database/agency.db`.
- **Sequential Low-RAM Pipeline**: Uses a single shared `_processing_lock` (`max_concurrent_tasks = 1`) and `unload_model()` (`keep_alive: 0`) before Whisper/FFmpeg so the full pipeline runs reliably on ~7.2 GB RAM / CPU-only machines.
- **End-to-End Autopilot (`Link-to-Short`)**:
  1. **Retrieve & Inspect**: Downloads permitted URLs via `yt-dlp` into `media/incoming/` (with disk-space guard) and inspects media via `ffprobe`.
  2. **Transcribe & Detect Hooks**: Runs CPU-only OpenAI Whisper (`fp16=False`) to extract timestamped segments.
  3. **AI Hook Ranking & Metadata**: Uses local Ollama (`qwen2.5-coder:3b`) to rank top hook moments and generate grounded YouTube Shorts titles, descriptions, and tags.
  4. **9:16 Shorts Rendering**: Renders `1080x1920` vertical MP4 clips with burned-in `.srt` captions and thumbnails via `ffmpeg`.
  5. **Approval Queue & Publishing**: Lands clips in `pending_review`, generates one-time HMAC-signed Approve/Reject email links (`media/outbox/` + optional Gmail SMTP), and supports scheduled uploads (`scheduled_publish_at`) via YouTube Data API v3 OAuth 2.0.

## Prerequisites

- **Python 3.11+**
- **FFmpeg & FFprobe** on `PATH`
- **Ollama** running locally (`http://127.0.0.1:11434`) with `qwen2.5-coder:3b`:
  ```powershell
  ollama pull qwen2.5-coder:3b
  ```
- **yt-dlp** and **openai-whisper** (CLI tools on `PATH` for URL downloads and CPU transcription)

## Quick Start (Terminal Commands)

```powershell
git clone https://github.com/touseef78286/YouTubeAgency.git
cd YouTubeAgency

python -m venv .venv
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
pip install -e .
```

Start the server using any of the following commands:

```powershell
youtube-agency
# or
.\run.ps1
# or
python main.py
```

On first run, `YouTubeAgency` automatically creates `config/`, `database/`, `media/incoming/`, `media/processing/`, `media/outbox/`, and `logs/`, and copies `config/settings.example.json` to `config/settings.json` if it does not exist.

Open `http://127.0.0.1:8000` in your browser.

## Setup Guides

### 1. YouTube OAuth (`config/youtube_client_secret.json`)
1. In Google Cloud Console, create a project and enable **YouTube Data API v3**.
2. Configure the **OAuth consent screen** (External, Testing mode) and add your Google account under **Test Users**.
3. Create an **OAuth 2.0 Client ID** (Desktop app), download the JSON, and save it as `config/youtube_client_secret.json`.
4. Connect your channel from the **Publishing Center** or **Settings** tab in the dashboard (`config/youtube_token.json` is saved locally and gitignored).

### 2. Scheduled Upload Time (`scheduled_publish_at`)
- Set a target date/time in **New Automation**, **Task Details**, or **Publishing Center**.
- Approved clips with a future `scheduled_publish_at` stay in `approved_scheduled` and are automatically uploaded by the background scheduler thread (every 30s) once the target time arrives.
- Leave it blank (or in the past) for immediate upload upon approval.

### 3. Email Approve / Reject Workflow
- Whenever a clip enters `pending_review`, `EmailNotifier` writes an HTML + `.eml` preview to `media/outbox/` containing one-time signed **Approve** and **Reject** links.
- To send live emails via Gmail SMTP (`STARTTLS` on port `587`), configure `approval_email_to`, `smtp_user`, and your Gmail **App Password** (`smtp_pass`) in the **Settings** tab (or via `SMTP_PASS` / `APPROVAL_EMAIL_TO` environment variables).

## Running Automated Tests

```powershell
python -m unittest discover -s tests -v
```
