"""AI Animation Studio orchestration (runs in the studio GitHub Actions workflow, never on your Mac).

produce():  pick the sub-niche that has the fewest recent videos (so all 10 formulas get tested evenly), write a
            Halal-checked script, generate consistent character images, check every image with the same Qwen3-VL
            Halal gate used for streams (fail-closed), synthesise voices, animate, build the 5 SFX variants, upload
            everything to your private dataset and add the video to the swipe deck.
reedit():   Up-Arrow re-edits re-render from the stored assets (pacing, motion, captions) or rewrite the story.
revoke():   Revoke Rejection re-renders a rejected video including the shots the gate dropped.
"""
import json
import random
import re
import shutil
import time
from pathlib import Path

from common import STUDIO_WORK, ex, get_logger, jdump, jload, load_rules, log_event, q, q1, time_left, wait_for_heavy

from . import animator, image_gen, script_writer, subniches, voice

log = get_logger("studio")


def _ml():
    import ml_learner

    try:
        return ml_learner.load_state()
    except Exception:
        return ml_learner.default_state()


def pick_subniche(rng, state):
    week = time.time() - 7 * 86400
    counts = {r["sub_niche"]: r["n"] for r in q("SELECT sub_niche, COUNT(*) n FROM clips WHERE kind='studio' AND "
                                                  "created > ? AND parent_id IS NULL GROUP BY sub_niche", (week,))}
    w = state.get("weights", {})
    act = subniches.active()
    return min(act, key=lambda s: (counts.get(s["id"], 0), -w.get(f"niche:{s['id']}", 0.0), rng.random()))


def visual_check(images, rules):
    """Run the Halal VLM over generated images. Returns (flags per image as {category: True}, error)."""
    if not rules.get("studio", {}).get("visual_check", True):
        return [{} for _ in images], None
    from halal_gatekeeper import Unavailable, inspect_frames

    if not wait_for_heavy():
        return None, "the Halal image check could not start in time (heavy packages not ready)"
    try:
        res = inspect_frames([str(p) for p in images], rules)
    except Unavailable as exc:
        return None, str(exc)
    reject = set(rules["halal"].get("reject_categories", []))
    frames = res.get("frames", [])
    if int(res.get("parse_failures", 0)) and int(res.get("parse_failures", 0)) >= int(res.get("units") or 1):
        return None, "vision model answers could not be parsed"
    out = []
    for i in range(len(images)):
        f = frames[i] if i < len(frames) else {}
        out.append({c: True for c, v in f.items() if v and c in reject})
    return out, None


def _upload(items):
    import storage

    return storage.upload_many(items)


def _insert_clip(sub, rules, parent=None):
    now = time.time()
    s = rules.get("studio", {})
    cid = ex("INSERT INTO clips (parent_id, kind, channel, sub_niche, platform, platform_label, status, triage, created, "
             "updated, run_id, traits, studio, score, peak_type) VALUES (?, 'studio', ?, ?, 'studio', 'AI Studio', "
             "'processing', 'pending', ?, ?, ?, ?, ?, 0, 'story')",
             (parent, s.get("channel", "roblox-stories"), sub["id"], now, now, None,
              jdump({"hour_utc": time.gmtime(now).tm_hour}), jdump({"subniche_name": sub["name"],
                                                                     "variables": sub.get("variables", {})})))
    return cid


def _make_assets(script, sub, rules, workdir, rng):
    chars = {c["id"]: c for c in script["characters"]}
    energy = sub.get("variables", {}).get("voice_energy", "normal")
    video_seed = rng.randint(0, 10 ** 6)
    shots, sources, engines = [], set(), set()
    n = 0
    image_gen.start_budget(rules)
    for sc in script["scenes"]:
        for sh in sc["shots"]:
            ch = chars.get(sh["char"]) or {"name": "Narrator", "look": "", "voice": "narrator"}
            img, src = image_gen.generate(sh, ch, sc["setting"], workdir / f"img{n:02d}.jpg", rules, video_seed)
            vpath, words, eng = voice.speak(sh["line"], ch.get("voice", "narrator"), energy, sh.get("emotion"),
                                            workdir / f"voice{n:02d}.mp3")
            sources.add(src)
            engines.add(eng.split(":")[0])
            shots.append({"n": n, "char": sh["char"], "name": ch.get("name"), "line": sh["line"],
                          "emotion": sh.get("emotion"), "action": sh.get("action", "still"), "sfx": sh.get("sfx", "none"),
                          "visual": sh.get("visual", ""), "setting": sc["setting"], "image": str(img),
                          "voice": str(vpath), "words": words, "image_source": src, "flags": {}})
            n += 1
    if "pollinations" in sources and "offline" in sources:
        # Pollinations failed part-way: redraw every shot offline so the whole video has one consistent look.
        log.info("mixed image sources: redrawing all %d shots with the offline renderer", len(shots))
        w, h = int(rules["studio"].get("image_width", 768)), int(rules["studio"].get("image_height", 1344))
        for sh in shots:
            if sh["image_source"] == "pollinations":
                ch = chars.get(sh["char"]) or {"name": "Narrator", "look": ""}
                seed = (image_gen.char_seed(ch.get("look") or sh["setting"]) + video_seed % 97) % 1_000_000
                img = image_gen.offline_image(sh, ch, sh["setting"], workdir / f"img{sh['n']:02d}_o.jpg",
                                              seed + image_gen.char_seed(sh.get("line", "")) % 97, (w, h))
                sh["image"], sh["image_source"] = str(img), "offline"
        sources = {"offline"}
    return shots, sorted(sources), sorted(engines), video_seed


def _gate_images(shots, script, rules, rng, video_seed, workdir):
    """Check images; regenerate flagged ones up to twice with stronger modesty wording; drop what still fails."""
    flags, err = visual_check([s["image"] for s in shots], rules)
    if flags is None:
        return None, err
    chars = {c["id"]: c for c in script["characters"]}
    for attempt in range(2):
        bad = [i for i, f in enumerate(flags) if f]
        if not bad:
            break
        for i in bad:
            sh = shots[i]
            ch = chars.get(sh["char"]) or {"name": "Narrator", "look": ""}
            img, src = image_gen.generate(sh, ch, sh["setting"], workdir / f"img{i:02d}_r{attempt}.jpg", rules,
                                          video_seed + 7919 * (attempt + 1),
                                          extra_safety="Simple clean scene, modest outfits, plain props.")
            sh["image"], sh["image_source"] = str(img), src
        new_flags, err = visual_check([shots[i]["image"] for i in bad], rules)
        if new_flags is None:
            return None, err
        for i, f in zip(bad, new_flags):
            flags[i] = f
    for sh, f in zip(shots, flags):
        sh["flags"] = f
    return flags, None


def _finish(cid, sub, script, shots, rules, state, provider, sources, engines, status, reason=None, style=None,
            workdir=None, upload_final=True):
    import ml_learner
    import sound_mixer

    workdir = Path(workdir)
    kept = [s for s in shots if not s.get("flags")] if status == "approved" else shots
    items = []
    final, thumb = workdir / "final.mp4", workdir / "thumb.jpg"
    duration, cues, edit_style, sfx = 0.0, [], {}, []
    if upload_final and kept:
        duration, cues, edit_style = animator.render(kept, rules, final, thumb, workdir, style)
        sfx = sound_mixer.make_variants(cues, duration, workdir, str(cid), rules)
        items += [(str(final), f"clips/{cid}.mp4", "video/mp4"), (str(thumb), f"thumbs/{cid}.jpg", "image/jpeg")]
        items += [(v["path"], f"sfx/{cid}_{v['n']}.m4a", "audio/mp4") for v in sfx]
    prefix = f"studio_assets/{cid}"
    for s in shots:
        items.append((s["image"], f"{prefix}/img{s['n']:02d}.jpg", "image/jpeg"))
        items.append((s["voice"], f"{prefix}/voice{s['n']:02d}.mp3", "audio/mpeg"))
    (workdir / "script.json").write_text(json.dumps(script, ensure_ascii=False, indent=1))
    manifest = [{k: v for k, v in s.items() if k not in ("image", "voice")} for s in shots]
    (workdir / "shots.json").write_text(json.dumps(manifest, ensure_ascii=False))
    items += [(str(workdir / "script.json"), f"{prefix}/script.json", "application/json"),
              (str(workdir / "shots.json"), f"{prefix}/shots.json", "application/json")]
    urls = _upload(items)
    studio = {"title": script.get("title"), "logline": script.get("logline"), "hook": script.get("hook"),
              "subniche_name": sub["name"], "variables": sub.get("variables", {}), "provider": provider,
              "image_source": sources, "voice_engine": engines, "characters": [c.get("name") for c in
                                                                                  script["characters"]],
              "shots": len(shots), "dropped_shots": [s["n"] for s in shots if s.get("flags")],
              "assets_url": urls.get(f"{prefix}/shots.json"), "script_url": urls.get(f"{prefix}/script.json"),
              "asset_prefix": prefix,
              "asset_urls": {name.rsplit("/", 1)[1]: url for name, url in urls.items() if name.startswith(prefix + "/")}}
    traits = {"final_duration": round(duration, 2), "hour_utc": time.gmtime().tm_hour, "shots": len(kept),
              "language": "en"}
    transcript = " ".join(s["line"] for s in kept)
    ex("UPDATE clips SET status=?, reject_reason=?, reject_details=?, final_url=?, thumb_url=?, traits=?, studio=?, "
       "edit_style=?, transcript=?, language='en', render_spec=?, updated=?, dirty=1 WHERE id=?",
       (status, reason, jdump({"flags": {s["n"]: s.get("flags") for s in shots if s.get("flags")}}),
        urls.get(f"clips/{cid}.mp4"), urls.get(f"thumbs/{cid}.jpg"), jdump(traits), jdump(studio), jdump(edit_style),
        transcript[:5000], jdump({"layout": "vertical", "captions": edit_style.get("captions", True)}), time.time(),
        cid))
    if sfx:
        ex("UPDATE clips SET sfx_variants=? WHERE id=?",
           (jdump([{"n": v["n"], "name": v["name"], "url": urls.get(f"sfx/{cid}_{v['n']}.m4a"), "plan": v["plan"]}
                   for v in sfx]), cid))
    row = q1("SELECT * FROM clips WHERE id=?", (cid,))
    ex("UPDATE clips SET ml_score=?, sound_variant=COALESCE(sound_variant, ?) WHERE id=?",
       (ml_learner.score(state, row), ml_learner.best_sound(state, row, rules["sfx"].get("default_variant", 1)), cid))
    shutil.rmtree(workdir, ignore_errors=True)
    log.info("studio video #%s (%s) -> %s %s", cid, sub["name"], status, reason or "")
    return status


def produce(rules=None, state=None, rng=None, sub=None, extra_prompt="", parent=None):
    rules = rules or load_rules()
    state = state or _ml()
    rng = rng or random.Random()
    sub = sub or pick_subniche(rng, state)
    script, provider, _fixes = script_writer.write(sub, rules, rng, extra_prompt)
    cid = _insert_clip(sub, rules, parent)
    workdir = STUDIO_WORK / str(cid)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        shots, sources, engines, seed = _make_assets(script, sub, rules, workdir, rng)
        flags, err = _gate_images(shots, script, rules, rng, seed, workdir)
        if flags is None:
            return cid, _finish(cid, sub, script, shots, rules, state, provider, sources, engines, "quarantined",
                                "vlm_unavailable", workdir=workdir, upload_final=False)
        dropped = [i for i, f in enumerate(flags) if f]
        if len(dropped) > 0.3 * len(shots) or len(shots) - len(dropped) < 5:
            cats = sorted({c for f in flags for c in f})
            return cid, _finish(cid, sub, script, shots, rules, state, provider, sources, engines, "rejected",
                                f"visual:{cats[0] if cats else 'unknown'}", workdir=workdir, upload_final=False)
        return cid, _finish(cid, sub, script, shots, rules, state, provider, sources, engines, "approved",
                            workdir=workdir)
    except Exception as exc:
        log.exception("studio video #%s failed", cid)
        ex("UPDATE clips SET status='error', reject_reason='studio_failed', reject_details=?, dirty=1 WHERE id=?",
           (jdump({"error": str(exc)[:600]}), cid))
        shutil.rmtree(workdir, ignore_errors=True)
        return cid, "error"


# ---------------------------------------------------------------- re-edits from stored assets
def _load_assets(clip, workdir):
    import storage

    studio = jload(clip.get("studio"), {}) or {}
    if not studio.get("assets_url"):
        raise RuntimeError("this studio video has no stored assets")
    urls = studio.get("asset_urls") or {}
    storage.download(studio["assets_url"], workdir / "shots.json")
    storage.download(studio["script_url"], workdir / "script.json")
    shots = json.loads((workdir / "shots.json").read_text())
    for s in shots:
        img, vo = f"img{s['n']:02d}.jpg", f"voice{s['n']:02d}.mp3"
        if img not in urls or vo not in urls:
            raise RuntimeError(f"asset {img} or {vo} of this studio video is missing")
        s["image"] = str(storage.download(urls[img], workdir / img))
        s["voice"] = str(storage.download(urls[vo], workdir / vo))
    return json.loads((workdir / "script.json").read_text()), shots, studio


def style_from_prompt(prompt, prev):
    p = (prompt or "").lower()
    st = dict(animator.DEFAULT_STYLE)
    st.update({k: v for k, v in (prev or {}).items() if k in st})
    if not p:
        st["gap"] = max(0.1, float(st["gap"]) * 0.6)
        st["intensity"] = min(1.8, float(st["intensity"]) * 1.3)
        return st, False
    if re.search(r"fast|quick|snappier|speed|pace", p):
        st["gap"] = 0.1
    if re.search(r"slow|calm|breath", p):
        st["gap"] = 0.45
        st["intensity"] = 0.7
    if re.search(r"crazier|chaotic|more (?:zoom|shake|motion|energy)|intense", p):
        st["intensity"] = 1.6
    if re.search(r"less (?:zoom|shake|motion)|smoother|gentle", p):
        st["intensity"] = 0.6
    if re.search(r"no captions|captions off|without captions", p):
        st["captions"] = False
    if re.search(r"captions on|add captions", p):
        st["captions"] = True
    rewrite = bool(re.search(r"rewrite|new (?:script|story|joke|ending)|funnier|different (?:story|ending)|"
                             r"change the (?:story|ending|script)", p))
    return st, rewrite


def reedit(job, rules, state):
    parent = q1("SELECT * FROM clips WHERE id=?", (int(job["clip_id"]),))
    if not parent:
        return {"clip_id": job["clip_id"], "error": "not found"}
    sub = subniches.get(parent.get("sub_niche")) or subniches.active()[0]
    prompt = job.get("prompt") or ""
    prev = jload(parent.get("edit_style"), {}) or {}
    st, rewrite = style_from_prompt(prompt, prev)
    if job.get("style") and not prompt:
        st.update({k: v for k, v in (job["style"] or {}).items() if k in st})
    if rewrite:
        cid, status = produce(rules, state, sub=sub, extra_prompt=f"The user asked: {prompt}", parent=parent["id"])
        return {"clip_id": parent["id"], "new_clip_id": cid, "status": status, "mode": "rewrite"}
    cid = _insert_clip(sub, rules, parent["id"])
    workdir = STUDIO_WORK / str(cid)
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        script, shots, studio = _load_assets(parent, workdir)
        keep_all = job.get("mode") == "revoke"
        for s in shots:
            if keep_all:
                s["flags"] = {}
        status = _finish(cid, sub, script, shots, rules, state, studio.get("provider"), studio.get("image_source", []),
                         studio.get("voice_engine", []), "approved", style=st, workdir=workdir)
        if keep_all:
            ex("UPDATE clips SET halal_review=?, dirty=1 WHERE id=?",
               (jdump({"override": True, "by": "you", "ts": time.time(), "from_clip": parent["id"]}), cid))
            import triage

            triage.enqueue(q1("SELECT * FROM clips WHERE id=?", (cid,)), rules)
        return {"clip_id": parent["id"], "new_clip_id": cid, "status": status, "style": st}
    except Exception as exc:
        log.exception("studio re-edit failed")
        ex("UPDATE clips SET status='error', reject_reason='studio_reedit_failed', reject_details=?, dirty=1 "
           "WHERE id=?", (jdump({"error": str(exc)[:600]}), cid))
        shutil.rmtree(workdir, ignore_errors=True)
        return {"clip_id": parent["id"], "new_clip_id": cid, "error": str(exc)[:300]}


def retry_quarantined(rules, state, limit=2):
    """Re-check images of quarantined studio videos (vision model was unavailable last time)."""
    out = []
    for clip in q("SELECT * FROM clips WHERE kind='studio' AND status='quarantined' AND retries < ? ORDER BY created "
                  "LIMIT ?", (int(rules["retention"].get("quarantine_max_retries", 12)), limit)):
        workdir = STUDIO_WORK / f"retry_{clip['id']}"
        workdir.mkdir(parents=True, exist_ok=True)
        try:
            script, shots, studio = _load_assets(clip, workdir)
            flags, err = visual_check([s["image"] for s in shots], rules)
            ex("UPDATE clips SET retries=retries+1, dirty=1 WHERE id=?", (clip["id"],))
            if flags is None:
                out.append({"clip_id": clip["id"], "status": "quarantined", "error": err})
                continue
            for s, f in zip(shots, flags):
                s["flags"] = f
            sub = subniches.get(clip.get("sub_niche")) or subniches.active()[0]
            dropped = [s for s in shots if s["flags"]]
            if len(dropped) > 0.3 * len(shots) or len(shots) - len(dropped) < 5:
                cats = sorted({c for s in dropped for c in s["flags"]})
                st = _finish(clip["id"], sub, script, shots, rules, state, studio.get("provider"), [], [], "rejected",
                             f"visual:{cats[0] if cats else 'unknown'}", workdir=workdir, upload_final=False)
            else:
                st = _finish(clip["id"], sub, script, shots, rules, state, studio.get("provider"),
                             studio.get("image_source", []), studio.get("voice_engine", []), "approved",
                             workdir=workdir)
            out.append({"clip_id": clip["id"], "status": st})
        except Exception as exc:
            log.exception("quarantine retry failed")
            out.append({"clip_id": clip["id"], "error": str(exc)[:300]})
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    return out


def run(count=None, jobs_file=None):
    """Studio workflow entry: process re-edit/revoke jobs from the dashboard, retry quarantined videos, then make
    `count` new videos (rules.studio.videos_per_run)."""
    import jsonstore

    jsonstore.load()
    rules = load_rules()
    s = rules.get("studio", {})
    state = _ml()
    results = {"jobs": [], "retried": [], "made": []}
    jobs = []
    if jobs_file and Path(jobs_file).exists():
        jobs = json.loads(Path(jobs_file).read_text() or "[]")
    # Phase 3: every studio job finishes well inside GitHub's 12-minute cap. A new story needs about 6 minutes,
    # a re-edit about 3, a quarantine re-check about 2; anything that does not fit waits for the next run.
    for job in jobs:
        if time_left(200) < 0:
            results["jobs"].append({"clip_id": job.get("clip_id"), "status": "deferred: out of time in this run"})
            continue
        results["jobs"].append(reedit(job, rules, state))
    n = int(s.get("videos_per_run", 1) if count is None else count)
    if s.get("enabled", True):
        rng = random.Random()
        for _ in range(n):
            if time_left(330) < 0:
                results["made"].append({"clip_id": None, "status": "deferred: not enough time left in this run"})
                break
            cid, status = produce(rules, state, rng)
            results["made"].append({"clip_id": cid, "status": status})
    if time_left(150) > 0:
        results["retried"] = retry_quarantined(rules, state, limit=1)
    jsonstore.export_dirty_clips()
    log_event("studio", json.dumps(results)[:1500])
    return results
