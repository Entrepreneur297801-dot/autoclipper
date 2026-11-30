"""Expressive multi-character voices with Edge-TTS (free Microsoft Edge read-aloud voices, no key, no card).

Each character type maps to a different neural voice with its own pitch and speed; the sub-niche's voice_energy
variable and the shot's emotion push rate, pitch and volume further. Word timings come from Edge-TTS word
boundaries (used for the dynamic captions). If Edge-TTS is unreachable, espeak-ng (installed by the studio workflow)
is used with evenly spread word timings.
"""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

from common import get_logger, run

log = get_logger("studio.voice")

VOICES = {
    "kid": ("en-US-ChristopherNeural", 12, 38),
    "teen": ("en-US-EricNeural", 8, 12),
    "deep": ("en-GB-RyanNeural", 0, -8),
    "sly": ("en-US-SteffanNeural", 6, 0),
    "calm": ("en-US-AndrewNeural", -6, 0),
    "narrator": ("en-US-GuyNeural", 0, 0),
}
FALLBACK_VOICE = "en-US-GuyNeural"
ESPEAK = {"kid": ("en-us+m3", 80), "teen": ("en-us+m2", 60), "deep": ("en-gb+m1", 30), "sly": ("en-us+m4", 50),
          "calm": ("en-us+m5", 40), "narrator": ("en-us+m1", 45)}
ENERGY = {"calm": (-6, -2, 0), "normal": (0, 0, 0), "hyper": (10, 6, 5), "chaotic": (18, 10, 10)}
EMOTION_BOOST = {"panicked": (12, 10), "chaotic": (14, 8), "shocked": (6, 14), "angry": (6, -4), "excited": (10, 8),
                 "happy": (4, 6), "calm": (-4, 0), "smug": (-2, -4), "sneaky": (-4, -6), "dramatic": (-8, -6),
                 "begging": (8, 12), "tired": (-10, -6)}


def _fmt(n, unit):
    return f"{'+' if n >= 0 else ''}{int(n)}{unit}"


def voice_params(voice_key, energy, emotion):
    name, rate, pitch = VOICES.get(voice_key, VOICES["narrator"])
    er, ep, ev = ENERGY.get(energy or "normal", (0, 0, 0))
    br, bp = EMOTION_BOOST.get((emotion or "").lower(), (0, 0))
    return name, _fmt(max(-40, min(60, rate + er + br)), "%"), _fmt(max(-40, min(60, pitch + ep + bp)), "Hz"), \
        _fmt(ev, "%")


async def _edge(text, voice, rate, pitch, volume, out_path):
    import edge_tts

    try:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume, boundary="WordBoundary")
    except TypeError:
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume)
    words = []
    with open(out_path, "wb") as fh:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                fh.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 1e7
                words.append({"w": chunk["text"], "s": round(s, 3), "e": round(s + chunk["duration"] / 1e7, 3),
                              "p": 1.0})
    return words


def _espeak(text, voice_key, energy, out_path):
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        raise RuntimeError("no TTS available: Edge-TTS failed and espeak-ng is not installed")
    v, pitch = ESPEAK.get(voice_key, ESPEAK["narrator"])
    speed = {"calm": 150, "normal": 170, "hyper": 190, "chaotic": 205}.get(energy or "normal", 170)
    wav = Path(out_path).with_suffix(".wav")
    subprocess.run([exe, "-v", v, "-s", str(speed), "-p", str(pitch), "-w", str(wav), text], check=True,
                   capture_output=True, timeout=60)
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav), "-c:a", "libmp3lame",
         "-b:a", "96k", str(out_path)], timeout=60)
    wav.unlink(missing_ok=True)
    dur = duration(out_path)
    toks = text.split()
    step = dur / max(1, len(toks))
    return [{"w": t, "s": round(i * step, 3), "e": round((i + 0.9) * step, 3), "p": 1.0} for i, t in enumerate(toks)]


# After 3 Edge-TTS failures in one run (service down or blocked), the rest of the lines use espeak-ng at once
# instead of waiting for more timeouts.
_EDGE_STATE = {"failures": 0}


def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)], timeout=30)
    return float(json.loads(out.stdout)["format"]["duration"])


def speak(text, voice_key, energy, emotion, out_path):
    """Synthesise one line. Returns (path, words, engine)."""
    text = re.sub(r"\s+", " ", text).strip()
    voice, rate, pitch, volume = voice_params(voice_key, energy, emotion)
    from common import load_rules

    timeout = float(load_rules().get("studio", {}).get("tts_timeout_seconds", 25))
    for v in (voice, FALLBACK_VOICE) if _EDGE_STATE["failures"] < 3 else ():
        try:
            words = asyncio.run(asyncio.wait_for(_edge(text, v, rate, pitch, volume, out_path), timeout))
            if Path(out_path).exists() and Path(out_path).stat().st_size > 1000:
                if not words:
                    dur = duration(out_path)
                    toks = text.split()
                    words = [{"w": t, "s": round(i * dur / len(toks), 3), "e": round((i + 0.9) * dur / len(toks), 3),
                              "p": 1.0} for i, t in enumerate(toks)]
                return Path(out_path), words, f"edge-tts:{v}"
        except Exception as exc:
            _EDGE_STATE["failures"] += 1
            log.warning("Edge-TTS %s failed: %s", v, str(exc)[:200] or exc.__class__.__name__)
    words = _espeak(text, voice_key, energy, out_path)
    return Path(out_path), words, "espeak-ng"
