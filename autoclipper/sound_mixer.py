"""5-variant clean SFX mixer (zero musical instruments, zero downloaded samples).

Every sound is synthesised here from noise and simple oscillators, so there are no copyright or licensing
problems and nothing musical: no melody, no beat, no instrument. The library is meme-style but original:
  oof       short voiced "oof" grunt (formant synthesis)
  bonk      cartoon head-bonk knock
  whoosh    swept air noise for zooms and cuts
  gasp      breathy inhale
  applause  crowd clapping
  boom      deep cinematic impact ("vine-boom" style)

For each clip, five SFX-only tracks (AAC, a few KB each) are built from the clip's cue points (loudness peaks,
punch-in zooms, freeze-frames, jump cuts, start and end). The dashboard plays the clean video and one track on top
(keys 1-5), and the poster mixes the chosen track into the upload.
"""
import math
import subprocess
from pathlib import Path

import numpy as np

from common import SFX_CACHE, get_logger, run

log = get_logger("sfx")
SR = 44100
SOUND_NAMES = ("oof", "bonk", "whoosh", "gasp", "applause", "boom")

VARIANTS = {
    1: {"name": "Vine Boom", "map": {"peak": ["boom"], "punch": ["whoosh"], "freeze": ["boom"], "start": [],
                                      "cut": [], "end": []}, "max": 5},
    2: {"name": "Cartoon", "map": {"peak": ["bonk"], "punch": ["whoosh"], "freeze": ["bonk"], "cut": ["bonk"],
                                   "start": [], "end": ["oof"]}, "max": 7, "cut_every": 3},
    3: {"name": "Reaction", "map": {"peak": ["gasp"], "punch": [], "freeze": ["gasp"], "cut": [], "start": [],
                                    "end": ["applause"]}, "max": 4, "lead": {"gasp": 0.35}},
    4: {"name": "Minimal", "map": {"peak": ["boom"], "punch": [], "freeze": [], "cut": [], "start": ["whoosh"],
                                   "end": []}, "max": 2, "top_peaks": 1},
    5: {"name": "Chaos", "map": {"peak": ["boom", "bonk"], "punch": ["whoosh"], "freeze": ["oof"], "cut": ["bonk"],
                                 "start": ["whoosh"], "end": ["applause"]}, "max": 9, "cut_every": 2},
}


# ---------------------------------------------------------------- synthesis helpers
def _env(n, attack, release, sr=SR):
    a = max(1, int(attack * sr))
    env = np.ones(n, dtype=np.float32)
    env[:a] = np.linspace(0, 1, a, dtype=np.float32)
    t = np.arange(n - a, dtype=np.float32) / sr
    env[a:] = np.exp(-t / max(1e-3, release))
    return env


def _resonator(x, freq, bw, sr=SR):
    """Two-pole resonant band-pass filter (formant)."""
    r = math.exp(-math.pi * bw / sr)
    c1, c2 = 2 * r * math.cos(2 * math.pi * freq / sr), -r * r
    g = 1 - r
    y = np.zeros_like(x)
    y1 = y2 = 0.0
    for i in range(x.size):
        v = g * x[i] + c1 * y1 + c2 * y2
        y[i] = v
        y2, y1 = y1, v
    return y


def _sweep_bandpass(x, f_start, f_peak, f_end, q=2.0, sr=SR):
    """State-variable band-pass whose centre frequency sweeps start -> peak -> end."""
    n = x.size
    half = n // 2
    freqs = np.concatenate([np.geomspace(f_start, f_peak, half), np.geomspace(f_peak, f_end, n - half)])
    low = band = 0.0
    y = np.zeros_like(x)
    damp = 1.0 / q
    for i in range(n):
        f = 2 * math.sin(math.pi * min(freqs[i], sr / 6) / sr)
        high = x[i] - low - damp * band
        band += f * high
        low += f * band
        y[i] = band
    return y


def _norm(x, peak=0.9):
    m = float(np.max(np.abs(x))) if x.size else 0.0
    return (x / m * peak).astype(np.float32) if m > 0 else x.astype(np.float32)


def synth(name, seed=7):
    rng = np.random.default_rng(seed + SOUND_NAMES.index(name))
    if name == "oof":
        dur = 0.34
        n = int(dur * SR)
        t = np.arange(n) / SR
        f0 = 165 * np.exp(-t * 2.2) + 85
        phase = np.cumsum(2 * np.pi * f0 / SR)
        src = (np.sin(phase) + 0.5 * np.sin(2 * phase) + 0.25 * np.sin(3 * phase)) + 0.05 * rng.standard_normal(n)
        y = _resonator(src, 320, 80) * 1.0 + _resonator(src, 800, 120) * 0.6 + _resonator(src, 2300, 200) * 0.15
        y *= _env(n, 0.015, 0.12)
        return _norm(np.tanh(y * 3))
    if name == "bonk":
        dur = 0.32
        n = int(dur * SR)
        t = np.arange(n) / SR
        f = 520 * np.exp(-t * 1.5)
        body = np.sin(np.cumsum(2 * np.pi * f / SR)) * np.exp(-t / 0.06)
        knock = np.sin(2 * np.pi * 1310 * t) * np.exp(-t / 0.018) * 0.6
        click = rng.standard_normal(n) * np.exp(-t / 0.003) * 0.5
        return _norm(np.tanh((body + knock + click) * 2.2))
    if name == "whoosh":
        dur = 0.6
        n = int(dur * SR)
        noise = rng.standard_normal(n).astype(np.float32)
        y = _sweep_bandpass(noise, 300, 3200, 700, q=1.6)
        t = np.linspace(0, 1, n)
        env = np.sin(np.pi * t) ** 1.6
        return _norm(y * env, 0.8)
    if name == "gasp":
        dur = 0.55
        n = int(dur * SR)
        noise = rng.standard_normal(n).astype(np.float32)
        y = _resonator(noise, 850, 260) + 0.7 * _resonator(noise, 1250, 300) + 0.3 * _resonator(noise, 2700, 500)
        t = np.linspace(0, 1, n)
        env = np.clip(t / 0.75, 0, 1) ** 1.5 * np.clip((1 - t) / 0.12, 0, 1)
        return _norm(y * env, 0.75)
    if name == "applause":
        dur = 1.8
        n = int(dur * SR)
        y = np.zeros(n, dtype=np.float32)
        claps = int(dur * 38)
        times = np.sort(rng.uniform(0, dur - 0.05, claps))
        for tc in times:
            m = int(0.012 * SR)
            burst = rng.standard_normal(m) * np.exp(-np.arange(m) / (0.0025 * SR))
            i = int(tc * SR)
            y[i:i + m] += burst[: max(0, min(m, n - i))] * rng.uniform(0.4, 1.0)
        y = _resonator(y, 1500, 1400) + 0.4 * y
        t = np.linspace(0, 1, n)
        env = np.clip(t / 0.12, 0, 1) * np.clip((1 - t) / 0.45, 0, 1)
        return _norm(y * env, 0.7)
    if name == "boom":
        dur = 1.1
        n = int(dur * SR)
        t = np.arange(n) / SR
        f = 38 + 70 * np.exp(-t * 9)
        sub = np.sin(np.cumsum(2 * np.pi * f / SR)) * np.exp(-t / 0.38)
        hit = rng.standard_normal(n) * np.exp(-t / 0.012) * 0.6
        body = np.tanh((sub * 2.4 + hit) * 1.6)
        tail = np.zeros(n)
        for delay, g in ((0.031, 0.35), (0.047, 0.25), (0.071, 0.18)):
            d = int(delay * SR)
            tail[d:] += body[:-d] * g
        return _norm(body + tail)
    raise ValueError(f"unknown sound {name}")


def library():
    """Synthesised sounds, cached as WAV for this run."""
    SFX_CACHE.mkdir(parents=True, exist_ok=True)
    out = {}
    for name in SOUND_NAMES:
        p = SFX_CACHE / f"{name}.npy"
        if p.exists():
            out[name] = np.load(p)
        else:
            out[name] = synth(name)
            np.save(p, out[name])
    return out


# ---------------------------------------------------------------- cue points
def loudness_peaks(wav_path, spike_db=6.0, max_n=4, min_gap=2.5):
    """Times (s) of loudness spikes in an audio file, strongest first."""
    try:
        raw = run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(wav_path), "-ac", "1",
                   "-ar", "8000", "-f", "s16le", "-"], timeout=300).stdout
    except Exception:
        return []
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    win = 800
    n = a.size // win
    if n < 8:
        return []
    db = 20 * np.log10(np.sqrt((a[: n * win].reshape(n, win) ** 2).mean(1)) + 1e-6)
    active = db[db > -55]
    if active.size < 5:
        return []
    med = float(np.median(active))
    s = db.copy()
    peaks = []
    while len(peaks) < max_n:
        i = int(np.argmax(s))
        if s[i] < med + spike_db:
            break
        peaks.append((round(i * win / 8000.0, 2), float(s[i] - med)))
        lo, hi = max(0, i - int(min_gap * 10)), min(n, i + int(min_gap * 10))
        s[lo:hi] = -200
    return peaks


def build_cues(duration, peaks=(), punches=(), freezes=(), cuts=(), fails=()):
    """Normalise cue points into [{"t": seconds, "type": ..., "strength": ...}] inside the clip."""
    cues = [{"t": 0.05, "type": "start", "strength": 0.5}]
    for item in peaks:
        t, strength = (item if isinstance(item, (list, tuple)) else (item, 6.0))
        cues.append({"t": float(t), "type": "peak", "strength": float(strength)})
    cues += [{"t": float(t), "type": "punch", "strength": 1.0} for t in punches]
    cues += [{"t": float(t), "type": "freeze", "strength": 2.0} for t in freezes]
    cues += [{"t": float(t), "type": "cut", "strength": 0.3} for t in cuts]
    cues += [{"t": float(t), "type": "fail", "strength": 1.5} for t in fails]
    cues.append({"t": max(0.0, duration - 1.9), "type": "end", "strength": 0.6})
    return [c for c in sorted(cues, key=lambda c: c["t"]) if 0 <= c["t"] < duration]


def plan_variant(k, cues, duration):
    """Which sounds play when, for variant k (1-5)."""
    v = VARIANTS[k]
    placements, last = [], -10.0
    cut_every = int(v.get("cut_every", 0))
    peaks = sorted([c for c in cues if c["type"] == "peak"], key=lambda c: -c["strength"])
    allowed_peaks = {id(c) for c in peaks[: int(v.get("top_peaks", 99))]}
    cut_i = 0
    alt = 0
    for c in cues:
        typ = c["type"] if c["type"] != "fail" else "end"
        sounds = v["map"].get(typ, [])
        if not sounds:
            continue
        if c["type"] == "peak" and id(c) not in allowed_peaks:
            continue
        if typ == "cut":
            cut_i += 1
            if not cut_every or cut_i % cut_every:
                continue
        name = sounds[alt % len(sounds)]
        alt += 1
        t = max(0.0, c["t"] - float(v.get("lead", {}).get(name, 0.0)))
        if t - last < 0.8:
            continue
        if name == "applause" and t > duration - 0.3:
            t = max(0.0, duration - 1.8)
        placements.append({"t": round(t, 2), "sound": name})
        last = t
        if len(placements) >= int(v.get("max", 6)):
            break
    return placements


def render_track(placements, duration, out_path, gain_db=-9.0):
    lib = library()
    n = int(math.ceil(duration * SR)) + 1
    track = np.zeros(n, dtype=np.float32)
    g = 10 ** (gain_db / 20.0)
    for p in placements:
        snd = lib[p["sound"]]
        i = int(p["t"] * SR)
        m = min(snd.size, n - i)
        if m > 0:
            track[i:i + m] += snd[:m] * g
    track = np.clip(track, -1, 1)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (track * 32767).astype("<i2").tobytes()
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(SR), "-ac", "1",
         "-i", "-", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(out_path)], timeout=120,
        input_bytes=pcm)
    return out_path


def make_variants(cues, duration, out_dir, stem, rules):
    """Build all five SFX tracks. Returns [{"n": 1..5, "name", "path", "plan"}]."""
    cfg = rules.get("sfx", {})
    if not cfg.get("enabled", True):
        return []
    out = []
    for k in range(1, int(cfg.get("variants", 5)) + 1):
        if k not in VARIANTS:
            break
        plan = plan_variant(k, cues, duration)
        path = Path(out_dir) / f"{stem}_sfx{k}.m4a"
        render_track(plan, duration, path, float(cfg.get("gain_db", -9.0)))
        out.append({"n": k, "name": VARIANTS[k]["name"], "path": str(path), "plan": plan})
    return out


def mix_into_video(video_path, sfx_path, out_path, rules):
    """Mix a chosen SFX track into a finished clip (video stream copied, audio re-encoded once)."""
    cfg = rules.get("sfx", {})
    if not sfx_path or not Path(sfx_path).exists():
        return Path(video_path)
    duck = "[0:a]asplit=2[v1][v2];[1:a][v2]sidechaincompress=threshold=0.05:ratio=3:attack=5:release=250[s];" \
           "[v1][s]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]" if cfg.get("duck_voice", True) \
        else "[0:a][1:a]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]"
    cmd = ["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(video_path), "-i",
           str(sfx_path), "-filter_complex", duck, "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
           "-b:a", "160k", "-movflags", "+faststart", str(out_path)]
    try:
        run(cmd, timeout=600)
    except RuntimeError as exc:
        log.warning("ducked mix failed (%s), using a plain mix", exc)
        cmd[cmd.index("-filter_complex") + 1] = "[0:a][1:a]amix=inputs=2:duration=first:normalize=0," \
                                                "alimiter=limit=0.95[a]"
        run(cmd, timeout=600)
    return Path(out_path)


def preview_all(out_dir):
    """Write every synthesised sound to WAV (used by the self-test so you can listen to them)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, snd in library().items():
        pcm = (snd * 32767).astype("<i2").tobytes()
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar",
                        str(SR), "-ac", "1", "-i", "-", str(out_dir / f"{name}.wav")], input=pcm, check=True)
    return sorted(out_dir.glob("*.wav"))
