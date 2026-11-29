"""Weekly self-analysis: correlates clip traits with real social performance and tunes rules.json.

Performance score per posted clip = 0.6 * normalised retention + 0.4 * normalised log(views)
(retention falls back to like-rate when a platform does not report retention).
Bounded, explainable adjustments (each run is stored in analyzer_runs and rules.json is backed up):
  * streamer_weights     : streamers whose clips outperform get more priority (max +/-25% per run)
  * clip length          : clip_pre/post seconds move toward the best performing duration bucket
  * detector.min_score   : raised if low-score clips clearly underperform, lowered if they do as well
  * editor.captions      : switched if one variant clearly wins with enough samples
Run:  python analyzer.py [--dry-run]
"""
import json
import math
import statistics
import sys
import time

from common import deep_merge, ex, get_logger, init_db, load_rules, log_event, q, save_rules

log = get_logger("analyzer")


def load_samples():
    rows = q("SELECT c.id, c.streamer, c.score, c.peak_type, c.traits, c.render_spec, s.platform, s.views, s.likes, "
             "s.retention_pct FROM social_videos s JOIN clips c ON c.id = s.clip_id WHERE s.views > 0")
    by_clip = {}
    for r in rows:
        d = by_clip.setdefault(r["id"], {"id": r["id"], "streamer": r["streamer"], "score": r["score"] or 0,
                                         "peak_type": r["peak_type"], "traits": json.loads(r["traits"] or "{}"),
                                         "spec": json.loads(r["render_spec"] or "{}"), "views": 0, "likes": 0,
                                         "ret": []})
        d["views"] += r["views"] or 0
        d["likes"] += r["likes"] or 0
        if r["retention_pct"] is not None:
            d["ret"].append(float(r["retention_pct"]))
    samples = list(by_clip.values())
    if not samples:
        return []
    lv = [math.log10(s["views"] + 1) for s in samples]
    lo, hi = min(lv), max(lv)
    rets = [statistics.mean(s["ret"]) for s in samples if s["ret"]]
    like_rates = [s["likes"] / max(1, s["views"]) for s in samples]
    lr_hi = max(like_rates) or 1.0
    for s, l, lr in zip(samples, lv, like_rates):
        v_norm = (l - lo) / (hi - lo) if hi > lo else 0.5
        if s["ret"]:
            r_norm = statistics.mean(s["ret"]) / 100.0
        elif rets:
            r_norm = statistics.mean(rets) / 100.0 * (0.5 + lr / lr_hi / 2)
        else:
            r_norm = lr / lr_hi
        s["perf"] = 0.6 * r_norm + 0.4 * v_norm
        s["duration"] = float(s["traits"].get("final_duration") or s["traits"].get("duration") or 0)
        s["captions"] = bool(s["spec"].get("captions", True))
    return samples


def bucket_duration(d):
    if d <= 25:
        return "<=25s"
    if d <= 35:
        return "26-35s"
    if d <= 45:
        return "36-45s"
    if d <= 60:
        return "46-60s"
    return ">60s"


BUCKET_TARGET = {"<=25s": 22, "26-35s": 30, "36-45s": 40, "46-60s": 52, ">60s": 60}


def group_mean(samples, key):
    groups = {}
    for s in samples:
        groups.setdefault(key(s), []).append(s["perf"])
    return {k: {"n": len(v), "perf": round(statistics.mean(v), 4)} for k, v in groups.items()}


def analyze(dry_run=False):
    init_db()
    rules = load_rules()
    cfg = rules.get("analyzer", {})
    samples = load_samples()
    report = {"ts": time.time(), "samples": len(samples), "changes": {}, "insights": {}}
    min_n = int(cfg.get("min_samples", 10))
    if len(samples) < min_n:
        report["note"] = f"need at least {min_n} posted clips with stats (have {len(samples)}); no changes made"
        ex("INSERT INTO analyzer_runs (ts, applied, report) VALUES (?,?,?)", (time.time(), 0, json.dumps(report)))
        return report
    overall = statistics.mean(s["perf"] for s in samples)
    report["insights"]["overall_perf"] = round(overall, 4)
    patch = {}
    max_change = float(cfg.get("max_weight_change", 0.25))

    by_streamer = group_mean(samples, lambda s: s["streamer"])
    report["insights"]["streamers"] = by_streamer
    weights = dict(rules.get("streamer_weights", {}))
    new_weights = {}
    for name, g in by_streamer.items():
        if g["n"] < 3:
            continue
        cur = float(weights.get(name, 1.0))
        ratio = g["perf"] / overall if overall > 0 else 1.0
        factor = max(1 - max_change, min(1 + max_change, ratio))
        new = round(max(0.2, min(3.0, cur * factor)), 3)
        if abs(new - cur) >= 0.02:
            new_weights[name] = new
    if new_weights:
        patch["streamer_weights"] = new_weights

    by_dur = group_mean(samples, lambda s: bucket_duration(s["duration"]))
    report["insights"]["duration_buckets"] = by_dur
    eligible = {k: v for k, v in by_dur.items() if v["n"] >= 4}
    if len(eligible) >= 2:
        best = max(eligible.items(), key=lambda kv: kv[1]["perf"])[0]
        target = BUCKET_TARGET[best]
        d = rules["detector"]
        cur_total = d["clip_pre_seconds"] + d["clip_post_seconds"]
        if abs(target - cur_total) >= 3:
            new_total = cur_total + max(-8, min(8, target - cur_total))
            pre_share = d["clip_pre_seconds"] / cur_total if cur_total else 0.55
            patch.setdefault("detector", {})["clip_pre_seconds"] = round(new_total * pre_share)
            patch["detector"]["clip_post_seconds"] = round(new_total * (1 - pre_share))

    scores = sorted(s["score"] for s in samples)
    q1_cut = scores[len(scores) // 4]
    low = [s["perf"] for s in samples if s["score"] <= q1_cut]
    high = [s["perf"] for s in samples if s["score"] > q1_cut]
    if len(low) >= 3 and len(high) >= 3:
        lm, hm = statistics.mean(low), statistics.mean(high)
        report["insights"]["score_quartile"] = {"cut": round(q1_cut, 3), "low_perf": round(lm, 4),
                                                "high_perf": round(hm, 4)}
        cur = float(rules["detector"]["min_score"])
        if lm < hm * 0.85:
            patch.setdefault("detector", {})["min_score"] = round(min(6.0, cur + 0.25), 2)
        elif lm >= hm * 0.98:
            patch.setdefault("detector", {})["min_score"] = round(max(1.8, cur - 0.15), 2)

    by_cap = group_mean(samples, lambda s: "on" if s["captions"] else "off")
    report["insights"]["captions"] = by_cap
    if all(by_cap.get(k, {}).get("n", 0) >= 5 for k in ("on", "off")):
        better = by_cap["on"]["perf"] >= by_cap["off"]["perf"]
        if better != bool(rules["editor"].get("captions", True)):
            patch.setdefault("editor", {})["captions"] = better

    report["insights"]["peak_types"] = group_mean(samples, lambda s: s["peak_type"] or "unknown")
    report["changes"] = patch
    applied = 0
    if patch and not dry_run and cfg.get("auto_apply", True):
        save_rules(deep_merge(rules, patch), note="analyzer")
        applied = 1
        log_event("analyzer", "applied weekly optimisation: " + json.dumps(patch))
    ex("INSERT INTO analyzer_runs (ts, applied, report) VALUES (?,?,?)", (time.time(), applied, json.dumps(report)))
    log.info("analyzer done: %s", json.dumps(report)[:1000])
    return report


if __name__ == "__main__":
    print(json.dumps(analyze(dry_run="--dry-run" in sys.argv), indent=2))
