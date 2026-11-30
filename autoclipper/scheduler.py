"""Smart-timing scheduler: dynamic queue re-ranking + posting at predicted peak engagement windows.

Runs every 30 minutes (scheduler.yml) and right after the dashboard adds a clip to the queue.
  1. Auto-Pilot tops up empty queues (triage.autopilot).
  2. Every queued clip is re-ranked: 60% taste-model score, 25% freshness (stream moments go stale), 15% how that
     streamer / sub-niche has really performed on each platform. Pinned clips (Manual Mode order) stay first.
  3. For each channel and posting platform, the day's best half-hour slots are chosen: an audience curve built from
     UK and US local peak hours (time zones and DST handled by zoneinfo), blended with your own history by platform,
     weekday and hour once you have enough posts. 3-4 posts a day per platform, at least 2.5 hours apart, never over
     the platform's free quota.
  4. If the current slot (or a chosen slot from the last hour that was missed because GitHub started the run late)
     is one of the chosen slots, the top clip is posted (one per platform per run).
"""
import json
import math
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from common import POST_PLATFORMS, ex, get_logger, jdump, jload, load_channels, load_rules, log_event, q, q1

log = get_logger("scheduler")
RETRYABLE = ("pending", "failed", "waiting_keys")


# ---------------------------------------------------------------- engagement model
def audience_value(dt_utc, rules):
    s = rules.get("scheduler", {})
    peaks = set(int(h) for h in s.get("local_peak_hours", [12, 13, 17, 18, 19, 20, 21]))
    total = 0.0
    for tz, w in (s.get("audience_timezones") or {"Europe/London": 1.0}).items():
        try:
            local = dt_utc.astimezone(ZoneInfo(tz))
        except Exception:
            continue
        h = local.hour + local.minute / 60.0
        if int(h) in peaks:
            v = 1.0
        elif any(abs(h - p) <= 1.0 or abs(h - p - 1) <= 1.0 for p in peaks):
            v = 0.6
        elif 9 <= h < 23.5:
            v = 0.35
        else:
            v = 0.05
        if local.weekday() >= 5 and 10 <= h < 23:
            v = min(1.0, v + 0.1)
        total += float(w) * v
    return total


def history_model(platform):
    """Mean normalised performance of your own posts by (weekday, hour) on this platform, shrunk to the mean."""
    rows = q("SELECT views, retention_pct, published_at FROM social_videos WHERE platform=? AND views IS NOT NULL",
             (platform,))
    pts = []
    for r in rows:
        try:
            dt = datetime.fromisoformat(str(r["published_at"]).replace("Z", "+00:00")).astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        perf = math.log10((r["views"] or 0) + 1)
        if r["retention_pct"] is not None:
            perf = 0.6 * perf / 6.0 + 0.4 * float(r["retention_pct"]) / 100.0
        else:
            perf = perf / 6.0
        pts.append((dt.weekday(), dt.hour, perf))
    if not pts:
        return None, 0
    mean = sum(p for _d, _h, p in pts) / len(pts)
    span = (max(p for *_x, p in pts) - min(p for *_x, p in pts)) or 1.0
    cells = {}
    for d, h, p in pts:
        for key in ((d, h), ("*", h)):
            c = cells.setdefault(key, [0.0, 0])
            c[0] += p
            c[1] += 1

    def value(dt):
        k = 3.0
        out = []
        for key in ((dt.weekday(), dt.hour), ("*", dt.hour)):
            s, n = cells.get(key, (0.0, 0))
            out.append((s + k * mean) / (n + k))
        v = 0.5 * out[0] + 0.5 * out[1]
        return max(0.0, min(1.0, 0.5 + (v - mean) / span))

    return value, len(pts)


def slot_values(platform, day_start, rules):
    s = rules.get("scheduler", {})
    step = int(s.get("slot_minutes", 30))
    hist, n = history_model(platform)
    hw = float(s.get("history_weight", 0.6)) * min(1.0, n / 20.0) if hist else 0.0
    out = []
    t = day_start
    while t < day_start + timedelta(days=1):
        v = (1 - hw) * audience_value(t, rules) + (hw * hist(t) if hist else 0.0)
        out.append((t, round(v, 4)))
        t += timedelta(minutes=step)
    return out


def choose_slots(values, count, min_gap_min, taken=()):
    """Greedy: best slots first, keeping min_gap minutes from each other and from posts already made today."""
    chosen = list(taken)
    picks = []
    for t, v in sorted(values, key=lambda tv: -tv[1]):
        if len(picks) >= count:
            break
        if all(abs((t - c).total_seconds()) >= min_gap_min * 60 for c in chosen):
            chosen.append(t)
            picks.append((t, v))
    return sorted(picks)


# ---------------------------------------------------------------- queue
def _queue(c):
    return jload(c.get("queue"), {}) if isinstance(c.get("queue"), str) else (c.get("queue") or {})


def queued_clips(channel=None):
    rows = q("SELECT * FROM clips WHERE status='approved' AND triage IN ('accepted','auto_accepted') AND queue IS NOT NULL")
    out = []
    for c in rows:
        if channel and (c.get("channel") or "main") != channel:
            continue
        if any(t.get("status") in RETRYABLE for t in (_queue(c).get("targets") or {}).values()):
            out.append(c)
    return out


def performance_prior(c, platform):
    """How this streamer (or sub-niche) really performs on this platform, 0..1 (0.5 = unknown)."""
    key, val = ("streamer", c.get("streamer")) if (c.get("kind") or "stream") == "stream" else ("sub_niche",
                                                                                                c.get("sub_niche"))
    if not val:
        return 0.5
    rows = q(f"SELECT s.views FROM social_videos s JOIN clips c ON c.id=s.clip_id WHERE s.platform=? AND c.{key}=?",
             (platform, val))
    allv = q("SELECT views FROM social_videos WHERE platform=?", (platform,))
    if len(rows) < 2 or not allv:
        return 0.5
    mine = sum(math.log10((r["views"] or 0) + 1) for r in rows) / len(rows)
    avg = sum(math.log10((r["views"] or 0) + 1) for r in allv) / len(allv)
    return max(0.0, min(1.0, 0.5 + (mine - avg) / 4.0))


def rerank(now=None):
    """Recompute queue.rank for every queued clip. Returns the ordered clip ids."""
    now = now or time.time()
    scored = []
    for c in queued_clips():
        qd = _queue(c)
        age_days = max(0.0, (now - float(c.get("created") or now)) / 86400.0)
        half_life = 3.0 if (c.get("kind") or "stream") == "stream" else 14.0
        fresh = 0.5 ** (age_days / half_life)
        prior = sum(performance_prior(c, p) for p in POST_PLATFORMS) / len(POST_PLATFORMS)
        value = 0.6 * float(c.get("ml_score") or 0.5) + 0.25 * fresh + 0.15 * prior
        scored.append((qd.get("pin") is None, qd.get("pin") or 0, -value, c["id"], c, qd, value))
    scored.sort(key=lambda t: t[:4])
    order = []
    for rank, (_a, _b, _v, cid, c, qd, value) in enumerate(scored):
        if qd.get("rank") != rank or abs(float(qd.get("value") or 0) - value) >= 0.005:
            qd["rank"], qd["value"] = rank, round(value, 4)
            ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump(qd), cid))
        order.append(cid)
    return order


def posts_today(channel, platform, day_start):
    out = []
    for c in q("SELECT queue, channel FROM clips WHERE queue IS NOT NULL"):
        if (c.get("channel") or "main") != channel:
            continue
        t = (_queue(c).get("targets") or {}).get(platform) or {}
        if t.get("status") == "posted" and t.get("at") and t["at"] >= day_start.timestamp():
            out.append(datetime.fromtimestamp(t["at"], timezone.utc))
    return sorted(out)


def plan(now_dt, rules):
    """Which (channel, platform) pairs should post in the current slot, and the next planned slot of each."""
    p = rules.get("poster", {})
    step = int(rules.get("scheduler", {}).get("slot_minutes", 30))
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    slot = now_dt.replace(minute=(now_dt.minute // step) * step, second=0, microsecond=0)
    # GitHub may start scheduled runs late (or, on private repos, only hourly): a chosen slot that started up to
    # catchup_minutes ago and has not been used yet still counts as due now.
    catch = timedelta(minutes=int(rules.get("scheduler", {}).get("catchup_minutes", 60)))
    import poster

    decisions = []
    for ch in load_channels():
        if not ch.get("enabled", True):
            continue
        for platform in POST_PLATFORMS:
            if not p.get("platforms", {}).get(platform, True) or not (ch.get("platforms") or {}).get(platform, True):
                continue
            done = posts_today(ch["id"], platform, day_start)
            cap = min(int(p.get("max_posts_per_day", 4)), len(done) + poster.estimate_quota_left(platform, len(done)))
            remaining = max(0, cap - len(done))
            future = [(t, v) for t, v in slot_values(platform, day_start, rules) if t >= slot - catch]
            picks = choose_slots(future, remaining, int(p.get("min_gap_minutes", 150)), taken=done)
            due = any(slot - catch <= t <= slot for t, _v in picks)
            nxt = next((t for t, _v in picks if t > slot), None)
            if nxt is None:
                tomorrow = [(t, v) for t, v in slot_values(platform, day_start + timedelta(days=1), rules)]
                first = choose_slots(tomorrow, int(p.get("max_posts_per_day", 4)), int(p.get("min_gap_minutes", 150)))
                nxt = first[0][0] if first else None
            decisions.append({"channel": ch["id"], "platform": platform, "due": due, "posted_today": len(done),
                              "remaining_today": remaining, "next_slot": nxt.timestamp() if nxt else None,
                              "slots": [t.strftime("%H:%M") for t, _v in picks]})
    return decisions


def _set_target(cid, platform, **fields):
    c = q1("SELECT queue FROM clips WHERE id=?", (cid,))
    qd = _queue(c or {})
    t = qd.setdefault("targets", {}).setdefault(platform, {"status": "pending", "tries": 0})
    t.update(fields)
    ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump(qd), cid))


def run(dry_run=False, force=None):
    """One scheduler tick. `force`=(clip_id, platform) posts that clip now (dashboard 'Post now')."""
    import jsonstore
    import ml_learner
    import poster
    import triage

    jsonstore.load()
    rules = load_rules()
    state = ml_learner.load_state()
    queued_auto = triage.autopilot(rules, state)
    triage.rescore(state)
    order = rerank()
    now_dt = datetime.now(timezone.utc)
    decisions = plan(now_dt, rules)
    for d in decisions:
        for cid in order:
            c = q1("SELECT * FROM clips WHERE id=?", (cid,))
            if (c.get("channel") or "main") != d["channel"]:
                continue
            qd = _queue(c)
            t = (qd.get("targets") or {}).get(d["platform"])
            if t and t.get("status") in RETRYABLE:
                qd["next"] = dict(qd.get("next") or {}, **{d["platform"]: d["next_slot"]})
                ex("UPDATE clips SET queue=?, dirty=1 WHERE id=?", (jdump(qd), cid))
                break
    posted, errors = [], []
    enabled = rules.get("poster", {}).get("enabled", False)
    todo = []
    if force:
        todo.append((int(force[0]), force[1]))
    elif enabled and not dry_run:
        for d in decisions:
            for cid in order:
                c = q1("SELECT * FROM clips WHERE id=?", (cid,))
                if (c.get("channel") or "main") != d["channel"]:
                    continue
                t = (_queue(c).get("targets") or {}).get(d["platform"])
                if not t or t.get("status") not in RETRYABLE or float(t.get("retry_after") or 0) > time.time():
                    continue
                if d["due"] or (t.get("force") and d["remaining_today"] > 0):
                    todo.append((cid, d["platform"]))
                    break
    videos = {}
    for cid, platform in todo:
        c = q1("SELECT * FROM clips WHERE id=?", (cid,))
        if not c:
            continue
        try:
            if cid not in videos:
                videos[cid] = poster.prepare_video(c, rules)
            res = poster.post_clip(c, platform, rules, videos[cid][0])
            _set_target(cid, platform, status="posted", at=time.time(), id=res.get("id"), url=res.get("url"),
                        privacy=res.get("privacy"), note=res.get("note"), error=None, force=False)
            ex("UPDATE clips SET posted=1, dirty=1 WHERE id=?", (cid,))
            if res.get("id") and res.get("privacy") != "inbox_draft":
                ex("INSERT OR IGNORE INTO social_videos (platform, video_id, clip_id, title, url, views, likes, comments,"
                   " shares, published_at, updated, manual_link) VALUES (?,?,?,?,?,0,0,0,0,?,?,1)",
                   (platform, str(res["id"]), cid, res.get("title"), res.get("url"),
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), time.time()))
            posted.append({"clip_id": cid, "platform": platform, **{k: res.get(k) for k in ("url", "privacy", "note")}})
        except poster.NotConfigured as exc:
            _set_target(cid, platform, status="waiting_keys", retry_after=time.time() + 12 * 3600, error=str(exc)[:300])
            errors.append({"clip_id": cid, "platform": platform, "error": str(exc)[:300]})
        except poster.QuotaError as exc:
            _set_target(cid, platform, status="pending", retry_after=time.time() + 6 * 3600, error=str(exc)[:300])
            errors.append({"clip_id": cid, "platform": platform, "error": str(exc)[:300]})
        except Exception as exc:
            log.exception("posting #%s to %s failed", cid, platform)
            t = (_queue(c).get("targets") or {}).get(platform) or {}
            tries = int(t.get("tries") or 0) + 1
            _set_target(cid, platform, status="failed" if tries < 3 else "skipped", tries=tries,
                        retry_after=time.time() + 3600 * tries, error=str(exc)[:300])
            errors.append({"clip_id": cid, "platform": platform, "error": str(exc)[:300]})
    for _cid, (_video, work) in videos.items():
        poster.cleanup(work)
    if posted:
        jsonstore.export_social()
    jsonstore.export_dirty_clips()
    summary = {"ts": time.time(), "poster_enabled": enabled, "autopilot_queued": queued_auto, "queue": order[:50],
               "decisions": decisions, "posted": posted, "errors": errors}
    jsonstore.record_file("schedule.json", summary)
    if posted or errors:
        jsonstore.record_append("post_log.json", [{"ts": time.time(), "posted": posted, "errors": errors}], keep=200)
        log_event("scheduler", json.dumps({"posted": posted, "errors": errors})[:1500])
    return summary
