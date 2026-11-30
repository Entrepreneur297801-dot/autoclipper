"""FFmpeg editor: cuts raw segments from the chunk cache and renders final vertical/horizontal clips
with clean (Halal-filtered) audio, burned-in captions (blocked words masked), optional text overlay,
zoom/crop, speed change and loudness normalisation.

Phase 2 anti-dry creative engine (render_creative):
  * 80% of edits use the PROVEN style: the pacing and zoom techniques your taste model (ml_learner) currently
    rates highest.
  * 20% (creative.explore_fraction) are EXPERIMENTS that deliberately try other techniques, so the model keeps
    learning and the channel never goes stale:
      - punch-in zooms onto the streamer's facecam (OpenCV face finder, centre if no face) on loudness spikes
      - comedic freeze-frames (hold + slow push-in) right after the biggest spike
      - fast jump-cuts that remove every quiet, wordless gap
  * Every edit returns SFX cue points for the 5 sound variants (sound_mixer.py).
"""
import json
import random
from pathlib import Path

from common import FONT_FILE, get_logger, run

TECHNIQUES = ("punch_in", "freeze", "jumpcut_fast", "jumpcut_soft")

log = get_logger("editor")

LAYOUTS = ("vertical_blur", "vertical_crop", "horizontal")


def cut_raw(chunks, start_ts, end_ts, out_path):
    """Frame-accurate cut of [start_ts, end_ts] (epoch seconds) spanning one or more chunks."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first = chunks[0]
    start_ts = max(start_ts, first["start_ts"])
    last_end = chunks[-1]["start_ts"] + chunks[-1]["duration"]
    end_ts = min(end_ts, last_end)
    offset = max(0.0, start_ts - first["start_ts"])
    duration = max(1.0, end_ts - start_ts)
    common = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "44100", "-movflags", "+faststart", str(out_path)]
    if len(chunks) == 1:
        cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{offset:.3f}",
               "-i", first["path"], "-t", f"{duration:.3f}"] + common
    else:
        lst = out_path.with_suffix(".concat.txt")
        lst.write_text("".join(f"file '{c['path']}'\n" for c in chunks))
        cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
               "-ss", f"{offset:.3f}", "-i", str(lst), "-t", f"{duration:.3f}"] + common
    run(cmd, timeout=900)
    return start_ts, end_ts


def _ass_time(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _ass_escape(text):
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def write_ass(words, path, width, height, cfg, trim_start, duration):
    per_line = max(1, int(cfg.get("caption_words_per_line", 3)))
    size = int(cfg.get("caption_font_size", 78) * (height / 1920 if height >= width else width / 1920))
    color = cfg.get("caption_color", "&H00FFFFFF")
    hl = cfg.get("caption_highlight_color", "&H0000E5FF")
    margin_v = int(height * (0.26 if height > width else 0.08))
    header = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,DejaVu Sans,{size},{color},{hl},&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
        f"{max(3, size // 14)},2,2,60,60,{margin_v},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    usable = [w for w in words if w["e"] > trim_start and w["s"] < trim_start + duration and w["w"].strip()]
    groups, cur = [], []
    for w in usable:
        if cur and (len(cur) >= per_line or w["s"] - cur[-1]["e"] > 0.5):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    for group in groups:
        start = max(0.0, group[0]["s"] - trim_start)
        end = min(duration, group[-1]["e"] - trim_start + 0.15)
        if end <= start:
            continue
        parts = []
        for w in group:
            k = max(1, int(round((w["e"] - w["s"]) * 100)))
            parts.append(f"{{\\k{k}}}{_ass_escape(w['w'].strip()).upper()}")
        lines.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Cap,,0,0,0,,{' '.join(parts)}")
    Path(path).write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def _filter_path(p):
    return str(p).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def build_spec(rules, overrides=None):
    e = dict(rules["editor"])
    spec = {
        "layout": e.get("layout", "vertical_blur"), "width": int(e.get("width", 1080)),
        "height": int(e.get("height", 1920)), "fps": int(e.get("fps", 30)), "captions": bool(e.get("captions", True)),
        "zoom": float(e.get("zoom", 1.0)), "speed": float(e.get("speed", 1.0)), "crop_x": 0.0, "text_overlay": "",
        "watermark_text": e.get("watermark_text", ""), "trim_start": 0.0, "trim_end": 0.0,
        "max_duration": float(e.get("max_duration_seconds", 60)),
        "punch_windows": [], "punch_zoom": float(rules.get("creative", {}).get("punch_in_zoom", 1.28)),
        "focus": None,
    }
    for k, v in (overrides or {}).items():
        if k in spec and v is not None:
            spec[k] = v
    if spec["layout"] not in LAYOUTS:
        spec["layout"] = "vertical_blur"
    if spec["layout"] == "horizontal" and spec["width"] < spec["height"]:
        spec["width"], spec["height"] = spec["height"], spec["width"]
    if spec["layout"] != "horizontal" and spec["width"] > spec["height"]:
        spec["width"], spec["height"] = spec["height"], spec["width"]
    spec["zoom"] = min(3.0, max(1.0, float(spec["zoom"])))
    spec["speed"] = min(2.0, max(0.5, float(spec["speed"])))
    spec["crop_x"] = min(1.0, max(-1.0, float(spec["crop_x"])))
    return spec


def render(raw_path, audio_path, words, spec, rules, out_path, thumb_path, workdir):
    """Render the final clip. `words` must already be masked. Returns the output duration."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    raw_dur = float(json.loads(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
                                    str(raw_path)], timeout=60).stdout)["format"]["duration"])
    trim_start = max(0.0, float(spec.get("trim_start", 0.0)))
    trim_end = max(0.0, float(spec.get("trim_end", 0.0)))
    duration = max(1.0, raw_dur - trim_start - trim_end)
    duration = min(duration, float(spec.get("max_duration", 60)) * float(spec["speed"]))
    W, H, z, cx = spec["width"], spec["height"], spec["zoom"], spec["crop_x"]

    chain = ["[0:v]setpts=PTS-STARTPTS"]
    punches = [p for p in (spec.get("punch_windows") or []) if float(p[1]) > float(p[0])]
    if punches:
        info = probe_video(raw_path)
        pz = float(spec.get("punch_zoom", 1.28))
        fx, fy = spec.get("focus") or (0.5, 0.45)
        ramp = 0.08
        terms = "+".join(f"clip(min((it-{a:.3f})/{ramp},({b:.3f}-it)/{ramp}),0,1)" for a, b in punches)
        zexpr = f"1+{pz - 1:.3f}*min(1,{terms})"
        chain.append(f"fps={info['fps']},zoompan=z='{zexpr}':x='max(0,min(iw-iw/zoom,{fx:.3f}*iw-iw/zoom/2))':"
                     f"y='max(0,min(ih-ih/zoom,{fy:.3f}*ih-ih/zoom/2))':d=1:s={info['width']}x{info['height']}:"
                     f"fps={info['fps']},setsar=1")
    if z > 1.0:
        chain.append(f"crop=iw/{z}:ih/{z}:(iw-iw/{z})/2*(1+{cx}):(ih-ih/{z})/2")
    vf = ",".join(chain)
    if spec["layout"] == "vertical_blur":
        graph = (f"{vf},split=2[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                 f"gblur=sigma=28,eq=brightness=-0.08[bg];[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
                 f"[bg][fg]overlay=(W-w)/2:(H-h)/2")
    elif spec["layout"] == "vertical_crop":
        graph = f"{vf},scale=-2:{H},crop={W}:{H}:(iw-{W})/2*(1+{cx}):0"
    else:
        graph = f"{vf},scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2"
    graph += f",fps={spec['fps']}"
    if spec.get("captions") and words:
        ass = workdir / "captions.ass"
        if write_ass(words, ass, W, H, rules["editor"], trim_start, duration):
            graph += f",subtitles=filename='{_filter_path(ass)}'"
    for key, ypos in (("text_overlay", "h*0.07"), ("watermark_text", "h-text_h-h*0.03")):
        text = str(spec.get(key) or "").strip()
        if text:
            tf = workdir / f"{key}.txt"
            tf.write_text(text[:120], encoding="utf-8")
            fs = int(H * (0.035 if key == "text_overlay" else 0.022))
            box = ":box=1:boxcolor=black@0.55:boxborderw=18" if key == "text_overlay" else ":alpha=0.7"
            graph += (f",drawtext=fontfile='{_filter_path(FONT_FILE)}':textfile='{_filter_path(tf)}':fontcolor=white:"
                      f"fontsize={fs}:x=(w-text_w)/2:y={ypos}{box}")
    if spec["speed"] != 1.0:
        graph += f",setpts=PTS/{spec['speed']}"
    graph += ",format=yuv420p[vout]"

    if audio_path and Path(audio_path).exists():
        inputs = ["-ss", f"{trim_start:.3f}", "-t", f"{duration:.3f}", "-i", str(raw_path),
                  "-ss", f"{trim_start:.3f}", "-t", f"{duration:.3f}", "-i", str(audio_path)]
        a_in = "[1:a]"
    else:
        inputs = ["-ss", f"{trim_start:.3f}", "-t", f"{duration:.3f}", "-i", str(raw_path)]
        a_in = "[0:a]"
    achain = f"{a_in}asetpts=PTS-STARTPTS"
    if spec["speed"] != 1.0:
        achain += f",atempo={spec['speed']}"
    if rules["editor"].get("loudnorm", True):
        achain += ",loudnorm=I=-14:TP=-1.5:LRA=11"
    achain += ",aresample=48000[aout]"
    fc = graph + ";" + achain
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = (["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error"] + inputs +
           ["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]", "-c:v", "libx264",
            "-preset", str(rules["editor"].get("preset", "veryfast")), "-crf", str(rules["editor"].get("crf", 23)),
            "-profile:v", "high", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-shortest",
            str(out_path)])
    run(cmd, timeout=1800)
    out_dur = duration / spec["speed"]
    try:
        run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{out_dur / 2:.2f}", "-i",
             str(out_path), "-frames:v", "1", "-vf", "scale=360:-2", str(thumb_path)], timeout=120)
    except Exception as exc:
        log.warning("thumbnail failed: %s", exc)
    return out_dur


# ======================================================================== Phase 2 creative engine
def probe_video(path):
    out = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,r_frame_rate:format=duration", "-of", "json", str(path)],
                         timeout=60).stdout)
    st = (out.get("streams") or [{}])[0]
    num, _, den = str(st.get("r_frame_rate", "30/1")).partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    fps = 30 if not 10 <= fps <= 120 else (60 if fps > 45 else 30)
    return {"width": int(st.get("width", 1280)) // 2 * 2, "height": int(st.get("height", 720)) // 2 * 2,
            "fps": fps, "duration": float((out.get("format") or {}).get("duration") or 0)}


def find_face_center(video_path, samples=6):
    """Rough facecam position (fractions of width/height) from a few frames, using OpenCV's bundled Haar
    cascade. Returns None if OpenCV is missing or no face is found (the punch-in then zooms on the centre)."""
    try:
        import cv2
    except ImportError:
        return None
    try:
        cap = cv2.VideoCapture(str(video_path))
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        centres = []
        for k in range(samples):
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(n * (k + 0.5) / samples)))
            ok, frame = cap.read()
            if not ok:
                continue
            h, w = frame.shape[:2]
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = casc.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=6, minSize=(max(24, w // 40),) * 2)
            if len(faces):
                x, y, fw, fh = max(faces, key=lambda f: f[2] * f[3])
                centres.append(((x + fw / 2) / w, (y + fh / 2) / h))
        cap.release()
        if len(centres) < 2:
            return None
        centres.sort()
        cx = centres[len(centres) // 2][0]
        cy = sorted(c[1] for c in centres)[len(centres) // 2]
        return (round(cx, 3), round(cy, 3))
    except Exception as exc:
        log.warning("face finder failed: %s", exc)
        return None


def _rms_db(path, sr=8000, win_s=0.1):
    import numpy as np

    raw = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1", "-ar",
               str(sr), "-f", "s16le", "-"], timeout=300).stdout
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    win = int(sr * win_s)
    n = a.size // win
    if n == 0:
        return np.zeros(0), win_s
    return 20 * np.log10(np.sqrt((a[: n * win].reshape(n, win) ** 2).mean(1)) + 1e-6), win_s


def keep_segments(words, audio_path, duration, min_gap, pad, protect=(), max_removed=0.35):
    """Source ranges to keep for jump-cuts: everything except gaps that are BOTH wordless and quiet (relative to
    the clip's own loudness) for at least `min_gap` seconds. Screams, laughs and game moments without words are
    never cut, the highlight itself (`protect`) is always kept, and at most `max_removed` of the clip is removed
    (the gap threshold grows until that holds)."""
    import numpy as np

    db, win = _rms_db(audio_path) if audio_path and Path(audio_path).exists() else (np.zeros(0), 0.1)
    active = db[db > -70] if len(db) else db
    quiet = min(-38.0, float(np.median(active)) - 12.0) if len(active) else -38.0
    loud = [i * win for i, v in enumerate(db) if v > quiet]
    base = sorted([(max(0.0, w["s"] - pad), min(duration, w["e"] + pad)) for w in words if w.get("e", 0) > w.get("s", 0)]
                  + [(max(0.0, t - pad), min(duration, t + win + pad)) for t in loud]
                  + [(max(0.0, a), min(duration, b)) for a, b in protect])
    if not base:
        return [[0.0, duration]]
    gap = min_gap
    for _ in range(12):
        merged = [list(base[0])]
        for a, b in base[1:]:
            if a - merged[-1][1] < gap:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        if merged[0][0] < gap:
            merged[0][0] = 0.0
        if duration - merged[-1][1] < gap:
            merged[-1][1] = duration
        kept = sum(b - a for a, b in merged)
        if duration <= 0 or 1 - kept / duration <= max_removed:
            return [[round(a, 3), round(b, 3)] for a, b in merged if b - a > 0.2]
        gap *= 1.6
    return [[0.0, duration]]


def choose_style(rules, prefs=None, rng=None, force=None):
    """80/20: proven techniques (positive taste weight) or a random experiment. Returns a style dict."""
    rng = rng or random.Random()
    c = rules.get("creative", {})
    prefs = prefs or {}
    explore = float(c.get("explore_fraction", 0.2))
    mode = force or ("experiment" if rng.random() < explore else "proven")
    if mode == "proven":
        techniques = [t for t in TECHNIQUES if prefs.get(f"tech:{t}", 0.0) > 0.05]
        if "jumpcut_fast" in techniques and "jumpcut_soft" in techniques:
            techniques.remove("jumpcut_soft" if prefs.get("tech:jumpcut_fast", 0) >= prefs.get("tech:jumpcut_soft", 0)
                              else "jumpcut_fast")
        if not techniques:
            techniques = ["jumpcut_soft"]
    else:
        pool = ["punch_in", "freeze", "jumpcut_fast"]
        untested = sorted(pool, key=lambda t: abs(prefs.get(f"tech:{t}", 0.0)))
        k = rng.choice([1, 2, 2, 3])
        techniques = sorted(set(untested[:1] + rng.sample(pool, k)))
    return {"mode": mode, "techniques": techniques}


def plan_edit(raw_path, clean_audio, words, rules, style):
    """Turn a style into concrete edit decisions in SOURCE time."""
    c = rules.get("creative", {})
    info = probe_video(raw_path)
    duration = info["duration"]
    audio = clean_audio if clean_audio and Path(clean_audio).exists() else raw_path
    import sound_mixer

    peaks = sound_mixer.loudness_peaks(audio, float(c.get("spike_db", 6.0)), int(c.get("max_punch_ins", 3)) + 1)
    tech = set(style.get("techniques", []))
    plan = {"style": style, "segments": [[0.0, duration]], "freezes": [], "punches_src": [], "peaks_src": peaks,
            "duration_src": duration, "focus": None}
    if "jumpcut_fast" in tech or "jumpcut_soft" in tech:
        gap = float(c.get("jumpcut_min_gap", 0.45)) if "jumpcut_fast" in tech else float(c.get("proven_jumpcut_gap", 0.9))
        protect = [(t - 2.0, t + 2.5) for t, _s in peaks[:2]]
        plan["segments"] = keep_segments(words, audio, duration, gap, float(c.get("jumpcut_keep_pad", 0.12)), protect,
                                         float(c.get("max_removed_fraction", 0.35)))
    if "punch_in" in tech and peaks:
        plan["focus"] = find_face_center(raw_path)
        dur = float(c.get("punch_in_seconds", 0.9))
        plan["punches_src"] = [[max(0.0, t - 0.15), min(duration, t - 0.15 + dur)]
                               for t, _s in peaks[: int(c.get("max_punch_ins", 3))]]
    if "freeze" in tech and peaks:
        t = peaks[0][0] + 0.45
        if t < duration - 1.0:
            plan["freezes"] = [{"at": round(t, 2), "dur": float(c.get("freeze_seconds", 0.7))}]
    return plan


def _pieces(plan):
    """Ordered output pieces: kept source segments, with freeze holds inserted at their source times."""
    pieces = []
    freezes = sorted(plan["freezes"], key=lambda f: f["at"])
    for a, b in plan["segments"]:
        cur = a
        for f in freezes:
            if a <= f["at"] < b:
                pieces.append({"kind": "seg", "a": cur, "b": f["at"]})
                pieces.append({"kind": "freeze", "at": f["at"], "dur": f["dur"]})
                cur = f["at"]
        pieces.append({"kind": "seg", "a": cur, "b": b})
    pieces = [p for p in pieces if p["kind"] == "freeze" or p["b"] - p["a"] > 0.05]
    t = 0.0
    for p in pieces:
        p["out"] = round(t, 3)
        t += p["dur"] if p["kind"] == "freeze" else (p["b"] - p["a"])
    return pieces, round(t, 3)


def src_to_out(pieces, t):
    for p in pieces:
        if p["kind"] == "seg" and p["a"] <= t < p["b"]:
            return p["out"] + (t - p["a"])
    return None


def remap_words(words, pieces):
    out = []
    for w in words:
        s, e = src_to_out(pieces, w["s"]), src_to_out(pieces, max(w["s"], w["e"] - 0.01))
        if s is None:
            continue
        out.append(dict(w, s=round(s, 3), e=round((e if e is not None else s + 0.2) + 0.01, 3)))
    return out


def build_timeline(raw_path, clean_audio, plan, out_path):
    """Cut/freeze the source into an intermediate timeline video (clean audio already muted/filtered)."""
    pieces, total = _pieces(plan)
    info = probe_video(raw_path)
    fps, W, H = info["fps"], info["width"], info["height"]
    has_clean = bool(clean_audio and Path(clean_audio).exists())
    n = len(pieces)
    fc = [f"[0:v]fps={fps},scale={W}:{H},setsar=1,split={n}" + "".join(f"[vs{i}]" for i in range(n)),
          f"[{1 if has_clean else 0}:a]aresample=44100,aformat=channel_layouts=stereo,asplit={n}" +
          "".join(f"[as{i}]" for i in range(n))]
    for i, p in enumerate(pieces):
        if p["kind"] == "seg":
            fc.append(f"[vs{i}]trim=start={p['a']:.3f}:end={p['b']:.3f},setpts=PTS-STARTPTS[v{i}]")
            fc.append(f"[as{i}]atrim=start={p['a']:.3f}:end={p['b']:.3f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            frames = max(2, int(round(p["dur"] * fps)))
            fc.append(f"[vs{i}]trim=start={p['at']:.3f}:duration={1.5 / fps:.4f},setpts=PTS-STARTPTS,"
                      f"tpad=stop_mode=clone:stop_duration={p['dur'] + 0.2:.3f},trim=end_frame={frames},"
                      f"zoompan=z='min(1+0.18*on/{frames},1.18)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
                      f"s={W}x{H}:fps={fps},eq=saturation=0.55:contrast=1.08,setsar=1,setpts=PTS-STARTPTS[v{i}]")
            fc.append(f"[as{i}]atrim=duration=0.001,asetpts=PTS-STARTPTS,apad=whole_dur={p['dur']:.3f},"
                      f"volume=0[a{i}]")
    fc.append("".join(f"[v{i}][a{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vout][aout]")
    inputs = ["-i", str(raw_path)] + (["-i", str(clean_audio)] if has_clean else [])
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", ";".join(fc),
         "-map", "[vout]", "-map", "[aout]", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt",
         "yuv420p", "-c:a", "pcm_s16le", "-f", "matroska", str(out_path)], timeout=1800)
    return pieces, total


def render_creative(raw_path, clean_audio, words, spec, rules, out_path, thumb_path, workdir, style=None,
                    prefs=None, rng=None):
    """Full Phase 2 render. Returns (duration, edit_style, sfx_cues). `words` must already be masked."""
    import sound_mixer

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if not rules.get("creative", {}).get("enabled", True):
        dur = render(raw_path, clean_audio, words, spec, rules, out_path, thumb_path, workdir)
        peaks = sound_mixer.loudness_peaks(out_path, 6.0, 3)
        return dur, {"mode": "off", "techniques": []}, sound_mixer.build_cues(dur, peaks=peaks)
    if isinstance(style, str):
        style = choose_style(rules, prefs, rng, force=style if style in ("proven", "experiment") else None)
    style = style or choose_style(rules, prefs, rng)
    plan = plan_edit(raw_path, clean_audio, words, rules, style)
    timeline = workdir / "timeline.mkv"
    pieces, total = build_timeline(raw_path, clean_audio, plan, timeline)
    spec = dict(spec)
    spec["trim_start"], spec["trim_end"] = 0.0, 0.0
    punches_out = []
    for a, b in plan["punches_src"]:
        oa, ob = src_to_out(pieces, a), src_to_out(pieces, b - 0.01)
        if oa is not None:
            punches_out.append([round(oa, 3), round(ob if ob is not None and ob > oa else oa + 0.8, 3)])
    spec["punch_windows"] = punches_out
    spec["focus"] = plan["focus"]
    dur = render(timeline, None, remap_words(words, pieces), spec, rules, out_path, thumb_path, workdir)
    speed = float(spec.get("speed", 1.0)) or 1.0
    scale = lambda t: round(t / speed, 3)  # noqa: E731
    freezes_out = [scale(p["out"]) for p in pieces if p["kind"] == "freeze"]
    cuts_out = [scale(p["out"]) for p in pieces[1:] if p["kind"] == "seg"]
    peaks_out = [(scale(o), s) for o, s in ((src_to_out(pieces, t), s) for t, s in plan["peaks_src"]) if o is not None]
    cues = sound_mixer.build_cues(dur, peaks=peaks_out, punches=[scale(a) for a, _b in punches_out],
                                  freezes=freezes_out, cuts=cuts_out)
    edit_style = {"mode": style["mode"], "techniques": style["techniques"], "pieces": len(pieces),
                  "removed_seconds": round(plan["duration_src"] - sum(p["b"] - p["a"] for p in pieces
                                                                   if p["kind"] == "seg"), 2),
                  "punch_ins": len(punches_out), "freezes": len(freezes_out), "focus": plan["focus"]}
    timeline.unlink(missing_ok=True)
    return dur, edit_style, cues
