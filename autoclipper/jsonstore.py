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
  data/stats.json            aggregate generated for the dashboard (internal pipeline vs live social metrics)
  data/clips_index.json      compact list of recent clips generated for the dashboard
  data/queue.json            the posting queue in rank order (generated)
  data/vault.json            the Rejected Vault: every rejected clip with reason and timestamp (generated)
  data/inbox/*.json          swipe/tag events written by the dashboard, consumed by triage.py
  data/allowlist.json        words un-muted through #BadCensor
  data/channels.json         niche channels (Mode 1 stream clips, Mode 2 studio, more you add)
  data/studio/               AI Animation Studio sub-niches and weekly evolution proposals
  data/ml_summary.json       what the taste model has learned (full weights: state/ml_weights.json in your dataset)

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
               "source_start", "source_end", "final_url", "thumb_url", "run_id", "kind", "channel", "sub_niche",
               "platform_label", "source_channel", "triage", "triage_ts", "triage_reason", "triage_source", "tags",
               "sound_variant", "sfx_variants", "edit_style", "ml_score", "queue", "mute_terms", "halal_review",
               "studio"]
JSON_FIELDS = {"reject_details", "mutes", "traits", "render_spec", "tags", "sfx_variants", "edit_style", "queue",
               "mute_terms", "halal_review", "studio"}
LIST_FIELDS = {"mutes", "tags", "sfx_variants", "mute_terms"}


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
        vals = [json.dumps(c[k], ensure_ascii=False) if k in JSON_FIELDS and not isinstance(c[k], str)
                and c[k] is not None else c[k] for k in cols]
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
            v = jload(v, [] if k in LIST_FIELDS else {}) if isinstance(v, str) else v
        out[k] = v
    if isinstance(out.get("mutes"), list):
        out["mutes"] = [{"s": m.get("s"), "e": m.get("e"), "text": "***"} for m in out["mutes"]]
    if out.get("kind") in (None, ""):
        out["kind"] = "stream"
    if out.get("kind") == "stream":
        from common import platform_label

        out["platform_label"] = out.get("platform_label") or platform_label(out.get("platform"))
        out["channel"] = out.get("channel") or "main"
    out["triage"] = out.get("triage") or "pending"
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
    """Rebuild the dashboard files: stats.json (multi-factor), clips_index.json, queue.json and vault.json."""
    import stats_builder

    clips = [c for c in (_read(f, None) for f in CLIP_DIR.glob("*.json")) if c] if CLIP_DIR.exists() else []
    runs = sorted([r for r in (_read(f, None) for f in RUN_DIR.glob("*.json")) if r] if RUN_DIR.exists() else [],
                  key=lambda r: r.get("started", 0))
    social = _read(REPO_DATA / "social.json", [])
    streamers = _read(REPO_DATA / "streamers.json", [])
    rules = _read(REPO_DATA / "rules.json", {})
    stats = stats_builder.build(clips, runs, social, streamers, rules)
    index = sorted(clips, key=lambda c: c.get("created") or 0, reverse=True)[:800]
    index = [stats_builder.index_entry(c) for c in index]
    (REPO_DATA / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1))
    (REPO_DATA / "clips_index.json").write_text(json.dumps(index, ensure_ascii=False))
    (REPO_DATA / "queue.json").write_text(json.dumps(stats_builder.queue_view(clips, rules), ensure_ascii=False,
                                                     indent=1))
    (REPO_DATA / "vault.json").write_text(json.dumps(stats_builder.vault_view(clips), ensure_ascii=False))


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
        _mirror()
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
            _mirror()
            return True
        log.warning("push rejected (attempt %d): %s", attempt, push.stderr.strip()[:300])
        time.sleep(3 * attempt)
    raise RuntimeError("could not push state after 7 attempts")


def _mirror():
    """Phase 3: after every saved change, copy the dashboard's files to the Hugging Face dataset as well."""
    if os.environ.get("AC_NO_MIRROR"):
        return
    try:
        import dashboard_state

        n = dashboard_state.mirror()
        if n:
            log.info("dashboard files mirrored to the dataset (%d files)", n)
    except Exception as exc:
        log.warning("dashboard mirror skipped: %s", exc)
