"""Weekly sub-niche evolution, applied only after YOUR approval in the dashboard.

Every 7 days:
  1. Rank the active sub-niches by real performance of their posted videos: 60% average watch retention, 40% views
     (log scale). Sub-niches without posts yet are ranked by your swipe accept-rate and marked low-confidence.
  2. Propose keeping the top 3 and replacing the bottom 7 with 7 mutations of the top 3. A mutation copies a winner
     and changes one or two micro-variables (hook style, archetype, escalation speed, twist timing, voice energy,
     ending), so each test isolates small differences.
  3. Write the proposal to data/studio/evolution.json with status "pending". Nothing changes until you press Approve
     (inbox event "evolution"). Reject keeps the current 10. A newer proposal replaces an older pending one.
"""
import copy
import json
import math
import random
import time
import uuid

from common import STUDIO_DATA, get_logger, load_rules, q

from . import subniches

log = get_logger("studio.evolve")
PATH = STUDIO_DATA / "evolution.json"
NAMES = {
    "hook_style": {"cold_open_scream": "Scream Open", "question_to_viewer": "Viewer Question",
                   "fake_out_calm": "Calm Fake-Out", "countdown": "Countdown", "mid_action": "Mid-Action Start"},
    "escalation_speed": {"slow_burn": "Slow Burn", "medium": "Steady", "instant_chaos": "Instant Chaos"},
    "twist_timing": {"early": "Early Twist", "middle": "Mid Twist", "last_3_seconds": "Last-Second Twist"},
    "voice_energy": {"calm": "Calm Voices", "normal": "Normal Voices", "hyper": "Hyper Voices",
                     "chaotic": "Chaotic Voices"},
    "ending": {"instant_karma": "Karma Ending", "wholesome_lesson": "Wholesome Ending",
               "role_reversal": "Role Reversal", "everyone_wins": "Win-Win Ending", "cliffhanger": "Cliffhanger"},
}


def _read():
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"proposals": []}


def _write(data):
    import jsonstore

    data["proposals"] = data["proposals"][-12:]
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    jsonstore.record_file("studio/evolution.json", data)


def metrics(days=21):
    """Per sub-niche: posted videos, average views, average retention, swipe accept rate."""
    since = time.time() - days * 86400
    out = {}
    for c in q("SELECT id, sub_niche, triage FROM clips WHERE kind='studio' AND created > ? AND status='approved'",
               (since,)):
        m = out.setdefault(c["sub_niche"], {"videos": 0, "accepted": 0, "swiped": 0, "views": [], "ret": []})
        m["videos"] += 1
        if c["triage"] in ("accepted", "auto_accepted", "rejected"):
            m["swiped"] += 1
            m["accepted"] += 1 if c["triage"] != "rejected" else 0
    for r in q("SELECT c.sub_niche, s.views, s.retention_pct FROM social_videos s JOIN clips c ON c.id=s.clip_id "
               "WHERE c.kind='studio'"):
        m = out.setdefault(r["sub_niche"], {"videos": 0, "accepted": 0, "swiped": 0, "views": [], "ret": []})
        m["views"].append(r["views"] or 0)
        if r["retention_pct"] is not None:
            m["ret"].append(float(r["retention_pct"]))
    return out


def rank(active, rules):
    m = metrics()
    min_posts = int(rules.get("studio", {}).get("evolve_min_posts", 3))
    rows = []
    all_lv = [math.log10(v + 1) for d in m.values() for v in d["views"]] or [0.0]
    lo, hi = min(all_lv), max(all_lv)
    for s in active:
        d = m.get(s["id"], {"videos": 0, "accepted": 0, "swiped": 0, "views": [], "ret": []})
        posts = len(d["views"])
        avg_views = sum(d["views"]) / posts if posts else 0.0
        avg_ret = sum(d["ret"]) / len(d["ret"]) if d["ret"] else None
        v_norm = (math.log10(avg_views + 1) - lo) / (hi - lo) if posts and hi > lo else (0.5 if posts else 0.0)
        accept = d["accepted"] / d["swiped"] if d["swiped"] else None
        if posts >= min_posts:
            score = 0.6 * ((avg_ret or 0) / 100.0 if avg_ret is not None else v_norm) + 0.4 * v_norm
            basis = "social"
        elif accept is not None:
            score = 0.25 * accept
            basis = "swipes"
        else:
            score = 0.0
            basis = "no data"
        rows.append({"id": s["id"], "name": s["name"], "posts": posts, "videos": d["videos"],
                     "avg_views": round(avg_views), "avg_retention": round(avg_ret, 1) if avg_ret is not None else None,
                     "accept_rate": round(100 * accept, 1) if accept is not None else None, "score": round(score, 4),
                     "basis": basis})
    rows.sort(key=lambda r: (-r["score"], -r["posts"], r["name"]))
    return rows


def mutate(parent, rng, existing_ids, n_changes=None):
    child = copy.deepcopy(parent)
    keys = [k for k in subniches.VARIABLE_SPACE if k != "archetype"]
    changes = {}
    for k in rng.sample(keys, n_changes or rng.choice([1, 1, 2])):
        options = [v for v in subniches.VARIABLE_SPACE[k] if v != parent["variables"].get(k)]
        if options:
            changes[k] = rng.choice(options)
    child["variables"].update(changes)
    label = " + ".join(NAMES.get(k, {}).get(v, v) for k, v in changes.items())
    base_name = parent["name"].split(" (")[0]
    child["name"] = f"{base_name} ({label})"[:80]
    child["template"] = parent.get("template") or parent["id"]
    child["parent"] = parent["id"]
    child["mutation"] = changes
    stem = (parent.get("template") or parent["id"])[:40]
    cid = f"{stem}-m{rng.randint(100, 999)}"
    while cid in existing_ids:
        cid = f"{stem}-m{rng.randint(100, 999)}"
    child["id"] = cid
    child["created"] = time.time()
    return child


def propose(rng=None):
    rules = load_rules()
    rng = rng or random.Random()
    data = subniches.load()
    active = data["active"]
    ranking = rank(active, rules)
    keep_n = int(rules.get("studio", {}).get("evolve_keep", 3))
    keep = [r["id"] for r in ranking[:keep_n]]
    replace = ranking[keep_n:]
    by_id = {s["id"]: s for s in active}
    existing = {s["id"] for s in active + data.get("archived", [])}
    new = []
    for i, r in enumerate(replace):
        parent = by_id[keep[i % len(keep)]]
        child = mutate(parent, rng, existing)
        existing.add(child["id"])
        new.append({"old_id": r["id"], "old_name": r["name"], "new": child})
    social_based = sum(1 for r in ranking if r["basis"] == "social")
    proposal = {"id": uuid.uuid4().hex[:10], "created": time.time(), "status": "pending", "ranking": ranking,
                "keep": keep, "replace": new,
                "confidence": "ok" if social_based >= len(ranking) // 2 else "low",
                "note": ("Ranked by real retention and views." if social_based >= len(ranking) // 2 else
                         "Not enough posted videos yet for most sub-niches, so this ranking leans on your swipes. "
                         "You can reject it and wait another week.")}
    ev = _read()
    for p in ev["proposals"]:
        if p.get("status") == "pending":
            p["status"] = "superseded"
    ev["proposals"].append(proposal)
    _write(ev)
    log.info("evolution proposal %s: keep %s, replace %d", proposal["id"], keep, len(new))
    return proposal


def decide(proposal_id, decision):
    ev = _read()
    prop = next((p for p in ev["proposals"] if p["id"] == proposal_id), None)
    if not prop:
        return "proposal not found"
    if prop.get("status") != "pending":
        return f"proposal already {prop.get('status')}"
    if decision == "approve":
        data = subniches.load()
        old_ids = {r["old_id"] for r in prop["replace"]}
        archived = [dict(s, archived=time.time()) for s in data["active"] if s["id"] in old_ids]
        data["active"] = [s for s in data["active"] if s["id"] not in old_ids] + [r["new"] for r in prop["replace"]]
        data["archived"] = (data.get("archived", []) + archived)[-60:]
        subniches.save(data)
        prop["status"] = "approved"
    else:
        prop["status"] = "rejected"
    prop["decided"] = time.time()
    _write(ev)
    return prop["status"]
