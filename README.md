# Auto-Clipper

This repo was created by `deploy_hf.py`. Everything here runs on free GitHub Actions runners. Your Mac does nothing.

## How it works

| Piece | Where | When |
|---|---|---|
| **Watch streams** (`.github/workflows/watch.yml`) | GitHub Actions, Ubuntu | On a schedule, or "Record now" in the dashboard |
| **Prompt** (`prompt.yml`) | GitHub Actions | Every time you press **Run** in the dashboard |
| **Maintenance** (`maintenance.yml`) | GitHub Actions | Daily at 04:30 UTC (stats sync and cleanup), Sundays at 03:00 UTC (analyzer and the studio sub-niche proposal) |
| **Queue and scheduler** (`scheduler.yml`) | GitHub Actions | When the dashboard saves swipes, every 30 min (public repo) or hourly 11:05–23:05 UTC (private repo), and after each recording or studio run |
| **AI Animation Studio** (`studio.yml`) | GitHub Actions | Twice a day (public repo) or Mon + Thu (private repo), or "Start studio run" in the dashboard |
| **Re-edit clips** (`recut.yml`) | GitHub Actions | When you press Up Arrow (re-edit) or Revoke on a stream clip |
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

## Phase 2 (installed by `update_phase2.py`)

| New piece | File | What it does |
|---|---|---|
| Whole-word profanity filter | `halal_gatekeeper.py` | Strict `\bword\b` regex matching, only words heard with Whisper confidence ≥ 0.75, muted ±0.05 s around the exact word. Ambiguous foreign words (French "bite", Portuguese "cu") only count when Whisper hears that language. Low-confidence hits are listed for review instead of muted. |
| Allowlist | `data/allowlist.json` | Tag a clip `#BadCensor` to un-mute words. Named words are allow-listed at once; otherwise each muted word needs 2 votes. Core profanity, slurs and blasphemy can never be allow-listed. |
| Exact attribution | `watcher.py`, `detector.py` | Each recording session id now names the streamer and platform, and chunk lookups filter by streamer, so a clip can no longer be cut from another streamer's recording. Every clip stores `streamer`, `platform` and `platform_label` (Twitch / Kick / YouTube) from capture time. |
| 80/20 creative engine | `editor.py` | 80% proven style (what your taste model likes), 20% experiments: facecam punch-in zooms on loud spikes, comedic freeze-frames, fast jump-cuts. |
| 5 sound variants | `sound_mixer.py` | Five clean, synthesised, non-musical SFX tracks per video (oof, bonk, whoosh, gasp, applause, boom). Keys 1–5 in the dashboard, the chosen one is mixed in when posting. |
| Taste clone | `ml_learner.py` | Online logistic regression trained by every swipe, tag, sound choice, revocation and real retention. Weights live in `state/ml_weights.json` in your private dataset. |
| Triage + Auto-Pilot | `triage.py` | Applies the dashboard's swipe/tag events from `data/inbox/`, manages the posting queue and the Rejected Vault, and fills empty queues in Auto-Pilot. |
| Smart poster | `poster.py`, `scheduler.py` | Re-ranks the queue and posts 3–4 times a day per platform at UK/US peak hours, blended with your own history. |
| Multi-factor stats | `stats_builder.py` | `stats.json` now separates internal pipeline metrics from live social metrics, by streamer, source platform, posting platform, sub-niche, hour and rejection reason. |
| AI Animation Studio | `ai_studio/` | Funny Roblox-style stories: Groq/Gemini script (built-in writer as fallback), Pollinations flux images, Edge-TTS voices, FFmpeg animation, Halal image check, 5 SFX variants. 10 sub-niches, evolved weekly only after you approve. |

### Honest limits of the free posting APIs
- **YouTube:** an upload costs 1,600 of the free 10,000 daily quota units, so 6 uploads a day at most. Uploads from a Google Cloud project that has not passed Google's free API audit are locked to **private** until you apply for the audit.
- **TikTok:** the Content Posting API needs a developer app. Until TikTok audits it, direct posts can only be private, so the default is **inbox mode**: the video lands in your TikTok inbox and you tap Post.
- **Instagram:** needs a Professional (Business or Creator) account and an Instagram Login token. Up to 50 API posts a day.
- **Pollinations.ai:** free with no key, but rate limited. A free token (secret `POLLINATIONS_TOKEN`) makes it faster. If it is down, the studio draws simpler offline characters instead.

### The dashboard (Phase 2)
- **Mode switcher:** ① Stream Auto-Clipper and ② AI Animation Studio, each with its own channels. **+ Add New Niche Channel** creates another channel with its own posting keys (secrets named `CH_<CHANNEL>_<KEY>`).
- **Swipe deck:** Right Arrow queues, Left Arrow rejects to the Rejected Vault, Up Arrow asks for an AI re-edit (type a wish or leave it empty for auto-improve), keys 1–5 audition the sound variants, Z undoes the last swipe that has not synced yet. Touch swipes work on a phone.
- **Tags:** #Haram (also rejects), #TooShort, #TooLong, #WrongStreamer (pick the right name), #DryEdit, #BadCensor (pick the words), #Banger.
- **Rejected Vault:** every rejection with its reason, source (Halal gate or you) and time. Keep Rejected, or Revoke (approve and train).
- **Queue:** drag to pin an order, Post now, Unqueue, the next planned slots, and the auto-posting switch (off until you turn it on).
- **Manual vs Auto-Pilot:** in Auto-Pilot, an empty queue is filled with the best Halal-approved clips the taste model likes.
- **Studio niches:** the 10 active sub-niches with their numbers, and the weekly evolution proposal with Approve and Reject.

Since Phase 3, swipes are no longer sent through GitHub: see below.

### Free GitHub minutes
Public repos have unlimited free Actions minutes. Private repos get 2,000 a month. Recording alone can use most of that on a private repo when streamers are live every day, so on a private repo the scheduler runs hourly and the studio twice a week. If runs stop near the end of a month, the free minutes have run out: make the repo public (your secrets and clip videos stay private), or lower `session.minutes` and `studio.videos_per_run` in rules.json.


## Phase 3 (installed by `fix_phase3.py`)

### Short jobs only
Every workflow has `timeout-minutes: 12` and a `concurrency` group, so two copies of the same job never run at once and nothing runs for an hour again.
- **Watch streams** checks one rotating batch of 5 streamers per run (`rules.watcher.batch_size`), captures at most 90 seconds per live stream, and keeps the best 1 or 2 moments. Heavy packages install in the background while the stream is captured, and the job stops its own work about 10 minutes in. With 18 streamers, a public repo checks each streamer about every 4 hours, and a private repo checks each one about once a day.
- **AI Animation Studio** makes 1 complete story per run. Images have a time budget: if Pollinations is slow, the remaining shots are drawn offline in one consistent style. Edge-TTS has a timeout and falls back to espeak-ng. `main.py doctor --studio` checks FFmpeg filters, fonts and voices before anything is rendered.
- Models are cached once by **Maintenance → warm** (fix_phase3.py starts it for you) and only restored after that.

Short, light jobs lower the load on GitHub. They can't guarantee that GitHub's automated checks never flag an account.

### Dashboard state lives in your Hugging Face dataset
The dashboard writes every swipe, tag, sound pick, queue order, auto-posting switch, rules edit, streamer list and custom tag directly to your private dataset, the moment you press the key:
- `state/decisions.json`: one entry per clip (action, sound, tags, with timestamps).
- `state/control.json`: settings (auto-pilot, auto-posting, queue order, rules patch, streamers, custom tags, evolution decisions, new channels).

The dashboard shows its own decisions on top of the backend data, so a swiped clip can never bounce back, even while GitHub Actions is down. `scheduler.yml` applies anything new on its next run and records what it applied in `data/dashboard_applied.json`. After every backend commit, the dashboard files are mirrored to `state/dashboard/` in the dataset, so the dashboard reads everything from Hugging Face. A GitHub token in the dashboard is only needed for Runs, secrets, studio runs and re-cuts.

### Custom feedback tags
Type a tag into **+ Add Tag** next to the tag chips and press Enter. It is saved at once, gets the next free letter as its keyboard shortcut (Z stays undo), and lands in `rules.json → feedback.custom_tags`. Choose 👎 (counts as a dislike), 👍 (counts as a like) or "just a note" for how `ml_learner.py` learns from it. Click × on a tag to remove it.

### Moving to another repo
`fix_phase3.py` works on any repo: the existing one, or a new one that it creates. For a new repo it restores your data from the old repo if the token can still read it, otherwise from the dataset (`state/backup/`, `state/dashboard/`, and the clip videos themselves). `ml_weights.json` never moves, because it already lives in the dataset. Platform keys (YouTube, TikTok, Instagram, Twitch, Kick, Groq, Gemini) are GitHub secrets, which can't be read back, so add them again in the dashboard's Settings tab.
