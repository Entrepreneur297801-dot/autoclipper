"""Shot images: consistent 3D blocky characters from the free Pollinations.ai image API (model "flux").

Consistency: every character has a fixed look description and a fixed seed (derived from the description), and
every prompt repeats the same style block, so the same character looks the same in every shot and every video.
Pollinations is free and needs no key. Without a key it is rate limited, so requests are spaced out
(rules.studio.image_interval_seconds). A free token from auth.pollinations.ai (secret POLLINATIONS_TOKEN) makes it
faster. If Pollinations is unreachable, an offline renderer draws the blocky characters with Pillow, so a video is
still produced (simpler look, flagged in the clip's studio info).
"""
import hashlib
import io
import random
import time
import urllib.parse
from pathlib import Path

import requests

from common import get_logger, get_setting

from .halal_text import IMAGE_SAFETY

log = get_logger("studio.images")
STYLE = ("3D Roblox-style animation still, blocky cube-shaped characters with cylinder-free square limbs, smooth "
         "glossy plastic shading, bright saturated colours, cinematic lighting, expressive cartoon face decal, "
         "vertical 9:16 composition, character in the centre")
_last_call = {"t": 0.0}
# Phase 3: the whole image phase of one video has a time budget (rules.studio.image_budget_seconds). When it is
# used up, or Pollinations failed twice in a row, the remaining images are drawn by the offline renderer at once.
_budget = {"until": None, "fails": 0}


def start_budget(rules):
    s = rules.get("studio", {})
    _budget["until"] = time.time() + float(s.get("image_budget_seconds", 170))
    _budget["fails"] = 0


def budget_left():
    return 1e9 if _budget["until"] is None else _budget["until"] - time.time()


def char_seed(look):
    return int(hashlib.sha1(look.encode("utf-8")).hexdigest()[:8], 16) % 1_000_000


def shot_prompt(shot, character, setting, extra_safety=""):
    who = f"{character['name']}, {character['look']}" if character.get("look") else "a wide view of the scene"
    return (f"{STYLE}. {who}, {shot.get('emotion', 'neutral')} expression, {shot.get('visual', '')}. Background: "
            f"{setting}. {IMAGE_SAFETY}. {extra_safety}").strip()


def pollinations(prompt, seed, out_path, rules):
    s = rules.get("studio", {})
    token = get_setting("pollinations_token")
    interval = min(3.0, float(s.get("image_interval_seconds", 16))) if token else \
        float(s.get("image_interval_seconds", 16))
    wait = _last_call["t"] + interval - time.time()
    if wait > 0:
        time.sleep(wait)
    w, h = int(s.get("image_width", 768)), int(s.get("image_height", 1344))
    url = (f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt[:1800])}?width={w}&height={h}"
           f"&seed={seed}&model={urllib.parse.quote(s.get('image_model', 'flux'))}&nologo=true&safe=true&enhance=false")
    headers = {"User-Agent": "autoclipper-studio/2"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    last = None
    per_image = float(s.get("image_timeout_seconds", 25))
    for attempt in range(2):
        if budget_left() < 5:
            raise RuntimeError("studio image time budget used up")
        _last_call["t"] = time.time()
        try:
            r = requests.get(url, headers=headers, timeout=(10, max(5.0, min(per_image, budget_left()))))
            ctype = r.headers.get("content-type", "")
            if r.status_code == 200 and ctype.startswith("image/") and len(r.content) > 5000:
                Path(out_path).write_bytes(r.content)
                return Path(out_path)
            last = f"HTTP {r.status_code} {ctype} {r.text[:120] if not ctype.startswith('image/') else ''}"
            if r.status_code in (429, 502, 503, 504) and budget_left() > interval + 10:
                time.sleep(min(interval, 10))
                continue
        except requests.RequestException as exc:
            last = str(exc)[:200]
    raise RuntimeError(f"Pollinations failed: {last}")


# ---------------------------------------------------------------- offline renderer
def _color(seed, k):
    rng = random.Random(seed * 31 + k)
    return tuple(int(c) for c in (rng.randint(40, 230), rng.randint(40, 230), rng.randint(40, 230)))


def offline_image(shot, character, setting, out_path, seed, size=(768, 1344)):
    """Draw a blocky 3D-ish character (cube head, square torso and limbs, shaded faces) on a gradient scene."""
    from PIL import Image, ImageDraw, ImageFilter

    W, H = size
    rng = random.Random(seed)
    sky = _color(char_seed(setting) % 9973, 1)
    ground = _color(char_seed(setting) % 9973, 2)
    img = Image.new("RGB", size, sky)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        c = tuple(int(sky[i] * (1 - t) + 255 * t * 0.35 + 20) for i in range(3))
        d.line([(0, y), (W, y)], fill=tuple(min(255, v) for v in c))
    d.rectangle([0, int(H * 0.68), W, H], fill=ground)
    for _ in range(7):
        bx, bw = rng.randint(-50, W), rng.randint(80, 220)
        bh = rng.randint(60, 260)
        col = _color(rng.randint(0, 999), 3)
        d.rectangle([bx, int(H * 0.68) - bh, bx + bw, int(H * 0.68)], fill=col, outline=(0, 0, 0), width=3)
    img = img.filter(ImageFilter.GaussianBlur(3))
    d = ImageDraw.Draw(img)
    if character.get("look"):
        cs = char_seed(character["look"])
        skin = (255, 214, 64) if "yellow" in character["look"] else (240, 200, 160)
        shirt, pants = _color(cs, 4), _color(cs, 5)
        cx, base = W // 2, int(H * 0.86)
        u = W // 9
        lean = {"shake": rng.randint(-25, 25), "bounce": 0}.get(shot.get("action"), 0)
        hop = -int(u * 0.6) if shot.get("action") == "bounce" else 0

        def block(x0, y0, x1, y1, col):
            dark = tuple(max(0, int(v * 0.72)) for v in col)
            light = tuple(min(255, int(v * 1.15)) for v in col)
            depth = max(6, (x1 - x0) // 7)
            d.polygon([(x1, y0), (x1 + depth, y0 - depth), (x1 + depth, y1 - depth), (x1, y1)], fill=dark)
            d.polygon([(x0, y0), (x0 + depth, y0 - depth), (x1 + depth, y0 - depth), (x1, y0)], fill=light)
            d.rectangle([x0, y0, x1, y1], fill=col, outline=(20, 20, 20), width=3)

        legs_top = base - int(u * 2.4) + hop
        block(cx - u + lean, legs_top, cx - 4 + lean, base + hop, pants)
        block(cx + 4 + lean, legs_top, cx + u + lean, base + hop, pants)
        torso_top = legs_top - int(u * 2.2)
        block(cx - u + lean, torso_top, cx + u + lean, legs_top, shirt)
        arm_up = shot.get("emotion") in ("panicked", "chaotic", "shocked", "happy", "angry", "excited")
        for side in (-1, 1):
            ax0 = cx + side * u + (0 if side > 0 else -int(u * 0.9)) + lean
            if arm_up:
                block(ax0, torso_top - int(u * 1.6), ax0 + int(u * 0.9), torso_top + int(u * 0.4), shirt)
            else:
                block(ax0, torso_top, ax0 + int(u * 0.9), torso_top + int(u * 2.0), skin)
        head = int(u * 1.5)
        hx0, hy0 = cx - head // 2 + lean, torso_top - head - 6
        block(hx0, hy0, hx0 + head, hy0 + head, skin)
        ey = hy0 + head // 3
        big = shot.get("emotion") in ("shocked", "panicked", "surprised", "amazed")
        r_e = head // (7 if big else 10)
        for ex_ in (hx0 + head // 3, hx0 + 2 * head // 3):
            d.ellipse([ex_ - r_e, ey - r_e, ex_ + r_e, ey + r_e], fill=(20, 20, 20))
        my = hy0 + int(head * 0.7)
        if big:
            d.ellipse([cx - head // 8 + lean, my - head // 10, cx + head // 8 + lean, my + head // 8], fill=(40, 10, 10))
        elif shot.get("emotion") in ("angry", "annoyed", "strict", "upset", "worried"):
            d.line([hx0 + head // 3, my + 6, hx0 + 2 * head // 3, my - 2], fill=(20, 20, 20), width=6)
        else:
            d.arc([hx0 + head // 4, my - head // 6, hx0 + 3 * head // 4, my + head // 8], 10, 170, fill=(20, 20, 20),
                  width=6)
    else:
        d.rectangle([W * 0.2, H * 0.35, W * 0.8, H * 0.62], fill=_color(seed, 6), outline=(0, 0, 0), width=5)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    Path(out_path).write_bytes(buf.getvalue())
    return Path(out_path)


def generate(shot, character, setting, out_path, rules, video_seed, extra_safety=""):
    """Returns (path, source) where source is 'pollinations' or 'offline'."""
    seed = (char_seed(character.get("look") or setting) + video_seed % 97) % 1_000_000
    prompt = shot_prompt(shot, character, setting, extra_safety)
    if rules.get("studio", {}).get("image_source", "pollinations") == "pollinations" and _budget["fails"] < 2 \
            and budget_left() > 8:
        try:
            path = pollinations(prompt, seed, out_path, rules)
            _budget["fails"] = 0
            return path, "pollinations"
        except Exception as exc:
            _budget["fails"] += 1
            log.warning("%s -> offline renderer", exc)
    w, h = int(rules.get("studio", {}).get("image_width", 768)), int(rules.get("studio", {}).get("image_height", 1344))
    return offline_image(shot, character, setting, out_path, seed + char_seed(shot.get("line", "")) % 97,
                         (w, h)), "offline"
