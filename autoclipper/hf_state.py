"""Small JSON state files kept in your PRIVATE Hugging Face dataset (state/<name>.json), so learned data such as
ml_weights.json survives forever and never depends on the GitHub repo. A mirror copy is also written into the
repo's data/ folder so the dashboard can show it. If no dataset is configured, the repo copy is used alone."""
import copy
import json
import shutil
import tempfile
from pathlib import Path

from common import DATASET_REPO, REPO_DATA, get_logger, get_setting

log = get_logger("hf_state")


def enabled():
    return bool(DATASET_REPO and get_setting("hf_token"))


def _repo_copy(name):
    return REPO_DATA / name


def get_json(name, default):
    """Read state/<name> from the dataset, falling back to data/<name> in the repo, then to `default`."""
    if enabled():
        tmp = tempfile.mkdtemp(prefix="hfstate_")
        try:
            from huggingface_hub import hf_hub_download

            p = hf_hub_download(DATASET_REPO, f"state/{name}", repo_type="dataset", token=get_setting("hf_token"),
                                local_dir=tmp)
            return json.loads(Path(p).read_text(encoding="utf-8"))
        except Exception as exc:
            if "404" not in str(exc) and "EntryNotFound" not in exc.__class__.__name__:
                log.warning("could not read state/%s from the dataset: %s", name, exc)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    try:
        return json.loads(_repo_copy(name).read_text(encoding="utf-8"))
    except Exception:
        return copy.deepcopy(default)


def put_json(name, obj, message=None, mirror=True):
    """Write state/<name> to the dataset (and record the repo mirror for this run's commit)."""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    ok = False
    if enabled():
        try:
            from huggingface_hub import HfApi

            HfApi(token=get_setting("hf_token")).upload_file(
                path_or_fileobj=text.encode("utf-8"), path_in_repo=f"state/{name}", repo_id=DATASET_REPO,
                repo_type="dataset", commit_message=message or f"update {name}")
            ok = True
        except Exception as exc:
            log.warning("could not write state/%s to the dataset: %s", name, exc)
    if mirror:
        import jsonstore

        jsonstore.record_file(name, obj)
        _repo_copy(name).write_text(text + "\n", encoding="utf-8")
    return ok


def backup_repo_state():
    """Daily: copy the repo's small JSON state (rules, streamers, queue, allowlist, channels, studio niches,
    social stats) into the dataset under state/backup/, so nothing is lost even if the repo is deleted."""
    if not enabled():
        return 0
    from huggingface_hub import CommitOperationAdd, HfApi

    names = ["rules.json", "streamers.json", "allowlist.json", "channels.json", "social.json", "queue.json",
             "stats.json", "ml_summary.json", "studio/subniches.json", "studio/evolution.json", "baselines.json",
             "analyzer_runs.json", "prompt_log.json", "post_log.json", "dashboard_applied.json"]
    ops = []
    for n in names:
        p = REPO_DATA / n
        if p.exists():
            ops.append(CommitOperationAdd(path_in_repo=f"state/backup/{n}", path_or_fileobj=p.read_bytes()))
    # Phase 3: every clip's full record (one JSON pack) and the run summaries, so the whole system can be restored
    # onto another repo from the dataset alone (fix_phase3.py does this).
    for folder, pack in (("clips", "clips_pack.json"), ("runs", "runs_pack.json")):
        d = REPO_DATA / folder
        if d.exists():
            items = {}
            for f in sorted(d.glob("*.json")):
                try:
                    items[f.name] = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
            ops.append(CommitOperationAdd(path_in_repo=f"state/backup/{pack}",
                                          path_or_fileobj=json.dumps(items, ensure_ascii=False).encode("utf-8")))
    if ops:
        HfApi(token=get_setting("hf_token")).create_commit(DATASET_REPO, ops, repo_type="dataset",
                                                           commit_message="daily state backup")
    return len(ops)
