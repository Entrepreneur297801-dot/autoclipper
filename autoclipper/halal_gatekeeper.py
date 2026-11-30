"""Islamic / Halal compliance gatekeeper.

For every candidate clip:
 1. Visual: samples frames (1 fps) and sends them to the private HF Space (Qwen3-VL). Any configured
    category flagged in >= `visual_min_flagged_frames` frames rejects the clip. If the Space is unreachable the
    clip is QUARANTINED (fail-closed) and retried later - it is never approved without a visual check.
 2. Music: Demucs htdemucs separation (HF Space first, local CPU Demucs fallback). Only the vocal stem is kept
    (plus the "other" stem outside music sections in voice_plus_sfx mode). With allow_nasheeds=false the vocal stem
    is also muted wherever an instrumental song is detected, because the vocals there are most likely sung lyrics.
 3. Words: faster-whisper word timestamps on the clean vocal stem. Strict whole-word regex matching (\\bword\\b) of the
    blocklist (English, Arabic, Spanish, Portuguese, French + your extras), only for words heard with confidence
    >= 0.75, muted with only +/-50 ms padding around the exact word. data/allowlist.json (fed by #BadCensor tags)
    removes false positives, but never core profanity, slurs or blasphemy.
"""
import json
import math
import re
import shutil
import threading
import time
import wave
from pathlib import Path

import numpy as np

from common import (CPU_THREADS, DEFAULT_BLOCKLIST, MODEL_DIR, get_logger, hf_client, normalize_word, reset_hf_client, run)

log = get_logger("gatekeeper")
_whisper = {"name": None, "model": None}
_whisper_lock = threading.Lock()
_demucs = {"model": None}
_demucs_lock = threading.Lock()
HF_TIMEOUT = 900


class Unavailable(Exception):
    """Raised when the remote Space cannot be reached; leads to quarantine (fail-closed)."""


# ---------------------------------------------------------------- wav helpers
def read_wav(path):
    with wave.open(str(path), "rb") as w:
        ch, sr, n = w.getnchannels(), w.getframerate(), w.getnframes()
        data = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float32) / 32768.0
    return data.reshape(-1, ch).T, sr


def write_wav(path, arr, sr):
    arr = np.clip(arr, -1.0, 1.0)
    pcm = (arr.T * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(arr.shape[0])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def extract_wav(video, out, sr=44100):
    run(["ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-i", str(video), "-vn", "-ac", "2",
         "-ar", str(sr), "-c:a", "pcm_s16le", str(out)], timeout=300)
    return out


def rms_profile(arr, sr, window_s=0.5):
    mono = arr.mean(0)
    win = max(1, int(sr * window_s))
    n = int(math.ceil(mono.size / win))
    pad = np.zeros(n * win, dtype=np.float32)
    pad[: mono.size] = mono
    return [float(v) for v in np.sqrt((pad.reshape(n, win) ** 2).mean(axis=1) + 1e-12)]


# ---------------------------------------------------------------- separation
def _result_path(obj):
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return obj.get("path") or obj.get("name") or obj.get("value")
    return getattr(obj, "path", None) or getattr(obj, "name", None)


def _json_result(obj):
    if isinstance(obj, dict):
        return obj
    if isinstance(obj, str):
        p = Path(obj)
        if p.exists() and p.suffix.lower() == ".json":
            return json.loads(p.read_text())
        return json.loads(obj)
    raise ValueError(f"unexpected JSON result type {type(obj)}")


def separate_remote(wav_path, workdir):
    client = hf_client()
    if client is None:
        raise Unavailable("HF Space not configured (Settings: Hugging Face token + Space id)")
    from gradio_client import handle_file

    try:
        job = client.submit(handle_file(str(wav_path)), api_name="/separate")
        vocals, other, profile = job.result(timeout=HF_TIMEOUT)
    except Exception as exc:
        reset_hf_client()
        raise Unavailable(f"HF separate failed: {exc}") from exc
    v_dst, o_dst = Path(workdir) / "vocals.wav", Path(workdir) / "other.wav"
    shutil.move(_result_path(vocals), v_dst)
    shutil.move(_result_path(other), o_dst)
    return v_dst, o_dst, _json_result(profile)


def separate_local(wav_path, workdir):
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    with _demucs_lock:
        if _demucs["model"] is None:
            torch.set_num_threads(CPU_THREADS)
            m = get_model("htdemucs")
            m.eval()
            _demucs["model"] = m
        model = _demucs["model"]
        arr, sr = read_wav(wav_path)
        if sr != model.samplerate:
            tmp = Path(workdir) / "resampled.wav"
            extract_wav(wav_path, tmp, model.samplerate)
            arr, sr = read_wav(tmp)
        mix = torch.from_numpy(arr.copy())
        with torch.no_grad():
            ref = mix.mean(0)
            mean, std = ref.mean(), ref.std() + 1e-8
            out = apply_model(model, ((mix - mean) / std)[None], device="cpu", shifts=1, split=True, overlap=0.25,
                              progress=False)[0]
            out = out * std + mean
        stems = {name: out[i].numpy() for i, name in enumerate(model.sources)}
    v_dst, o_dst = Path(workdir) / "vocals.wav", Path(workdir) / "other.wav"
    write_wav(v_dst, stems["vocals"], sr)
    write_wav(o_dst, stems["other"], sr)
    profile = {"window_s": 0.5, "samplerate": sr, "duration_s": arr.shape[1] / sr, "device": "oracle-cpu",
               "stems": {k: rms_profile(v, sr) for k, v in stems.items()}}
    return v_dst, o_dst, profile


def separate(wav_path, workdir, rules):
    """Local CPU Demucs by default; a private GPU Space is used first only when GPU_SPACE_ID is configured."""
    if hf_client() is not None:
        try:
            return separate_remote(wav_path, workdir)
        except Unavailable as exc:
            log.warning("%s -> using local Demucs", exc)
    try:
        return separate_local(wav_path, workdir)
    except Exception as exc:
        raise Unavailable(f"local Demucs failed: {exc}") from exc


# ---------------------------------------------------------------- visual inspection
def extract_frames(video, workdir, fps):
    fdir = Path(workdir) / "frames"
    if fdir.exists():
        shutil.rmtree(fdir)
    fdir.mkdir(parents=True)
    run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(video), "-vf",
         f"fps={fps},scale=512:-2", "-q:v", "4", str(fdir / "f%04d.jpg")], timeout=300)
    return sorted(fdir.glob("f*.jpg"))


def inspect_remote(frames, rules):
    client = hf_client()
    if client is None:
        raise Unavailable("no GPU Space configured")
    from gradio_client import handle_file

    h = rules["halal"]
    opts = {"categories": h.get("categories"), "grid": h.get("visual_grid", "auto")}
    try:
        job = client.submit([handle_file(str(f)) for f in frames], json.dumps(opts), api_name="/inspect")
        return _json_result(job.result(timeout=HF_TIMEOUT))
    except Exception as exc:
        reset_hf_client()
        raise Unavailable(f"HF inspect failed: {exc}") from exc


def inspect_frames(frames, rules):
    """Optional private GPU Space first (only if GPU_SPACE_ID is configured), otherwise Qwen3-VL on this CPU."""
    try:
        return inspect_remote(frames, rules)
    except Unavailable as exc:
        if hf_client() is not None:
            log.warning("%s -> falling back to local CPU inspection", exc)
    import vision_local

    h = rules["halal"]
    try:
        return vision_local.inspect(frames, h.get("categories"), h.get("visual_grid", "auto"),
                                    h.get("vlm_model", "Qwen/Qwen3-VL-2B-Instruct"))
    except Exception as exc:
        raise Unavailable(f"local vision model failed: {exc}") from exc


def visual_verdict(result, rules, fps):
    h = rules["halal"]
    min_frames = int(h.get("visual_min_flagged_frames", 1))
    frames = result.get("frames", [])
    flagged = {}
    for idx, f in enumerate(frames):
        for cat, val in f.items():
            if val and cat in h.get("reject_categories", []):
                flagged.setdefault(cat, []).append(round(idx / max(fps, 0.01), 1))
    hits = {c: ts for c, ts in flagged.items() if len(ts) >= min_frames}
    units = int(result.get("units") or max(1, math.ceil(len(frames) / max(1, int(result.get("grid", 1)) ** 2))))
    unparsable = int(result.get("parse_failures", 0)) >= units
    return hits, unparsable


# ---------------------------------------------------------------- transcription & blocklist
def whisper_model(name):
    with _whisper_lock:
        if _whisper["model"] is None or _whisper["name"] != name:
            from faster_whisper import WhisperModel

            _whisper["model"] = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=CPU_THREADS,
                                             download_root=str(MODEL_DIR / "whisper"))
            _whisper["name"] = name
        return _whisper["model"]


def transcribe(path, rules):
    model = whisper_model(rules["halal"].get("whisper_model", "small"))
    with _whisper_lock:
        segments, info = model.transcribe(str(path), word_timestamps=True, vad_filter=True, beam_size=2,
                                          condition_on_previous_text=False)
        words = []
        for seg in segments:
            for w in seg.words or []:
                words.append({"w": w.word.strip(), "s": round(float(w.start), 3), "e": round(float(w.end), 3),
                              "p": round(float(w.probability or 0), 3)})
    return words, getattr(info, "language", "") or ""


LANG_CODES = {"english": "en", "spanish": "es", "portuguese": "pt", "arabic": "ar", "french": "fr"}

# Core profanity, slurs and blasphemy. A #BadCensor tag can never put these on the allowlist.
NEVER_ALLOW = {
    "fuck", "motherfuck", "fck", "fuk", "shit", "bullshit", "bitch", "cunt", "nigga", "nigger", "fag", "faggot",
    "retard", "porn", "cocksuck", "goddamn", "goddam", "god damn", "jesus christ", "christ almighty",
    "for christ's sake", "holy christ", "son of a bitch", "whore", "slut", "puta", "puto", "mierda", "joder",
    "chinga", "hijo de puta", "me cago en dios", "me cago en la virgen", "caralho", "porra", "foda", "filho da puta",
    "puta que pariu", "putain", "merde", "encule", "fils de pute", "nique ta mere", "كس امك", "لعنة الله", "يلعن",
    "sharmout", "sharmoot", "kos omak",
}


def load_allowlist():
    """data/allowlist.json: {"words": [...], "votes": {term: [clip ids]}, "history": [...]}. Updated by triage.py
    whenever you tag a clip #BadCensor."""
    from common import ALLOWLIST_PATH

    try:
        data = json.loads(Path(ALLOWLIST_PATH).read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data.setdefault("words", [])
    data.setdefault("votes", {})
    data.setdefault("history", [])
    return data


# Foreign words that are also ordinary words (or names) in English or in each other's languages, e.g. French
# "bite" vs English "bite", Portuguese "cu", Spanish "concha". They are only used when Whisper heard that language.
AMBIGUOUS_FOREIGN = {
    "bite", "cu", "pd", "tg", "rola", "culo", "cono", "concha", "polla", "hostia", "bordel", "chatte", "verga",
    "carajo", "cacete", "corno", "safad", "mamada", "pinche", "zorra", "cojones", "vagabund", "kos", "teez", "a7a",
    "zebi", "zeby", "kuss", "ahbe", "kahba", "manyak", "khawal", "metnak", "حمار", "couille", "branle",
}


def _entry_language_ok(list_name, entry, language, rules):
    """Language scoping: an ambiguous foreign word is only used when Whisper heard that language. Everything else
    (English, your extras, unambiguous foreign swear words and phrases) is always checked."""
    if not rules["halal"].get("language_scoped", True) or list_name in ("english", "extra"):
        return True
    if not language or LANG_CODES.get(list_name) == language:
        return True
    return normalize_word(entry.rstrip("*")) not in AMBIGUOUS_FOREIGN


def build_matchers(rules, language=None):
    """Compile every blocklist entry into a strict whole-word regex on the normalised transcript.
    A trailing * only allows the listed inflection suffixes (halal.stem_suffixes), never arbitrary letters,
    so "puta*" matches "putas" but not "putative", and "ass" never matches "class" or "assassin"."""
    h = rules["halal"]
    allow_data = load_allowlist()
    allow = {normalize_word(a) for a in list(h.get("blocklist_allow", [])) + list(allow_data.get("words", []))}
    allow.discard("")
    suffixes = sorted({normalize_word(x) for x in h.get("stem_suffixes", []) if normalize_word(x)}, key=len,
                      reverse=True)
    suffix_group = "(?:" + "|".join(re.escape(x) for x in suffixes) + ")?" if suffixes else ""
    sources = [(name, e) for name, lst in DEFAULT_BLOCKLIST.items() for e in lst]
    sources += [("extra", e) for e in h.get("blocklist_extra", [])]
    matchers, seen = [], set()
    for list_name, entry in sources:
        tokens = [t for t in re.split(r"\s+", str(entry).strip()) if t]
        if not tokens or not _entry_language_ok(list_name, entry, language, rules):
            continue
        parts, term_tokens = [], []
        for t in tokens:
            star = t.endswith("*")
            stem = normalize_word(t.rstrip("*"))
            if not stem:
                parts = []
                break
            term_tokens.append(stem)
            parts.append(re.escape(stem) + (suffix_group if star else ""))
        if not parts:
            continue
        term = " ".join(term_tokens)
        if term in allow and term not in NEVER_ALLOW:
            continue
        if term in seen:
            continue
        seen.add(term)
        rx = re.compile(r"\b" + r"\s+".join(parts) + r"\b", re.UNICODE)
        matchers.append({"term": term, "rx": rx, "tokens": len(parts), "list": list_name})
    matchers.sort(key=lambda m: m["tokens"], reverse=True)
    return matchers, allow


def _joined(words):
    """Normalised transcript as one string plus the character span of every word in it."""
    text, spans = "", []
    for i, w in enumerate(words):
        n = normalize_word(w["w"])
        if not n:
            continue
        if text:
            text += " "
        spans.append((len(text), len(text) + len(n), i))
        text += n
    return text, spans


def find_mutes(words, rules, language=None, report=None):
    """Mute every blocklisted word or phrase heard with confidence >= halal.word_confidence, padded by only
    halal.mute_padding_ms (50 ms) around the word's own timestamps. Lower-confidence matches are not muted but
    are listed in report["low_confidence"] so they can be reviewed in the dashboard."""
    h = rules["halal"]
    matchers, allow = build_matchers(rules, language)
    pad = float(h.get("mute_padding_ms", 50)) / 1000.0
    min_conf = float(h.get("word_confidence", 0.75))
    text, spans = _joined(words)
    taken = set()
    hits, low = [], []
    for m in matchers:
        for mt in m["rx"].finditer(text):
            idx = [i for a, b, i in spans if a < mt.end() and b > mt.start()]
            if not idx or any(i in taken for i in idx):
                continue
            heard = " ".join(normalize_word(words[i]["w"]) for i in idx)
            if heard in allow and m["term"] not in NEVER_ALLOW:
                continue
            conf = sum(float(words[i].get("p", 1.0) or 0.0) for i in idx) / len(idx)
            s0, e0 = float(words[idx[0]]["s"]), float(words[idx[-1]]["e"])
            if conf < min_conf:
                low.append({"s": round(s0, 3), "e": round(e0, 3), "term": m["term"], "p": round(conf, 3)})
                continue
            taken.update(idx)
            hits.append({"s": max(0.0, round(s0 - pad, 3)), "e": round(e0 + pad, 3), "spans": [[s0, e0]],
                         "text": " ".join(words[i]["w"] for i in idx), "term": m["term"], "p": round(conf, 3)})
    for i, w in enumerate(words):
        raw = w["w"]
        if i not in taken and re.search(r"\w\*+", raw):  # Whisper itself censored a swear word ("f***")
            s0, e0 = float(w["s"]), float(w["e"])
            hits.append({"s": max(0.0, round(s0 - pad, 3)), "e": round(e0 + pad, 3), "spans": [[s0, e0]],
                         "text": raw, "term": "self-censored", "p": round(float(w.get("p", 1.0) or 0), 3)})
    for extra in h.get("_extra_mutes", []) or []:
        hits.append({"s": max(0.0, float(extra["s"])), "e": float(extra["e"]), "text": "manual", "term": "manual"})
    merged = []
    for hit in sorted(hits, key=lambda x: x["s"]):
        if merged and hit["s"] <= merged[-1]["e"]:
            merged[-1]["e"] = max(merged[-1]["e"], hit["e"])
            merged[-1]["spans"] = merged[-1].get("spans", []) + hit.get("spans", [])
            merged[-1]["text"] += " | " + hit["text"]
            merged[-1]["term"] = merged[-1].get("term", "") + " | " + hit.get("term", "")
        else:
            merged.append(dict(hit))
    if report is not None:
        report["low_confidence"] = low[:50]
    return merged


def masked_words(words, mutes):
    out = []
    for w in words:
        mid = (w["s"] + w["e"]) / 2
        hidden = any(
            any(a <= mid <= b for a, b in m["spans"]) if m.get("spans") else (m["s"] <= mid <= m["e"])
            for m in mutes)
        out.append(dict(w, w=("*" * max(3, len(w["w"].strip()))) if hidden else w["w"]))
    return out


# ---------------------------------------------------------------- music windows & clean mix
def music_windows(profile, threshold):
    stems = profile.get("stems", {})
    n = min(len(v) for v in stems.values()) if stems else 0
    if n == 0:
        return np.zeros(0, dtype=bool)
    g = lambda k: np.array(stems.get(k, [0.0] * n)[:n])  # noqa: E731
    drums, bass, other, vocals = g("drums"), g("bass"), g("other"), g("vocals")
    total = drums + bass + other + vocals + 1e-6
    ratio = (drums + bass + 0.5 * other) / total
    loud = (drums + bass + other) > 0.01
    k = 7
    padded = np.pad(ratio, (k // 2, k // 2), mode="edge")
    smooth = np.array([np.median(padded[i:i + k]) for i in range(n)])
    return (smooth > threshold) & loud


def gate_envelope(mask_windows, window_s, sr, n_samples, ramp_s=0.03):
    env = np.ones(n_samples, dtype=np.float32)
    win = int(window_s * sr)
    for i, m in enumerate(mask_windows):
        if m:
            env[i * win:(i + 1) * win] = 0.0
    ramp = max(1, int(ramp_s * sr))
    kernel = np.ones(ramp, dtype=np.float32) / ramp
    return np.clip(np.convolve(env, kernel, mode="same"), 0, 1)


def interval_envelope(intervals, sr, n_samples, ramp_s=0.02):
    env = np.ones(n_samples, dtype=np.float32)
    for iv in intervals:
        a, b = int(max(0, iv["s"]) * sr), int(max(0, iv["e"]) * sr)
        env[a:min(b, n_samples)] = 0.0
    ramp = max(1, int(ramp_s * sr))
    kernel = np.ones(ramp, dtype=np.float32) / ramp
    return np.clip(np.convolve(env, kernel, mode="same"), 0, 1)


def build_clean_audio(vocals_path, other_path, profile, rules, mutes, out_path):
    h = rules["halal"]
    vocals, sr = read_wav(vocals_path)
    other, _sr2 = read_wav(other_path)
    n = min(vocals.shape[1], other.shape[1])
    vocals, other = vocals[:, :n], other[:, :n]
    window_s = float(profile.get("window_s", 0.5))
    music = music_windows(profile, float(h.get("music_window_threshold", 0.35)))
    music_env = gate_envelope(music, window_s, sr, n)
    vocal_gain = np.ones(n, dtype=np.float32) if h.get("allow_nasheeds") else music_env
    mix = vocals * vocal_gain
    if h.get("audio_mode", "voice_only") == "voice_plus_sfx":
        mix = mix + other * music_env
    word_env = interval_envelope(mutes, sr, n)
    mix = mix * word_env
    write_wav(out_path, mix, sr)
    total_env = vocal_gain * word_env
    muted_fraction = float((total_env < 0.5).mean()) if n else 0.0
    return {"muted_fraction": round(muted_fraction, 3), "music_windows": int(music.sum()),
            "music_fraction": round(float(music.mean()) if music.size else 0.0, 3)}


# ---------------------------------------------------------------- main entry
def check_clip(raw_path, workdir, rules, skip_visual=False):
    """Run the full gate. Returns a dict with status approved | rejected | quarantined."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    h = rules["halal"]
    started = time.time()
    report = {"status": "approved", "reason": None, "details": {}}
    if not h.get("enabled", True):
        wav = extract_wav(raw_path, workdir / "mix.wav")
        words, lang = transcribe(wav, rules)
        report.update({"clean_audio": str(wav), "words": words, "mutes": [], "language": lang})
        report["details"]["note"] = "halal gate disabled in rules"
        return report

    # 1) visual first: cheapest way to reject early
    if not skip_visual:
        fps = float(h.get("visual_fps", 1))
        frames = extract_frames(raw_path, workdir, fps)
        try:
            vis = inspect_frames(frames, rules)
        except Unavailable as exc:
            if h.get("fail_closed", True):
                return {"status": "quarantined", "reason": "vlm_unavailable", "details": {"error": str(exc)[:500]}}
            vis = {"frames": [], "grid": 1, "parse_failures": 0}
        hits, unparsable = visual_verdict(vis, rules, fps)
        report["details"]["visual"] = {"counts": vis.get("counts"), "model": vis.get("model"),
                                       "device": vis.get("device"), "elapsed_s": vis.get("elapsed_s"),
                                       "hits": hits}
        if hits:
            worst = max(hits.items(), key=lambda kv: len(kv[1]))
            report.update({"status": "rejected", "reason": f"visual:{worst[0]}"})
            report["details"]["flagged_at_seconds"] = worst[1][:20]
            return report
        if unparsable and h.get("fail_closed", True):
            return {"status": "quarantined", "reason": "vlm_unparsable", "details": report["details"]}

    # 2) music removal
    wav = extract_wav(raw_path, workdir / "mix.wav")
    try:
        vocals, other, profile = separate(wav, workdir, rules)
    except Unavailable as exc:
        return {"status": "quarantined", "reason": "demucs_unavailable", "details": {"error": str(exc)[:500]}}
    report["details"]["separation_device"] = profile.get("device")
    (workdir / "profile.json").write_text(json.dumps(profile))

    # 3) words
    words, lang = transcribe(vocals, rules)
    review = {}
    mutes = find_mutes(words, rules, lang, review)
    report["details"]["low_confidence"] = review.get("low_confidence", [])
    clean = workdir / "clean.wav"
    mix_stats = build_clean_audio(vocals, other, profile, rules, mutes, clean)
    report["details"].update(mix_stats)
    report["details"]["muted_words"] = len(mutes)
    report.update({"clean_audio": str(clean), "words": words, "mutes": mutes, "language": lang})
    if mix_stats["muted_fraction"] > float(h.get("max_muted_fraction", 0.55)):
        report.update({"status": "rejected", "reason": "audio:mostly_muted"})
    report["details"]["elapsed_s"] = round(time.time() - started, 1)
    return report


def remix_with_extra_mutes(workdir, rules, words, extra_ranges, language=None):
    """Rebuild clean audio for a re-render using cached stems + updated mute list."""
    workdir = Path(workdir)
    profile_file = workdir / "profile.json"
    if not (workdir / "vocals.wav").exists() or not profile_file.exists():
        return None, None
    profile = json.loads(profile_file.read_text())
    mutes = find_mutes(words, rules, language) + [{"s": float(a), "e": float(b), "text": "manual", "term": "manual"}
                                                  for a, b in extra_ranges]
    out = workdir / "clean.wav"
    build_clean_audio(workdir / "vocals.wav", workdir / "other.wav", profile, rules, mutes, out)
    return str(out), mutes
