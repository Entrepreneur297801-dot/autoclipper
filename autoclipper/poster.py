"""Auto-poster for YouTube Shorts, TikTok and Instagram Reels (official free APIs only).

Honest limits of the free APIs (none of them cost money, but each has rules):
  * YouTube Data API v3: an upload costs 1,600 of the free 10,000 daily quota units, so at most 6 uploads a day
    per Google Cloud project (3-4 a day is the plan). Videos uploaded by a Google Cloud project that has not passed
    Google's free API compliance audit are locked to PRIVATE. Until your project is audited, uploads arrive as
    private videos that you make public in YouTube Studio with one click.
  * TikTok Content Posting API: needs a TikTok developer app with the video.upload (inbox mode) or video.publish
    (direct mode) scope. Until TikTok audits the app, direct posts can only be private (SELF_ONLY). The default
    "inbox" mode sends the video to your TikTok inbox as a draft and you tap Post in the app, which keeps it public.
  * Instagram Graph API (Instagram Login): needs an Instagram Professional account (Business or Creator). Reels
    are uploaded directly from the runner (resumable upload), so your private clip storage never has to be public.
    Limit: 50 API posts per 24 hours.
Every post's title or caption carries the clip tag (#AC123) so stats_sync.py can match views and retention.
"""
import json
import math
import os
import re
import time
from pathlib import Path

import requests

from common import (CLIP_WORK_DIR, get_channel_setting, get_logger, get_setting, jload, load_rules, log_event,
                    set_channel_setting)

log = get_logger("poster")
TIMEOUT = 60


class NotConfigured(Exception):
    """The platform has no keys for this channel; the target waits instead of failing."""


class QuotaError(Exception):
    """The platform's free daily quota is used up; retry on the next day."""


# ---------------------------------------------------------------- titles & captions
def _hook_from_transcript(text, n=8):
    words = [w for w in re.split(r"\s+", text or "") if w and "*" not in w]
    hook = " ".join(words[:n]).strip(" ,.!?")
    return (hook[:60] + "…") if len(hook) > 60 else hook


def _llm_title(clip, platform, rules):
    """Optional free Groq/Gemini title. Returns (title, description) or None."""
    if not rules.get("poster", {}).get("use_llm_titles", True):
        return None
    studio = jload(clip.get("studio"), {}) if isinstance(clip.get("studio"), str) else (clip.get("studio") or {})
    context = (f"Kind: {clip.get('kind') or 'stream'} clip. Streamer: {clip.get('streamer') or '-'}. "
               f"Story title: {studio.get('title') or '-'}. Transcript: {(clip.get('transcript') or '')[:600]}")
    system = ("You write short-form video titles. Return JSON {\"title\": str, \"description\": str}. Title: max 70 "
              "characters, curiosity-driven but truthful, family friendly, no profanity, no religious mockery, no "
              "romance, no gambling, no alcohol, no music references. Description: one sentence. No hashtags.")
    key = get_setting("groq_api_key")
    try:
        if key:
            r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=45,
                              headers={"Authorization": f"Bearer {key}"},
                              json={"model": rules["prompt"].get("groq_model", "llama-3.3-70b-versatile"),
                                    "temperature": 0.7, "response_format": {"type": "json_object"},
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": context}]})
            r.raise_for_status()
            d = json.loads(r.json()["choices"][0]["message"]["content"])
            return str(d.get("title", ""))[:90], str(d.get("description", ""))[:300]
        key = get_setting("gemini_api_key")
        if key:
            model = rules["prompt"].get("gemini_model", "gemini-2.5-flash")
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              timeout=45, headers={"x-goog-api-key": key},
                              json={"systemInstruction": {"parts": [{"text": system}]},
                                    "contents": [{"role": "user", "parts": [{"text": context}]}],
                                    "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"}})
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            d = json.loads("".join(p.get("text", "") for p in parts))
            return str(d.get("title", ""))[:90], str(d.get("description", ""))[:300]
    except Exception as exc:
        log.warning("LLM title failed, using the template: %s", exc)
    return None


def metadata(clip, platform, rules):
    from halal_gatekeeper import find_mutes

    p = rules.get("poster", {})
    prefix = rules["editor"].get("clip_tag_prefix", "AC")
    tag = f"#{prefix}{clip['id']}"
    studio = jload(clip.get("studio"), {}) if isinstance(clip.get("studio"), str) else (clip.get("studio") or {})
    kind = clip.get("kind") or "stream"
    llm = _llm_title(clip, platform, rules)
    if kind == "studio":
        title = (llm[0] if llm and llm[0] else studio.get("title")) or "Roblox story gone wrong"
        desc = (llm[1] if llm and llm[1] else studio.get("logline")) or "A funny animated Roblox story."
        hashtags = p.get("studio_hashtags", [])
    else:
        hook = _hook_from_transcript(clip.get("transcript")) or "This moment"
        title = (llm[0] if llm and llm[0] else p.get("title_template", "{hook} | {streamer} #Shorts").format(
            hook=hook, streamer=clip.get("streamer") or "", platform=clip.get("platform_label") or ""))
        credit = f"Clip from {clip.get('streamer')}'s live stream on {clip.get('platform_label') or 'stream'}."
        desc = ((llm[1] + " ") if llm and llm[1] else "") + credit
        hashtags = p.get("hashtags", []) + ([f"#{re.sub(r'[^A-Za-z0-9]', '', clip['streamer'])}"]
                                            if clip.get("streamer") else [])
    words = [{"w": w, "s": i, "e": i + 0.5, "p": 1.0} for i, w in enumerate(re.split(r"\s+", f"{title} {desc}"))]
    if find_mutes(words, rules):  # never post a title that the Halal word filter would mute
        title = studio.get("title") or f"{clip.get('streamer') or 'Funny'} moment"
        desc = "Funny moment."
    if platform == "youtube" and "#shorts" not in (title + " ".join(hashtags)).lower():
        hashtags = hashtags + ["#Shorts"]
    title = title.replace("<", "").replace(">", "")[:95]
    description = f"{desc}\n\n{' '.join(dict.fromkeys(hashtags))} {tag}".strip()
    caption = f"{title}\n\n{' '.join(dict.fromkeys(hashtags))} {tag}"[:2100]
    return {"title": title, "description": description[:4900], "caption": caption, "tag": tag,
            "tags": [h.lstrip("#") for h in hashtags][:15]}


# ---------------------------------------------------------------- media preparation
def prepare_video(clip, rules):
    """Download the clean final clip and mix in the chosen sound variant (1-5)."""
    import sound_mixer
    import storage

    work = CLIP_WORK_DIR / f"post_{clip['id']}"
    work.mkdir(parents=True, exist_ok=True)
    video = storage.download(clip["final_url"], work / "final.mp4")
    variants = jload(clip.get("sfx_variants"), []) if isinstance(clip.get("sfx_variants"), str) \
        else (clip.get("sfx_variants") or [])
    k = int(clip.get("sound_variant") or rules["sfx"].get("default_variant", 1))
    chosen = next((v for v in variants if int(v.get("n", 0)) == k and v.get("url")), None)
    if not chosen or not rules["sfx"].get("enabled", True):
        return video, work
    sfx = storage.download(chosen["url"], work / "sfx.m4a")
    return sound_mixer.mix_into_video(video, sfx, work / "upload.mp4", rules), work


# ---------------------------------------------------------------- YouTube
def youtube_token(channel):
    cid, secret, refresh = (get_channel_setting(channel, "youtube_client_id"),
                            get_channel_setting(channel, "youtube_client_secret"),
                            get_channel_setting(channel, "youtube_refresh_token"))
    if not (cid and secret and refresh):
        raise NotConfigured("YouTube needs youtube_client_id, youtube_client_secret and a youtube_refresh_token with "
                            "the youtube.upload scope (run update_phase2.py --youtube-auth)")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=TIMEOUT, data={
        "client_id": cid, "client_secret": secret, "refresh_token": refresh, "grant_type": "refresh_token"})
    if r.status_code in (400, 401):
        raise NotConfigured(f"YouTube refresh token rejected: {r.text[:200]}")
    r.raise_for_status()
    return r.json()["access_token"]


def post_youtube(path, meta, channel, rules):
    token = youtube_token(channel)
    privacy = rules.get("poster", {}).get("youtube_privacy", "public")
    body = {"snippet": {"title": meta["title"][:100], "description": meta["description"], "tags": meta["tags"],
                        "categoryId": "23"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True}}
    size = os.path.getsize(path)
    r = requests.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                      timeout=TIMEOUT, json=body,
                      headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                               "X-Upload-Content-Length": str(size)})
    if r.status_code == 403 and "quota" in r.text.lower():
        raise QuotaError("YouTube daily upload quota used up")
    r.raise_for_status()
    loc = r.headers["Location"]
    with open(path, "rb") as fh:
        up = requests.put(loc, data=fh, timeout=1800, headers={"Authorization": f"Bearer {token}",
                                                               "Content-Type": "video/mp4"})
    if up.status_code == 403 and "quota" in up.text.lower():
        raise QuotaError("YouTube daily upload quota used up")
    up.raise_for_status()
    v = up.json()
    status = (v.get("status") or {}).get("privacyStatus", privacy)
    return {"id": v["id"], "url": f"https://youtube.com/shorts/{v['id']}", "privacy": status,
            "note": "Google locked this upload to private: your Cloud project needs the free API audit"
            if status == "private" and privacy != "private" else None}


# ---------------------------------------------------------------- TikTok
def tiktok_token(channel):
    token = get_channel_setting(channel, "tiktok_access_token")
    ck, cs, rt = (get_channel_setting(channel, "tiktok_client_key"), get_channel_setting(channel, "tiktok_client_secret"),
                  get_channel_setting(channel, "tiktok_refresh_token"))
    if ck and cs and rt:
        r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", timeout=TIMEOUT,
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          data={"client_key": ck, "client_secret": cs, "grant_type": "refresh_token",
                                "refresh_token": rt})
        if r.ok and r.json().get("access_token"):
            d = r.json()
            token = d["access_token"]
            set_channel_setting(channel, "tiktok_access_token", token)
            if d.get("refresh_token") and d["refresh_token"] != rt:
                set_channel_setting(channel, "tiktok_refresh_token", d["refresh_token"])
    if not token:
        raise NotConfigured("TikTok needs an access token (plus client key/secret and refresh token to renew it)")
    return token


def _tt(token, path, body):
    r = requests.post(f"https://open.tiktokapis.com{path}", json=body, timeout=TIMEOUT,
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"})
    data = r.json() if r.content else {}
    err = (data.get("error") or {})
    if err.get("code") not in (None, "ok"):
        if err.get("code") in ("spam_risk_too_many_posts", "rate_limit_exceeded"):
            raise QuotaError(f"TikTok: {err.get('message')}")
        if err.get("code") in ("access_token_invalid", "scope_not_authorized", "unaudited_client_can_only_post_to_"
                                                                                 "private_accounts"):
            raise NotConfigured(f"TikTok: {err.get('code')}: {err.get('message')}")
        raise RuntimeError(f"TikTok {path}: {err.get('code')}: {err.get('message')}")
    r.raise_for_status()
    return data.get("data") or {}


def post_tiktok(path, meta, channel, rules):
    token = tiktok_token(channel)
    mode = rules.get("poster", {}).get("tiktok_mode", "inbox")
    size = os.path.getsize(path)
    if size <= 64 * 1024 * 1024:
        chunk, total = size, 1
    else:
        chunk = 10 * 1024 * 1024
        total = size // chunk
    source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": total}
    privacy = None
    if mode == "direct":
        info = _tt(token, "/v2/post/publish/creator_info/query/", {})
        options = info.get("privacy_level_options") or ["SELF_ONLY"]
        privacy = "PUBLIC_TO_EVERYONE" if "PUBLIC_TO_EVERYONE" in options else options[0]
        data = _tt(token, "/v2/post/publish/video/init/", {
            "post_info": {"title": meta["caption"][:2100], "privacy_level": privacy, "disable_comment": False,
                          "disable_duet": False, "disable_stitch": False, "video_cover_timestamp_ms": 1000,
                          "is_aigc": (meta.get("kind") == "studio")},
            "source_info": source})
    else:
        data = _tt(token, "/v2/post/publish/inbox/video/init/", {"source_info": source})
    upload_url, publish_id = data["upload_url"], data["publish_id"]
    with open(path, "rb") as fh:
        for i in range(total):
            start = i * chunk
            end = size - 1 if i == total - 1 else start + chunk - 1
            fh.seek(start)
            part = fh.read(end - start + 1)
            r = requests.put(upload_url, data=part, timeout=900, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(part)),
                "Content-Range": f"bytes {start}-{end}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"TikTok chunk upload failed: {r.status_code} {r.text[:200]}")
    status = {}
    for _ in range(20):
        time.sleep(6)
        status = _tt(token, "/v2/post/publish/status/fetch/", {"publish_id": publish_id})
        if status.get("status") in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX", "FAILED"):
            break
    if status.get("status") == "FAILED":
        raise RuntimeError(f"TikTok processing failed: {status.get('fail_reason')}")
    ids = status.get("publicaly_available_post_id") or status.get("publicly_available_post_id") or []
    vid = str(ids[0]) if ids else publish_id
    return {"id": vid, "url": f"https://www.tiktok.com/video/{ids[0]}" if ids else None,
            "privacy": privacy or "inbox_draft", "note": f"Sent to your TikTok inbox: open TikTok, paste "
            f"'{meta['caption'][:150]}' as the caption (it contains {meta['tag']} for stats) and tap Post"
            if mode != "direct" else ("TikTok allows only private posts until your app is audited"
                                      if privacy == "SELF_ONLY" else None)}


# ---------------------------------------------------------------- Instagram
def instagram_token(channel):
    token = get_channel_setting(channel, "instagram_access_token")
    if not token:
        raise NotConfigured("Instagram needs a long-lived Instagram Login access token of a Professional account")
    return token


def post_instagram(path, meta, channel, rules):
    token = instagram_token(channel)
    ver = rules.get("poster", {}).get("graph_version", "v23.0")
    base = f"https://graph.instagram.com/{ver}"
    me = requests.get(f"{base}/me", params={"fields": "user_id,username,account_type", "access_token": token},
                      timeout=TIMEOUT)
    if me.status_code in (400, 401, 403):
        raise NotConfigured(f"Instagram token rejected: {me.text[:200]}")
    me.raise_for_status()
    ig_id = me.json().get("user_id") or me.json().get("id")
    r = requests.post(f"{base}/{ig_id}/media", timeout=TIMEOUT, data={
        "media_type": "REELS", "upload_type": "resumable", "caption": meta["caption"], "share_to_feed": "true",
        "access_token": token})
    if r.status_code == 400 and "limit" in r.text.lower():
        raise QuotaError(f"Instagram: {r.text[:200]}")
    r.raise_for_status()
    container = r.json()["id"]
    upload_uri = r.json().get("uri") or f"https://rupload.facebook.com/ig-api-upload/{ver}/{container}"
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        up = requests.post(upload_uri, data=fh, timeout=1800, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)})
    if not up.ok:
        raise RuntimeError(f"Instagram upload failed: {up.status_code} {up.text[:200]}")
    for _ in range(40):
        time.sleep(8)
        st = requests.get(f"{base}/{container}", params={"fields": "status_code,status", "access_token": token},
                          timeout=TIMEOUT).json()
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing failed: {st.get('status')}")
    else:
        raise RuntimeError("Instagram is still processing after 5 minutes; will retry")
    pub = requests.post(f"{base}/{ig_id}/media_publish", data={"creation_id": container, "access_token": token},
                        timeout=TIMEOUT)
    if pub.status_code == 400 and "limit" in pub.text.lower():
        raise QuotaError(f"Instagram: {pub.text[:200]}")
    pub.raise_for_status()
    mid = pub.json()["id"]
    link = None
    try:
        link = requests.get(f"{base}/{mid}", params={"fields": "permalink", "access_token": token},
                            timeout=TIMEOUT).json().get("permalink")
    except Exception:
        pass
    return {"id": mid, "url": link, "privacy": "public", "note": None}


POSTERS = {"youtube": post_youtube, "tiktok": post_tiktok, "instagram": post_instagram}


def post_clip(clip, platform, rules=None, video=None):
    """Post one clip to one platform. Returns the result dict (raises NotConfigured / QuotaError / other)."""
    rules = rules or load_rules()
    if clip.get("status") != "approved":
        raise RuntimeError("only Halal-approved clips can be posted")
    tags = jload(clip.get("tags"), []) if isinstance(clip.get("tags"), str) else (clip.get("tags") or [])
    if "#Haram" in tags:
        raise RuntimeError("clip is tagged #Haram")
    meta = metadata(clip, platform, rules)
    meta["kind"] = clip.get("kind") or "stream"
    channel = clip.get("channel") or "main"
    res = POSTERS[platform](str(video), meta, channel, rules)
    res["title"] = meta["title"]
    log_event("poster", f"posted clip #{clip['id']} to {platform}: {res.get('url') or res.get('id')}")
    return res


def estimate_quota_left(platform, posted_today):
    """Free daily capacity per platform (used by the scheduler on top of rules.poster.max_posts_per_day)."""
    caps = {"youtube": 6, "tiktok": 15, "instagram": 50}
    return max(0, caps.get(platform, 4) - posted_today)


def cleanup(work):
    import shutil

    shutil.rmtree(work, ignore_errors=True)


def human_size(path):
    b = Path(path).stat().st_size
    return f"{b / 1e6:.1f} MB" if b >= 1e6 else f"{math.ceil(b / 1e3)} KB"
