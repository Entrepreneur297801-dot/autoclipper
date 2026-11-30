"""Auto-Clipper (GitHub Actions edition) command line.

  python autoclipper/main.py session [--minutes N]   watch + record + detect + Halal gate + render + upload
  python autoclipper/main.py prompt  --text "..."     interpret a dashboard prompt (rules patch + re-cut jobs)
  python autoclipper/main.py recut   [--jobs FILE]    re-cut clips from their stored source (re-runs the Halal gate)
  python autoclipper/main.py daily                    social stats sync + 48h source cleanup + clip expiry
  python autoclipper/main.py weekly                   retention-vs-trait analyzer (updates rules.json)
  python autoclipper/main.py commit  --message "..."  push this run's state changes (retrying on conflicts)
  python autoclipper/main.py regenerate               rebuild data/stats.json, clips_index.json, queue.json, vault.json
  python autoclipper/main.py selftest                 offline test of every Phase 1 + Phase 2 module
Phase 2:
  python autoclipper/main.py triage                   apply dashboard swipes/tags (data/inbox), train the taste model
  python autoclipper/main.py schedule [--dry-run]     re-rank the queue, Auto-Pilot, post at peak times
  python autoclipper/main.py studio [--count N]       AI Animation Studio: re-edits, then N new Roblox stories
  python autoclipper/main.py evolve                   weekly studio sub-niche proposal (waits for your approval)
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (APP_DIR, CLIP_FINAL_DIR, CLIP_RAW_DIR, CLIP_WORK_DIR, THUMB_DIR, ex, get_logger, init_db,  # noqa: E402
                    jdump, jload, job_deadline, load_rules, q, q1, time_left, wait_for_heavy)

log = get_logger("main")
RECUT_JOBS = APP_DIR / "recut_jobs.json"


def gh_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            fh.write(f"{key}={value}\n")


def gh_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(text + "\n")


def _paths(clip_id):
    return (CLIP_RAW_DIR / f"{clip_id}.mp4", CLIP_RAW_DIR / f"{clip_id}_source.mp4", CLIP_WORK_DIR / str(clip_id),
            CLIP_FINAL_DIR / f"{clip_id}.mp4", THUMB_DIR / f"{clip_id}.jpg")


# ======================================================================== clip pipeline
_ML = {"state": None}


def ml_state():
    """Taste model, loaded once per run (state/ml_weights.json in the private dataset)."""
    if _ML["state"] is None:
        try:
            import ml_learner

            _ML["state"] = ml_learner.load_state()
        except Exception as exc:
            log.warning("taste model unavailable, using defaults: %s", exc)
            import ml_learner

            _ML["state"] = ml_learner.default_state()
    return _ML["state"]


def gate_and_render(clip, rules, src_chunk, src_url=None, style=None):
    """Cut the exact range from the source, run the Halal gate, render (80/20 creative engine), build the 5 SFX
    variants, upload. Updates the clip row, keeping the streamer and platform recorded at capture time."""
    import editor
    import ml_learner
    import sound_mixer
    import storage
    from halal_gatekeeper import check_clip, masked_words

    raw, source, workdir, final, thumb = _paths(clip["id"])
    start, end = editor.cut_raw([src_chunk], clip["start_ts"], clip["end_ts"], raw)
    ex("UPDATE clips SET start_ts=?, end_ts=?, status='processing', updated=? WHERE id=?",
       (start, end, time.time(), clip["id"]))
    rep = check_clip(raw, workdir, rules, skip_visual=(clip.get("reject_reason") == "force_approved"))
    uploads = []
    sfx = []
    if not src_url and Path(src_chunk["path"]).exists():
        uploads.append((src_chunk["path"], f"sources/{clip['id']}.mp4", "video/mp4"))
    if rep["status"] == "approved":
        spec = editor.build_spec(rules, jload(clip.get("render_spec"), {}) or {})
        words, mutes = rep.get("words", []), rep.get("mutes", [])
        state = ml_state()
        duration, edit_style, cues = editor.render_creative(
            raw, rep.get("clean_audio"), masked_words(words, mutes), spec, rules, final, thumb, workdir, style=style,
            prefs=ml_learner.style_preferences(state))
        sfx = sound_mixer.make_variants(cues, duration, workdir, str(clip["id"]), rules)
        uploads += [(str(final), f"clips/{clip['id']}.mp4", "video/mp4"), (str(thumb), f"thumbs/{clip['id']}.jpg",
                                                                            "image/jpeg")]
        uploads += [(v["path"], f"sfx/{clip['id']}_{v['n']}.m4a", "audio/mp4") for v in sfx]
        traits = jload(clip.get("traits"), {}) or {}
        traits.update({"final_duration": round(duration, 2), "layout": spec["layout"], "captions": spec["captions"],
                       "language": rep.get("language"), "muted_words": len(mutes),
                       "muted_fraction": rep.get("details", {}).get("muted_fraction"),
                       "streamer": clip.get("streamer"), "platform_label": clip.get("platform_label")})
        transcript = " ".join(w["w"] for w in masked_words(words, mutes))
        mute_terms = [{"s": m.get("s"), "e": m.get("e"), "term": m.get("term")} for m in mutes]
        ex("UPDATE clips SET status='approved', reject_reason=NULL, reject_details=?, transcript=?, mutes=?, traits=?, "
           "render_spec=?, language=?, edit_style=?, mute_terms=?, updated=?, dirty=1 WHERE id=?",
           (jdump(rep.get("details", {})), transcript[:5000], jdump(mutes), jdump(traits), jdump(spec),
            rep.get("language"), jdump(edit_style), jdump(mute_terms), time.time(), clip["id"]))
        row = q1("SELECT * FROM clips WHERE id=?", (clip["id"],))
        ex("UPDATE clips SET ml_score=?, sound_variant=COALESCE(sound_variant, ?) WHERE id=?",
           (ml_learner.score(state, row), ml_learner.best_sound(state, row, rules["sfx"].get("default_variant", 1)),
            clip["id"]))
    elif rep["status"] == "quarantined":
        ex("UPDATE clips SET status='quarantined', reject_reason=?, reject_details=?, retries=retries+1, updated=?, "
           "dirty=1 WHERE id=?", (rep["reason"], jdump(rep.get("details", {})), time.time(), clip["id"]))
    else:
        ex("UPDATE clips SET status='rejected', reject_reason=?, reject_details=?, updated=?, dirty=1 WHERE id=?",
           (rep["reason"], jdump(rep.get("details", {})), time.time(), clip["id"]))
        uploads = [u for u in uploads if u[1].startswith("sources/")]
    if uploads:
        try:
            urls = storage.upload_many(uploads)
            ex("UPDATE clips SET source_url=COALESCE(?, source_url), final_url=COALESCE(?, final_url), "
               "thumb_url=COALESCE(?, thumb_url), source_start=?, source_end=?, dirty=1 WHERE id=?",
               (urls.get(f"sources/{clip['id']}.mp4") or src_url, urls.get(f"clips/{clip['id']}.mp4"),
                urls.get(f"thumbs/{clip['id']}.jpg"), src_chunk["start_ts"],
                src_chunk["start_ts"] + src_chunk["duration"], clip["id"]))
            if sfx:
                ex("UPDATE clips SET sfx_variants=? WHERE id=?",
                   (jdump([{"n": v["n"], "name": v["name"], "url": urls.get(f"sfx/{clip['id']}_{v['n']}.m4a"),
                            "plan": v["plan"]} for v in sfx]), clip["id"]))
        except Exception as exc:
            log.exception("upload failed for clip %s", clip["id"])
            ex("UPDATE clips SET status='error', reject_reason='upload_failed', reject_details=?, dirty=1 WHERE id=?",
               (jdump({"error": str(exc)[:500]}), clip["id"]))
    elif src_url:
        ex("UPDATE clips SET source_url=?, source_start=?, source_end=?, dirty=1 WHERE id=?",
           (src_url, src_chunk["start_ts"], src_chunk["start_ts"] + src_chunk["duration"], clip["id"]))
    shutil.rmtree(workdir, ignore_errors=True)
    for p in (raw, final):
        p.unlink(missing_ok=True)
    status = q1("SELECT status, reject_reason, streamer, platform_label FROM clips WHERE id=?", (clip["id"],))
    log.info("clip #%s (%s, %s) -> %s %s", clip["id"], status["streamer"], status["platform_label"], status["status"],
             status["reject_reason"] or "")
    return status["status"]


def process_candidate(clip, rules):
    import editor
    from detector import range_ready

    ready, chunks = range_ready(clip)
    if not ready:
        return None
    margin = float(rules["session"].get("source_margin_seconds", 30))
    _raw, source, _wd, _f, _t = _paths(clip["id"])
    s0, s1 = editor.cut_raw(chunks, clip["start_ts"] - margin, clip["end_ts"] + margin, source)
    src_chunk = {"path": str(source), "start_ts": s0, "duration": s1 - s0}
    try:
        return gate_and_render(clip, rules, src_chunk)
    finally:
        source.unlink(missing_ok=True)


# ======================================================================== session
def run_session(minutes=None):
    import detector
    import jsonstore
    import watcher

    jsonstore.load()
    rules = load_rules()
    s = rules["session"]
    minutes = float(minutes or s.get("minutes", 40))
    run_id = os.environ.get("GITHUB_RUN_ID") or time.strftime("%Y%m%d%H%M%S", time.gmtime())
    started = time.time()
    rec_deadline = started + minutes * 60
    proc_deadline = rec_deadline + float(s.get("processing_budget_minutes", 6)) * 60
    if job_deadline():
        # Phase 3: never run into the 12-minute job cap; keep 75 s for saving state.
        proc_deadline = min(proc_deadline, job_deadline() - 75)
        rec_deadline = min(rec_deadline, proc_deadline - 60)
    max_clips = int(s.get("max_clips_per_session", 2))
    done_ids, stop_detect = [], threading.Event()
    heavy = {"ok": None}

    def detect_loop():
        while not stop_detect.is_set():
            try:
                detector.register_chunks()
                n = detector.process_pending(limit=4)
            except Exception as exc:
                log.exception("detector: %s", exc)
                n = 0
            stop_detect.wait(2 if n else 10)

    def clip_loop():
        while time.time() < proc_deadline and len(done_ids) < max_clips:
            todo = q("SELECT * FROM clips WHERE status='candidate' AND run_id IS NULL ORDER BY score DESC LIMIT 20")
            progressed = False
            for clip in todo:
                if time.time() > proc_deadline or len(done_ids) >= max_clips:
                    break
                if heavy["ok"] is None:
                    heavy["ok"] = wait_for_heavy(max(0.0, proc_deadline - time.time() - 90))
                if not heavy["ok"]:
                    log.warning("heavy packages unavailable: candidates are left unprocessed (never approved)")
                    return
                try:
                    st = process_candidate(clip, rules)
                except Exception as exc:
                    log.exception("clip %s failed", clip["id"])
                    ex("UPDATE clips SET status='error', reject_reason='pipeline_error', reject_details=?, dirty=1 "
                       "WHERE id=?", (jdump({"error": str(exc)[:600]}), clip["id"]))
                    st = "error"
                if st is not None:
                    done_ids.append(clip["id"])
                    progressed = True
                    break
            if not progressed:
                if stop_detect.is_set() and not q("SELECT id FROM chunks WHERE status='pending'") and not todo:
                    return
                time.sleep(5)

    w = watcher.Watcher()
    threads = [threading.Thread(target=detect_loop, daemon=True), threading.Thread(target=clip_loop, daemon=True)]
    for t in threads:
        t.start()
    first = True
    while time.time() < rec_deadline:
        try:
            w.tick()
        except Exception as exc:
            log.exception("watcher tick: %s", exc)
        live = q("SELECT name FROM streamer_status WHERE live=1")
        if first and not live:
            log.info("nobody is live right now: ending the session early to save Actions minutes")
            break
        first = False
        if not w.recorders and not live:
            log.info("all streams ended")
            break
        time.sleep(max(1.0, min(max(15, int(rules["watcher"].get("poll_seconds", 60))), rec_deadline - time.time())))
    w.shutdown()
    time.sleep(5)
    for _ in range(3):
        detector.register_chunks()
        while detector.process_pending(limit=8):
            pass
        time.sleep(2)
    stop_detect.set()
    remaining = max(0.0, proc_deadline - time.time())
    threads[1].join(timeout=remaining)
    skipped = q("SELECT id FROM clips WHERE status='candidate'")
    ex("UPDATE clips SET status='skipped' WHERE status IN ('candidate','processing')")

    per = {}
    for st in q("SELECT * FROM streamer_status"):
        per[st["name"]] = {"live": bool(st["live"]) or bool(st["last_live"]), "platform": st["platform"],
                           "title": st["title"], "viewers": st["viewers"], "error": st["last_error"]}
    for row in q("SELECT streamer, COUNT(*) n, SUM(has_highlight) h FROM chunks WHERE processed IS NOT NULL "
                 "GROUP BY streamer"):
        per.setdefault(row["streamer"], {})
        per[row["streamer"]].update({"chunks": row["n"], "highlight_chunks": row["h"] or 0, "recorded": True})
    versions = {}
    for tool in ("yt-dlp", "streamlink", "ffmpeg"):
        try:
            out = subprocess.run([tool, "--version"] if tool != "ffmpeg" else [tool, "-version"], capture_output=True,
                                 text=True, timeout=30).stdout.splitlines()
            versions[tool] = out[0][:60] if out else ""
        except Exception:
            versions[tool] = "missing"
    summary = {"run_id": run_id, "kind": "session", "started": started, "ended": time.time(),
               "live": sorted(n for n, d in per.items() if d.get("live")),
               "recorded": sorted(n for n, d in per.items() if d.get("recorded")), "clips": done_ids,
               "skipped_candidates": len(skipped), "streamers": per, "tool_versions": versions,
               "errors": [r["message"] for r in q("SELECT message FROM events WHERE level='warning' ORDER BY id DESC "
                                                  "LIMIT 10")]}
    ex("UPDATE clips SET run_id=? WHERE run_id IS NULL AND dirty=1", (run_id,))
    n = jsonstore.export_dirty_clips()
    jsonstore.export_baselines()
    jsonstore.record_file(f"runs/{run_id}.json", summary)
    approved = q1("SELECT COUNT(*) n FROM clips WHERE status='approved' AND id IN (%s)" %
                  (",".join(str(i) for i in done_ids) or "0"))["n"]
    gh_summary(f"### Auto-Clipper session\n* live: {', '.join(summary['live']) or 'nobody'}\n"
               f"* recorded: {', '.join(summary['recorded']) or 'none'}\n* clips processed: {len(done_ids)} "
               f"(approved {approved}), skipped candidates: {len(skipped)}\n* clip files exported: {n}")
    log.info("session done: %s", json.dumps({k: summary[k] for k in ("live", "recorded", "clips")}))
    return summary


# ======================================================================== prompt & re-cut
def run_prompt(text):
    import jsonstore
    from prompt_engine import handle_prompt

    jsonstore.load()
    res = handle_prompt(text)
    if res.get("rules_patch"):
        jsonstore.record_rules_patch(res["rules_patch"])
    jobs = res.get("rerender") or []
    RECUT_JOBS.parent.mkdir(parents=True, exist_ok=True)
    RECUT_JOBS.write_text(json.dumps(jobs))
    entry = {"ts": time.time(), "prompt": text[:1000], "message": res.get("message") or res.get("error"),
             "engine": res.get("engine"), "rules_patch": res.get("rules_patch"), "rerender": jobs,
             "ignored": res.get("ignored"), "run_id": os.environ.get("GITHUB_RUN_ID")}
    jsonstore.record_append("prompt_log.json", [entry], keep=50)
    gh_output("recut", "true" if jobs else "false")
    gh_summary(f"### Prompt\n> {text}\n\n**{entry['message']}** (engine: {entry['engine']})\n\n```json\n"
               f"{json.dumps({'rules_patch': entry['rules_patch'], 'rerender': jobs}, indent=1)}\n```")
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return res


def run_recut(jobs_file=None):
    import jsonstore
    import storage

    jsonstore.load()
    rules = load_rules()
    jobs = json.loads(Path(jobs_file or RECUT_JOBS).read_text()) if Path(jobs_file or RECUT_JOBS).exists() else []
    results = []
    heavy_ok = wait_for_heavy() if jobs else True
    for job in jobs:
        if not heavy_ok:
            results.append({"clip_id": job.get("clip_id"), "error": "heavy packages unavailable, try again"})
            continue
        if time_left(240) < 0:
            results.append({"clip_id": job.get("clip_id"), "error": "out of time in this run, press re-edit again"})
            continue
        src = q1("SELECT * FROM clips WHERE id=?", (int(job["clip_id"]),))
        if not src or not src.get("source_url"):
            results.append({"clip_id": job.get("clip_id"), "error": "source video not available (kept for 48h only)"})
            continue
        local = CLIP_RAW_DIR / f"src_{src['id']}.mp4"
        storage.download(src["source_url"], local)
        s0, s1 = float(src["source_start"]), float(src["source_end"])
        new_start = max(s0, src["start_ts"] + float(job.get("start_offset", 0)))
        new_end = min(s1, src["end_ts"] + float(job.get("end_offset", 0)))
        if new_end - new_start < 3:
            results.append({"clip_id": src["id"], "error": "requested range is too short or outside the source"})
            continue
        spec = dict(jload(src.get("render_spec"), {}) or {})
        for k in ("layout", "captions", "speed", "zoom", "crop_x", "text_overlay"):
            if k in job:
                spec[k] = job[k]
        for k in ("trim_start", "trim_end", "punch_windows", "focus"):
            spec.pop(k, None)
        cid = ex("INSERT INTO clips (parent_id, streamer, platform, platform_label, source_channel, session_id, "
                 "start_ts, end_ts, peak_ts, score, audio_z, chat_z, peak_type, status, traits, render_spec, created, "
                 "updated, run_id, kind, channel, sub_niche, triage, sound_variant, reject_reason) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'processing', ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                 (src["id"], src["streamer"], src["platform"], src.get("platform_label"), src.get("source_channel"),
                  src["session_id"], new_start, new_end, src["peak_ts"], src["score"], src["audio_z"], src["chat_z"],
                  src["peak_type"], src["traits"] if isinstance(src["traits"], str) else jdump(src["traits"]),
                  jdump(spec), time.time(), time.time(), os.environ.get("GITHUB_RUN_ID"), src.get("kind") or "stream",
                  src.get("channel") or "main", src.get("sub_niche"), job.get("sound_variant") or src.get("sound_variant"),
                  "force_approved" if job.get("force_approved") else None))
        clip = q1("SELECT * FROM clips WHERE id=?", (cid,))
        if job.get("mute_ranges"):
            extra = [{"s": float(a) + (src["start_ts"] - new_start), "e": float(b) + (src["start_ts"] - new_start)}
                     for a, b in job["mute_ranges"]]
            rules = json.loads(json.dumps(rules))
            rules["halal"]["_extra_mutes"] = extra
        try:
            st = gate_and_render(clip, rules, {"path": str(local), "start_ts": s0, "duration": s1 - s0},
                                 src_url=src["source_url"], style=job.get("style"))
            if st == "approved" and job.get("accept_after"):
                import triage

                triage.enqueue(q1("SELECT * FROM clips WHERE id=?", (cid,)), rules)
            results.append({"clip_id": src["id"], "new_clip_id": cid, "status": st, "reason": job.get("reason")})
        except Exception as exc:
            log.exception("re-cut failed")
            ex("UPDATE clips SET status='error', reject_reason='recut_failed', reject_details=?, dirty=1 WHERE id=?",
               (jdump({"error": str(exc)[:500]}), cid))
            results.append({"clip_id": src["id"], "new_clip_id": cid, "error": str(exc)[:300]})
        local.unlink(missing_ok=True)
    jsonstore.export_dirty_clips()
    jsonstore.record_append("prompt_log.json", [{"ts": time.time(), "prompt": "(re-cut results)", "message":
                                                 json.dumps(results), "engine": "recut",
                                                 "run_id": os.environ.get("GITHUB_RUN_ID")}], keep=50)
    gh_summary("### Re-cut results\n```json\n" + json.dumps(results, indent=1) + "\n```")
    print(json.dumps(results, indent=2))
    return results


# ======================================================================== maintenance
def run_daily():
    import jsonstore
    import stats_sync
    import storage

    jsonstore.load()
    rules = load_rules()
    r = rules["retention"]
    now = time.time()
    summary = {"stats": None, "sources_deleted": 0, "clips_expired": 0, "deleted_clip_files": 0}
    try:
        summary["stats"] = stats_sync.sync_all()
        jsonstore.export_social()
    except Exception as exc:
        log.exception("stats sync failed")
        summary["stats"] = {"error": str(exc)[:300]}
    try:
        import ml_learner

        state = ml_learner.load_state()
        clips_by_id = {c["id"]: c for c in q("SELECT * FROM clips WHERE posted=1")}
        summary["ml_social_updates"] = ml_learner.learn_from_social(
            state, clips_by_id, q("SELECT * FROM social_videos WHERE clip_id IS NOT NULL AND views > 0"))
        if summary["ml_social_updates"]:
            ml_learner.save_state(state, "learn from social retention")
    except Exception as exc:
        log.exception("taste model social update failed")
        summary["ml_social_updates"] = {"error": str(exc)[:300]}
    old_src = q("SELECT id, source_url FROM clips WHERE source_url IS NOT NULL AND created < ?",
                (now - float(r.get("source_hours", 48)) * 3600,))
    if old_src:
        storage.delete_many([c["source_url"] for c in old_src])
        for c in old_src:
            ex("UPDATE clips SET source_url=NULL, dirty=1 WHERE id=?", (c["id"],))
        summary["sources_deleted"] = len(old_src)
    expired = q("SELECT id, final_url, thumb_url FROM clips WHERE status='approved' AND final_url IS NOT NULL AND "
                "created < ?", (now - float(r.get("final_clip_days", 30)) * 86400,))
    deleted = q("SELECT id, final_url, thumb_url FROM clips WHERE status='deleted' AND (final_url IS NOT NULL OR "
                "thumb_url IS NOT NULL)")
    if expired or deleted:
        sfx_urls = []
        for c in expired + deleted:
            row = q1("SELECT sfx_variants FROM clips WHERE id=?", (c["id"],)) or {}
            sfx_urls += [v.get("url") for v in (jload(row.get("sfx_variants"), []) or []) if v.get("url")]
        storage.delete_many([u for c in expired + deleted for u in (c["final_url"], c["thumb_url"])] + sfx_urls)
        for c in expired:
            ex("UPDATE clips SET status='expired', final_url=NULL, thumb_url=NULL, dirty=1 WHERE id=?", (c["id"],))
        for c in deleted:
            ex("UPDATE clips SET final_url=NULL, thumb_url=NULL, dirty=1 WHERE id=?", (c["id"],))
        summary["clips_expired"], summary["deleted_clip_files"] = len(expired), len(deleted)
    stale = []
    for f in jsonstore.RUN_DIR.glob("*.json") if jsonstore.RUN_DIR.exists() else []:
        info = jsonstore._read(f, {})
        if (info.get("started") or now) < now - 60 * 86400:
            stale.append(f"runs/{f.name}")
    if stale:
        ch = jsonstore._changes()
        ch["delete"].extend(stale)
        jsonstore._save_changes(ch)
    jsonstore.export_dirty_clips()
    try:
        import hf_state

        jsonstore.regenerate()
        summary["state_backup_files"] = hf_state.backup_repo_state()
    except Exception as exc:
        log.warning("state backup to the dataset failed: %s", exc)
    versions = {}
    for tool in ("yt-dlp", "streamlink"):
        try:
            versions[tool] = subprocess.run([tool, "--version"], capture_output=True, text=True,
                                            timeout=30).stdout.strip().splitlines()[0][:60]
        except Exception:
            versions[tool] = "missing"
    jsonstore.record_file(f"runs/daily-{time.strftime('%Y%m%d', time.gmtime())}.json",
                          {"run_id": f"daily-{time.strftime('%Y%m%d', time.gmtime())}", "kind": "daily",
                           "started": now, "ended": time.time(), "summary": summary, "tool_versions": versions})
    gh_summary("### Daily maintenance\n```json\n" + json.dumps(summary, indent=1, default=str)[:4000] + "\n```")
    print(json.dumps(summary, indent=2, default=str))
    return summary


def run_weekly():
    import analyzer
    import jsonstore

    jsonstore.load()
    rules = load_rules()
    report = analyzer.analyze(dry_run=True)
    if rules.get("studio", {}).get("enabled", True):
        try:
            from ai_studio import niche_evolver

            prop = niche_evolver.propose()
            report["studio_proposal"] = {"id": prop["id"], "keep": prop["keep"], "confidence": prop["confidence"]}
        except Exception as exc:
            log.exception("studio evolution proposal failed")
            report["studio_proposal"] = {"error": str(exc)[:300]}
    applied = False
    if report.get("changes") and rules.get("analyzer", {}).get("auto_apply", True):
        jsonstore.record_rules_patch(report["changes"])
        applied = True
        ex("UPDATE analyzer_runs SET applied=1 WHERE id=(SELECT MAX(id) FROM analyzer_runs)")
    jsonstore.export_analyzer()
    gh_summary(f"### Weekly analyzer\n* samples: {report.get('samples')}\n* applied: {applied}\n```json\n"
               f"{json.dumps(report.get('changes'), indent=1)}\n```\n{report.get('note', '')}")
    print(json.dumps(report, indent=2))
    return report


# ======================================================================== Phase 2 commands
def run_triage():
    import jsonstore
    import triage

    jsonstore.load()
    res = triage.process()
    gh_output("recut", "true" if res["recut_jobs"] else "false")
    gh_output("studio", "true" if res["studio_jobs"] else "false")
    gh_output("queued", "true" if res["autopilot_queued"] or res["events"] else "false")
    gh_summary("### Triage\n```json\n" + json.dumps(res, indent=1)[:4000] + "\n```")
    print(json.dumps(res, indent=2))
    return res


def run_schedule(dry_run=False, force=None):
    import scheduler

    f = None
    if force:
        cid, _, platform = force.partition(":")
        f = (int(cid), platform or "youtube")
    res = scheduler.run(dry_run=dry_run, force=f)
    lines = [f"* {d['channel']} / {d['platform']}: posted today {d['posted_today']}, slots {', '.join(d['slots']) or '-'}"
             f"{' **(posting now)**' if d['due'] else ''}" for d in res["decisions"]]
    gh_summary("### Scheduler\n" + "\n".join(lines) + "\n```json\n" +
               json.dumps({"posted": res["posted"], "errors": res["errors"]}, indent=1)[:3000] + "\n```")
    print(json.dumps({k: res[k] for k in ("posted", "errors", "autopilot_queued", "poster_enabled")}, indent=2))
    return res


def run_studio(count=None, jobs=None):
    from ai_studio import studio
    from triage import STUDIO_JOBS

    res = studio.run(count, jobs or str(STUDIO_JOBS))
    gh_summary("### AI Animation Studio\n```json\n" + json.dumps(res, indent=1)[:4000] + "\n```")
    print(json.dumps(res, indent=2))
    return res


def run_evolve():
    import jsonstore
    from ai_studio import niche_evolver

    jsonstore.load()
    prop = niche_evolver.propose()
    gh_summary("### Studio sub-niche proposal (waiting for your approval)\n" + "\n".join(
        f"{i + 1}. {r['name']}: score {r['score']} ({r['basis']})" for i, r in enumerate(prop["ranking"])))
    print(json.dumps({k: prop[k] for k in ("id", "keep", "confidence", "note")}, indent=2))
    return prop


# ======================================================================== Phase 3 commands
def run_backup():
    """Rebuild the dashboard files, mirror them to the dataset and write the full state backup (clip records too)."""
    import dashboard_state
    import hf_state
    import jsonstore

    jsonstore.load()
    jsonstore.regenerate()
    res = {"mirrored": dashboard_state.mirror(), "backup_files": hf_state.backup_repo_state()}
    gh_summary(f"### Backup\n* dashboard files mirrored: {res['mirrored']}\n* backup files: {res['backup_files']}")
    print(json.dumps(res))
    return res


def run_warm():
    """Download every model once so the model cache is complete (Qwen3-VL-2B, Faster-Whisper, Demucs htdemucs).
    Run by maintenance.yml (task "warm"); later recording and studio jobs then start in seconds."""
    rules = load_rules()
    out = {}
    t0 = time.time()
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(rules["halal"].get("vlm_model", "Qwen/Qwen3-VL-2B-Instruct"))
        out["vlm"] = "ok"
    except Exception as exc:
        out["vlm"] = f"failed: {exc}"[:200]
    try:
        from halal_gatekeeper import whisper_model

        whisper_model(rules["halal"].get("whisper_model", "small"))
        out["whisper"] = "ok"
    except Exception as exc:
        out["whisper"] = f"failed: {exc}"[:200]
    try:
        from demucs.pretrained import get_model

        get_model("htdemucs")
        out["demucs"] = "ok"
    except Exception as exc:
        out["demucs"] = f"failed: {exc}"[:200]
    out["seconds"] = round(time.time() - t0)
    gh_summary("### Model cache warm-up\n```json\n" + json.dumps(out, indent=1) + "\n```")
    print(json.dumps(out, indent=1))
    if any(str(v).startswith("failed") for v in out.values()):
        sys.exit(1)
    return out


def run_doctor(studio=False):
    """Preflight check of the runner: FFmpeg filters, the caption font, TTS and image libraries.
    Prints what is missing and what the fallback will be, never stops the run on its own."""
    import shutil
    import subprocess

    from common import FONT_FILE

    checks = {}
    ff = shutil.which("ffmpeg")
    checks["ffmpeg"] = bool(ff)
    if ff:
        filters = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
        for f in ("zoompan", "ass", "drawtext", "sidechaincompress", "tpad"):
            checks[f"ffmpeg filter {f}"] = f" {f} " in filters
        enc = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
        checks["ffmpeg libx264"] = "libx264" in enc
        checks["ffmpeg aac"] = " aac " in enc
    checks["caption font"] = Path(FONT_FILE).exists()
    if studio:
        checks["espeak-ng (TTS fallback)"] = bool(shutil.which("espeak-ng") or shutil.which("espeak"))
        for mod in ("edge_tts", "PIL"):
            try:
                __import__(mod)
                checks[f"python {mod}"] = True
            except ImportError:
                checks[f"python {mod}"] = False
    bad = [k for k, v in checks.items() if not v]
    lines = [f"* {'✅' if v else '❌'} {k}" for k, v in checks.items()]
    gh_summary("### Runner check\n" + "\n".join(lines))
    print(json.dumps(checks, indent=1))
    if bad:
        log.warning("missing on this runner: %s", ", ".join(bad))
    return checks


# ======================================================================== selftest
def selftest():
    import tempfile

    import detector
    import editor
    from halal_gatekeeper import build_clean_audio, find_mutes, masked_words, read_wav, rms_profile, write_wav
    from prompt_engine import parse_rules

    init_db()
    rules = load_rules()
    tmp = Path(tempfile.mkdtemp(prefix="ac_selftest_"))
    src = tmp / "20250101-000000.ts"
    editor.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc2=size=1280x720:rate=30:duration=40", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=40:sample_rate=44100", "-af",
                "volume='if(between(t,20,22),1.0,0.05)':eval=frame", "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", "-f", "mpegts", str(src)], timeout=300)
    scores = detector.audio_scores(detector.decode_audio(src), "selftest")
    peak = int(scores.argmax())
    print(f"detector peak at {peak}s (expected 20-22s)")
    assert 19 <= peak <= 23
    chunk = {"path": str(src), "start_ts": 1735689600.0, "duration": 40.0}
    raw = tmp / "raw.mp4"
    editor.cut_raw([chunk], chunk["start_ts"] + 5, chunk["start_ts"] + 35, raw)
    words = [{"w": "what", "s": 1.0, "e": 1.3, "p": 0.9}, {"w": "the", "s": 1.3, "e": 1.5, "p": 0.9},
             {"w": "fuck", "s": 1.5, "e": 1.9, "p": 0.9}, {"w": "was", "s": 2.0, "e": 2.2, "p": 0.9},
             {"w": "that", "s": 2.2, "e": 2.6, "p": 0.9}, {"w": "joder", "s": 3.0, "e": 3.4, "p": 0.9},
             {"w": "f***ing", "s": 4.0, "e": 4.4, "p": 0.9}, {"w": "insane", "s": 4.5, "e": 5.0, "p": 0.9}]
    mutes = find_mutes(words, rules)
    assert len(mutes) == 3, mutes
    assert [w["w"] for w in masked_words(words, mutes)][:3] == ["what", "the", "****"]
    wav = tmp / "mix.wav"
    editor.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(raw), "-vn", "-ac", "2", "-ar", "44100",
                "-c:a", "pcm_s16le", str(wav)], timeout=120)
    arr, sr = read_wav(wav)
    write_wav(tmp / "vocals.wav", arr, sr)
    write_wav(tmp / "other.wav", arr * 0.5, sr)
    n = len(rms_profile(arr, sr))
    prof = {"window_s": 0.5, "stems": {"vocals": rms_profile(arr, sr), "other": rms_profile(arr * 0.5, sr),
                                       "drums": [0.0] * n, "bass": [0.0] * n}}
    print("clean audio:", build_clean_audio(tmp / "vocals.wav", tmp / "other.wav", prof, rules, mutes, tmp / "c.wav"))
    for layout in ("vertical_blur", "vertical_crop", "horizontal"):
        spec = editor.build_spec(rules, {"layout": layout, "text_overlay": "Self test", "zoom": 1.2})
        out = tmp / f"final_{layout}.mp4"
        dur = editor.render(raw, tmp / "c.wav", masked_words(words, mutes), spec, rules, out, tmp / f"{layout}.jpg",
                            tmp / "work")
        assert out.exists() and out.stat().st_size > 10000
        print(f"render {layout}: {dur:.1f}s, {out.stat().st_size // 1024} KB")
    for p, expect in (("make clips 30 seconds", "clip_pre_seconds"), ("more clips", "min_score"),
                      ("prioritise CaseOh", "streamer_weights"), ("captions off", "captions"),
                      ("allow nasheeds", "allow_nasheeds")):
        res = parse_rules(p, rules)
        assert expect in json.dumps(res["rules_patch"]), (p, res)
    print("rule parser ok")
    selftest_phase3(rules)
    selftest_phase2(tmp, rules)
    print(f"SELFTEST OK ({tmp})")
    return 0


def selftest_phase3(rules):
    """Offline checks of the Phase 3 pieces: streamer batches, custom tags, dashboard state translation."""
    import common
    import dashboard_state
    import ml_learner
    import watcher

    # rotating batches: every streamer is covered once per cycle, never more than batch_size per run
    r = json.loads(json.dumps(rules))
    os.environ.pop("AC_WATCH_BATCH", None)
    streamers = [{"name": f"S{i}", "twitch": f"s{i}", "enabled": True} for i in range(18)]
    r.setdefault("watcher", {}).update({"batch_size": 5, "rotation_minutes": 60})
    seen = []
    orig = watcher.load_streamers
    watcher.load_streamers = lambda: streamers
    try:
        for hour in range(4):
            batch, idx, count = watcher.batch_streamers(r, now=1_700_000_000 - 1_700_000_000 % 14400 + hour * 3600)
            assert count == 4 and len(batch) <= 5, (count, len(batch))
            seen += [s["name"] for s in batch]
    finally:
        watcher.load_streamers = orig
    assert sorted(seen) == sorted(s["name"] for s in streamers), seen
    # custom tags: sanitised, de-duplicated, built-ins refused
    tags = common.custom_tags({"feedback": {"custom_tags": [{"tag": "cringe!!", "key": "Q", "polarity": -1},
                                                            {"tag": "#Cringe"}, {"tag": "#Haram"},
                                                            {"tag": "#Wholesome", "key": "w", "polarity": 5}]}})
    assert tags == [{"tag": "#cringe", "key": "q", "polarity": -1}, {"tag": "#Wholesome", "key": "w", "polarity": 1}], tags
    # the taste model learns from a custom tag
    orig_ct = common.custom_tags
    common.custom_tags = lambda rules=None: tags
    try:
        st = ml_learner.default_state()
        clip = {"id": 2, "kind": "stream", "streamer": "CaseOh", "platform_label": "Twitch", "peak_type": "both",
                "traits": {"final_duration": 30, "hour_utc": 20}}
        before = ml_learner.score(st, clip)
        for _ in range(4):
            ml_learner.learn_event(st, clip, {"action": "tag", "tags": ["#cringe"]})
        assert ml_learner.score(st, clip) < before and st["custom_tags"]["#cringe"] == 4, st.get("custom_tags")
    finally:
        common.custom_tags = orig_ct
    # dashboard decisions -> triage events, each applied exactly once
    dec = {"clips": {"5": {"action": "accept", "ts": 100, "variant": 3, "variant_ts": 100,
                           "tags": [{"tag": "#Banger", "ts": 99}]},
                     "6": {"action": "reject", "ts": 101, "reason": "swipe_left"}, "x": {"action": "accept"}}}
    ctl = {"autopilot": {"value": True, "ts": 102}, "order": {"value": [6, 5], "ts": 103},
           "custom_tags": {"value": [{"tag": "#Cringe", "key": "q", "polarity": -1}], "ts": 104},
           "rules": {"value": {"session": {"max_clips_per_session": 3}, "bogus": 1, "rules_version": 1}, "ts": 105},
           "poster_enabled": {"value": True, "ts": 106},
           "evolution": {"p1": {"decision": "approve", "ts": 107}},
           "channels": {"mc": {"name": "MC", "mode": "studio", "ts": 108}}}
    events, patch, streamers_new, applied = dashboard_state.events_from(dec, ctl, {"clips": {}, "control": {}})
    acts = [e["action"] for e in events]
    assert acts == ["tag", "sound", "accept", "reject", "mode", "reorder", "evolution", "channel_add"], acts
    assert patch["session"]["max_clips_per_session"] == 3 and "bogus" not in patch and "rules_version" not in patch
    assert patch["poster"]["enabled"] is True and patch["feedback"]["custom_tags"][0]["tag"] == "#Cringe", patch
    again, patch2, _, _ = dashboard_state.events_from(dec, ctl, applied)
    assert again == [] and patch2 == {}, (again, patch2)
    dec["clips"]["5"].update({"action": "unqueue", "ts": 200})
    later, _, _, _ = dashboard_state.events_from(dec, ctl, applied)
    assert [e["action"] for e in later] == ["unqueue"], later
    print("phase 3 ok (rotating streamer batches, custom tags + learning, dashboard state applied once)")


def selftest_phase2(tmp, rules):
    """Offline checks of every Phase 2 module (no network, no tokens, nothing committed)."""
    import random

    import editor
    import ml_learner
    import scheduler
    import sound_mixer
    import stats_builder
    import triage
    from ai_studio import animator, halal_text, image_gen, niche_evolver, script_writer, subniches
    from halal_gatekeeper import find_mutes

    # 1. whole-word profanity filter, confidence and padding
    W = lambda *a: [{"w": w, "s": i * 0.5, "e": i * 0.5 + 0.4, "p": p} for i, (w, p) in enumerate(a)]  # noqa: E731
    assert not find_mutes(W(("class", .9), ("assassin", .9), ("putative", .9), ("cocktail", .9)), rules, "en")
    m = find_mutes(W(("what", .9), ("the", .9), ("fuck", .9)), rules, "en")
    assert len(m) == 1 and abs(m[0]["s"] - 0.95) < 1e-6 and abs(m[0]["e"] - 1.45) < 1e-6, m
    rep = {}
    assert not find_mutes(W(("shit", .5),), rules, "en", rep) and rep["low_confidence"], rep
    assert not find_mutes(W(("bite", .9),), rules, "en") and find_mutes(W(("bite", .9),), rules, "fr")
    print("whole-word filter ok (50 ms padding, confidence >= 0.75, language scoping)")
    # 2. creative engine + 5 SFX variants
    style = {"mode": "experiment", "techniques": ["punch_in", "freeze", "jumpcut_fast"]}
    words = [{"w": w, "s": 6 + i * 0.5, "e": 6 + i * 0.5 + 0.4, "p": .9} for i, w in enumerate("that was insane".split())]
    spec = editor.build_spec(rules, {})
    dur, es, cues = editor.render_creative(tmp / "raw.mp4", tmp / "c.wav", words, spec, rules, tmp / "creative.mp4",
                                           tmp / "creative.jpg", tmp / "cw", style=style)
    assert (tmp / "creative.mp4").stat().st_size > 10000 and es["mode"] == "experiment", es
    variants = sound_mixer.make_variants(cues, dur, tmp, "st", rules)
    assert len(variants) == 5 and all(Path(v["path"]).stat().st_size > 500 for v in variants)
    mixed = sound_mixer.mix_into_video(tmp / "creative.mp4", variants[0]["path"], tmp / "mixed.mp4", rules)
    assert Path(mixed).stat().st_size > 10000
    print(f"creative edit ok ({es['techniques']}, {dur:.1f}s), 5 SFX variants ok")
    # 3. taste model
    st = ml_learner.default_state()
    clip = {"id": 1, "kind": "stream", "streamer": "CaseOh", "platform_label": "Twitch", "peak_type": "both",
            "traits": {"final_duration": 35, "hour_utc": 20}, "edit_style": es, "render_spec": spec}
    before = ml_learner.score(st, clip)
    for _ in range(5):
        ml_learner.learn_event(st, clip, {"action": "accept", "tags": ["#Banger"]})
    assert ml_learner.score(st, clip) > before
    ml_learner.learn_event(st, clip, {"action": "sound", "variant": 3})
    assert ml_learner.best_sound(st, clip) == 3
    ml_learner.learn_event(st, clip, {"action": "tag", "tags": ["#TooShort"]})
    assert st["duration"]["stream"]["target"] > 35
    print("taste model ok")
    # 4. triage, queue, stats
    init_db()
    ex("INSERT INTO clips (id, streamer, platform, platform_label, status, triage, created, kind, channel, final_url, "
       "traits) VALUES (99001, 'CaseOh', 'twitch', 'Twitch', 'approved', 'pending', ?, 'stream', 'main', "
       "'file:///x.mp4', '{}')", (time.time(),))
    jobs, sj, patches, notes = [], [], {}, []
    triage.handle_event({"action": "accept", "clip_id": 99001, "variant": 2}, rules, st, jobs, sj, patches, notes)
    row = q1("SELECT * FROM clips WHERE id=99001")
    assert row["triage"] == "accepted" and row["sound_variant"] == 2 and "youtube" in (jload(row["queue"], {})["targets"])
    order = scheduler.rerank()
    assert 99001 in order
    from datetime import datetime, timezone

    decisions = scheduler.plan(datetime.now(timezone.utc), rules)
    assert decisions and all(d["remaining_today"] <= 4 for d in decisions)
    triage.handle_event({"action": "reject", "clip_id": 99001, "tags": ["#DryEdit"]}, rules, st, jobs, sj, patches,
                        notes)
    import jsonstore

    cj = jsonstore.clip_to_json(q1("SELECT * FROM clips WHERE id=99001"))
    stats = stats_builder.build([cj], [], [{"platform": "youtube", "video_id": "x", "clip_id": 99001, "views": 100,
                                            "likes": 5, "retention_pct": 61.0,
                                            "published_at": "2026-11-29T19:00:00Z"}], [], rules)
    assert stats["internal"]["by_rejection_reason"][0]["by_you"] == 1
    assert stats["live"]["by_posting_platform"][0]["posting_platform"] == "YT Shorts"
    assert stats_builder.vault_view([cj])[0]["source"] == "you"
    ex("DELETE FROM clips WHERE id=99001")
    print("triage, queue, scheduler plan, stats ok")
    # 5. studio: every built-in script passes the Halal text check, offline images + animation
    rng = random.Random(4)
    try:
        import PIL  # noqa: F401
    except ImportError:
        print("studio animation test skipped: Pillow is not installed in this workflow (requirements-studio.txt)")
        return
    for sub in subniches.DEFAULT_SUBNICHES:
        sc = script_writer.builtin_script(sub, rng)
        problems = halal_text.check_script(sc, rules)
        assert not problems, (sub["id"], problems)
    assert halal_text.check_text("they go to the casino and drink beer", rules)
    sub = subniches.DEFAULT_SUBNICHES[3]
    sc = script_writer.builtin_script(sub, rng, 6)
    chars = {c["id"]: c for c in sc["characters"]}
    shots = []
    for i, sh in enumerate(sc["scenes"][0]["shots"][:6]):
        img = image_gen.offline_image(sh, chars.get(sh["char"], {"name": "Narrator", "look": ""}),
                                      sc["scenes"][0]["setting"], tmp / f"s{i}.jpg", i)
        voice_file = tmp / f"v{i}.mp3"
        n = len(sh["line"].split())
        editor.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={180 + 20 * i}:duration={0.3 * n:.2f}", "-c:a", "libmp3lame", str(voice_file)],
                   timeout=60)
        shots.append({"image": str(img), "voice": str(voice_file), "action": sh["action"], "sfx": sh["sfx"],
                      "line": sh["line"], "words": [{"w": w, "s": 0.3 * k, "e": 0.3 * k + 0.25, "p": 1.0}
                                                   for k, w in enumerate(sh["line"].split())]})
    total, scues, ses = animator.render(shots, rules, tmp / "studio.mp4", tmp / "studio.jpg", tmp / "sw")
    assert (tmp / "studio.mp4").stat().st_size > 10000 and total > 3, total
    assert len(sound_mixer.make_variants(scues, total, tmp, "studio", rules)) == 5
    child = niche_evolver.mutate(subniches.DEFAULT_SUBNICHES[0], rng, set())
    assert child["mutation"] and child["template"] == subniches.DEFAULT_SUBNICHES[0]["id"]
    print(f"studio ok (10 built-in scripts Halal-clean, offline animation {total:.1f}s, mutation {child['name']})")


# ======================================================================== CLI
def main():
    parser = argparse.ArgumentParser(description="Auto-Clipper (GitHub Actions edition)")
    parser.add_argument("command", choices=["session", "prompt", "recut", "daily", "weekly", "commit", "regenerate",
                                            "selftest", "watcher", "triage", "schedule", "studio", "evolve", "backup",
                                            "warm", "doctor"])
    parser.add_argument("--studio", action="store_true", help="doctor: also check the studio tools")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", default=None, help="schedule: post CLIP_ID:PLATFORM now")
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--minutes", type=float, default=None)
    parser.add_argument("--text", default="")
    parser.add_argument("--jobs", default=None)
    parser.add_argument("--message", default="Auto-Clipper state update")
    args = parser.parse_args()
    if args.command == "session":
        run_session(args.minutes)
    elif args.command == "prompt":
        res = run_prompt(args.text)
        if res.get("error"):
            sys.exit(1)
    elif args.command == "recut":
        run_recut(args.jobs)
    elif args.command == "daily":
        run_daily()
    elif args.command == "weekly":
        run_weekly()
    elif args.command == "commit":
        import jsonstore

        jsonstore.commit(args.message)
    elif args.command == "regenerate":
        import jsonstore

        jsonstore.regenerate()
    elif args.command == "selftest":
        sys.exit(selftest())
    elif args.command == "watcher":
        import watcher

        watcher.run_forever()
    elif args.command == "triage":
        run_triage()
    elif args.command == "schedule":
        run_schedule(args.dry_run, args.force)
    elif args.command == "studio":
        run_studio(args.count, args.jobs)
    elif args.command == "evolve":
        run_evolve()
    elif args.command == "backup":
        run_backup()
    elif args.command == "warm":
        run_warm()
    elif args.command == "doctor":
        run_doctor(args.studio)


if __name__ == "__main__":
    main()
