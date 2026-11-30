"""Shared configuration, run-local database, rules, settings and helpers for Auto-Clipper (GitHub Actions edition).

Persistent state lives as JSON in the repository's data/ folder (rules, streamers, one file per clip, social stats,
run summaries). Each workflow run loads it into a throw-away SQLite database in the runner's temp folder, works on
it, and commits the changes back (see jsonstore.py)."""
import copy
import json
import logging
import logging.handlers
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import unicodedata
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(os.environ.get("AC_REPO_ROOT", str(CODE_DIR.parent)))
REPO_DATA = REPO_ROOT / "data"
APP_DIR = Path(os.environ.get("AUTOCLIPPER_HOME") or os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "ac"))
CPU_THREADS = max(1, int(os.environ.get("AC_THREADS") or (os.cpu_count() or 2)))
DATASET_REPO = os.environ.get("AC_DATASET_REPO", "").strip()
DATA_DIR = APP_DIR / "work"
CHUNK_DIR = DATA_DIR / "chunks"
CLIP_RAW_DIR = DATA_DIR / "clips" / "raw"
CLIP_WORK_DIR = DATA_DIR / "clips" / "work"
CLIP_FINAL_DIR = DATA_DIR / "clips" / "final"
THUMB_DIR = DATA_DIR / "clips" / "thumbs"
MODEL_DIR = Path(os.environ.get("AC_MODEL_DIR", str(Path.home() / ".cache" / "autoclipper-models")))
LOG_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "run.db"
RULES_PATH = REPO_DATA / "rules.json"
STREAMERS_PATH = REPO_DATA / "streamers.json"
CHANGES_PATH = APP_DIR / "changes.json"
ALLOWLIST_PATH = REPO_DATA / "allowlist.json"
CHANNELS_PATH = REPO_DATA / "channels.json"
INBOX_DIR = REPO_DATA / "inbox"
STUDIO_DATA = REPO_DATA / "studio"
SFX_CACHE = APP_DIR / "sfx"
STUDIO_WORK = DATA_DIR / "studio"
RULES_VERSION = 3
PLATFORM_LABELS = {"twitch": "Twitch", "kick": "Kick", "youtube": "YouTube"}
POST_PLATFORMS = ("youtube", "tiktok", "instagram")
POST_PLATFORM_LABELS = {"youtube": "YT Shorts", "tiktok": "TikTok", "instagram": "IG Reels"}
FEEDBACK_TAGS = ("#Haram", "#TooShort", "#TooLong", "#WrongStreamer", "#DryEdit", "#BadCensor", "#Banger")
FONT_FILE = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

for _d in (DATA_DIR, CHUNK_DIR, CLIP_RAW_DIR, CLIP_WORK_DIR, CLIP_FINAL_DIR, THUMB_DIR, MODEL_DIR, LOG_DIR,
           REPO_DATA, SFX_CACHE, STUDIO_WORK):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        pass

DEFAULT_CATEGORIES = {
    "awrah_immodesty": "a person wearing revealing or immodest clothing (exposed cleavage, bare midriff, exposed thighs, "
    "swimwear, lingerie, skin-tight or see-through outfits), nudity, or sexually suggestive poses or content",
    "gambling": "gambling or betting: casinos, slot machines, roulette, poker chips, betting or casino websites, "
    "crash/plinko/dice gambling games, or real-money case-opening or spin-the-wheel gambling",
    "alcohol_intoxicants": "alcohol (beer, wine, liquor bottles or cans, people drinking alcohol, bars), drugs, "
    "smoking or vaping, or intoxicated behaviour",
    "extreme_gore": "extreme graphic violence or gore: realistic blood and wounds, dismemberment, corpses, torture",
    "shirk_occult": "idol worship, occult or satanic symbols, pentagrams, witchcraft or magic rituals, tarot or "
    "fortune telling, ouija boards",
}

# Word-level blocklist. A trailing * matches any word starting with the stem. Multi-word entries match phrases.
DEFAULT_BLOCKLIST = {
    "english": [
        "fuck*", "motherfuck*", "fck*", "fuk*", "shit*", "bullshit*", "bitch*", "cunt*", "dick", "dicks", "dickhead*",
        "cock", "cocks", "cocksuck*", "pussy", "pussies", "asshole*", "arsehole*", "ass", "arse", "bastard*", "slut*",
        "whore*", "hoe", "hoes", "nigga*", "nigger*", "fag", "fags", "faggot*", "retard*", "twat*", "wank*", "wanker*",
        "jerk off", "porn*", "horny", "boob*", "tits", "titties", "titty", "sex", "sexy", "dildo*", "cum", "cumming",
        "bollocks", "prick*", "piss*", "damn", "dammit", "damnit", "crap",
        "goddamn*", "goddam*", "god damn*", "jesus christ", "christ almighty", "for christ's sake", "holy christ",
        "son of a bitch",
    ],
    "spanish": [
        "puta*", "puto*", "mierda*", "joder", "jodido*", "jodete", "coño", "cono", "cabron*", "pendej*", "verga*",
        "chinga*", "chingad*", "culero*", "culo", "maricon*", "gilipolla*", "hostia*", "carajo", "polla*", "follar*",
        "concha*", "hijo de puta", "hijueputa*", "malparid*", "zorra*", "me cago en dios", "me cago en la virgen",
        "cojones", "mamada*", "pinche*",
    ],
    "portuguese": [
        "porra*", "caralho*", "merda*", "foda*", "foder*", "fodase", "foda-se", "fodasse", "buceta*", "boceta*", "cu",
        "viado*", "arrombad*", "filho da puta", "fdp", "pqp", "puta que pariu", "cacete*", "piroca*", "vai se foder",
        "vsf", "otario*", "desgraca*", "punheta*", "rola", "xoxota*", "safad*", "vagabund*", "corno*",
    ],
    "arabic": [
        "كس", "كسمك", "كس امك", "زب", "زبي", "شرموط*", "منيوك*", "متناك*", "خول", "عرص*", "قحب*", "طيز*", "نيك*",
        "انيك*", "يلعن*", "لعنة الله", "ابن الكلب", "ابن الحرام", "حمار", "سكس", "kos omak", "kuss*", "kos", "sharmout*",
        "sharmoot*", "manyak*", "zebi", "zeby", "ahbe*", "kahba*", "metnak*", "khawal", "yel3an*", "yil3an*", "ibn el kalb",
        "teez", "a7a",
    ],
    "french": [
        "putain*", "merde*", "connard*", "connasse*", "salope*", "salaud*", "encule*", "enculé*", "bordel", "nique*",
        "niquer*", "ta gueule", "ferme ta gueule", "pute*", "batard*", "bâtard*", "fils de pute", "couille*", "bite",
        "chatte", "branle*", "pd", "tg", "ntm", "nique ta mere", "nique ta mère",
    ],
}

DEFAULT_RULES = {
    "watcher": {
        "poll_seconds": 60,
        "max_concurrent_recordings": 5,
        "batch_size": 5,
        "rotation_minutes": 60,
        "chunk_seconds": 90,
        "quality": "720p60,720p,480p,best",
        "platform_priority": ["twitch", "kick", "youtube"],
        "min_free_disk_gb": 6,
        "kick_fallback_check_minutes": 5,
    },
    "detector": {
        "min_score": 3.0,
        "max_clips_per_chunk": 2,
        "clip_pre_seconds": 22,
        "clip_post_seconds": 18,
        "min_gap_seconds": 75,
        "audio_weight": 1.0,
        "chat_weight": 1.3,
        "chat_delay_seconds": 6,
        "hype_keywords": [
            "lul", "lmao", "lmfao", "kekw", "omegalul", "lol", "clip", "clip it", "clipped", "w", "ww", "www", "pog",
            "poggers", "pogchamp", "holy", "no way", "noway", "insane", "what", "wtf", "bro", "jaja", "kkkk", "mdr",
            "ptdr", "😂", "💀", "🔥",
        ],
        "max_pending_chunks": 24,
    },
    "halal": {
        "enabled": True,
        "audio_mode": "voice_only",
        "allow_nasheeds": False,
        "music_window_threshold": 0.35,
        "max_muted_fraction": 0.55,
        "mute_padding_ms": 50,
        "word_confidence": 0.75,
        "language_scoped": True,
        "stem_suffixes": ["s", "es", "ed", "er", "ers", "ing", "in", "ings", "y", "ies", "ery", "head", "heads",
                          "hole", "holes", "face", "o", "a", "os", "as", "ao", "oes", "ada", "adas", "ado", "ados",
                          "azo", "inho", "inha", "e", "ee", "ography", "ographic", "ass", "off", "\u0629", "\u0647", "\u0627\u062a",
                          "\u064a\u0646", "\u064a"],
        "badcensor_votes_to_allow": 2,
        "low_confidence_review": True,
        "whisper_model": "small",
        "vlm_model": "Qwen/Qwen3-VL-2B-Instruct",
        "visual_fps": 1,
        "visual_grid": "auto",
        "visual_min_flagged_frames": 1,
        "fail_closed": True,
        "categories": copy.deepcopy(DEFAULT_CATEGORIES),
        "reject_categories": list(DEFAULT_CATEGORIES.keys()),
        "blocklist_extra": [],
        "blocklist_allow": [],
        "local_demucs_fallback": True,
    },
    "editor": {
        "layout": "vertical_blur",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "captions": True,
        "caption_words_per_line": 3,
        "caption_font_size": 78,
        "caption_color": "&H00FFFFFF",
        "caption_highlight_color": "&H0000E5FF",
        "zoom": 1.0,
        "crf": 23,
        "preset": "veryfast",
        "loudnorm": True,
        "watermark_text": "",
        "speed": 1.0,
        "max_duration_seconds": 60,
        "clip_tag_prefix": "AC",
    },
    "streamer_weights": {},
    "retention": {
        "chunk_cache_hours": 48,
        "final_clip_days": 30,
        "rejected_clip_days": 3,
        "source_hours": 48,
        "quarantine_retry_minutes": 30,
        "quarantine_max_retries": 12,
    },
    "session": {
        "minutes": 1.5,
        "processing_budget_minutes": 6,
        "max_clips_per_session": 2,
        "source_margin_seconds": 30,
    },
    "prompt": {
        "provider": "auto",
        "groq_model": "llama-3.3-70b-versatile",
        "gemini_model": "gemini-2.5-flash",
    },
    "analyzer": {
        "enabled": True,
        "auto_apply": True,
        "min_samples": 10,
        "max_weight_change": 0.25,
    },
    "rules_version": RULES_VERSION,
    "creative": {
        "enabled": True,
        "explore_fraction": 0.2,
        "punch_in_zoom": 1.28,
        "punch_in_seconds": 0.9,
        "max_punch_ins": 3,
        "spike_db": 6.0,
        "freeze_seconds": 0.7,
        "jumpcut_min_gap": 0.45,
        "jumpcut_keep_pad": 0.12,
        "proven_jumpcut_gap": 0.9,
        "max_removed_fraction": 0.35,
    },
    "sfx": {
        "enabled": True,
        "variants": 5,
        "gain_db": -9.0,
        "duck_voice": True,
        "default_variant": 1,
    },
    "ml": {
        "enabled": True,
        "learning_rate": 0.08,
        "l2": 0.0005,
        "autopilot_min_score": 0.55,
        "history_keep": 300,
    },
    "autopilot": {
        "enabled": False,
        "max_auto_queue": 6,
        "include_studio": True,
    },
    "poster": {
        "enabled": False,
        "platforms": {"youtube": True, "tiktok": True, "instagram": True},
        "max_posts_per_day": 4,
        "min_posts_per_day": 3,
        "min_gap_minutes": 150,
        "tiktok_mode": "inbox",
        "youtube_privacy": "public",
        "title_template": "{hook} | {streamer} #Shorts",
        "hashtags": ["#shorts", "#funny", "#clips"],
        "studio_hashtags": ["#roblox", "#robloxanimation", "#funny", "#shorts"],
        "use_llm_titles": True,
        "graph_version": "v23.0",
    },
    "scheduler": {
        "audience_timezones": {"Europe/London": 0.5, "America/New_York": 0.35, "America/Los_Angeles": 0.15},
        "local_peak_hours": [12, 13, 17, 18, 19, 20, 21],
        "history_weight": 0.6,
        "lookahead_hours": 24,
        "slot_minutes": 30,
        "catchup_minutes": 60,
    },
    "studio": {
        "enabled": True,
        "videos_per_run": 1,
        "channel": "roblox-stories",
        "image_model": "flux",
        "image_source": "pollinations",
        "image_width": 768,
        "image_height": 1344,
        "image_interval_seconds": 16,
        "image_timeout_seconds": 25,
        "image_budget_seconds": 170,
        "tts_timeout_seconds": 25,
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "max_shots": 8,
        "min_seconds": 20,
        "max_seconds": 58,
        "llm_provider": "auto",
        "evolve_keep": 3,
        "evolve_min_posts": 3,
        "visual_check": True,
    },
    "feedback": {
        "custom_tags": [],
    },
}

DEFAULT_STREAMERS = [
    {"name": "Alanzoka", "twitch": "alanzoka", "kick": "", "youtube": "@alanzoka", "enabled": True},
    {"name": "AuronPlay", "twitch": "auronplay", "kick": "", "youtube": "@auronplay", "enabled": True},
    {"name": "ohnePixel", "twitch": "ohnepixel", "kick": "", "youtube": "@ohnePixel", "enabled": True},
    {"name": "Squeezie", "twitch": "squeezie", "kick": "", "youtube": "@Squeezie", "enabled": True},
    {"name": "KaiCenat", "twitch": "kaicenat", "kick": "", "youtube": "@KaiCenat", "enabled": True},
    {"name": "IShowSpeed", "twitch": "", "kick": "", "youtube": "@IShowSpeed", "enabled": True},
    {"name": "JasonTheWeen", "twitch": "jasontheween", "kick": "", "youtube": "@JasonTheWeen", "enabled": True},
    {"name": "Lacy", "twitch": "lacy", "kick": "", "youtube": "@lacy", "enabled": True},
    {"name": "StableRonaldo", "twitch": "stableronaldo", "kick": "", "youtube": "@StableRonaldo", "enabled": True},
    {"name": "Marlon", "twitch": "marlon", "kick": "", "youtube": "@marlon", "enabled": True},
    {"name": "Agent00", "twitch": "agent00", "kick": "", "youtube": "@Agent00", "enabled": True},
    {"name": "Zerkaa", "twitch": "zerkaa", "kick": "", "youtube": "@ZerkaaPlays", "enabled": True},
    {"name": "Syndicate", "twitch": "syndicate", "kick": "", "youtube": "@Syndicate", "enabled": True},
    {"name": "CohhCarnage", "twitch": "cohhcarnage", "kick": "", "youtube": "@CohhCarnage", "enabled": True},
    {"name": "HutchMF", "twitch": "hutchmf", "kick": "hutchmf", "youtube": "@HutchMF", "enabled": True},
    {"name": "TheBurntPeanut", "twitch": "theburntpeanut", "kick": "", "youtube": "@TheBurntPeanut", "enabled": True},
    {"name": "xQc", "twitch": "xqc", "kick": "xqc", "youtube": "@xQcOW", "enabled": True},
    {"name": "CaseOh", "twitch": "caseoh_", "kick": "", "youtube": "@caseoh", "enabled": True},
]

SECRET_KEYS = {
    "pollinations_token", "hf_token", "youtube_api_key", "youtube_client_secret", "youtube_refresh_token", "tiktok_access_token",
    "tiktok_refresh_token", "tiktok_client_secret", "instagram_access_token", "twitch_client_secret",
    "kick_client_secret", "groq_api_key", "gemini_api_key",
}
SETTING_KEYS = [
    "hf_token", "hf_space_id", "youtube_api_key", "youtube_channel_id", "youtube_client_id", "youtube_client_secret",
    "youtube_refresh_token", "tiktok_access_token", "tiktok_refresh_token", "tiktok_client_key",
    "tiktok_client_secret", "instagram_access_token", "instagram_token_refreshed_at", "twitch_client_id",
    "twitch_client_secret", "kick_client_id", "kick_client_secret", "groq_api_key", "gemini_api_key", "pollinations_token",
]

_db_local = threading.local()
_rules_lock = threading.Lock()


# ---------------------------------------------------------------- logging
def get_logger(name):
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    try:
        fh = logging.handlers.RotatingFileHandler(LOG_DIR / f"{name}.log", maxBytes=5_000_000, backupCount=3)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception:
        pass
    logger.propagate = False
    return logger


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS streamer_status (
    name TEXT PRIMARY KEY, platform TEXT, live INTEGER DEFAULT 0, recording INTEGER DEFAULT 0,
    title TEXT, viewers INTEGER, url TEXT, live_platforms TEXT, last_checked REAL, last_live REAL,
    last_error TEXT, pid INTEGER);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, streamer TEXT, platform TEXT, path TEXT UNIQUE, session_id TEXT,
    source_channel TEXT,
    start_ts REAL, duration REAL, status TEXT DEFAULT 'pending', has_highlight INTEGER DEFAULT 0,
    max_score REAL, created REAL, processed REAL, deleted REAL);
CREATE INDEX IF NOT EXISTS idx_chunks_status ON chunks(status);
CREATE INDEX IF NOT EXISTS idx_chunks_streamer ON chunks(streamer, start_ts);
CREATE TABLE IF NOT EXISTS chat_rate (
    streamer TEXT, sec INTEGER, msgs INTEGER, hype INTEGER, PRIMARY KEY (streamer, sec));
CREATE TABLE IF NOT EXISTS clips (
    id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, streamer TEXT, platform TEXT, session_id TEXT,
    start_ts REAL, end_ts REAL, peak_ts REAL, score REAL, audio_z REAL, chat_z REAL, peak_type TEXT,
    status TEXT DEFAULT 'candidate', reject_reason TEXT, reject_details TEXT, raw_path TEXT, clean_audio_path TEXT,
    final_path TEXT, thumb_path TEXT, transcript TEXT, words TEXT, mutes TEXT, traits TEXT, render_spec TEXT,
    language TEXT, retries INTEGER DEFAULT 0, created REAL, updated REAL, posted INTEGER DEFAULT 0,
    source_url TEXT, source_start REAL, source_end REAL, final_url TEXT, thumb_url TEXT, run_id TEXT,
    dirty INTEGER DEFAULT 0, kind TEXT DEFAULT 'stream', channel TEXT, sub_niche TEXT, platform_label TEXT,
    source_channel TEXT, triage TEXT DEFAULT 'pending', triage_ts REAL, triage_reason TEXT, triage_source TEXT,
    tags TEXT, sound_variant INTEGER, sfx_variants TEXT, edit_style TEXT, ml_score REAL, queue TEXT,
    mute_terms TEXT, halal_review TEXT, studio TEXT);
CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, clip_id INTEGER, payload TEXT, status TEXT DEFAULT 'queued',
    result TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS social_videos (
    platform TEXT, video_id TEXT, clip_id INTEGER, title TEXT, url TEXT, views INTEGER, likes INTEGER,
    comments INTEGER, shares INTEGER, retention_pct REAL, avg_view_seconds REAL, duration REAL,
    published_at TEXT, updated REAL, manual_link INTEGER DEFAULT 0, PRIMARY KEY (platform, video_id));
CREATE TABLE IF NOT EXISTS analyzer_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, applied INTEGER, report TEXT);
CREATE TABLE IF NOT EXISTS prompt_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, prompt TEXT, response TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, source TEXT, level TEXT, message TEXT);
"""


def db():
    conn = getattr(_db_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), timeout=60, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=60000")
        _db_local.conn = conn
    return conn


def init_db():
    conn = db()
    conn.executescript(SCHEMA)
    try:
        os.chmod(DB_PATH, 0o600)
    except Exception:
        pass
    # globally unique clip ids across runs: deciseconds since 2025-01-01 (about 10 digits)
    seed = int((time.time() - 1735689600) * 10)
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='clips'").fetchone() if conn.execute(
        "SELECT name FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else None
    if row is None:
        conn.execute("INSERT INTO clips (id, status) VALUES (?, 'seed')", (seed,))
        conn.execute("DELETE FROM clips WHERE id=?", (seed,))
    elif row[0] < seed:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='clips'", (seed,))
    if not RULES_PATH.exists():
        save_rules(copy.deepcopy(DEFAULT_RULES), note="initial")
    if not STREAMERS_PATH.exists():
        save_streamers(DEFAULT_STREAMERS)



def q(sql, params=()):
    return [dict(r) for r in db().execute(sql, params).fetchall()]


def q1(sql, params=()):
    row = db().execute(sql, params).fetchone()
    return dict(row) if row else None


def ex(sql, params=()):
    cur = db().execute(sql, params)
    return cur.lastrowid


def log_event(source, message, level="info"):
    try:
        ex("INSERT INTO events (ts, source, level, message) VALUES (?,?,?,?)", (time.time(), source, level, message[:2000]))
        ex("DELETE FROM events WHERE id < (SELECT COALESCE(MAX(id),0) - 5000 FROM events)")
    except Exception:
        pass


# ---------------------------------------------------------------- settings
ENV_FALLBACKS = {"hf_token": "HF_TOKEN", "hf_space_id": "GPU_SPACE_ID", "groq_api_key": "GROQ_API_KEY",
                 "gemini_api_key": "GEMINI_API_KEY"}


def get_setting(key, default=""):
    env_key = "AC_" + key.upper()
    if os.environ.get(env_key):
        return os.environ[env_key]
    row = q1("SELECT value FROM settings WHERE key=?", (key,))
    if row and row["value"]:
        return row["value"]
    fallback = ENV_FALLBACKS.get(key)
    if fallback and os.environ.get(fallback):
        return os.environ[fallback]
    return default


_ALL_SECRETS = None


def all_secrets():
    """Every repository secret, passed by the workflows as AC_ALL_SECRETS=${{ toJSON(secrets) }}. Used for the
    per-channel keys of extra niche channels (CH_<CHANNEL>_<KEY>), which cannot be listed one by one in YAML."""
    global _ALL_SECRETS
    if _ALL_SECRETS is None:
        try:
            _ALL_SECRETS = json.loads(os.environ.get("AC_ALL_SECRETS") or "{}") or {}
        except ValueError:
            _ALL_SECRETS = {}
    return _ALL_SECRETS


def channel_secret_name(channel, key):
    return "CH_" + re.sub(r"[^A-Z0-9]", "_", str(channel).upper()) + "_" + key.upper()


def get_channel_setting(channel, key, default=""):
    """Key for one niche channel. The default channel ("main") uses the normal secrets; any other channel first
    looks for its own CH_<CHANNEL>_<KEY> secret and only falls back to the main secret when
    channels.json says use_main_keys=true for that channel."""
    if not channel or channel == "main":
        return get_setting(key, default)
    name = channel_secret_name(channel, key)
    sec = all_secrets()
    if sec.get(name):
        return sec[name]
    if os.environ.get(name):
        return os.environ[name]
    row = q1("SELECT value FROM settings WHERE key=?", (name.lower(),))
    if row and row["value"]:
        return row["value"]
    ch = next((c for c in load_channels() if c.get("id") == channel), None)
    if ch and ch.get("use_main_keys"):
        return get_setting(key, default)
    return default


def set_channel_setting(channel, key, value):
    if not channel or channel == "main":
        return set_setting(key, value)
    name = channel_secret_name(channel, key)
    if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("AC_GH_PAT"):
        try:
            import github_api

            github_api.set_secret(name, value)
        except Exception as exc:
            get_logger("main").warning("could not store rotated secret %s: %s", name, exc)
    ex("INSERT INTO settings (key, value, updated) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
       "updated=excluded.updated", (name.lower(), value, time.time()))


DEFAULT_CHANNELS = [
    {"id": "main", "name": "Stream Clips", "mode": "stream", "niche": "stream_clips", "enabled": True,
     "use_main_keys": True, "platforms": {"youtube": True, "tiktok": True, "instagram": True}},
    {"id": "roblox-stories", "name": "Funny Roblox Stories", "mode": "studio", "niche": "roblox_funny",
     "enabled": True, "use_main_keys": False, "platforms": {"youtube": True, "tiktok": True, "instagram": True}},
]


def load_channels():
    try:
        data = json.loads(CHANNELS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            ids = {c.get("id") for c in data}
            return data + [copy.deepcopy(c) for c in DEFAULT_CHANNELS if c["id"] not in ids and c["id"] == "main"]
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_CHANNELS)


def platform_label(platform):
    p = str(platform or "").strip().lower()
    return PLATFORM_LABELS.get(p, "Twitch" if "twitch" in p else "Kick" if "kick" in p else
                               "YouTube" if "youtu" in p else "")


def set_setting(key, value):
    if key in SECRET_KEYS and os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("AC_GH_PAT"):
        try:
            import github_api

            github_api.set_secret(key.upper(), value)
        except Exception as exc:
            get_logger("main").warning("could not store rotated secret %s: %s", key, exc)
    ex("INSERT INTO settings (key, value, updated) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
       "updated=excluded.updated", (key, value, time.time()))


def masked_settings():
    out = {}
    for k in SETTING_KEYS:
        v = get_setting(k, "")
        if k in SECRET_KEYS:
            out[k] = {"set": bool(v), "hint": ("…" + v[-4:]) if len(v) >= 8 else ""}
        else:
            out[k] = {"set": bool(v), "value": v}
    return out


# ---------------------------------------------------------------- rules & streamers
def deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def migrate_rules(data):
    """Upgrade an older rules.json in memory. Version 2 (Phase 2) tightens the profanity mute padding to 50 ms
    around the exact word and adds the word-confidence threshold; every other user value is kept."""
    data = copy.deepcopy(data or {})
    if int(data.get("rules_version", 1) or 1) < 2:
        h = data.setdefault("halal", {})
        h["mute_padding_ms"] = 50
        h["word_confidence"] = 0.75
        data["rules_version"] = 2
    if int(data.get("rules_version", 1) or 1) < 3:
        # Phase 3: short GitHub Actions jobs (every job ends well inside 12 minutes). Recording checks a rotating
        # batch of 5 streamers per run and captures at most 90 s per live stream; the studio makes 1 story per run.
        w = data.setdefault("watcher", {})
        w.update({"batch_size": 5, "rotation_minutes": 60, "chunk_seconds": 90,
                  "max_concurrent_recordings": min(5, int(w.get("max_concurrent_recordings", 5) or 5))})
        data.setdefault("session", {}).update({"minutes": 1.5, "processing_budget_minutes": 6,
                                               "max_clips_per_session": 2})
        st = data.setdefault("studio", {})
        st.update({"videos_per_run": 1, "max_shots": min(8, int(st.get("max_shots", 8) or 8)),
                   "min_seconds": 20, "image_timeout_seconds": 25, "image_budget_seconds": 170,
                   "tts_timeout_seconds": 25})
        data["rules_version"] = 3
    return data


# ---------------------------------------------------------------- job time budget (Phase 3)
def job_deadline():
    """Epoch second by which this GitHub Actions job must have finished its own work (set by each workflow as
    AC_JOB_DEADLINE, about 10 minutes after the job started, so the 12-minute job cap is never reached)."""
    try:
        v = float(os.environ.get("AC_JOB_DEADLINE") or 0)
    except ValueError:
        v = 0.0
    return v or None


def time_left(reserve=0.0):
    """Seconds left before the job deadline minus `reserve` (a large number when no deadline is set)."""
    d = job_deadline()
    return 1e9 if d is None else d - time.time() - reserve


def wait_for_heavy(max_wait=None):
    """The workflows install PyTorch/Whisper/Demucs/Qwen in the background while recording or script writing runs.
    Block until that install has finished (marker file AC_HEAVY_DONE holds pip's exit code). Returns True if the
    heavy stack is ready, False if it failed or did not finish in time (callers then quarantine, never approve)."""
    marker = os.environ.get("AC_HEAVY_DONE")
    if not marker:
        return True
    limit = time.time() + (max_wait if max_wait is not None else max(0.0, time_left(60)))
    logged = False
    while time.time() < limit:
        if os.path.exists(marker):
            try:
                code = int(Path(marker).read_text().strip() or "1")
            except (OSError, ValueError):
                code = 1
            if code != 0:
                get_logger("main").error("background install of the heavy packages failed (exit %s)", code)
            return code == 0
        if not logged:
            get_logger("main").info("waiting for the background install of the heavy packages")
            logged = True
        time.sleep(3)
    get_logger("main").warning("heavy packages were not ready in time")
    return False


def custom_tags(rules=None):
    """Your own feedback tags from the dashboard (+ Add Tag): [{"tag": "#Cringe", "key": "q", "polarity": -1}].
    polarity 1 = the model treats it like a like, -1 = like a dislike, 0 = only counted."""
    rules = rules or load_rules()
    out = []
    for t in (rules.get("feedback", {}) or {}).get("custom_tags", []) or []:
        tag = str(t.get("tag") if isinstance(t, dict) else t).strip()
        if not tag:
            continue
        tag = "#" + re.sub(r"[^0-9A-Za-z_]", "", tag.lstrip("#"))[:30]
        if len(tag) > 1 and tag.lower() not in {x.lower() for x in FEEDBACK_TAGS} and \
                tag.lower() not in {x["tag"].lower() for x in out}:
            key = str(t.get("key") or "")[:1].lower() if isinstance(t, dict) else ""
            pol = t.get("polarity", -1) if isinstance(t, dict) else -1
            try:
                pol = max(-1, min(1, int(pol)))
            except (TypeError, ValueError):
                pol = -1
            out.append({"tag": tag, "key": key or None, "polarity": pol})
    return out


def load_rules():
    with _rules_lock:
        try:
            data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    return deep_merge(DEFAULT_RULES, migrate_rules(data))


def save_rules(rules, note="manual"):
    """Write rules.json in the working tree. Git (via jsonstore.commit) keeps the history."""
    with _rules_lock:
        tmp = RULES_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(rules, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(RULES_PATH)


def validate_patch(base, patch, path=""):
    """Return list of problems if patch does not fit the rules structure (type-checked)."""
    problems = []
    if not isinstance(patch, dict):
        return [f"{path or 'root'} must be an object"]
    open_maps = {"streamer_weights", "halal.categories", "poster.platforms", "scheduler.audience_timezones"}
    for k, v in patch.items():
        p = f"{path}.{k}" if path else k
        if k not in base:
            if path in open_maps:
                continue
            problems.append(f"unknown key {p}")
            continue
        bv = base[k]
        if isinstance(bv, dict):
            if not isinstance(v, dict):
                problems.append(f"{p} must be an object")
            else:
                problems.extend(validate_patch(bv, v, p))
        elif isinstance(bv, bool):
            if not isinstance(v, bool):
                problems.append(f"{p} must be true/false")
        elif isinstance(bv, (int, float)):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                problems.append(f"{p} must be a number")
        elif isinstance(bv, list):
            if not isinstance(v, list):
                problems.append(f"{p} must be a list")
        elif isinstance(bv, str):
            if not isinstance(v, str):
                problems.append(f"{p} must be text")
    return problems


def load_streamers():
    try:
        data = json.loads(STREAMERS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_STREAMERS)


def save_streamers(items):
    clean = []
    for s in items:
        if not isinstance(s, dict) or not s.get("name"):
            continue
        clean.append({
            "name": str(s["name"]).strip(),
            "twitch": str(s.get("twitch", "")).strip().lower(),
            "kick": str(s.get("kick", "")).strip().lower(),
            "youtube": str(s.get("youtube", "")).strip(),
            "enabled": bool(s.get("enabled", True)),
        })
    tmp = STREAMERS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    tmp.replace(STREAMERS_PATH)
    return clean


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=None, check=True, capture=True, input_bytes=None):
    proc = subprocess.run(cmd, timeout=timeout, capture_output=capture, input=input_bytes)
    if check and proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace")[-1500:]
        raise RuntimeError(f"command failed ({proc.returncode}): {' '.join(map(str, cmd[:6]))} ... {err}")
    return proc


def ffprobe_duration(path):
    try:
        out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                  timeout=60).stdout.decode().strip()
        return float(out)
    except Exception:
        return 0.0


def free_disk_gb(path=DATA_DIR):
    usage = shutil.disk_usage(str(path))
    return usage.free / 1e9


def dir_size_gb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / 1e9


def normalize_word(word):
    w = unicodedata.normalize("NFKD", word.lower())
    w = "".join(ch for ch in w if not unicodedata.combining(ch))
    w = re.sub(r"[^\w؀-ۿ'\-]+", "", w)
    return w.strip("'-")


def safe_unlink(path):
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def jload(text, default=None):
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


_hf_client_lock = threading.Lock()
_hf_client = {"key": None, "client": None}


def hf_client():
    """Return a cached gradio_client.Client for the private Space, or None if not configured."""
    space = get_setting("hf_space_id", "").strip()
    token = get_setting("hf_token", "").strip()
    if not space or not token:
        return None
    key = (space, token)
    with _hf_client_lock:
        if _hf_client["key"] == key and _hf_client["client"] is not None:
            return _hf_client["client"]
        from gradio_client import Client

        dl = CLIP_WORK_DIR / "hf_downloads"
        dl.mkdir(parents=True, exist_ok=True)
        client = Client(space, token=token, verbose=False, download_files=str(dl))
        _hf_client["key"] = key
        _hf_client["client"] = client
        return client


def reset_hf_client():
    with _hf_client_lock:
        _hf_client["key"] = None
        _hf_client["client"] = None
