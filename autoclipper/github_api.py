"""Small GitHub REST helpers used inside Actions: release assets (clip storage fallback) and repository secrets
(to persist rotated TikTok/Instagram tokens)."""
import base64
import os
import time

import requests

API = "https://api.github.com"


def repo():
    r = os.environ.get("GITHUB_REPOSITORY", "")
    if not r:
        raise RuntimeError("GITHUB_REPOSITORY is not set (not running inside GitHub Actions?)")
    return r


def session(token=None):
    token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("AC_GH_PAT")
    if not token:
        raise RuntimeError("no GitHub token available")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                      "X-GitHub-Api-Version": "2022-11-28"})
    return s


def set_secret(name, value):
    from nacl import encoding, public

    s = session(os.environ.get("AC_GH_PAT"))
    k = s.get(f"{API}/repos/{repo()}/actions/secrets/public-key", timeout=30)
    k.raise_for_status()
    key = k.json()
    box = public.SealedBox(public.PublicKey(key["key"].encode(), encoding.Base64Encoder()))
    enc = base64.b64encode(box.encrypt(value.encode())).decode()
    r = s.put(f"{API}/repos/{repo()}/actions/secrets/{name}", json={"encrypted_value": enc, "key_id": key["key_id"]},
              timeout=30)
    r.raise_for_status()


def ensure_release(tag):
    s = session()
    r = s.get(f"{API}/repos/{repo()}/releases/tags/{tag}", timeout=30)
    if r.status_code == 200:
        return r.json()
    r = s.post(f"{API}/repos/{repo()}/releases", timeout=30, json={
        "tag_name": tag, "name": f"Auto-Clipper clips {tag}", "body": "Approved clips (managed automatically).",
        "draft": False, "prerelease": True})
    r.raise_for_status()
    return r.json()


def upload_asset(local_path, name, content_type):
    rel = ensure_release("clips-" + time.strftime("%Y-%m", time.gmtime()))
    s = session()
    for a in rel.get("assets", []):
        if a["name"] == name:
            s.delete(f"{API}/repos/{repo()}/releases/assets/{a['id']}", timeout=30)
    url = rel["upload_url"].split("{")[0]
    with open(local_path, "rb") as fh:
        r = s.post(url, params={"name": name}, data=fh, timeout=600, headers={"Content-Type": content_type})
    r.raise_for_status()
    return r.json()["browser_download_url"]


def find_asset(download_url):
    s = session()
    page = 1
    while True:
        r = s.get(f"{API}/repos/{repo()}/releases", params={"per_page": 50, "page": page}, timeout=30)
        r.raise_for_status()
        rels = r.json()
        if not rels:
            return None
        for rel in rels:
            for a in rel.get("assets", []):
                if a["browser_download_url"] == download_url:
                    return a
        page += 1


def delete_asset(download_url):
    a = find_asset(download_url)
    if a:
        session().delete(f"{API}/repos/{repo()}/releases/assets/{a['id']}", timeout=30)
        return True
    return False


def download_asset(download_url, dest):
    a = find_asset(download_url)
    if not a:
        raise RuntimeError(f"release asset not found: {download_url}")
    s = session()
    with s.get(a["url"], headers={"Accept": "application/octet-stream"}, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    return dest
