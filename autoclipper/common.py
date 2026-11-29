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
FONT_FILE = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

for _d in (DATA_DIR, CHUNK_DIR, CLIP_RAW_DIR, CLIP_WORK_DIR, CLIP_FINAL_DIR, THUMB_DIR, MODEL_DIR, LOG_DIR,
           REPO_DATA):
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
        "max_concurrent_recordings": 6,
        "chunk_seconds": 300,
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
        "mute_padding_ms": 180,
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
        "minutes": 40,
        "processing_budget_minutes": 35,
        "max_clips_per_session": 6,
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
    "hf_token", "youtube_api_key", "youtube_client_secret", "youtube_refresh_token", "tiktok_access_token",
    "tiktok_refresh_token", "tiktok_client_secret", "instagram_access_token", "twitch_client_secret",
    "kick_client_secret", "groq_api_key", "gemini_api_key",
}
SETTING_KEYS = [
    "hf_token", "hf_space_id", "youtube_api_key", "youtube_channel_id", "youtube_client_id", "youtube_client_secret",
    "youtube_refresh_token", "tiktok_access_token", "tiktok_refresh_token", "tiktok_client_key",
    "tiktok_client_secret", "instagram_access_token", "instagram_token_refreshed_at", "twitch_client_id",
    "twitch_client_secret", "kick_client_id", "kick_client_secret", "groq_api_key", "gemini_api_key",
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
    dirty INTEGER DEFAULT 0);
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


def load_rules():
    with _rules_lock:
        try:
            data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    return deep_merge(DEFAULT_RULES, data)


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
    open_maps = {"streamer_weights", "halal.categories"}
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
