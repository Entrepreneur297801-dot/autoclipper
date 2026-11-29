"""FFmpeg editor: cuts raw segments from the chunk cache and renders final vertical/horizontal clips
with clean (Halal-filtered) audio, burned-in captions (blocked words masked), optional text overlay,
zoom/crop, speed change and loudness normalisation."""
import json
from pathlib import Path

from common import FONT_FILE, get_logger, run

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
    for i in range(0, len(usable), per_line):
        group = usable[i:i + per_line]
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
