"""Halal frame inspection with Qwen3-VL running on the GitHub runner's CPU (no GPU, no paid API).

Frames are tiled into grids (3x3 by default) so a 40-second clip needs about 5 model calls instead of 40.
Uses bfloat16 when the runner has less than 12 GB RAM (private-repo runners), float32 otherwise."""
import json
import math
import os
import re
import threading
import time

from common import CPU_THREADS, get_logger

log = get_logger("vision")
_model = {"name": None, "model": None, "processor": None}
_lock = threading.Lock()


def _ram_gb():
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9
    except Exception:
        return 16.0


def load(name):
    import torch
    from transformers import AutoModelForImageTextToText, AutoProcessor

    with _lock:
        if _model["model"] is None or _model["name"] != name:
            torch.set_num_threads(CPU_THREADS)
            dtype = torch.float32 if _ram_gb() >= 12 else torch.bfloat16
            started = time.time()
            proc = AutoProcessor.from_pretrained(name)
            try:
                proc.tokenizer.padding_side = "left"
            except Exception:
                pass
            model = AutoModelForImageTextToText.from_pretrained(name, dtype=dtype)
            model.eval()
            _model.update({"name": name, "model": model, "processor": proc})
            log.info("loaded %s (%s) in %.0fs", name, dtype, time.time() - started)
        return _model["model"], _model["processor"]


def make_grid(images, cols, tile=336):
    from PIL import Image

    rows = int(math.ceil(len(images) / cols))
    grid = Image.new("RGB", (cols * tile, rows * tile), (0, 0, 0))
    for i, img in enumerate(images):
        im = img.copy()
        im.thumbnail((tile, tile))
        grid.paste(im, ((i % cols) * tile + (tile - im.width) // 2, (i // cols) * tile + (tile - im.height) // 2))
    return grid


def build_prompt(categories, n_tiles):
    lines = [f'- "{k}": {v}' for k, v in categories.items()]
    keys = ", ".join(f'"{k}": []' for k in categories)
    if n_tiles > 1:
        intro = (f"This image is a grid of {n_tiles} video frames, numbered 1 to {n_tiles} from left to right, top to "
                 "bottom. Inspect every frame carefully, including small details, backgrounds, overlays and webcams.")
        ask = "For each category, list the numbers of the frames that clearly contain it."
    else:
        intro = "This image is one video frame from a live stream. Inspect it carefully, including webcam and overlays."
        ask = "For each category, answer [1] if the frame clearly contains it, otherwise []."
    return (f"{intro}\nCategories:\n" + "\n".join(lines) + f"\n{ask}\n"
            "Normal gameplay, fully clothed people, cartoon violence without realistic gore and ordinary rooms are NOT "
            f"violations.\nReply with only one JSON object exactly in this form: {{{keys}}}")


def parse_answer(text, categories, n_tiles):
    result = {k: [] for k in categories}
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return result, False
    try:
        data = json.loads(m.group(0))
    except Exception:
        try:
            data = json.loads(m.group(0).replace("'", '"'))
        except Exception:
            return result, False
    for k in categories:
        v = data.get(k, [])
        if isinstance(v, bool):
            v = list(range(1, n_tiles + 1)) if v else []
        if isinstance(v, (int, float)):
            v = [int(v)]
        if not isinstance(v, list):
            v = []
        clean = set()
        for item in v:
            try:
                idx = int(item)
            except Exception:
                continue
            if 1 <= idx <= n_tiles:
                clean.add(idx)
        result[k] = sorted(clean)
    return result, True


def inspect(frame_paths, categories, grid_opt="auto", model_name="Qwen/Qwen3-VL-2B-Instruct"):
    import torch
    from PIL import Image

    started = time.time()
    model, proc = load(model_name)
    images = []
    for p in frame_paths:
        img = Image.open(p).convert("RGB")
        img.thumbnail((640, 640))
        images.append(img)
    grid = 3 if str(grid_opt) == "auto" else max(1, min(4, int(grid_opt)))
    per = grid * grid
    frames = [{k: False for k in categories} for _ in images]
    failures, units, raw = 0, 0, []
    for start in range(0, len(images), per):
        group = images[start:start + per]
        if grid == 1 or len(group) == 1:
            batch = [(img, build_prompt(categories, 1), [start + j]) for j, img in enumerate(group)]
        else:
            batch = [(make_grid(group, grid), build_prompt(categories, len(group)), list(range(start, start + len(group))))]
        for img, prompt, ids in batch:
            units += 1
            msgs = [{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": prompt}]}]
            inputs = proc.apply_chat_template(msgs, tokenize=True, add_generation_prompt=True, return_dict=True,
                                              return_tensors="pt")
            with torch.no_grad():
                out = model.generate(**inputs, max_new_tokens=40 + 12 * len(categories) + 6 * len(ids),
                                     do_sample=False)
            text = proc.batch_decode(out[:, inputs["input_ids"].shape[1]:], skip_special_tokens=True)[0]
            raw.append(text.strip()[:300])
            parsed, ok = parse_answer(text, categories, len(ids))
            if not ok:
                failures += 1
            for cat, tiles in parsed.items():
                for t in tiles:
                    frames[ids[t - 1]][cat] = True
    return {"frames": frames, "counts": {k: sum(1 for f in frames if f[k]) for k in categories},
            "n_frames": len(images), "grid": grid, "parse_failures": failures, "units": units, "raw": raw[:10],
            "model": model_name, "device": "github-runner-cpu", "elapsed_s": round(time.time() - started, 1)}
