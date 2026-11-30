"""Highlight detector.

Registers finished 5-minute chunks written by watcher.py, scores every second of each chunk using
audio loudness spikes (robust z-score against the chunk and the streamer's rolling baseline) and Twitch
chat velocity / hype-keyword bursts, and creates candidate clips around the strongest peaks.
Chunks without highlights are deleted as soon as their neighbour has been analysed.
"""
import calendar
import csv
import json
import re
import time
from pathlib import Path

import numpy as np

from common import (CHUNK_DIR, PLATFORM_LABELS, ex, get_logger, get_setting, jdump, load_rules, load_streamers,
                    log_event, q, q1, run, safe_unlink, set_setting)

log = get_logger("detector")
SR = 8000


def _parse_ts(name):
    try:
        return float(calendar.timegm(time.strptime(Path(name).stem, "%Y%m%d-%H%M%S")))
    except Exception:
        return None


def session_meta(streamer_dir, session_dir):
    """Streamer and platform of a recording session, exactly as the watcher wrote them at capture time.
    If meta.json is missing, they are recovered from the folder names (<Streamer>/<Streamer>-<platform>-<time>)
    and the streamer name is matched against streamers.json, so a clip is never labelled 'unknown'."""
    meta = {}
    try:
        meta = json.loads((session_dir / "meta.json").read_text())
    except Exception:
        meta = {}
    names = {re.sub(r"[^A-Za-z0-9]+", "", s["name"]).lower(): s for s in load_streamers()}
    streamer = meta.get("streamer") or ""
    platform = str(meta.get("platform") or "").lower()
    parts = session_dir.name.split("-")
    if not platform and len(parts) >= 3 and parts[-2] in PLATFORM_LABELS:
        platform = parts[-2]
    if not streamer:
        s = names.get(streamer_dir.name.lower())
        streamer = s["name"] if s else streamer_dir.name
    if platform not in PLATFORM_LABELS:
        s = names.get(re.sub(r"[^A-Za-z0-9]+", "", streamer).lower())
        handles = [p for p in ("twitch", "kick", "youtube") if s and s.get(p)]
        platform = handles[0] if len(handles) == 1 else (platform or "twitch")
    return {"streamer": streamer, "platform": platform, "platform_label": PLATFORM_LABELS[platform],
            "session_id": meta.get("session_id") or session_dir.name, "source_channel": meta.get("source_channel", "")}


def register_chunks():
    """Insert newly completed chunks (listed in ffmpeg's segment list) into the database."""
    added = 0
    for streamer_dir in CHUNK_DIR.iterdir() if CHUNK_DIR.exists() else []:
        if not streamer_dir.is_dir():
            continue
        for session_dir in streamer_dir.iterdir():
            list_csv = session_dir / "list.csv"
            if not list_csv.exists():
                continue
            meta = session_meta(streamer_dir, session_dir)
            try:
                rows = list(csv.reader(list_csv.open()))
            except Exception:
                continue
            for row in rows:
                if len(row) < 3:
                    continue
                path = session_dir / row[0]
                if not path.exists():
                    continue
                if q1("SELECT id FROM chunks WHERE path=?", (str(path),)):
                    continue
                try:
                    duration = float(row[2]) - float(row[1])
                except ValueError:
                    duration = 0.0
                start_ts = _parse_ts(row[0]) or path.stat().st_mtime - duration
                if duration <= 1:
                    safe_unlink(path)
                    continue
                ex("INSERT OR IGNORE INTO chunks (streamer, platform, path, session_id, source_channel, start_ts, "
                   "duration, status, created) VALUES (?,?,?,?,?,?,?, 'pending', ?)",
                   (meta["streamer"], meta["platform"], str(path), meta["session_id"], meta.get("source_channel", ""),
                    start_ts, duration, time.time()))
                added += 1
            if (session_dir / "ended").exists():
                leftovers = [p for p in session_dir.glob("*.ts") if not q1("SELECT id FROM chunks WHERE path=?", (str(p),))]
                ended_at = float((session_dir / "ended").read_text() or 0)
                if time.time() - ended_at > 120:
                    for p in leftovers:
                        safe_unlink(p)
                    if not any(session_dir.glob("*.ts")):
                        for f in session_dir.iterdir():
                            safe_unlink(f)
                        try:
                            session_dir.rmdir()
                        except OSError:
                            pass
    return added


def decode_audio(path):
    raw = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
               "-ar", str(SR), "-f", "s16le", "-"], timeout=300).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def loudness_per_second(audio):
    win = SR // 2
    n = len(audio) // win
    if n < 4:
        return np.zeros(0)
    frames = audio[: n * win].reshape(n, win)
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-6)
    secs = n // 2
    return np.maximum(db[0:secs * 2:2], db[1:secs * 2:2])


def robust_z(x, med=None, mad=None):
    if med is None:
        med = float(np.median(x))
    if mad is None:
        mad = float(np.median(np.abs(x - med)))
    return (x - med) / (1.4826 * mad + 0.75), med, mad


def rolling_mean(x, k):
    if k <= 1 or len(x) == 0:
        return x
    kernel = np.ones(k) / k
    return np.convolve(x, kernel, mode="same")


def audio_scores(audio, streamer):
    db = loudness_per_second(audio)
    if db.size == 0:
        return db
    active = db[db > -60]
    if active.size < 10:
        return np.zeros_like(db)
    chunk_med = float(np.median(active))
    chunk_mad = float(np.median(np.abs(active - chunk_med)))
    key = f"baseline:{streamer}"
    base = json.loads(get_setting(key, "{}") or "{}")
    if base:
        med = 0.7 * base["med"] + 0.3 * chunk_med
        mad = 0.7 * base["mad"] + 0.3 * chunk_mad
    else:
        med, mad = chunk_med, chunk_mad
    set_setting(key, json.dumps({"med": med, "mad": mad}))
    z, _m, _d = robust_z(db, med, mad)
    sustained = rolling_mean(z, 3)
    return np.maximum(sustained, 0.6 * z)


def chat_scores(streamer, start_ts, n_secs, delay):
    rows = q("SELECT sec, msgs, hype FROM chat_rate WHERE streamer=? AND sec BETWEEN ? AND ?",
             (streamer, int(start_ts) - 1800, int(start_ts + n_secs + delay + 5)))
    if not rows:
        return None
    hist_start = int(start_ts) - 1800
    total = int(start_ts + n_secs + delay + 5) - hist_start + 1
    msgs = np.zeros(total)
    hype = np.zeros(total)
    for r in rows:
        i = r["sec"] - hist_start
        if 0 <= i < total:
            msgs[i] += r["msgs"]
            hype[i] += r["hype"]
    roll = rolling_mean(msgs, 10) * 10
    hroll = rolling_mean(hype, 10) * 10
    hist = roll[:1800]
    hist = hist[hist > 0] if np.any(hist > 0) else roll
    med = float(np.median(hist))
    mad = float(np.median(np.abs(hist - med)))
    z = (roll - med) / (1.4826 * mad + np.sqrt(med + 1.0) + 1.0)
    ratio = np.where(roll > 0, hroll / np.maximum(roll, 1.0), 0.0)
    score = z + 2.0 * ratio * (z > 0)
    offset = 1800 + int(delay)
    out = score[offset: offset + n_secs]
    if out.size < n_secs:
        out = np.pad(out, (0, n_secs - out.size))
    return out


def pick_peaks(score, min_score, max_n, min_gap):
    s = score.copy()
    peaks = []
    while len(peaks) < max_n and s.size:
        i = int(np.argmax(s))
        if s[i] < min_score:
            break
        peaks.append(i)
        lo, hi = max(0, i - min_gap), min(s.size, i + min_gap + 1)
        s[lo:hi] = -1e9
    return peaks


def analyze_chunk(chunk, rules):
    d = rules["detector"]
    audio = decode_audio(chunk["path"])
    a = audio_scores(audio, chunk["streamer"])
    n = a.size
    if n == 0:
        return [], 0.0
    c = chat_scores(chunk["streamer"], chunk["start_ts"], n, float(d.get("chat_delay_seconds", 6)))
    aw, cw = float(d.get("audio_weight", 1.0)), float(d.get("chat_weight", 1.3))
    if c is not None and np.any(c != 0):
        combined = aw * a + cw * np.clip(c, -3, 12)
        combined = combined / max(1.0, (aw + cw) / 2)
    else:
        c = np.zeros(n)
        combined = aw * a
    weight = float(rules.get("streamer_weights", {}).get(chunk["streamer"], 1.0))
    threshold = float(d.get("min_score", 3.0)) / max(0.25, weight)
    peaks = pick_peaks(combined, threshold, int(d.get("max_clips_per_chunk", 2)), int(d.get("min_gap_seconds", 75)))
    pre, post = float(d.get("clip_pre_seconds", 22)), float(d.get("clip_post_seconds", 18))
    out = []
    for i in peaks:
        az, cz = float(a[i]), float(c[i])
        if az > 0 and cz > 0 and min(az, cz) > 0.4 * max(az, cz):
            ptype = "both"
        else:
            ptype = "audio" if aw * az >= cw * cz else "chat"
        peak_ts = chunk["start_ts"] + i
        out.append({"peak_ts": peak_ts, "start_ts": peak_ts - pre, "end_ts": peak_ts + post,
                    "score": float(combined[i]), "audio_z": az, "chat_z": cz, "peak_type": ptype})
    return out, float(np.max(combined))


def create_candidates(chunk, highlights):
    ids = []
    for h in highlights:
        dup = q1("SELECT id FROM clips WHERE streamer=? AND parent_id IS NULL AND ABS(peak_ts-?) < 30",
                 (chunk["streamer"], h["peak_ts"]))
        if dup:
            continue
        hour = time.gmtime(h["peak_ts"]).tm_hour
        label = PLATFORM_LABELS.get(chunk["platform"], chunk["platform"])
        traits = {"streamer": chunk["streamer"], "platform": chunk["platform"], "platform_label": label,
                  "score": round(h["score"], 3), "peak_type": h["peak_type"], "hour_utc": hour,
                  "duration": round(h["end_ts"] - h["start_ts"], 1), "audio_z": round(h["audio_z"], 2),
                  "chat_z": round(h["chat_z"], 2)}
        cid = ex("INSERT INTO clips (streamer, platform, platform_label, source_channel, session_id, start_ts, end_ts, "
                 "peak_ts, score, audio_z, chat_z, peak_type, status, traits, created, updated, kind, channel, triage) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'candidate', ?, ?, ?, 'stream', 'main', 'pending')",
                 (chunk["streamer"], chunk["platform"], label, chunk.get("source_channel") or "", chunk["session_id"],
                  h["start_ts"], h["end_ts"], h["peak_ts"], h["score"], h["audio_z"], h["chat_z"], h["peak_type"],
                  jdump(traits), time.time(), time.time()))
        ids.append(cid)
        log.info("candidate clip #%s %s score=%.2f (%s)", cid, chunk["streamer"], h["score"], h["peak_type"])
    return ids


def chunk_needed(chunk):
    """A chunk is needed if any clip (not rejected/deleted) overlaps it, or its successor is not analysed yet."""
    end = chunk["start_ts"] + chunk["duration"]
    clip = q1("SELECT id FROM clips WHERE session_id=? AND streamer=? AND start_ts < ? AND end_ts > ? AND status NOT IN "
              "('rejected','deleted','error')", (chunk["session_id"], chunk["streamer"], end + 2, chunk["start_ts"] - 2))
    return clip is not None


def prune_neighbors(chunk):
    """Delete the previous chunk of the same session if neither it nor any clip needs it."""
    prev = q1("SELECT * FROM chunks WHERE session_id=? AND streamer=? AND start_ts < ? AND status='processed' "
              "AND deleted IS NULL ORDER BY start_ts DESC LIMIT 1", (chunk["session_id"], chunk["streamer"],
                                                                     chunk["start_ts"]))
    if prev and not prev["has_highlight"] and not chunk_needed(prev):
        safe_unlink(prev["path"])
        ex("UPDATE chunks SET status='deleted', deleted=? WHERE id=?", (time.time(), prev["id"]))


def process_pending(limit=4):
    """Analyse up to `limit` pending chunks. Returns number processed."""
    rules = load_rules()
    d = rules["detector"]
    pending = q("SELECT * FROM chunks WHERE status='pending' ORDER BY start_ts ASC")
    max_pending = int(d.get("max_pending_chunks", 40))
    if len(pending) > max_pending:
        overflow = pending[: len(pending) - max_pending]
        for ch in overflow:
            safe_unlink(ch["path"])
            ex("UPDATE chunks SET status='skipped', deleted=?, processed=? WHERE id=?", (time.time(), time.time(), ch["id"]))
        log_event("detector", f"backlog too large: skipped {len(overflow)} oldest chunks", "warning")
        pending = pending[len(overflow):]
    done = 0
    for ch in pending[:limit]:
        try:
            highlights, max_score = analyze_chunk(ch, rules)
            ids = create_candidates(ch, highlights)
            ex("UPDATE chunks SET status='processed', processed=?, has_highlight=?, max_score=? WHERE id=?",
               (time.time(), 1 if ids else 0, max_score, ch["id"]))
            ch = q1("SELECT * FROM chunks WHERE id=?", (ch["id"],))
            prune_neighbors(ch)
            if not ids and not chunk_needed(ch):
                nxt_ended = q1("SELECT id FROM chunks WHERE session_id=? AND start_ts > ?", (ch["session_id"], ch["start_ts"]))
                session_over = (Path(ch["path"]).parent / "ended").exists()
                if nxt_ended or session_over:
                    safe_unlink(ch["path"])
                    ex("UPDATE chunks SET status='deleted', deleted=? WHERE id=?", (time.time(), ch["id"]))
        except Exception as exc:
            log.exception("chunk %s failed: %s", ch["path"], exc)
            ex("UPDATE chunks SET status='error', processed=? WHERE id=?", (time.time(), ch["id"]))
            safe_unlink(ch["path"])
        done += 1
    return done


def chunks_for_range(session_id, start_ts, end_ts, streamer):
    return q("SELECT * FROM chunks WHERE session_id=? AND streamer=? AND deleted IS NULL AND start_ts < ? AND "
             "start_ts + duration > ? ORDER BY start_ts", (session_id, streamer, end_ts, start_ts))


def range_ready(clip):
    """True when every chunk covering the clip range has been recorded (or the session ended)."""
    chunks = chunks_for_range(clip["session_id"], clip["start_ts"], clip["end_ts"], clip["streamer"])
    if not chunks:
        return False, chunks
    last_end = chunks[-1]["start_ts"] + chunks[-1]["duration"]
    if last_end >= clip["end_ts"] - 0.5:
        return True, chunks
    session_dir = Path(chunks[-1]["path"]).parent
    if (session_dir / "ended").exists() or time.time() - clip["created"] > 900:
        return True, chunks
    return False, chunks
