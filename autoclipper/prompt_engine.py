"""Prompt interpreter: turns a dashboard prompt into validated rules.json changes and clip re-cuts.

Order of engines (rules.prompt.provider = auto | groq | gemini | rules):
  1. Groq free tier      (secret GROQ_API_KEY, no credit card)    OpenAI-compatible JSON mode
  2. Google AI Studio    (secret GEMINI_API_KEY, no credit card)  JSON response mode
  3. Built-in rule parser (always available, deterministic, no network)
If an LLM call fails, the rule parser is used automatically. A prompt that is itself a JSON object is executed
directly. Output (never applied without validation):
  {"message": str, "rules_patch": {...}, "rerender": [{"clip_id": int, "start_offset": s, "end_offset": s,
   "layout": ..., "captions": bool, "speed": x, "zoom": x, "crop_x": x, "text_overlay": str, "mute_ranges": [[a,b]]}]}
"""
import json
import re

import requests

from common import get_logger, get_setting, load_rules, load_streamers, q, q1, validate_patch

log = get_logger("prompt")

SYSTEM_PROMPT = """You are the control engine of Auto-Clipper, a live-stream clipping system with a strict Islamic/Halal filter.
Convert the user's request into ONE JSON object with exactly these keys:
- "message": one short sentence explaining what you changed.
- "rules_patch": a PARTIAL object with ONLY the keys to change, using exactly the key names in CURRENT RULES
  (empty object if no global change).
- "rerender": a list (possibly empty) of clip re-edits: {"clip_id": int, "start_offset": seconds (negative = start
  earlier), "end_offset": seconds (positive = end later), "layout": "vertical_blur"|"vertical_crop"|"horizontal",
  "captions": bool, "speed": 0.5-2.0, "zoom": 1.0-3.0, "crop_x": -1.0..1.0, "text_overlay": short text,
  "mute_ranges": [[start,end],...] seconds within the clip, "techniques": any of ["punch_in", "freeze",
  "jumpcut_fast", "jumpcut_soft"] (punch_in = zoom onto the facecam on loud moments, freeze = comedic freeze-frame,
  jumpcut_fast = remove every pause, jumpcut_soft = remove only long pauses), "style": "proven"|"experiment"}.
  Include only fields that change.
Rules of thumb: clip length = detector.clip_pre_seconds + detector.clip_post_seconds. "more clips" lowers
detector.min_score, "fewer/better clips" raises it (range 1.5-6). Streamer priority = streamer_weights {"Name": w}
(1 normal, 2 double, 0 ignore). Never weaken the Halal filter unless explicitly asked. To mute extra words set
halal.blocklist_extra to the FULL list (existing + new). Output JSON only."""

LAYOUT_WORDS = {"vertical_blur": ["blur", "blurred", "vertical", "portrait", "9:16", "shorts", "tiktok", "reels"],
                "vertical_crop": ["crop", "cropped", "fill", "full screen", "fullscreen"],
                "horizontal": ["horizontal", "landscape", "16:9", "widescreen"]}


# ---------------------------------------------------------------- context
def build_context(rules):
    clips = q("SELECT id, streamer, status, reject_reason, start_ts, end_ts, score FROM clips WHERE status != 'seed' "
              "ORDER BY created DESC LIMIT 15")
    lines = [f"#{c['id']} {c['streamer']} {c['status']} {round((c['end_ts'] or 0) - (c['start_ts'] or 0))}s "
             f"score={round(c['score'] or 0, 2)} {c['reject_reason'] or ''}".strip() for c in clips]
    slim = json.loads(json.dumps(rules))
    slim["halal"]["categories"] = {k: "(definition)" for k in rules["halal"].get("categories", {})}
    slim["detector"]["hype_keywords"] = f"[{len(rules['detector'].get('hype_keywords', []))} keywords]"
    names = [s["name"] for s in load_streamers()]
    return ("CURRENT RULES:\n" + json.dumps(slim, ensure_ascii=False) + "\nSTREAMERS: " + ", ".join(names) +
            "\nRECENT CLIPS:\n" + "\n".join(lines or ["(none yet)"]))


def _extract_json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    return json.loads(m.group(0) if m else text)


# ---------------------------------------------------------------- LLM engines (free tiers)
def ask_groq(prompt, rules):
    key = get_setting("groq_api_key")
    if not key:
        raise RuntimeError("no GROQ_API_KEY")
    r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=90,
                      headers={"Authorization": f"Bearer {key}"},
                      json={"model": rules["prompt"].get("groq_model", "llama-3.3-70b-versatile"), "temperature": 0.1,
                            "response_format": {"type": "json_object"},
                            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                                         {"role": "user", "content": build_context(rules) + "\n\nREQUEST: " + prompt}]})
    r.raise_for_status()
    return _extract_json(r.json()["choices"][0]["message"]["content"])


def ask_gemini(prompt, rules):
    key = get_setting("gemini_api_key")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    model = rules["prompt"].get("gemini_model", "gemini-2.5-flash")
    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", timeout=90,
                      headers={"x-goog-api-key": key},
                      json={"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                            "contents": [{"role": "user", "parts": [{"text": build_context(rules) + "\n\nREQUEST: " +
                                                                     prompt}]}],
                            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}})
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return _extract_json("".join(p.get("text", "") for p in parts))


# ---------------------------------------------------------------- deterministic rule parser
def _num(pattern, text, cast=float):
    m = re.search(pattern, text)
    return cast(m.group(1)) if m else None


def _streamer_in(text):
    found = []
    for s in load_streamers():
        if re.search(rf"\b{re.escape(s['name'].lower())}\b", text):
            found.append(s["name"])
    return found


def parse_rules(prompt, rules):
    t = " " + prompt.lower().strip() + " "
    patch, rerender, notes = {}, [], []

    def setp(path, value):
        d = patch
        for k in path[:-1]:
            d = d.setdefault(k, {})
        d[path[-1]] = value

    clip_id = _num(r"\b(?:clip|#ac|#|id)\s*#?\s*(\d{3,12})\b", t, int)
    if clip_id and re.search(r"re-?render|re-?cut|re-?edit|redo|fix|change|make clip|retry|again|improve", t):
        rr = {"clip_id": clip_id}
        v = _num(r"start\s+(?:it\s+)?(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?\s+earlier", t)
        if v is not None:
            rr["start_offset"] = -v
        v = _num(r"start\s+(?:it\s+)?(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?\s+later", t)
        if v is not None:
            rr["start_offset"] = v
        v = _num(r"end\s+(?:it\s+)?(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?\s+later", t)
        if v is not None:
            rr["end_offset"] = v
        v = _num(r"end\s+(?:it\s+)?(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?\s+earlier", t)
        if v is not None:
            rr["end_offset"] = -v
        v = _num(r"(?:cut|trim)\s+(?:the\s+)?(?:first|start)\s+(\d+(?:\.\d+)?)", t)
        if v is not None:
            rr["start_offset"] = v
        v = _num(r"(?:cut|trim)\s+(?:the\s+)?(?:last|end)\s+(\d+(?:\.\d+)?)", t)
        if v is not None:
            rr["end_offset"] = -v
        if re.search(r"captions?\s+off|no captions|without captions|remove captions", t):
            rr["captions"] = False
        elif re.search(r"captions?\s+on|with captions|add captions", t):
            rr["captions"] = True
        for layout, words in LAYOUT_WORDS.items():
            if any(w in t for w in words):
                rr["layout"] = layout
        v = _num(r"speed\s*(?:to|x|=)?\s*(\d+(?:\.\d+)?)", t)
        if v is not None:
            rr["speed"] = v
        v = _num(r"zoom\s*(?:in)?\s*(?:to|x|=)?\s*(\d+(?:\.\d+)?)", t)
        if v is not None:
            rr["zoom"] = v
        elif "zoom in" in t:
            rr["zoom"] = 1.3
        if "left" in t and "crop" in t:
            rr["crop_x"] = -0.6
        if "right" in t and "crop" in t:
            rr["crop_x"] = 0.6
        m = re.search(r"(?:title|text|overlay|caption it)\s*[:=]?\s*[\"“']([^\"”']{1,80})[\"”']", prompt, re.I)
        if m:
            rr["text_overlay"] = m.group(1).strip()
        techs = []
        if re.search(r"punch[- ]?in|zoom (?:on|into) (?:the )?(?:face|facecam|cam)", t):
            techs.append("punch_in")
        if re.search(r"freeze", t):
            techs.append("freeze")
        if re.search(r"jump[- ]?cuts?|faster cuts|remove (?:the )?pauses|cut (?:the )?silence|snappier|faster pac", t):
            techs.append("jumpcut_fast")
        if techs:
            rr["techniques"] = techs
        for a, b in re.findall(r"mute\s+(?:from\s+)?(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)", t):
            rr.setdefault("mute_ranges", []).append([float(a), float(b)])
        rerender.append(rr)
        notes.append(f"re-cut clip #{clip_id}")
        return {"message": "; ".join(notes), "rules_patch": patch, "rerender": rerender}

    v = _num(r"clips?\s+(?:to\s+be\s+|of\s+|around\s+|about\s+)?(\d{1,3})\s*(?:s|sec|secs|seconds)\b", t, int) or \
        _num(r"(\d{1,3})\s*(?:s|sec|second)[- ]?(?:long\s+)?clips?", t, int)
    if v:
        v = max(10, min(120, v))
        pre = round(v * 0.55)
        setp(["detector", "clip_pre_seconds"], pre)
        setp(["detector", "clip_post_seconds"], v - pre)
        setp(["editor", "max_duration_seconds"], max(v, rules["editor"].get("max_duration_seconds", 60)))
        notes.append(f"clip length {v}s")
    cur = float(rules["detector"]["min_score"])
    v = _num(r"(?:min(?:imum)?\s*score|threshold)\s*(?:to|=|of)?\s*(\d+(?:\.\d+)?)", t)
    if v is not None:
        setp(["detector", "min_score"], v)
        notes.append(f"min score {v}")
    elif re.search(r"\bmore clips\b|lower (?:the )?threshold|less strict detection", t):
        setp(["detector", "min_score"], round(max(1.5, cur - 0.4), 2))
        notes.append("more clips")
    elif re.search(r"\bfewer clips\b|less clips|only the best|better clips|raise (?:the )?threshold", t):
        setp(["detector", "min_score"], round(min(6.0, cur + 0.4), 2))
        notes.append("fewer, stronger clips")
    v = _num(r"(\d+)\s*clips?\s+per\s+chunk", t, int)
    if v:
        setp(["detector", "max_clips_per_chunk"], max(1, min(5, v)))
    v = _num(r"(\d+)\s*clips?\s+per\s+(?:session|run)", t, int)
    if v:
        setp(["session", "max_clips_per_session"], max(1, min(30, v)))
    v = _num(r"(?:record|session|sessions?)\s+(?:for\s+)?(\d{1,3})\s*min", t, int)
    if v:
        setp(["session", "minutes"], max(5, min(300, v)))
    v = _num(r"(\d{1,2})\s+(?:streamers?|streams?|recordings?)\s+at\s+(?:once|a time)", t, int)
    if v:
        setp(["watcher", "max_concurrent_recordings"], max(1, min(18, v)))

    names = _streamer_in(t)
    if names:
        weights = {}
        if re.search(r"ignore|disable|stop (?:watching|recording)|skip|remove", t):
            weights = {n: 0 for n in names}
            notes.append("ignore " + ", ".join(names))
        elif re.search(r"priorit|focus|more of|boost|favou?r", t):
            w = _num(r"(?:weight|x)\s*(\d+(?:\.\d+)?)", t) or 2.0
            weights = {n: w for n in names}
            notes.append("prioritise " + ", ".join(names))
        elif re.search(r"less of|deprioriti|lower priority", t):
            weights = {n: 0.5 for n in names}
            notes.append("lower priority " + ", ".join(names))
        elif re.search(r"enable|resume|watch again|normal priority", t):
            weights = {n: 1.0 for n in names}
            notes.append("normal priority " + ", ".join(names))
        if weights:
            setp(["streamer_weights"], weights)

    if re.search(r"captions?\s+off|no captions|disable captions|without captions", t):
        setp(["editor", "captions"], False)
        notes.append("captions off")
    elif re.search(r"captions?\s+on|enable captions|add captions|with captions", t):
        setp(["editor", "captions"], True)
        notes.append("captions on")
    for layout, words in LAYOUT_WORDS.items():
        if re.search(r"\b(layout|format|make (?:them|clips|all))\b", t) and any(w in t for w in words):
            setp(["editor", "layout"], layout)
            notes.append(f"layout {layout}")
            break
    if re.search(r"(?:allow|enable|keep)\s+(?:vocal\s+)?nasheeds?", t):
        setp(["halal", "allow_nasheeds"], True)
        notes.append("vocal nasheeds allowed")
    elif re.search(r"(?:no|disallow|disable|block)\s+nasheeds?", t):
        setp(["halal", "allow_nasheeds"], False)
        notes.append("nasheeds blocked")
    if re.search(r"keep (?:game )?(?:sfx|sound effects)|voice plus sfx", t):
        setp(["halal", "audio_mode"], "voice_plus_sfx")
        notes.append("voice + game SFX")
    elif re.search(r"voice only|only voice|remove (?:all )?(?:sfx|sound effects)", t):
        setp(["halal", "audio_mode"], "voice_only")
        notes.append("voice only")
    m = re.search(r"(?:also\s+)?mute\s+(?:the\s+)?words?\s*[:=]?\s*(.+?)(?:$|\.\s)", prompt.strip(), re.I)
    if m:
        words = [w.strip(" \"'“”") for w in re.split(r",|\band\b", m.group(1)) if w.strip(" \"'“”")]
        if words:
            setp(["halal", "blocklist_extra"], sorted(set(rules["halal"].get("blocklist_extra", []) + words)))
            notes.append("mute " + ", ".join(words))
    m = re.search(r"(?:allow|don'?t mute|stop muting)\s+(?:the\s+)?words?\s*[:=]?\s*(.+?)(?:$|\.\s)", prompt.strip(), re.I)
    if m:
        words = [w.strip(" \"'“”") for w in re.split(r",|\band\b", m.group(1)) if w.strip(" \"'“”")]
        setp(["halal", "blocklist_allow"], sorted(set(rules["halal"].get("blocklist_allow", []) + words)))
        notes.append("allow " + ", ".join(words))
    v = _num(r"zoom\s*(?:to|x|=)?\s*(\d+(?:\.\d+)?)", t)
    if v is not None and not clip_id:
        setp(["editor", "zoom"], max(1.0, min(3.0, v)))
    m = re.search(r"watermark\s*[:=]?\s*[\"“']([^\"”']{1,40})[\"”']", prompt, re.I)
    if m:
        setp(["editor", "watermark_text"], m.group(1))
        notes.append("watermark set")
    if not notes:
        return {"message": "I could not map that request to a setting. Try e.g. 'make clips 30 seconds', 'more clips', "
                           "'prioritise CaseOh', 're-cut clip 123 start 5s earlier', or add a free Groq/Gemini key in "
                           "Settings for free-form prompts.", "rules_patch": {}, "rerender": []}
    return {"message": "Updated: " + "; ".join(notes), "rules_patch": patch, "rerender": rerender}


# ---------------------------------------------------------------- validation & entry point
def clean_patch(rules, patch):
    problems = validate_patch(rules, patch)
    if not problems:
        return patch, []
    clean = {}
    for k, v in patch.items():
        if not validate_patch(rules, {k: v}):
            clean[k] = v
        elif isinstance(v, dict) and isinstance(rules.get(k), dict):
            sub = {sk: sv for sk, sv in v.items() if not validate_patch(rules, {k: {sk: sv}})}
            if sub:
                clean[k] = sub
    return clean, problems


def clean_rerender(items):
    out, problems = [], []
    if isinstance(items, dict):
        items = [items]
    for rr in items or []:
        if not isinstance(rr, dict):
            continue
        try:
            cid = int(rr.get("clip_id"))
        except (TypeError, ValueError):
            problems.append("re-render without a valid clip_id")
            continue
        if not q1("SELECT id FROM clips WHERE id=?", (cid,)):
            problems.append(f"clip #{cid} not found")
            continue
        keep = {"clip_id": cid}
        for k in ("start_offset", "end_offset", "speed", "zoom", "crop_x"):
            if isinstance(rr.get(k), (int, float)) and not isinstance(rr.get(k), bool):
                keep[k] = float(rr[k])
        if isinstance(rr.get("captions"), bool):
            keep["captions"] = rr["captions"]
        if rr.get("layout") in LAYOUT_WORDS:
            keep["layout"] = rr["layout"]
        if isinstance(rr.get("text_overlay"), str):
            keep["text_overlay"] = rr["text_overlay"][:80]
        techs = [t for t in (rr.get("techniques") or []) if t in ("punch_in", "freeze", "jumpcut_fast", "jumpcut_soft")]
        if techs:
            keep["style"] = {"mode": "experiment", "techniques": sorted(set(techs))}
        elif rr.get("style") in ("proven", "experiment"):
            keep["style"] = rr["style"]
        if isinstance(rr.get("mute_ranges"), list):
            keep["mute_ranges"] = [[float(a), float(b)] for a, b in
                                   (x for x in rr["mute_ranges"] if isinstance(x, list) and len(x) == 2)]
        out.append(keep)
    return out, problems


def handle_prompt(prompt):
    prompt = (prompt or "").strip()
    if not prompt:
        return {"error": "empty prompt"}
    rules = load_rules()
    provider = rules.get("prompt", {}).get("provider", "auto")
    action, used, errors = None, None, []
    if prompt.startswith("{"):
        try:
            action, used = json.loads(prompt), "json"
        except Exception as exc:
            return {"error": f"invalid JSON action: {exc}"}
    else:
        engines = []
        if provider in ("auto", "groq") and get_setting("groq_api_key"):
            engines.append(("groq", ask_groq))
        if provider in ("auto", "gemini") and get_setting("gemini_api_key"):
            engines.append(("gemini", ask_gemini))
        for name, fn in engines:
            try:
                action, used = fn(prompt, rules), name
                break
            except Exception as exc:
                errors.append(f"{name}: {str(exc)[:200]}")
                log.warning("%s failed: %s", name, exc)
        if action is None:
            action, used = parse_rules(prompt, rules), "rule-parser"
    patch, problems = clean_patch(rules, action.get("rules_patch") or {})
    rerender, rr_problems = clean_rerender(action.get("rerender"))
    return {"message": action.get("message", ""), "engine": used, "rules_patch": patch, "rerender": rerender,
            "ignored": problems + rr_problems, "engine_errors": errors}
