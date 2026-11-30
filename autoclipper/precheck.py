"""Cheap liveness pre-check (requests only) so a scheduled run exits in ~1 minute when nobody is live,
before spending Actions minutes on installing PyTorch/Whisper/Demucs/Qwen3-VL."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import init_db, load_rules  # noqa: E402
import watcher  # noqa: E402


def main():
    init_db()
    rules = load_rules()
    streamers, idx, count = watcher.batch_streamers(rules)
    status = watcher.Watcher().check_all(streamers, rules)
    live = sorted(name for name, plats in status.items() if plats)
    print(json.dumps({"batch": f"{idx + 1}/{count}", "checked": [s["name"] for s in streamers], "live": live},
                     indent=1))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"live={'true' if live else 'false'}\n")
            fh.write(f"names={', '.join(live)}\n")
            fh.write(f"batch={idx + 1}/{count}\n")
    env = os.environ.get("GITHUB_ENV")
    if env and not (os.environ.get("AC_WATCH_BATCH") or "").strip():
        with open(env, "a") as fh:
            fh.write(f"AC_WATCH_BATCH={idx}\n")


if __name__ == "__main__":
    main()
