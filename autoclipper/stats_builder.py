"""Builds the dashboard's data files from the per-clip JSON, run summaries and social stats.

stats.json keeps the Phase 1 keys (so an older dashboard still works) and adds two clearly separated blocks:
  internal : pipeline metrics (what the system captured, approved, rejected and why, and what you swiped)
  live     : real social metrics of posted videos (views, likes, average retention)
Both are broken down by streamer, source platform (Twitch/Kick/YouTube), posting platform (YT Shorts/TikTok/
IG Reels), sub-niche, hour of day (UTC) and rejection reason.
"""
import time
from datetime import datetime, timezone

from common import POST_PLATFORM_LABELS, platform_label

GATE_REJECT = "rejected"
QUEUED = ("accepted", "auto_accepted")


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def _hour(ts):
    try:
        return time.gmtime(float(ts)).tm_hour
    except (TypeError, ValueError):
        return None


def _iso_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _label(c):
    if (c.get("kind") or "stream") != "stream":
        return "AI Studio"
    return c.get("platform_label") or platform_label(c.get("platform")) or "Unknown"


def _reason(c):
    if c.get("status") == GATE_REJECT:
        return c.get("reject_reason") or "unknown", "gate"
    if c.get("triage") == "rejected":
        return c.get("triage_reason") or "swipe_left", "you"
    return None, None


class _Agg:
    def __init__(self, key_name):
        self.key_name = key_name
        self.rows = {}

    def add(self, key, **inc):
        if key is None or key == "":
            return
        r = self.rows.setdefault(key, {self.key_name: key})
        for k, v in inc.items():
            if isinstance(v, list):
                r.setdefault(k, []).extend(v)
            else:
                r[k] = r.get(k, 0) + v

    def out(self, sort_key=None, finalize=None):
        rows = list(self.rows.values())
        for r in rows:
            for k in [k for k, v in r.items() if isinstance(v, list)]:
                r[k[:-5]] = _mean(r.pop(k))
            if finalize:
                finalize(r)
        return sorted(rows, key=sort_key or (lambda r: str(r[self.key_name]).lower()))


def build(clips, runs, social, streamers, rules):
    originals = [c for c in clips if not c.get("parent_id")]
    counts, reasons = {}, {}
    for c in clips:
        counts[c.get("status")] = counts.get(c.get("status"), 0) + 1
        if c.get("status") == GATE_REJECT:
            r = c.get("reject_reason") or "unknown"
            reasons[r] = reasons.get(r, 0) + 1
    # ---- Phase 1 compatible per-streamer block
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
    for c in originals:
        d = per.get(c.get("streamer"))
        if d and c.get("status") in ("approved", "rejected") and (c.get("kind") or "stream") == "stream":
            d[c["status"]] += 1
    for d in per.values():
        d["hit_rate"] = round(100.0 * d["approved"] / d["chunks"], 1) if d["chunks"] else 0.0
    daily = {}
    for c in clips:
        day = time.strftime("%Y-%m-%d", time.gmtime(c.get("created") or 0))
        e = daily.setdefault(day, {"day": day, "approved": 0, "rejected": 0})
        if c.get("status") in ("approved", "rejected"):
            e[c["status"]] += 1

    # ---- internal pipeline metrics
    i_streamer, i_src, i_niche, i_hour = _Agg("streamer"), _Agg("source_platform"), _Agg("sub_niche"), _Agg("hour")
    i_reason, i_kind = _Agg("reason"), _Agg("kind")
    triage = {}
    for c in originals:
        st = c.get("status")
        tri = c.get("triage") or "pending"
        kind = c.get("kind") or "stream"
        inc = {"clips": 1, "approved": int(st == "approved"), "rejected": int(st == GATE_REJECT),
               "quarantined": int(st == "quarantined"), "accepted": int(tri in QUEUED),
               "swiped_left": int(tri == "rejected"), "posted": int(bool(c.get("posted"))), "score_list": [c.get("ml_score")]}
        if kind == "stream":
            i_streamer.add(c.get("streamer"), **inc)
        i_src.add(_label(c), **inc)
        i_niche.add(c.get("sub_niche") or ("stream_clips" if kind == "stream" else None), **inc)
        i_hour.add(_hour(c.get("peak_ts") or c.get("created")), **inc)
        i_kind.add(kind, **inc)
        reason, source = _reason(c)
        if reason:
            i_reason.add(reason, n=1, **{f"by_{source}": 1})
        if st == "approved" or tri != "pending":
            triage[tri] = triage.get(tri, 0) + 1

    def acc_rate(r):
        r["accept_rate"] = round(100.0 * r.get("accepted", 0) / r["approved"], 1) if r.get("approved") else None
        r["approve_rate"] = round(100.0 * r.get("approved", 0) / r["clips"], 1) if r.get("clips") else None

    # ---- live social metrics
    by_id = {c.get("id"): c for c in clips}
    l_post, l_streamer, l_src, l_niche, l_hour, l_day = (_Agg("posting_platform"), _Agg("streamer"),
                                                         _Agg("source_platform"), _Agg("sub_niche"), _Agg("hour"),
                                                         _Agg("weekday"))
    totals = {"videos": 0, "views": 0, "likes": 0, "comments": 0, "shares": 0, "ret": []}
    top = []
    for v in social:
        c = by_id.get(v.get("clip_id")) or {}
        inc = {"videos": 1, "views": int(v.get("views") or 0), "likes": int(v.get("likes") or 0),
               "comments": int(v.get("comments") or 0), "shares": int(v.get("shares") or 0),
               "retention_list": [v.get("retention_pct")]}
        totals["videos"] += 1
        for k in ("views", "likes", "comments", "shares"):
            totals[k] += inc[k]
        if v.get("retention_pct") is not None:
            totals["ret"].append(v["retention_pct"])
        l_post.add(POST_PLATFORM_LABELS.get(v.get("platform"), v.get("platform")), **inc)
        if c:
            if (c.get("kind") or "stream") == "stream":
                l_streamer.add(c.get("streamer"), **inc)
            l_src.add(_label(c), **inc)
            l_niche.add(c.get("sub_niche") or ("stream_clips" if (c.get("kind") or "stream") == "stream" else None),
                        **inc)
        dt = _iso_dt(v.get("published_at"))
        if dt:
            l_hour.add(dt.hour, **inc)
            l_day.add(dt.strftime("%a"), **inc)
        top.append({"platform": POST_PLATFORM_LABELS.get(v.get("platform"), v.get("platform")),
                    "title": v.get("title"), "url": v.get("url"), "views": inc["views"],
                    "retention": v.get("retention_pct"), "clip_id": v.get("clip_id"),
                    "streamer": c.get("streamer") if c else None, "sub_niche": c.get("sub_niche") if c else None})

    def avg_views(r):
        r["avg_views"] = round(r["views"] / r["videos"]) if r.get("videos") else 0

    soc_old = [{"platform": r["posting_platform"], "videos": r["videos"], "views": r["views"], "likes": r["likes"],
                "retention": r.get("retention")} for r in l_post.out(finalize=avg_views)]
    last = runs[-1] if runs else {}
    weekday_order = {d: i for i, d in enumerate(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])}
    return {
        "generated": time.time(), "counts": counts,
        "rejections": sorted([{"reason": k, "n": v} for k, v in reasons.items()], key=lambda x: -x["n"]),
        "streamers": sorted(per.values(), key=lambda d: d["name"].lower()),
        "daily": sorted(daily.values(), key=lambda d: d["day"])[-14:], "social": soc_old,
        "last_run": {k: last.get(k) for k in ("run_id", "started", "ended", "live", "recorded", "clips", "errors",
                                               "tool_versions", "kind")},
        "runs": [{k: r.get(k) for k in ("run_id", "started", "ended", "kind", "live", "recorded", "clips")}
                 for r in runs[-30:]],
        "internal": {
            "triage": triage,
            "by_streamer": i_streamer.out(finalize=acc_rate),
            "by_source_platform": i_src.out(finalize=acc_rate),
            "by_sub_niche": i_niche.out(finalize=acc_rate),
            "by_hour_utc": i_hour.out(sort_key=lambda r: r["hour"], finalize=acc_rate),
            "by_kind": i_kind.out(finalize=acc_rate),
            "by_rejection_reason": i_reason.out(sort_key=lambda r: -r["n"]),
        },
        "live": {
            "totals": {"videos": totals["videos"], "views": totals["views"], "likes": totals["likes"],
                       "comments": totals["comments"], "shares": totals["shares"],
                       "avg_retention": _mean(totals["ret"])},
            "by_posting_platform": l_post.out(finalize=avg_views),
            "by_streamer": l_streamer.out(sort_key=lambda r: -r["views"], finalize=avg_views),
            "by_source_platform": l_src.out(finalize=avg_views),
            "by_sub_niche": l_niche.out(sort_key=lambda r: -r["views"], finalize=avg_views),
            "by_hour_utc": l_hour.out(sort_key=lambda r: r["hour"], finalize=avg_views),
            "by_weekday": l_day.out(sort_key=lambda r: weekday_order.get(r["weekday"], 9), finalize=avg_views),
            "top_videos": sorted(top, key=lambda r: -r["views"])[:15],
        },
    }


def index_entry(c):
    traits = c.get("traits") or {}
    style = c.get("edit_style") or {}
    studio = c.get("studio") or {}
    queue = c.get("queue") or {}
    details = c.get("reject_details") or {}
    return {
        "id": c.get("id"), "parent_id": c.get("parent_id"), "kind": c.get("kind") or "stream",
        "channel": c.get("channel") or "main", "streamer": c.get("streamer"), "platform": c.get("platform"),
        "platform_label": _label(c), "source_channel": c.get("source_channel"), "sub_niche": c.get("sub_niche"),
        "status": c.get("status"), "reject_reason": c.get("reject_reason"), "triage": c.get("triage") or "pending",
        "triage_reason": c.get("triage_reason"), "triage_ts": c.get("triage_ts"), "tags": c.get("tags") or [],
        "score": c.get("score"), "ml_score": c.get("ml_score"), "peak_type": c.get("peak_type"),
        "created": c.get("created"), "language": c.get("language"), "final_url": c.get("final_url"),
        "thumb_url": c.get("thumb_url"), "source_url": c.get("source_url"), "posted": c.get("posted"),
        "duration": traits.get("final_duration"), "transcript": (c.get("transcript") or "")[:300],
        "sfx_variants": [{"n": v.get("n"), "name": v.get("name"), "url": v.get("url")}
                         for v in (c.get("sfx_variants") or []) if v.get("url")],
        "sound_variant": c.get("sound_variant"),
        "edit_style": {"mode": style.get("mode"), "techniques": style.get("techniques", [])},
        "mute_terms": sorted({m.get("term") for m in (c.get("mute_terms") or []) if m.get("term")}),
        "low_confidence": len(details.get("low_confidence") or []) if isinstance(details, dict) else 0,
        "title": studio.get("title") or None,
        "queue": {"targets": {p: t.get("status") for p, t in (queue.get("targets") or {}).items()},
                  "next": queue.get("next")} if queue else None,
    }


def queue_view(clips, rules):
    items = []
    for c in clips:
        q = c.get("queue") or {}
        if c.get("status") != "approved" or (c.get("triage") not in QUEUED) or not q:
            continue
        targets = q.get("targets") or {}
        if targets and all(t.get("status") in ("posted", "skipped") for t in targets.values()):
            continue
        items.append({"clip_id": c["id"], "kind": c.get("kind") or "stream", "channel": c.get("channel") or "main",
                      "streamer": c.get("streamer"), "platform_label": _label(c), "sub_niche": c.get("sub_niche"),
                      "title": (c.get("studio") or {}).get("title"), "thumb_url": c.get("thumb_url"),
                      "final_url": c.get("final_url"), "ml_score": c.get("ml_score"), "rank": q.get("rank"),
                      "pin": q.get("pin"), "auto": bool(q.get("auto")), "queued_at": q.get("queued_at"),
                      "sound_variant": c.get("sound_variant"), "next": q.get("next"),
                      "targets": {p: {k: t.get(k) for k in ("status", "at", "url", "error", "privacy")}
                                  for p, t in targets.items()}})
    items.sort(key=lambda i: (i["pin"] is None, i["pin"] if i["pin"] is not None else 0,
                              i["rank"] if i["rank"] is not None else 1e9, -(i["ml_score"] or 0)))
    posted = []
    for c in clips:
        for p, t in ((c.get("queue") or {}).get("targets") or {}).items():
            if t.get("status") == "posted":
                posted.append({"clip_id": c["id"], "platform": p, "at": t.get("at"), "url": t.get("url"),
                               "streamer": c.get("streamer"), "sub_niche": c.get("sub_niche")})
    ap = rules.get("autopilot", {})
    return {"generated": time.time(), "mode": "autopilot" if ap.get("enabled") else "manual",
            "poster_enabled": bool(rules.get("poster", {}).get("enabled")), "items": items,
            "posted_recent": sorted(posted, key=lambda r: -(r["at"] or 0))[:40]}


def vault_view(clips):
    out = []
    for c in clips:
        reason, source = _reason(c)
        if not reason:
            continue
        details = c.get("reject_details") or {}
        out.append({"clip_id": c["id"], "kind": c.get("kind") or "stream", "streamer": c.get("streamer"),
                    "platform_label": _label(c), "sub_niche": c.get("sub_niche"), "reason": reason, "source": source,
                    "ts": c.get("triage_ts") if source == "you" else (c.get("updated") or c.get("created")),
                    "tags": c.get("tags") or [], "thumb_url": c.get("thumb_url"), "final_url": c.get("final_url"),
                    "flagged_at": details.get("flagged_at_seconds") if isinstance(details, dict) else None,
                    "kept": bool((c.get("halal_review") or {}).get("kept")),
                    "revocable": bool(c.get("final_url") or c.get("source_url") or
                                      (c.get("studio") or {}).get("assets_url"))})
    return sorted(out, key=lambda r: -(r["ts"] or 0))[:500]
