"""FFmpeg animation of still shots into a fast-paced vertical story video.

Per shot: the image is scaled up and animated with zoompan:
  still   slow push-in              zoom_in  fast punch-in then hold
  shake   camera shake (panic)      bounce   hop up and down
  pan     sideways camera slide
Shots are cut hard (fast pacing), the voice lines are laid on a single track, and word-timed captions are burned in.
The style dict lets re-edits change pacing (gap between lines), motion intensity and captions.
"""
import json
from pathlib import Path

import numpy as np

from common import get_logger, run

log = get_logger("studio.animate")
W, H, FPS = 1080, 1920, 30
DEFAULT_STYLE = {"gap": 0.22, "intensity": 1.0, "captions": True, "first_hold": 0.0}


def _effect(action, k, frames):
    F = max(1, frames)
    cx, cy = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if action == "zoom_in":
        return (f"if(lt(on,8),1+{0.30 * k:.3f}*on/8,{1 + 0.30 * k:.3f}+0.04*(on-8)/{F})", cx, cy)
    if action == "shake":
        return ("1.14", f"{cx}+{22 * k:.1f}*sin(on*2.3)", f"{cy}+{16 * k:.1f}*cos(on*1.9)")
    if action == "bounce":
        return ("1.07", cx, f"{cy}-{38 * k:.1f}*abs(sin(on*0.42))")
    if action == "pan":
        return ("1.2", f"(iw-iw/zoom)*on/{F}", cy)
    return (f"1+{0.07 * k:.3f}*on/{F}", cx, cy)


def render_shot(image, seconds, action, intensity, out_path):
    frames = max(2, int(round(seconds * FPS)))
    z, x, y = _effect(action, intensity, frames)
    vf = (f"scale={int(W * 1.5)}:{int(H * 1.5)}:force_original_aspect_ratio=increase,crop={int(W * 1.5)}:{int(H * 1.5)},"
          f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={W}x{H}:fps={FPS},setsar=1,format=yuv420p")
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-framerate", str(FPS),
         "-i", str(image), "-frames:v", str(frames), "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-r", str(FPS), "-an", str(out_path)], timeout=600)
    return frames / FPS


def _decode(path, sr=44100):
    raw = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", str(sr),
               "-f", "s16le", "-"], timeout=120).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def render(shots, rules, out_path, thumb_path, workdir, style=None):
    """shots: [{"image", "voice", "words", "action", "sfx", "line", "char"}]. Returns (duration, cues, edit_style)."""
    import editor
    import sound_mixer

    st = dict(DEFAULT_STYLE, **(style or {}))
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    sr = 44100
    max_s = float(rules.get("studio", {}).get("max_seconds", 58))
    segs, words, offsets, t = [], [], [], 0.0
    voice_parts = []
    for i, sh in enumerate(shots):
        audio = _decode(sh["voice"], sr)
        vdur = audio.size / sr
        seg = max(0.9, vdur + float(st["gap"]) + (float(st["first_hold"]) if i == 0 else 0.0))
        if t + seg > max_s and i >= 5:
            break
        seg_path = workdir / f"seg{i:02d}.mp4"
        seg = render_shot(sh["image"], seg, sh.get("action", "still"), float(st["intensity"]), seg_path)
        segs.append(seg_path)
        offsets.append(t)
        voice_parts.append((t, audio))
        for w in sh.get("words", []):
            words.append(dict(w, s=round(w["s"] + t, 3), e=round(w["e"] + t, 3)))
        t += seg
    total = t
    track = np.zeros(int(total * sr) + sr // 10, dtype=np.float32)
    for start, audio in voice_parts:
        i = int(start * sr)
        m = min(audio.size, track.size - i)
        track[i:i + m] += audio[:m]
    track = np.clip(track, -1, 1)
    voice_wav = workdir / "voice.wav"
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(sr), "-ac", "1",
         "-i", "-", str(voice_wav)], timeout=120, input_bytes=(track * 32767).astype("<i2").tobytes())
    lst = workdir / "segs.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in segs))
    joined = workdir / "joined.mp4"
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
         "-c", "copy", str(joined)], timeout=600)
    vf = "setsar=1"
    if st.get("captions", True) and words:
        ass = workdir / "captions.ass"
        if editor.write_ass(words, ass, W, H, rules["editor"], 0.0, total):
            vf += f",subtitles=filename='{editor._filter_path(ass)}'"
    vf += ",format=yuv420p"
    af = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" if rules["editor"].get("loudnorm", True) else "aresample=48000"
    out_path = Path(out_path)
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(joined), "-i", str(voice_wav),
         "-vf", vf, "-af", af, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset",
         str(rules["editor"].get("preset", "veryfast")), "-crf", str(rules["editor"].get("crf", 23)), "-c:a", "aac",
         "-b:a", "160k", "-movflags", "+faststart", "-t", f"{total:.3f}", str(out_path)], timeout=1800)
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{min(1.0, total / 3):.2f}", "-i",
         str(out_path), "-frames:v", "1", "-vf", "scale=360:-2", str(thumb_path)], timeout=120)
    peaks, punches, cuts, fails = [], [], [], []
    for i, off in enumerate(offsets):
        sh = shots[i]
        nxt = offsets[i + 1] if i + 1 < len(offsets) else total
        if i:
            cuts.append(off)
        if sh.get("action") == "zoom_in":
            punches.append(off)
        sfx = sh.get("sfx", "none")
        if sfx in ("boom", "gasp"):
            peaks.append((off + 0.1, 9.0 if sfx == "boom" else 7.0))
        elif sfx == "whoosh":
            punches.append(off)
        elif sfx in ("bonk", "oof"):
            fails.append(max(off, nxt - 0.6))
    cues = sound_mixer.build_cues(total, peaks=peaks, punches=punches, cuts=cuts, fails=fails)
    edit_style = {"mode": "studio", "techniques": sorted({sh.get("action", "still") for sh in shots[:len(offsets)]}),
                  "shots": len(offsets), "gap": st["gap"], "intensity": st["intensity"],
                  "captions": bool(st.get("captions", True))}
    for p in segs + [joined, voice_wav]:
        Path(p).unlink(missing_ok=True)
    (workdir / "timeline.json").write_text(json.dumps({"offsets": offsets, "total": total}))
    return total, cues, edit_style
