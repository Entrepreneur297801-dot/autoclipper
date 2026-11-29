"""Git-backed JSON state.

Repository layout (all plain JSON so the static dashboard can read it with the GitHub API):
  data/rules.json            global rules (edited by prompts, dashboard and the weekly analyzer)
  data/streamers.json        the 18 streamers and their channel handles
  data/clips/<id>.json       one file per clip (approved, rejected, quarantined ...) - never conflicts
  data/runs/<run>.json       one summary per watch session (live status, chunks, hit-rates)
  data/social.json           social-media stats of your posted clips
  data/analyzer_runs.json    last weekly optimiser reports
  data/prompt_log.json       last prompts and what they changed
  data/baselines.json        per-streamer loudness baselines used by the detector
  data/stats.json            aggregate generated for the dashboard
  data/clips_index.json      compact list of recent clips generated for the dashboard

Each run loads this into a temporary SQLite database, records its changes in changes.json, and `commit()`
re-applies them on top of the newest remote main branch (fetch -> reset -> apply -> regenerate -> push, retried),
so parallel workflows never overwrite each other.
"""
import copy
import json
import os
import subprocess
import time
from pathlib import Path

from common import (CHANGES_PATH, REPO_DATA, REPO_ROOT, deep_merge, ex, get_logger, init_db, jload, load_rules, q,
                    save_rules)

log = get_logger("store")
CLIP_DIR = REPO_DATA / "clips"
RUN_DIR = REPO_DATA / "runs"
CLIP_FIELDS = ["id", "parent_id", "streamer", "platform", "session_id", "start_ts", "end_ts", "peak_ts", "score",
               "audio_z", "chat_z", "peak_type", "status", "reject_reason", "reject_details", "transcript", "mutes",
               "traits", "render_spec", "language", "retries", "created", "updated", "posted", "source_url",
               "source_start", "source_end", "final_url", "thumb_url", "run_id"]
JSON_FIELDS = {"reject_details", "mutes", "traits", "render_spec"}


def _read(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return copy.deepcopy(default)


# ---------------------------------------------------------------- load into the run database
def load():
    init_db()
    for f in sorted(CLIP_DIR.glob("*.json")) if CLIP_DIR.exists() else []:
        c = _read(f, None)
        if not c or "id" not in c:
            continue
        cols = [k for k in CLIP_FIELDS if k in c]
        vals = [json.dumps(c[k], ensure_ascii=False) if k in JSON_FIELDS and not isinstance(c[k], str) else c[k]
                for k in cols]
        ex(f"INSERT OR REPLACE INTO clips ({','.join(cols)}, dirty) VALUES ({','.join('?' * len(cols))}, 0)", vals)
    for v in _read(REPO_DATA / "social.json", []):
        cols = list(v.keys())
        ex(f"INSERT OR REPLACE INTO social_videos ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
           [v[k] for k in cols])
    for r in _read(REPO_DATA / "analyzer_runs.json", []):
        ex("INSERT INTO analyzer_runs (ts, applied, report) VALUES (?,?,?)", (r["ts"], r.get("applied", 0),
                                                                            json.dumps(r.get("report", {}))))
    for name, val in _read(REPO_DATA / "baselines.json", {}).items():
        ex("INSERT OR REPLACE INTO settings (key, value, updated) VALUES (?,?,?)", (f"baseline:{name}", json.dumps(val),
                                                                                   time.time()))
    init_db()


# ---------------------------------------------------------------- change log for this run
def _changes():
    return _read(CHANGES_PATH, {"files": {}, "rules_patch": {}, "append": {}, "delete": []})


def _save_changes(ch):
    CHANGES_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHANGES_PATH.write_text(json.dumps(ch, ensure_ascii=False))


def record_file(rel_path, obj):
    ch = _changes()
    ch["files"][rel_path] = obj
    _save_changes(ch)


def record_append(rel_path, entries, key="ts", keep=50):
    ch = _changes()
    lst = ch["append"].setdefault(rel_path, {"entries": [], "key": key, "keep": keep})
    lst["entries"].extend(entries)
    _save_changes(ch)


def record_rules_patch(patch):
    """Apply locally now (so later steps of this run see it) and remember it for the commit."""
    if not patch:
        return
    ch = _changes()
    ch["rules_patch"] = deep_merge(ch.get("rules_patch", {}), patch)
    _save_changes(ch)
    save_rules(deep_merge(load_rules(), patch), note="patch")


def clip_to_json(c):
    out = {}
    for k in CLIP_FIELDS:
        v = c.get(k)
        if k in JSON_FIELDS:
            v = jload(v, {} if k != "mutes" else []) if isinstance(v, str) else v
        out[k] = v
    if isinstance(out.get("mutes"), list):
        out["mutes"] = [{"s": m.get("s"), "e": m.get("e"), "text": "***"} for m in out["mutes"]]
    return out


def export_dirty_clips():
    rows = q("SELECT * FROM clips WHERE dirty=1 AND status NOT IN ('seed', 'candidate', 'processing')")
    for c in rows:
        record_file(f"clips/{c['id']}.json", clip_to_json(c))
    ex("UPDATE clips SET dirty=0 WHERE dirty=1")
    return len(rows)


def export_social():
    record_file("social.json", q("SELECT * FROM social_videos ORDER BY published_at DESC"))
    for c in q("SELECT * FROM clips WHERE posted=1"):
        ex("UPDATE clips SET dirty=1 WHERE id=? AND posted=1", (c["id"],))
    export_dirty_clips()


def export_baselines():
    rows = q("SELECT key, value FROM settings WHERE key LIKE 'baseline:%'")
    record_file("baselines.json", {r["key"].split(":", 1)[1]: jload(r["value"], {}) for r in rows})


def export_analyzer():
    rows = q("SELECT ts, applied, report FROM analyzer_runs ORDER BY ts DESC LIMIT 1")
    if rows:
        record_append("analyzer_runs.json", [{"ts": rows[0]["ts"], "applied": rows[0]["applied"],
                                              "report": jload(rows[0]["report"], {})}], keep=20)


# ---------------------------------------------------------------- aggregates for the dashboard
def regenerate():
    clips = [c for c in (_read(f, None) for f in CLIP_DIR.glob("*.json")) if c] if CLIP_DIR.exists() else []
    runs = sorted([r for r in (_read(f, None) for f in RUN_DIR.glob("*.json")) if r] if RUN_DIR.exists() else [],
                  key=lambda r: r.get("started", 0))
    social = _read(REPO_DATA / "social.json", [])
    streamers = _read(REPO_DATA / "streamers.json", [])
    rules = _read(REPO_DATA / "rules.json", {})
    counts, reasons = {}, {}
    for c in clips:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
        if c["status"] == "rejected":
            reasons[c.get("reject_reason") or "unknown"] = reasons.get(c.get("reject_reason") or "unknown", 0) + 1
    per = {s["name"]: {"name": s["name"], "enabled": s.get("enabled", True), "chunks": 0, "highlight_chunks": 0,
                       "approved": 0, "rejected": 0, "sessions_live": 0,
                       "weight": rules.get("streamer_weights", {}).get(s["name"], 1.0)} for s in streamers}
    for r in runs:
        for name, st in (r.get("streamers") or {}).items():
            d = per.setdefault(name, {"name": name, "enabled": True, "chunks": 0, "highlight_chunks": 0, "approved": 0,
                                      "rejected": 0, "sessions_live": 0, "weight": 1.0})
            d["chunks"] += st.get("chunks", 0)
            d["highlight_chunks"] += st.get("highlight_chunks", 0)
            d["sessions_live"] += 1 if st.get("live") else 0
    for c in clips:
        if c.get("parent_id"):
            continue
        d = per.get(c["streamer"])
        if d and c["status"] in ("approved", "rejected"):
            d[c["status"]] += 1
    for d in per.values():
        d["hit_rate"] = round(100.0 * d["approved"] / d["chunks"], 1) if d["chunks"] else 0.0
    daily = {}
    for c in clips:
        day = time.strftime("%Y-%m-%d", time.gmtime(c.get("created") or 0))
        e = daily.setdefault(day, {"day": day, "approved": 0, "rejected": 0})
        if c["status"] in ("approved", "rejected"):
            e[c["status"]] += 1
    soc = {}
    for v in social:
        p = soc.setdefault(v["platform"], {"platform": v["platform"], "videos": 0, "views": 0, "likes": 0, "ret": []})
        p["videos"] += 1
        p["views"] += v.get("views") or 0
        p["likes"] += v.get("likes") or 0
        if v.get("retention_pct") is not None:
            p["ret"].append(v["retention_pct"])
    social_totals = [{"platform": p["platform"], "videos": p["videos"], "views": p["views"], "likes": p["likes"],
                      "retention": (sum(p["ret"]) / len(p["ret"])) if p["ret"] else None} for p in soc.values()]
    last = runs[-1] if runs else {}
    stats = {
        "generated": time.time(), "counts": counts,
        "rejections": sorted([{"reason": k, "n": v} for k, v in reasons.items()], key=lambda x: -x["n"]),
        "streamers": sorted(per.values(), key=lambda d: d["name"].lower()),
        "daily": sorted(daily.values(), key=lambda d: d["day"])[-14:], "social": social_totals,
        "last_run": {k: last.get(k) for k in ("run_id", "started", "ended", "live", "recorded", "clips", "errors",
                                               "tool_versions", "kind")},
        "runs": [{k: r.get(k) for k in ("run_id", "started", "ended", "kind", "live", "recorded", "clips")}
                 for r in runs[-30:]],
    }
    index = sorted(clips, key=lambda c: c.get("created") or 0, reverse=True)[:600]
    index = [{k: c.get(k) for k in ("id", "parent_id", "streamer", "platform", "status", "reject_reason", "score",
                                    "peak_type", "created", "language", "final_url", "thumb_url", "source_url",
                                    "posted")} | {"duration": (c.get("traits") or {}).get("final_duration"),
                                                   "transcript": (c.get("transcript") or "")[:300]} for c in index]
    (REPO_DATA / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1))
    (REPO_DATA / "clips_index.json").write_text(json.dumps(index, ensure_ascii=False))


# ---------------------------------------------------------------- commit with retry
def _git(*args, check=True):
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT), check=check, capture_output=True, text=True)


def apply_changes(ch):
    for rel, obj in ch.get("files", {}).items():
        p = REPO_DATA / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for rel in ch.get("delete", []):
        (REPO_DATA / rel).unlink(missing_ok=True)
    for rel, spec in ch.get("append", {}).items():
        p = REPO_DATA / rel
        cur = _read(p, [])
        cur.extend(spec["entries"])
        key = spec.get("key", "ts")
        seen, merged = set(), []
        for e in sorted(cur, key=lambda e: e.get(key, 0), reverse=True):
            ident = json.dumps(e, sort_keys=True)[:2000]
            if ident in seen:
                continue
            seen.add(ident)
            merged.append(e)
        p.write_text(json.dumps(merged[: spec.get("keep", 50)], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if ch.get("rules_patch"):
        rules = deep_merge(load_rules(), ch["rules_patch"])
        save_rules(rules, note="commit")


def commit(message):
    ch = _changes()
    if not (ch["files"] or ch["rules_patch"] or ch["append"] or ch["delete"]):
        log.info("nothing to commit")
        return False
    if not (REPO_ROOT / ".git").exists():
        apply_changes(ch)
        regenerate()
        log.info("not a git checkout: changes written locally only")
        return True
    _git("config", "user.name", "autoclipper-bot")
    _git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    for attempt in range(1, 8):
        _git("fetch", "origin", branch)
        _git("reset", "--hard", f"origin/{branch}")
        apply_changes(ch)
        regenerate()
        _git("add", "-A", "data")
        if _git("diff", "--cached", "--quiet", check=False).returncode == 0:
            log.info("no effective changes")
            return False
        _git("commit", "-m", message)
        push = _git("push", "origin", f"HEAD:{branch}", check=False)
        if push.returncode == 0:
            log.info("committed state (%s) on attempt %d", message, attempt)
            CHANGES_PATH.unlink(missing_ok=True)
            return True
        log.warning("push rejected (attempt %d): %s", attempt, push.stderr.strip()[:300])
        time.sleep(3 * attempt)
    raise RuntimeError("could not push state after 7 attempts")
