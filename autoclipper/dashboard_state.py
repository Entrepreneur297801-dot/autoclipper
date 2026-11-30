"""Phase 3: the dashboard saves straight to your private Hugging Face dataset, not through GitHub Actions.

Every swipe, tag, sound pick, queue order and settings change is written by the browser the moment you press the key,
into two small files in the dataset (only the dashboard writes them):

  state/decisions.json   per clip: {"action", "ts", "variant", "variant_ts", "reason", "prompt", "platform",
                                    "tags": [{"tag", "ts", "words"?, "streamer"?}]}
  state/control.json     settings: {"autopilot", "poster_enabled", "custom_tags", "order", "rules", "streamers"}
                         each as {"value": ..., "ts": ...}, plus "evolution": {proposal_id: {"decision", "ts"}}
                         and "channels": {channel_id: {..., "ts"}}

The dashboard shows its own decisions at once (so a swiped clip can never bounce back), and the backend turns
anything newer than what it already applied into the usual triage events on its next run (scheduler.yml). What has
been applied is remembered in data/dashboard_applied.json (also mirrored to the dataset), so nothing is applied twice.

After every successful state commit the dashboard's read files (clips_index, queue, vault, stats, ...) are also
mirrored to state/dashboard/ in the dataset, so the dashboard keeps working from Hugging Face alone.
"""
import json
import time

from common import (REPO_DATA, custom_tags, get_logger, jload, load_rules, save_streamers, validate_patch,
                    DEFAULT_RULES)

log = get_logger("dashboard_state")
APPLIED_NAME = "dashboard_applied.json"
CLIP_ACTIONS = ("accept", "reject", "reedit", "revoke", "keep_rejected", "unqueue", "post_now")
MIRROR_FILES = ["stats.json", "clips_index.json", "queue.json", "vault.json", "schedule.json", "ml_summary.json",
                "post_log.json", "triage_log.json", "prompt_log.json", "social.json", "analyzer_runs.json",
                "rules.json", "streamers.json", "channels.json", "allowlist.json", "studio/subniches.json",
                "studio/evolution.json", APPLIED_NAME]


def _f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def load_applied():
    try:
        data = json.loads((REPO_DATA / APPLIED_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("clips", {})
            data.setdefault("control", {})
            return data
    except Exception:
        pass
    return {"clips": {}, "control": {}}


def read_remote():
    """(decisions, control) from the dataset; empty when no dataset is configured or nothing was written yet."""
    import hf_state

    if not hf_state.enabled():
        return {}, {}
    dec = hf_state.get_json("decisions.json", {}) or {}
    ctl = hf_state.get_json("control.json", {}) or {}
    return (dec if isinstance(dec, dict) else {}), (ctl if isinstance(ctl, dict) else {})


def events_from(decisions, control, applied):
    """Translate dashboard state into triage events, only for what is newer than `applied`.
    Returns (events, rules_patch, streamers_or_None, new_applied)."""
    new = json.loads(json.dumps(applied))
    events, patch, streamers = [], {}, None
    # ---- per-clip decisions
    for cid, d in (decisions.get("clips") or {}).items():
        if not isinstance(d, dict):
            continue
        try:
            clip_id = int(cid)
        except (TypeError, ValueError):
            continue
        a = new["clips"].setdefault(str(clip_id), {})
        for t in d.get("tags") or []:
            if not isinstance(t, dict) or not t.get("tag"):
                continue
            seen = a.setdefault("tag_ts", {})
            if _f(t.get("ts")) > _f(seen.get(t["tag"])):
                ev = {"action": "tag", "clip_id": clip_id, "ts": _f(t.get("ts")), "tags": [t["tag"]],
                      "source": "dashboard"}
                if t.get("words"):
                    ev["words"] = t["words"]
                if t.get("streamer"):
                    ev["streamer"] = t["streamer"]
                events.append(ev)
                seen[t["tag"]] = _f(t.get("ts"))
        if d.get("variant") and _f(d.get("variant_ts")) > _f(a.get("variant_ts")):
            events.append({"action": "sound", "clip_id": clip_id, "ts": _f(d.get("variant_ts")),
                           "variant": int(d["variant"]), "source": "dashboard"})
            a["variant_ts"] = _f(d.get("variant_ts"))
        if d.get("action") in CLIP_ACTIONS and _f(d.get("ts")) > _f(a.get("action_ts")):
            ev = {"action": d["action"], "clip_id": clip_id, "ts": _f(d.get("ts")), "source": "dashboard"}
            for k in ("variant", "reason", "prompt", "platform"):
                if d.get(k) not in (None, ""):
                    ev[k] = d[k]
            events.append(ev)
            a["action_ts"] = _f(d.get("ts"))
    # ---- settings
    c = new["control"]

    def fresh(key):
        item = control.get(key)
        if isinstance(item, dict) and "value" in item and _f(item.get("ts")) > _f(c.get(key)):
            c[key] = _f(item.get("ts"))
            return item
        return None

    item = fresh("autopilot")
    if item:
        events.append({"action": "mode", "autopilot": bool(item["value"]), "ts": _f(item["ts"]), "source": "dashboard"})
    item = fresh("order")
    if item and isinstance(item["value"], list):
        events.append({"action": "reorder", "order": item["value"][:200], "ts": _f(item["ts"]), "source": "dashboard"})
    item = fresh("rules")
    if item and isinstance(item["value"], dict):
        problems = validate_patch(DEFAULT_RULES, item["value"])
        bad_top = {(p[len("unknown key "):] if p.startswith("unknown key ") else p.split(" must ")[0]).split(".")[0]
                   for p in problems}
        clean = {k: v for k, v in item["value"].items() if k in DEFAULT_RULES and k not in bad_top}
        if problems:
            log.warning("dashboard rules edit: ignored %s", "; ".join(problems[:10]))
        clean.pop("rules_version", None)
        _merge(patch, clean)
    item = fresh("poster_enabled")
    if item:
        _merge(patch, {"poster": {"enabled": bool(item["value"])}})
    item = fresh("custom_tags")
    if item and isinstance(item["value"], list):
        tags = custom_tags({"feedback": {"custom_tags": item["value"]}})
        _merge(patch, {"feedback": {"custom_tags": tags}})
    item = fresh("streamers")
    if item and isinstance(item["value"], list):
        streamers = [s for s in item["value"] if isinstance(s, dict) and str(s.get("name", "")).strip()]
    for pid, ev in (control.get("evolution") or {}).items():
        key = f"evolution:{pid}"
        if isinstance(ev, dict) and ev.get("decision") in ("approve", "reject") and _f(ev.get("ts")) > _f(c.get(key)):
            events.append({"action": "evolution", "proposal_id": pid, "decision": ev["decision"], "ts": _f(ev["ts"]),
                           "source": "dashboard"})
            c[key] = _f(ev["ts"])
    for chid, ch in (control.get("channels") or {}).items():
        key = f"channel:{chid}"
        if isinstance(ch, dict) and _f(ch.get("ts")) > _f(c.get(key)):
            events.append({"action": "channel_add", "channel": dict(ch, id=chid), "ts": _f(ch["ts"]),
                           "source": "dashboard"})
            c[key] = _f(ch["ts"])
    events.sort(key=lambda e: _f(e.get("ts")))
    return events, patch, streamers, new


def _merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def pull():
    """Called by triage.process(): returns (events, rules_patch, streamers, applied_to_save)."""
    try:
        decisions, control = read_remote()
    except Exception as exc:
        log.warning("could not read the dashboard state from the dataset: %s", exc)
        return [], {}, None, None
    if not decisions and not control:
        return [], {}, None, None
    applied = load_applied()
    events, patch, streamers, new = events_from(decisions, control, applied)
    return events, patch, streamers, (new if new != applied else None)


def save_applied(applied, streamers=None):
    import jsonstore

    applied["updated"] = time.time()
    (REPO_DATA / APPLIED_NAME).write_text(json.dumps(applied, indent=1) + "\n", encoding="utf-8")
    jsonstore.record_file(APPLIED_NAME, applied)
    if streamers is not None:
        save_streamers(streamers)
        jsonstore.record_file("streamers.json", json.loads((REPO_DATA / "streamers.json").read_text(encoding="utf-8")))


def mirror():
    """Copy the dashboard's read files to state/dashboard/ in the dataset (one commit). Never raises."""
    import hf_state

    if not hf_state.enabled():
        return 0
    try:
        from huggingface_hub import CommitOperationAdd, HfApi

        from common import DATASET_REPO, get_setting

        ops = []
        for name in MIRROR_FILES:
            p = REPO_DATA / name
            if p.exists():
                ops.append(CommitOperationAdd(path_in_repo=f"state/dashboard/{name}", path_or_fileobj=p.read_bytes()))
        manifest = {"updated": time.time(), "files": [o.path_in_repo for o in ops], "rules_version":
                    jload((REPO_DATA / "rules.json").read_text(encoding="utf-8"), {}).get("rules_version")
                    if (REPO_DATA / "rules.json").exists() else None}
        ops.append(CommitOperationAdd(path_in_repo="state/dashboard/manifest.json",
                                      path_or_fileobj=json.dumps(manifest).encode()))
        HfApi(token=get_setting("hf_token")).create_commit(DATASET_REPO, ops, repo_type="dataset",
                                                           commit_message="dashboard data")
        return len(ops)
    except Exception as exc:
        log.warning("could not mirror the dashboard files to the dataset: %s", exc)
        return 0


def known_tags(rules=None):
    from common import FEEDBACK_TAGS

    return list(FEEDBACK_TAGS) + [t["tag"] for t in custom_tags(rules or load_rules())]
