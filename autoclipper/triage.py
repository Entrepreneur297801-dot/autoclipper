"""Swipe triage, feedback tags, Rejected Vault actions and Auto-Pilot.

The dashboard never needs a server: every swipe, tag or button press is written as a small JSON file into
data/inbox/ of your repo (one file per batch). This module consumes those files in order, updates each clip,
trains the taste model, maintains the posting queue, and deletes the processed inbox files.

Inbox event fields (one event = one user action):
  {"id": "...", "ts": 1732950000, "action": "...", "clip_id": 123, ...}
  action = accept        Right Arrow: accept and send to the posting queue (optional "variant": 1-5)
           reject        Left Arrow: reject into the Rejected Vault (optional "reason")
           reedit        Up Arrow: AI re-edit ("prompt": optional text; empty = auto-improve)
           tag           1-click tags: "tags": ["#Haram", "#TooShort", "#TooLong", "#WrongStreamer", "#DryEdit",
                         "#BadCensor", "#Banger"]; #WrongStreamer may carry "streamer" (the right name),
                         #BadCensor may carry "words" (the words that should not have been muted)
           sound         keys 1-5: "variant": 1-5 (locks the SFX mix used when posting)
           revoke        Rejected Vault: Revoke Rejection (Approve & Train)
           keep_rejected Rejected Vault: Keep Rejected
           unqueue       remove from the posting queue (back to the swipe deck)
           post_now      post this queued clip on the next scheduler run ("platform": optional), within the daily cap
           reorder       "order": [clip ids] manual queue order (Manual Mode)
           mode          "autopilot": true/false (Manual vs Auto-Pilot)
           evolution     "decision": "approve" | "reject", "proposal_id": "..." (weekly studio niche swap)
           channel_add   "channel": {"id","name","mode","niche","use_main_keys"} (+ Add New Niche Channel)
"""
import json
import os
import time
from pathlib import Path

from common import (ALLOWLIST_PATH, APP_DIR, FEEDBACK_TAGS, INBOX_DIR, POST_PLATFORMS, custom_tags, ex, get_logger,
                    jdump, jload, load_channels, load_rules, load_streamers, log_event, normalize_word, q, q1)

log = get_logger("triage")
RECUT_JOBS = APP_DIR / "recut_jobs.json"
STUDIO_JOBS = APP_DIR / "studio_jobs.json"
TAG_SET = {t.lower(): t for t in FEEDBACK_TAGS}


# ---------------------------------------------------------------- queue helpers (shared with scheduler.py)
def channel_platforms(channel_id, rules):
    ch = next((c for c in load_channels() if c.get("id") == (channel_id or "main")), {}) or {}
    enabled = rules.get("poster", {}).get("platforms", {})
    chp = ch.get("platforms") or {}
    return [p for p in POST_PLATFORMS if enabled.get(p, True) and chp.get(p, True)]


def enqueue(clip, rules, auto=False, now=None):
    now = now or time.time()
    q_ = jload(clip.get("queue"), {}) if isinstance(clip.get("queue"), str) else (clip.get("queue") or {})
    targets = q_.get("targets") or {}
    for p in channel_platforms(clip.get("channel"), rules):
        targets.setdefault(p, {"status": "pending", "tries": 0})
    q_.update({"queued_at": q_.get("queued_at") or now, "targets": targets, "auto": bool(auto)})
    ex("UPDATE clips SET triage=?, triage_ts=?, triage_source=?, triage_reason=NULL, queue=?, dirty=1 WHERE id=?",
       ("auto_accepted" if auto else "accepted", now, "autopilot" if auto else "you", jdump(q_), clip["id"]))


def dequeue(clip):
    q_ = jload(clip.get("queue"), {}) if isinstance(clip.get("queue"), str) else (clip.get("queue") or {})
    targets = {p: t for p, t in (q_.get("targets") or {}).items() if t.get("status") == "posted"}
    ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump({"targets": targets}) if targets else None, clip["id"]))


# ---------------------------------------------------------------- allowlist (#BadCensor)
def _read_allowlist():
    from halal_gatekeeper import load_allowlist

    return load_allowlist()


def bad_censor(clip, words, rules):
    """Explicit words are allow-listed immediately. Without words, every term muted in this clip gets one vote and
    is allow-listed after halal.badcensor_votes_to_allow votes from different clips. Core profanity, slurs and
    blasphemy are never allow-listed."""
    from halal_gatekeeper import NEVER_ALLOW

    data = _read_allowlist()
    added, voted, refused = [], [], []
    terms = [normalize_word(w) for w in (words or []) if normalize_word(w)]
    explicit = bool(terms)
    if not terms:
        mt = jload(clip.get("mute_terms"), []) if isinstance(clip.get("mute_terms"), str) else (clip.get("mute_terms") or [])
        for m in mt:
            for t in str(m.get("term") or "").split(" | "):
                if t and t not in ("manual", "self-censored"):
                    terms.append(t)
    need = int(rules["halal"].get("badcensor_votes_to_allow", 2))
    for t in sorted(set(terms)):
        if t in NEVER_ALLOW or any(t.startswith(n) for n in NEVER_ALLOW if " " not in n and len(n) >= 4):
            refused.append(t)
            continue
        if t in data["words"]:
            continue
        if explicit:
            data["words"].append(t)
            added.append(t)
            continue
        votes = data["votes"].setdefault(t, [])
        if clip["id"] not in votes:
            votes.append(clip["id"])
        if len(votes) >= need:
            data["words"].append(t)
            data["votes"].pop(t, None)
            added.append(t)
        else:
            voted.append(t)
    data["words"] = sorted(set(data["words"]))
    data["history"].append({"ts": time.time(), "clip_id": clip["id"], "added": added, "voted": voted,
                            "refused": refused, "explicit": explicit})
    data["history"] = data["history"][-300:]
    import jsonstore

    jsonstore.record_file("allowlist.json", data)
    Path(ALLOWLIST_PATH).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return {"added": added, "voted": voted, "refused": refused}


# ---------------------------------------------------------------- inbox processing
def read_inbox():
    files = sorted(INBOX_DIR.glob("*.json")) if INBOX_DIR.exists() else []
    events = []
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("unreadable inbox file %s: %s", f.name, exc)
            continue
        items = data.get("events", []) if isinstance(data, dict) else data
        for e in items if isinstance(items, list) else []:
            if isinstance(e, dict) and e.get("action"):
                e.setdefault("ts", f.stat().st_mtime)
                events.append(e)
    events.sort(key=lambda e: float(e.get("ts") or 0))
    return files, events


def _clip(cid):
    try:
        return q1("SELECT * FROM clips WHERE id=?", (int(cid),))
    except (TypeError, ValueError):
        return None


def _add_tags(clip, tags):
    cur = jload(clip.get("tags"), []) if isinstance(clip.get("tags"), str) else (clip.get("tags") or [])
    for t in tags:
        if t not in cur:
            cur.append(t)
    ex("UPDATE clips SET tags=?, dirty=1 WHERE id=?", (jdump(cur), clip["id"]))
    return cur


def _normalise_tags(tags, rules=None):
    known = dict(TAG_SET)
    for ct in custom_tags(rules):
        known[ct["tag"].lower()] = ct["tag"]
    out = []
    for t in tags or []:
        key = ("#" + str(t).lstrip("#")).lower()
        if key in known and known[key] not in out:
            out.append(known[key])
    return out


def _auto_improve_job(clip, state):
    from ml_learner import style_preferences

    prefs = style_preferences(state)
    avoid = sorted(k[5:] for k, v in prefs.items() if k.startswith("tech:") and v < -0.05)
    cur = jload(clip.get("edit_style"), {}) if isinstance(clip.get("edit_style"), str) else (clip.get("edit_style") or {})
    pool = [t for t in ("punch_in", "freeze", "jumpcut_fast") if t not in avoid and t not in cur.get("techniques", [])]
    if not pool:
        pool = [t for t in ("punch_in", "freeze", "jumpcut_fast") if t not in avoid] or ["jumpcut_soft"]
    return {"clip_id": clip["id"], "style": {"mode": "experiment", "techniques": pool[:2]}, "reason": "auto-improve"}


def handle_event(e, rules, state, jobs, studio_jobs, patches, notes):
    import ml_learner

    action = e.get("action")
    now = float(e.get("ts") or time.time())
    if action == "mode":
        patches.setdefault("autopilot", {})["enabled"] = bool(e.get("autopilot"))
        notes.append(f"mode -> {'Auto-Pilot' if e.get('autopilot') else 'Manual'}")
        return
    if action == "evolution":
        from ai_studio import niche_evolver

        res = niche_evolver.decide(e.get("proposal_id"), e.get("decision"))
        notes.append(f"studio evolution {e.get('decision')}: {res}")
        return
    if action == "channel_add":
        import jsonstore

        ch = e.get("channel") or {}
        cid = "".join(ch_ for ch_ in str(ch.get("id") or ch.get("name") or "").lower().replace(" ", "-")
                      if ch_.isalnum() or ch_ == "-").strip("-")[:40]
        if cid:
            chans = [c for c in load_channels() if c.get("id") != cid]
            chans.append({"id": cid, "name": str(ch.get("name") or cid)[:60], "mode": ch.get("mode") or "studio",
                          "niche": str(ch.get("niche") or cid)[:60], "enabled": True,
                          "use_main_keys": bool(ch.get("use_main_keys", False)),
                          "platforms": {p: True for p in POST_PLATFORMS}, "created": now})
            jsonstore.record_file("channels.json", chans)
            from common import CHANNELS_PATH

            CHANNELS_PATH.write_text(json.dumps(chans, indent=1) + "\n", encoding="utf-8")
            notes.append(f"channel added: {cid}")
        return
    if action == "reorder":
        for i, cid in enumerate(e.get("order") or []):
            c = _clip(cid)
            if c:
                qd = jload(c.get("queue"), {}) or {}
                qd["pin"] = i
                ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump(qd), c["id"]))
        return
    clip = _clip(e.get("clip_id"))
    if not clip:
        notes.append(f"clip {e.get('clip_id')} not found ({action})")
        return
    tags = _normalise_tags(e.get("tags"), rules)
    kind = clip.get("kind") or "stream"
    if action == "accept":
        variant = e.get("variant")
        if variant:
            ex("UPDATE clips SET sound_variant=?, dirty=1 WHERE id=?", (int(variant), clip["id"]))
        elif not clip.get("sound_variant"):
            ex("UPDATE clips SET sound_variant=?, dirty=1 WHERE id=?",
               (ml_learner.best_sound(state, clip, rules["sfx"].get("default_variant", 1)), clip["id"]))
        enqueue(_clip(clip["id"]), rules, auto=False, now=now)
        if variant:
            ml_learner.record_sound(state, clip, int(variant), 0.5)
    elif action == "reject":
        reason = e.get("reason") or (", ".join(tags) if tags else "swipe_left")
        ex("UPDATE clips SET triage='rejected', triage_ts=?, triage_source='you', triage_reason=?, dirty=1 WHERE id=?",
           (now, reason[:200], clip["id"]))
        dequeue(_clip(clip["id"]))
    elif action == "reedit":
        ex("UPDATE clips SET triage='reedit', triage_ts=?, triage_source='you', dirty=1 WHERE id=?", (now, clip["id"]))
        dequeue(_clip(clip["id"]))
        prompt = str(e.get("prompt") or "").strip()
        if kind == "studio":
            studio_jobs.append({"clip_id": clip["id"], "mode": "reedit", "prompt": prompt,
                                "style": None if prompt else _auto_improve_job(clip, state)["style"]})
        elif prompt:
            from prompt_engine import handle_prompt

            res = handle_prompt(f"Re-edit clip #{clip['id']} only (do not change global rules): {prompt}")
            mine = [r for r in res.get("rerender") or [] if int(r.get("clip_id", 0)) == clip["id"]]
            if mine:
                jobs.extend(mine)
            else:
                job = _auto_improve_job(clip, state)
                job["reason"] = f"prompt not understood, auto-improve instead ({res.get('message', '')[:120]})"
                jobs.append(job)
        else:
            jobs.append(_auto_improve_job(clip, state))
    elif action == "sound":
        ex("UPDATE clips SET sound_variant=?, dirty=1 WHERE id=?", (int(e.get("variant") or 1), clip["id"]))
    elif action == "revoke":
        if clip.get("status") == "rejected":
            if kind == "studio":
                studio_jobs.append({"clip_id": clip["id"], "mode": "revoke"})
            elif clip.get("source_url"):
                jobs.append({"clip_id": clip["id"], "force_approved": True, "accept_after": True,
                             "reason": "revoked gate rejection"})
            else:
                notes.append(f"clip #{clip['id']}: source video already expired (kept 48h), cannot re-render")
            ex("UPDATE clips SET triage='revoked', triage_ts=?, triage_source='you', dirty=1 WHERE id=?",
               (now, clip["id"]))
        else:
            enqueue(clip, rules, auto=False, now=now)
    elif action == "keep_rejected":
        hr = jload(clip.get("halal_review"), {}) or {}
        hr.update({"kept": True, "kept_ts": now})
        ex("UPDATE clips SET halal_review=?, dirty=1 WHERE id=?", (jdump(hr), clip["id"]))
    elif action == "post_now":
        qd = jload(clip.get("queue"), {}) or {}
        if not qd:
            enqueue(clip, rules, auto=False, now=now)
            qd = jload(_clip(clip["id"]).get("queue"), {}) or {}
        for p, t in (qd.get("targets") or {}).items():
            if (not e.get("platform") or e.get("platform") == p) and t.get("status") != "posted":
                t.update({"force": True, "retry_after": 0, "status": "pending"})
        ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump(qd), clip["id"]))
    elif action == "unqueue":
        ex("UPDATE clips SET triage='pending', triage_ts=?, dirty=1 WHERE id=?", (now, clip["id"]))
        dequeue(_clip(clip["id"]))
    if tags:
        _add_tags(_clip(clip["id"]), tags)
        if "#Haram" in tags:
            ex("UPDATE clips SET triage='rejected', triage_ts=?, triage_source='you', triage_reason='you: #Haram', "
               "dirty=1 WHERE id=?", (now, clip["id"]))
            dequeue(_clip(clip["id"]))
        if "#WrongStreamer" in tags and e.get("streamer"):
            names = {s["name"].lower(): s["name"] for s in load_streamers()}
            right = names.get(str(e["streamer"]).lower())
            if right:
                tr = jload(clip.get("traits"), {}) or {}
                tr["streamer_corrected_from"] = clip.get("streamer")
                ex("UPDATE clips SET streamer=?, traits=?, dirty=1 WHERE id=?", (right, jdump(tr), clip["id"]))
                notes.append(f"clip #{clip['id']} streamer {clip.get('streamer')} -> {right}")
        if "#BadCensor" in tags:
            res = bad_censor(clip, e.get("words"), rules)
            notes.append(f"#BadCensor #{clip['id']}: {res}")
    ml_learner.learn_event(state, _clip(clip["id"]), dict(e, tags=tags))


def rescore(state):
    """Refresh ml_score of every approved clip that is still in play (deck or queue)."""
    import ml_learner

    n = 0
    for c in q("SELECT * FROM clips WHERE status='approved' AND COALESCE(triage,'pending') IN "
               "('pending','accepted','auto_accepted')"):
        s = ml_learner.score(state, c)
        if c.get("ml_score") is None or abs(float(c["ml_score"]) - s) >= 0.01:
            ex("UPDATE clips SET ml_score=?, dirty=1 WHERE id=?", (s, c["id"]))
            n += 1
    return n


def autopilot(rules, state):
    """Auto-Pilot: when the queue is empty (per channel), queue the best Halal-approved clips the taste model likes."""
    import ml_learner

    ap = rules.get("autopilot", {})
    if not ap.get("enabled"):
        return []
    added = []
    min_score = float(rules.get("ml", {}).get("autopilot_min_score", 0.55))
    for ch in load_channels():
        if not ch.get("enabled", True):
            continue
        cid = ch["id"]
        queued = [c for c in q("SELECT * FROM clips WHERE status='approved' AND triage IN ('accepted','auto_accepted') "
                               "AND COALESCE(channel,'main')=?", (cid,))
                  if any(t.get("status") == "pending" for t in ((jload(c.get("queue"), {}) or {}).get("targets") or {})
                         .values())]
        if queued:
            continue
        kinds = ("stream", "studio") if ap.get("include_studio", True) else ("stream",)
        pool = [c for c in q("SELECT * FROM clips WHERE status='approved' AND COALESCE(triage,'pending')='pending' AND "
                             "COALESCE(channel,'main')=? AND final_url IS NOT NULL", (cid,))
                if (c.get("kind") or "stream") in kinds]
        scored = sorted(((ml_learner.score(state, c), c) for c in pool), key=lambda t: -t[0])
        for s, c in scored[: int(ap.get("max_auto_queue", 6))]:
            if s < min_score:
                break
            if not c.get("sound_variant"):
                ex("UPDATE clips SET sound_variant=? WHERE id=?",
                   (ml_learner.best_sound(state, c, rules["sfx"].get("default_variant", 1)), c["id"]))
            enqueue(_clip(c["id"]), rules, auto=True)
            ex("UPDATE clips SET ml_score=? WHERE id=?", (s, c["id"]))
            added.append(c["id"])
    if added:
        log_event("autopilot", f"queued {len(added)} clips: {added}")
    return added


def process():
    """Consume the inbox. Returns a summary; writes recut/studio job files for the follow-up workflow steps."""
    import jsonstore
    import ml_learner

    import dashboard_state

    rules = load_rules()
    files, events = read_inbox()
    d_events, d_patch, d_streamers, d_applied = dashboard_state.pull()
    if d_patch:
        jsonstore.record_rules_patch(d_patch)
        rules = load_rules()
    events = sorted(events + d_events, key=lambda e: float(e.get("ts") or 0))
    state = ml_learner.load_state()
    jobs, studio_jobs, patches, notes = [], [], {}, []
    for e in events:
        try:
            handle_event(e, rules, state, jobs, studio_jobs, patches, notes)
        except Exception as exc:
            log.exception("event failed: %s", e)
            notes.append(f"{e.get('action')} #{e.get('clip_id')}: {str(exc)[:160]}")
    if patches:
        jsonstore.record_rules_patch(patches)
        rules = load_rules()
    queued = autopilot(rules, state)
    rescored = rescore(state)
    if events or queued:
        ml_learner.save_state(state, f"learn from {len(events)} dashboard events")
    if d_applied is not None or d_streamers is not None:
        dashboard_state.save_applied(d_applied or dashboard_state.load_applied(), d_streamers)
    RECUT_JOBS.parent.mkdir(parents=True, exist_ok=True)
    RECUT_JOBS.write_text(json.dumps(jobs))
    STUDIO_JOBS.write_text(json.dumps(studio_jobs))
    if files:
        ch = jsonstore._changes()
        ch["delete"].extend(f"inbox/{f.name}" for f in files)
        jsonstore._save_changes(ch)
    jsonstore.export_dirty_clips()
    summary = {"events": len(events), "dashboard_events": len(d_events), "files": len(files), "recut_jobs": len(jobs), "studio_jobs": len(studio_jobs),
               "autopilot_queued": queued, "rescored": rescored, "notes": notes[-30:]}
    if events:
        jsonstore.record_append("triage_log.json", [{"ts": time.time(), **summary,
                                                     "run_id": os.environ.get("GITHUB_RUN_ID")}], keep=100)
    log.info("triage: %s", json.dumps(summary))
    return summary
