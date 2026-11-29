"""Cheap liveness pre-check (requests only) so a scheduled run exits in ~1 minute when nobody is live,
before spending Actions minutes on installing PyTorch/Whisper/Demucs/Qwen3-VL."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import init_db, load_rules, load_streamers  # noqa: E402
import watcher  # noqa: E402


def main():
    init_db()
    rules = load_rules()
    streamers = [s for s in load_streamers() if s.get("enabled", True)
                 and float(rules.get("streamer_weights", {}).get(s["name"], 1.0)) > 0]
    status = watcher.Watcher().check_all(streamers, rules)
    live = sorted(name for name, plats in status.items() if plats)
    print(json.dumps({"live": live}, indent=1))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"live={'true' if live else 'false'}\n")
            fh.write(f"names={', '.join(live)}\n")


if __name__ == "__main__":
    main()
