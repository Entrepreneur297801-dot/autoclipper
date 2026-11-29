"""Clip storage: a private Hugging Face Dataset (default, needs HF_TOKEN + AC_DATASET_REPO) or GitHub Releases."""
import os
import shutil
import tempfile
from pathlib import Path

from common import DATASET_REPO, get_logger, get_setting

log = get_logger("storage")
HF_PREFIX = "https://huggingface.co/datasets/"


def backend():
    if DATASET_REPO and get_setting("hf_token"):
        return "hf"
    if os.environ.get("GITHUB_REPOSITORY"):
        return "github"
    return "local"


def _hf_api():
    from huggingface_hub import HfApi

    return HfApi(token=get_setting("hf_token"))


def upload_many(items):
    """items: list of (local_path, remote_name, content_type). Returns {remote_name: url}."""
    b = backend()
    urls = {}
    if b == "hf":
        from huggingface_hub import CommitOperationAdd

        ops = [CommitOperationAdd(path_in_repo=name, path_or_fileobj=str(p)) for p, name, _ct in items]
        _hf_api().create_commit(DATASET_REPO, ops, commit_message="add clip files", repo_type="dataset")
        for _p, name, _ct in items:
            urls[name] = f"{HF_PREFIX}{DATASET_REPO}/resolve/main/{name}"
    elif b == "github":
        import github_api

        for p, name, ct in items:
            urls[name] = github_api.upload_asset(p, name.replace("/", "_"), ct)
    else:
        out = Path(os.environ.get("AC_LOCAL_STORAGE", "/tmp/ac-storage"))
        for p, name, _ct in items:
            dest = out / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            urls[name] = dest.as_uri()
    return urls


def _hf_path(url):
    prefix = f"{HF_PREFIX}{DATASET_REPO}/resolve/main/"
    return url[len(prefix):] if url and url.startswith(prefix) else None


def delete_many(urls):
    urls = [u for u in urls if u]
    if not urls:
        return 0
    hf_paths = [p for p in (_hf_path(u) for u in urls) if p]
    n = 0
    if hf_paths and backend() == "hf":
        from huggingface_hub import CommitOperationDelete

        api = _hf_api()
        existing = set(api.list_repo_files(DATASET_REPO, repo_type="dataset"))
        ops = [CommitOperationDelete(path_in_repo=p) for p in hf_paths if p in existing]
        if ops:
            api.create_commit(DATASET_REPO, ops, commit_message="expire clip files", repo_type="dataset")
            n += len(ops)
    for u in urls:
        if u.startswith("https://github.com/"):
            import github_api

            try:
                n += 1 if github_api.delete_asset(u) else 0
            except Exception as exc:
                log.warning("could not delete %s: %s", u, exc)
        elif u.startswith("file://"):
            Path(u[7:]).unlink(missing_ok=True)
            n += 1
    return n


def download(url, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    path = _hf_path(url)
    if path:
        from huggingface_hub import hf_hub_download

        tmp = tempfile.mkdtemp(prefix="dl_")
        p = hf_hub_download(DATASET_REPO, path, repo_type="dataset", token=get_setting("hf_token"), local_dir=tmp)
        shutil.move(p, dest)
        shutil.rmtree(tmp, ignore_errors=True)
        return dest
    if url.startswith("https://github.com/"):
        import github_api

        return Path(github_api.download_asset(url, dest))
    if url.startswith("file://"):
        shutil.copy2(url[7:], dest)
        return dest
    raise RuntimeError(f"unsupported storage url: {url}")
