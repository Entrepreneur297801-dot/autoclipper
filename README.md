# Auto-Clipper

This repo was created by `deploy_hf.py`. Everything here runs on free GitHub Actions runners. Your Mac does nothing.

## How it works

| Piece | Where | When |
|---|---|---|
| **Watch streams** (`.github/workflows/watch.yml`) | GitHub Actions, Ubuntu | On a schedule, or "Record now" in the dashboard |
| **Prompt** (`prompt.yml`) | GitHub Actions | Every time you press **Run** in the dashboard |
| **Maintenance** (`maintenance.yml`) | GitHub Actions | Daily at 04:30 UTC (stats sync and cleanup), Sundays at 03:00 UTC (analyzer) |
| **Dashboard** | Hugging Face Static Space (free) | Always on. It reads `data/` from this repo |
| **Clip videos** | Your private Hugging Face dataset (or GitHub Releases if no dataset is set) | |

A recording session does five things:
1. It checks who of the 18 streamers is live. If nobody is live it stops after about a minute.
2. It records the live streams for `rules.session.minutes`, using streamlink and FFmpeg stream-copy.
3. It scores highlights from audio loudness and Twitch chat speed.
4. It runs every candidate through the Halal gate. The gate checks:
   - **Qwen3-VL-2B frame screening** for awrah, alcohol, gambling, gore and shirk/occult. Any hit rejects the clip.
   - **Demucs htdemucs** to remove music. Vocal-only nasheeds can be kept with a toggle.
   - **Faster-Whisper** muting of profanity and blasphemy in English, Arabic, Spanish, Portuguese and French.
5. It renders the approved clips and uploads them.

If the visual check cannot run, the clip is **quarantined**, never approved.

## Data (`data/`)
- `rules.json`: every setting. You change it through dashboard prompts or by editing it directly.
- `streamers.json`: the channel handles. Please check them, because some are guesses.
- `clips/<id>.json`: one file per clip.
- `runs/<run>.json`: one file per session.
- `stats.json` and `clips_index.json`: these are regenerated after every run, and the dashboard reads them.
- `social.json`, `analyzer_runs.json`, `prompt_log.json` and `baselines.json`.

Git history keeps every earlier version of every file.

## Limits you should know
- GitHub's terms say Actions should serve the repository's own software project. This repo is that software, but heavy 24/7 use is at your own risk.
- Private repos get 2,000 free minutes per month. That is why a private repo records once a day. Public repos get unlimited minutes, but anyone can read this code and `data/`. Your secrets and the clip videos in your private dataset stay private either way.
- One job can run for at most 6 hours. Scheduled runs can start a few minutes late.
