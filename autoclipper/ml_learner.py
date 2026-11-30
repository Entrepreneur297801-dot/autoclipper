"""Ongoing preference-cloning model ("taste clone").

An online logistic-regression model with named, human-readable features, trained one event at a time by
stochastic gradient descent (no GPU, no training jobs, a few KB of JSON). The weights live in
state/ml_weights.json in your private Hugging Face dataset (mirrored to data/ml_weights.json), so learning
never resets.

What it learns from (label y, sample weight w):
  swipe right (accept) ............ y=1    w=1
  swipe left (reject) ............. y=0    w=1
  swipe up (send to re-edit) ...... y=0.35 w=0.5
  #Banger ......................... y=1    w=2
  #Haram .......................... y=0    w=3    (and the clip goes to the Rejected Vault)
  #DryEdit ........................ y=0    w=1.5  only on editing-style features (pacing, zooms, freezes)
  #TooShort / #TooLong ............ moves the preferred duration for that kind of video, y=0 on the length bucket
  revoke a rejection .............. y=1    w=2
  keep rejected ................... y=0    w=0.5
  sound variant 1-5 chosen ........ separate per-context sound preference (decayed counts)
  real social retention / views ... y = performance (0..1), w = 0.5..3 by view count, once per post per day

Features: streamer, source platform (Twitch/Kick/YouTube), kind (stream/studio), channel, sub-niche, peak type,
hour-of-day bucket, length bucket, layout, captions, editing mode and techniques, language, detector score,
muted words, and for studio videos the micro-variables (hook style, archetype, escalation, twist timing,
voice energy).
"""
import copy
import json
import math
import time

from common import get_logger, jload, load_rules

log = get_logger("ml")
STATE_NAME = "ml_weights.json"
STYLE_PREFIXES = ("tech:", "style:", "layout:", "captions:", "pace:")


def default_state():
    return {"version": 2, "created": time.time(), "updated": 0.0, "n_updates": 0, "bias": 0.0, "weights": {},
            "counts": {}, "sound": {}, "duration": {"stream": {"target": 38.0, "n": 0},
                                                    "studio": {"target": 42.0, "n": 0}},
            "halal_feedback": {"user_haram": 0, "gate_overrides": {}, "bad_censor": 0, "wrong_streamer": 0},
            "social_seen": {}, "history": []}


def load_state():
    import hf_state

    st = hf_state.get_json(STATE_NAME, default_state())
    base = default_state()
    for k, v in base.items():
        st.setdefault(k, copy.deepcopy(v))
    return st


def save_state(state, message="update taste model"):
    import hf_state
    import jsonstore

    state["updated"] = time.time()
    keep = int(load_rules().get("ml", {}).get("history_keep", 300))
    state["history"] = state.get("history", [])[-keep:]
    hf_state.put_json(STATE_NAME, state, message)
    jsonstore.record_file("ml_summary.json", summary(state))


# ---------------------------------------------------------------- features
def _bucket(v, edges, labels):
    for e, lab in zip(edges, labels):
        if v <= e:
            return lab
    return labels[-1]


def features(clip):
    """Named binary/real features of a clip (dict). Works on DB rows and on clip JSON."""
    t = clip.get("traits")
    t = jload(t, {}) if isinstance(t, str) else (t or {})
    spec = clip.get("render_spec")
    spec = jload(spec, {}) if isinstance(spec, str) else (spec or {})
    style = clip.get("edit_style")
    style = jload(style, {}) if isinstance(style, str) else (style or {})
    studio = clip.get("studio")
    studio = jload(studio, {}) if isinstance(studio, str) else (studio or {})
    kind = clip.get("kind") or "stream"
    f = {f"kind:{kind}": 1.0}
    if clip.get("channel"):
        f[f"channel:{clip['channel']}"] = 1.0
    if kind == "stream":
        if clip.get("streamer"):
            f[f"streamer:{clip['streamer']}"] = 1.0
        label = clip.get("platform_label") or t.get("platform_label") or clip.get("platform")
        if label:
            f[f"src:{label}"] = 1.0
        if clip.get("peak_type"):
            f[f"peak:{clip['peak_type']}"] = 1.0
        score = float(clip.get("score") or 0)
        f["score:" + _bucket(score, (3, 4.5, 6), ("low", "mid", "high", "very_high"))] = 1.0
        hour = t.get("hour_utc")
        if hour is not None:
            f["hour:" + _bucket(int(hour), (3, 7, 11, 15, 19, 23), ("00-03", "04-07", "08-11", "12-15", "16-19",
                                                                   "20-23", "20-23"))] = 1.0
        muted = int(t.get("muted_words") or 0)
        f["muted:" + ("none" if muted == 0 else "few" if muted <= 3 else "many")] = 1.0
    if clip.get("sub_niche"):
        f[f"niche:{clip['sub_niche']}"] = 1.0
    for k, v in (studio.get("variables") or {}).items():
        f[f"var:{k}={v}"] = 1.0
    dur = float(t.get("final_duration") or t.get("duration") or 0)
    if dur:
        f["len:" + _bucket(dur, (20, 30, 40, 50), ("<=20s", "21-30s", "31-40s", "41-50s", ">50s"))] = 1.0
    if spec.get("layout"):
        f[f"layout:{spec['layout']}"] = 1.0
    if "captions" in spec:
        f[f"captions:{'on' if spec['captions'] else 'off'}"] = 1.0
    if style.get("mode"):
        f[f"style:{style['mode']}"] = 1.0
        for tech in style.get("techniques", []):
            f[f"tech:{tech}"] = 1.0
        if not style.get("techniques"):
            f["tech:none"] = 1.0
    lang = clip.get("language") or t.get("language")
    if lang:
        f[f"lang:{lang}"] = 1.0
    return f


# ---------------------------------------------------------------- model
def _sigmoid(x):
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


def predict(state, feats):
    w = state.get("weights", {})
    return _sigmoid(state.get("bias", 0.0) + sum(w.get(k, 0.0) * v for k, v in feats.items()))


def update(state, feats, y, weight=1.0, only_prefixes=None, note=""):
    """One SGD step of logistic regression with L2 shrinkage on the touched weights."""
    cfg = load_rules().get("ml", {})
    lr = float(cfg.get("learning_rate", 0.08))
    l2 = float(cfg.get("l2", 0.0005))
    if only_prefixes:
        feats = {k: v for k, v in feats.items() if k.startswith(tuple(only_prefixes))}
        if not feats:
            return None
    p = predict(state, feats)
    g = (float(y) - p) * float(weight)
    w = state.setdefault("weights", {})
    counts = state.setdefault("counts", {})
    for k, v in feats.items():
        n = counts.get(k, 0) + 1
        counts[k] = n
        step = lr / math.sqrt(1.0 + n / 20.0)
        w[k] = round(w.get(k, 0.0) * (1 - l2) + step * g * v, 6)
    if not only_prefixes:
        state["bias"] = round(state.get("bias", 0.0) + lr * 0.25 * g, 6)
    state["n_updates"] = state.get("n_updates", 0) + 1
    state.setdefault("history", []).append({"ts": round(time.time()), "y": round(float(y), 3),
                                            "w": round(float(weight), 2), "p": round(p, 3), "note": note[:60]})
    return p


def score(state, clip):
    return round(predict(state, features(clip)), 4)


def style_preferences(state):
    """Weights of editing techniques, used by the 80/20 creative engine (proven = positive weights)."""
    w = state.get("weights", {})
    return {k: v for k, v in w.items() if k.startswith(("tech:", "style:"))}


# ---------------------------------------------------------------- sound variants
def _sound_contexts(clip):
    ctx = [f"kind:{clip.get('kind') or 'stream'}"]
    if clip.get("streamer") and (clip.get("kind") or "stream") == "stream":
        ctx.append(f"streamer:{clip['streamer']}")
    if clip.get("sub_niche"):
        ctx.append(f"niche:{clip['sub_niche']}")
    return ctx


def record_sound(state, clip, k, strength=1.0):
    k = str(int(k))
    snd = state.setdefault("sound", {})
    for ctx in _sound_contexts(clip):
        d = snd.setdefault(ctx, {})
        for key in list(d):
            d[key] = round(d[key] * 0.97, 4)
        d[k] = round(d.get(k, 0.0) + strength, 4)


def best_sound(state, clip, default=1):
    """Most preferred sound variant for this clip's context (most specific context first)."""
    snd = state.get("sound", {})
    total = {}
    for i, ctx in enumerate(reversed(_sound_contexts(clip))):
        for k, v in snd.get(ctx, {}).items():
            total[k] = total.get(k, 0.0) + v * (2.0 if i == 0 else 1.0)
    if not total:
        return int(default)
    return int(max(total.items(), key=lambda kv: kv[1])[0])


# ---------------------------------------------------------------- duration preference
def nudge_duration(state, kind, direction, current):
    d = state.setdefault("duration", {}).setdefault(kind or "stream", {"target": 38.0, "n": 0})
    step = 4.0 / math.sqrt(1 + d.get("n", 0) / 5.0)
    base = float(current or d["target"])
    d["target"] = round(min(90.0, max(12.0, (d["target"] + base) / 2 + direction * step)), 1)
    d["n"] = d.get("n", 0) + 1
    return d["target"]


# ---------------------------------------------------------------- events
def learn_event(state, clip, event):
    """Apply one dashboard event to the model. Returns a short description."""
    action = event.get("action")
    f = features(clip)
    cid = clip.get("id")
    if action == "accept":
        update(state, f, 1.0, 1.0, note=f"accept #{cid}")
    elif action == "reject":
        update(state, f, 0.0, 1.0, note=f"reject #{cid}")
    elif action == "reedit":
        update(state, f, 0.35, 0.5, note=f"re-edit #{cid}")
    elif action == "revoke":
        update(state, f, 1.0, 2.0, note=f"revoke #{cid}")
        reason = str(clip.get("reject_reason") or "")
        if reason.startswith("visual:"):
            go = state.setdefault("halal_feedback", {}).setdefault("gate_overrides", {})
            go[reason[7:]] = go.get(reason[7:], 0) + 1
    elif action == "keep_rejected":
        update(state, f, 0.0, 0.5, note=f"keep rejected #{cid}")
    elif action == "sound":
        record_sound(state, clip, int(event.get("variant", 1)))
    for tag in event.get("tags", []) or []:
        tag = tag if tag.startswith("#") else "#" + tag
        if tag == "#Banger":
            update(state, f, 1.0, 2.0, note=f"#Banger #{cid}")
        elif tag == "#Haram":
            update(state, f, 0.0, 3.0, note=f"#Haram #{cid}")
            hf = state.setdefault("halal_feedback", {})
            hf["user_haram"] = hf.get("user_haram", 0) + 1
        elif tag == "#DryEdit":
            update(state, f, 0.0, 1.5, only_prefixes=STYLE_PREFIXES, note=f"#DryEdit #{cid}")
        elif tag in ("#TooShort", "#TooLong"):
            t = clip.get("traits")
            t = jload(t, {}) if isinstance(t, str) else (t or {})
            cur = t.get("final_duration") or t.get("duration")
            nudge_duration(state, clip.get("kind"), 1 if tag == "#TooShort" else -1, cur)
            update(state, f, 0.0, 1.0, only_prefixes=("len:",), note=f"{tag} #{cid}")
        elif tag == "#BadCensor":
            hf = state.setdefault("halal_feedback", {})
            hf["bad_censor"] = hf.get("bad_censor", 0) + 1
        elif tag == "#WrongStreamer":
            hf = state.setdefault("halal_feedback", {})
            hf["wrong_streamer"] = hf.get("wrong_streamer", 0) + 1
        else:
            # Your own tags (+ Add Tag in the dashboard): learned as a like, a dislike, or only counted.
            from common import custom_tags

            ct = next((c for c in custom_tags() if c["tag"].lower() == tag.lower()), None)
            if ct is None:
                continue
            counts = state.setdefault("custom_tags", {})
            counts[ct["tag"]] = counts.get(ct["tag"], 0) + 1
            if ct["polarity"] > 0:
                update(state, f, 1.0, 1.0, note=f"{ct['tag']} #{cid}")
            elif ct["polarity"] < 0:
                update(state, f, 0.0, 1.0, note=f"{ct['tag']} #{cid}")
    return action


def learn_from_social(state, clips_by_id, social_rows):
    """Real-world signal: each posted video's retention and views, applied at most once per video per day."""
    if not social_rows:
        return 0
    views = [math.log10((r.get("views") or 0) + 1) for r in social_rows]
    lo, hi = min(views), max(views)
    seen = state.setdefault("social_seen", {})
    day = time.strftime("%Y-%m-%d", time.gmtime())
    n = 0
    for r, lv in zip(social_rows, views):
        clip = clips_by_id.get(r.get("clip_id"))
        if not clip:
            continue
        key = f"{r['platform']}:{r['video_id']}"
        if seen.get(key) == day:
            continue
        v_norm = (lv - lo) / (hi - lo) if hi > lo else 0.5
        ret = r.get("retention_pct")
        perf = 0.6 * (float(ret) / 100.0) + 0.4 * v_norm if ret is not None else v_norm
        w = min(3.0, max(0.5, lv / 2.0))
        update(state, features(clip), max(0.0, min(1.0, perf)), w, note=f"social {key}")
        seen[key] = day
        n += 1
    if len(seen) > 5000:
        for k in sorted(seen, key=lambda k: seen[k])[: len(seen) - 5000]:
            seen.pop(k, None)
    return n


# ---------------------------------------------------------------- dashboard summary
def summary(state, top=12):
    w = state.get("weights", {})
    counts = state.get("counts", {})
    ranked = sorted(((k, v) for k, v in w.items() if counts.get(k, 0) >= 1), key=lambda kv: kv[1])
    return {"updated": state.get("updated"), "n_updates": state.get("n_updates", 0), "bias": state.get("bias", 0.0),
            "likes": [{"feature": k, "weight": round(v, 3), "n": counts.get(k, 0)} for k, v in ranked[::-1][:top]
                      if v > 0],
            "dislikes": [{"feature": k, "weight": round(v, 3), "n": counts.get(k, 0)} for k, v in ranked[:top]
                         if v < 0],
            "sound": state.get("sound", {}), "duration": state.get("duration", {}),
            "halal_feedback": state.get("halal_feedback", {}), "custom_tags": state.get("custom_tags", {}),
            "recent": state.get("history", [])[-25:]}


if __name__ == "__main__":
    print(json.dumps(summary(load_state()), indent=1))
