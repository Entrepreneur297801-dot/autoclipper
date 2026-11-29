"""Pull performance stats of YOUR posted clips from YouTube, TikTok and Instagram into SQLite.

Clips are matched to posts by the tag the dashboard shows for each clip (e.g. "#AC123") in the title,
description or caption, or by a manual link made in the dashboard.

* YouTube  : Data API v3 key + channel id -> views/likes/comments (free quota: 10,000 units/day).
             Average watch retention needs the YouTube Analytics API, which only accepts OAuth: add your
             OAuth client id/secret + refresh token (free Google Cloud project) in Settings.
* TikTok   : Display API (approved developer app + user access/refresh token) -> views/likes/comments/shares.
             TikTok's API does not expose retention.
* Instagram: Instagram API with Instagram Login (long-lived token) -> likes/comments + Reels insights
             (views, average watch time -> retention % against the clip duration).
"""
import json
import re
import sys
import time

import requests

from common import ex, get_logger, get_setting, init_db, load_rules, log_event, q1, set_setting

log = get_logger("stats")
TIMEOUT = 30


def clip_id_from_text(text, prefix):
    if not text:
        return None
    m = re.search(rf"#?{re.escape(prefix)}(\d{{1,12}})\b", text, re.I)
    if not m:
        return None
    cid = int(m.group(1))
    return cid if q1("SELECT id FROM clips WHERE id=?", (cid,)) else None


def clip_duration(clip_id):
    row = q1("SELECT traits FROM clips WHERE id=?", (clip_id,)) if clip_id else None
    if not row:
        return None
    try:
        return float(json.loads(row["traits"] or "{}").get("final_duration") or 0) or None
    except Exception:
        return None


def upsert(platform, vid, clip_id, title, url, views, likes, comments, shares, retention, avg_view, duration, published):
    existing = q1("SELECT clip_id, manual_link FROM social_videos WHERE platform=? AND video_id=?", (platform, vid))
    if existing and existing["manual_link"]:
        clip_id = existing["clip_id"]
    ex("INSERT INTO social_videos (platform, video_id, clip_id, title, url, views, likes, comments, shares, retention_pct, "
       "avg_view_seconds, duration, published_at, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
       "ON CONFLICT(platform, video_id) DO UPDATE SET clip_id=excluded.clip_id, title=excluded.title, url=excluded.url, "
       "views=excluded.views, likes=excluded.likes, comments=excluded.comments, shares=excluded.shares, "
       "retention_pct=COALESCE(excluded.retention_pct, social_videos.retention_pct), "
       "avg_view_seconds=COALESCE(excluded.avg_view_seconds, social_videos.avg_view_seconds), "
       "duration=excluded.duration, published_at=excluded.published_at, updated=excluded.updated",
       (platform, vid, clip_id, (title or "")[:300], url, views, likes, comments, shares, retention, avg_view, duration,
        published, time.time()))
    if clip_id:
        ex("UPDATE clips SET posted=1 WHERE id=?", (clip_id,))


# ---------------------------------------------------------------- YouTube
def youtube_access_token():
    cid, secret, refresh = (get_setting("youtube_client_id"), get_setting("youtube_client_secret"),
                            get_setting("youtube_refresh_token"))
    if not (cid and secret and refresh):
        return None
    r = requests.post("https://oauth2.googleapis.com/token", timeout=TIMEOUT, data={
        "client_id": cid, "client_secret": secret, "refresh_token": refresh, "grant_type": "refresh_token"})
    r.raise_for_status()
    return r.json()["access_token"]


def _iso_duration(s):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def sync_youtube(prefix):
    key = get_setting("youtube_api_key")
    channel = get_setting("youtube_channel_id")
    token = None
    try:
        token = youtube_access_token()
    except Exception as exc:
        log.warning("YouTube OAuth refresh failed: %s", exc)
    if not key and not token:
        return 0, "YouTube: no API key or OAuth configured"
    base = "https://www.googleapis.com/youtube/v3"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    auth = {} if token else {"key": key}
    params = dict(auth, part="contentDetails")
    if channel:
        params["id"] = channel
    elif token:
        params["mine"] = "true"
    else:
        return 0, "YouTube: set your channel id (starts with UC) or add OAuth"
    r = requests.get(f"{base}/channels", params=params, headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    items = r.json().get("items", [])
    if not items:
        return 0, "YouTube: channel not found"
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    channel_id = items[0]["id"]
    video_ids, page = [], None
    for _ in range(4):
        p = dict(auth, part="contentDetails", playlistId=uploads, maxResults=50)
        if page:
            p["pageToken"] = page
        r = requests.get(f"{base}/playlistItems", params=p, headers=headers, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        video_ids += [i["contentDetails"]["videoId"] for i in data.get("items", [])]
        page = data.get("nextPageToken")
        if not page:
            break
    retention = {}
    if token:
        try:
            r = requests.get("https://youtubeanalytics.googleapis.com/v2/reports", headers=headers, timeout=TIMEOUT,
                             params={"ids": f"channel=={channel_id}", "startDate": "2020-01-01",
                                     "endDate": time.strftime("%Y-%m-%d"), "metrics":
                                     "views,averageViewPercentage,averageViewDuration", "dimensions": "video",
                                     "sort": "-views", "maxResults": 200})
            r.raise_for_status()
            for row in r.json().get("rows", []):
                retention[row[0]] = (float(row[2]), float(row[3]))
        except Exception as exc:
            log.warning("YouTube Analytics failed: %s", exc)
    count = 0
    for i in range(0, len(video_ids), 50):
        r = requests.get(f"{base}/videos", headers=headers, timeout=TIMEOUT,
                         params=dict(auth, part="snippet,statistics,contentDetails", id=",".join(video_ids[i:i + 50])))
        r.raise_for_status()
        for v in r.json().get("items", []):
            sn, st = v.get("snippet", {}), v.get("statistics", {})
            text = f"{sn.get('title', '')}\n{sn.get('description', '')}\n{' '.join(sn.get('tags', []) or [])}"
            cid = clip_id_from_text(text, prefix)
            ret = retention.get(v["id"], (None, None))
            upsert("youtube", v["id"], cid, sn.get("title"), f"https://youtu.be/{v['id']}", int(st.get("viewCount", 0)),
                   int(st.get("likeCount", 0)), int(st.get("commentCount", 0)), 0, ret[0], ret[1],
                   _iso_duration(v.get("contentDetails", {}).get("duration")), sn.get("publishedAt"))
            count += 1
    return count, None


# ---------------------------------------------------------------- TikTok
def tiktok_token():
    token = get_setting("tiktok_access_token")
    ck, cs, rt = get_setting("tiktok_client_key"), get_setting("tiktok_client_secret"), get_setting("tiktok_refresh_token")
    expires = float(get_setting("tiktok_token_expires", "0") or 0)
    if ck and cs and rt and (not token or time.time() > expires - 600):
        r = requests.post("https://open.tiktokapis.com/v2/oauth/token/", timeout=TIMEOUT,
                          headers={"Content-Type": "application/x-www-form-urlencoded"},
                          data={"client_key": ck, "client_secret": cs, "grant_type": "refresh_token", "refresh_token": rt})
        r.raise_for_status()
        d = r.json()
        if d.get("access_token"):
            token = d["access_token"]
            set_setting("tiktok_access_token", token)
            set_setting("tiktok_refresh_token", d.get("refresh_token", rt))
            set_setting("tiktok_token_expires", str(time.time() + int(d.get("expires_in", 86400))))
    return token


def sync_tiktok(prefix):
    token = tiktok_token()
    if not token:
        return 0, "TikTok: no access token configured"
    fields = "id,title,video_description,duration,view_count,like_count,comment_count,share_count,create_time,share_url"
    cursor, count = None, 0
    for _ in range(10):
        body = {"max_count": 20}
        if cursor:
            body["cursor"] = cursor
        r = requests.post(f"https://open.tiktokapis.com/v2/video/list/?fields={fields}", json=body, timeout=TIMEOUT,
                          headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        data = r.json().get("data", {})
        for v in data.get("videos", []):
            text = f"{v.get('title', '')}\n{v.get('video_description', '')}"
            cid = clip_id_from_text(text, prefix)
            upsert("tiktok", v["id"], cid, v.get("title") or v.get("video_description"), v.get("share_url"),
                   int(v.get("view_count", 0)), int(v.get("like_count", 0)), int(v.get("comment_count", 0)),
                   int(v.get("share_count", 0)), None, None, v.get("duration"),
                   time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(v.get("create_time", 0)))))
            count += 1
        if not data.get("has_more"):
            break
        cursor = data.get("cursor")
    return count, None


# ---------------------------------------------------------------- Instagram
def instagram_token():
    token = get_setting("instagram_access_token")
    if not token:
        return None
    last = float(get_setting("instagram_token_refreshed_at", "0") or 0)
    if time.time() - last > 20 * 86400:
        try:
            r = requests.get("https://graph.instagram.com/refresh_access_token", timeout=TIMEOUT,
                             params={"grant_type": "ig_refresh_token", "access_token": token})
            if r.ok and r.json().get("access_token"):
                token = r.json()["access_token"]
                set_setting("instagram_access_token", token)
            set_setting("instagram_token_refreshed_at", str(time.time()))
        except Exception as exc:
            log.warning("Instagram token refresh failed: %s", exc)
    return token


def sync_instagram(prefix):
    token = instagram_token()
    if not token:
        return 0, "Instagram: no access token configured"
    url = "https://graph.instagram.com/me/media"
    params = {"fields": "id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count",
              "limit": 50, "access_token": token}
    count = 0
    for _ in range(4):
        r = requests.get(url, params=params, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        for m in data.get("data", []):
            if m.get("media_type") != "VIDEO":
                continue
            cid = clip_id_from_text(m.get("caption", ""), prefix)
            views, avg_ms, shares = None, None, 0
            try:
                ir = requests.get(f"https://graph.instagram.com/{m['id']}/insights", timeout=TIMEOUT, params={
                    "metric": "views,shares,ig_reels_avg_watch_time", "access_token": token})
                if ir.ok:
                    for metric in ir.json().get("data", []):
                        val = (metric.get("values") or [{}])[0].get("value")
                        if metric["name"] == "views":
                            views = val
                        elif metric["name"] == "shares":
                            shares = val or 0
                        elif metric["name"] == "ig_reels_avg_watch_time":
                            avg_ms = val
            except Exception as exc:
                log.warning("Instagram insights failed for %s: %s", m["id"], exc)
            dur = clip_duration(cid)
            avg_s = (avg_ms / 1000.0) if avg_ms else None
            retention = round(min(100.0, 100.0 * avg_s / dur), 1) if (avg_s and dur) else None
            upsert("instagram", m["id"], cid, (m.get("caption") or "")[:120], m.get("permalink"), int(views or 0),
                   int(m.get("like_count", 0)), int(m.get("comments_count", 0)), int(shares or 0), retention, avg_s, dur,
                   m.get("timestamp"))
            count += 1
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            break
        url, params = nxt, {}
    return count, None


def sync_all():
    init_db()
    prefix = load_rules()["editor"].get("clip_tag_prefix", "AC")
    summary = {}
    for name, fn in (("youtube", sync_youtube), ("tiktok", sync_tiktok), ("instagram", sync_instagram)):
        try:
            n, note = fn(prefix)
            summary[name] = {"synced": n, "note": note}
        except Exception as exc:
            log.warning("%s sync failed: %s", name, exc)
            summary[name] = {"synced": 0, "error": str(exc)[:300]}
    set_setting("stats_last_sync", json.dumps({"ts": time.time(), "summary": summary}))
    log_event("stats", "social stats sync: " + json.dumps(summary))
    return summary


if __name__ == "__main__":
    print(json.dumps(sync_all(), indent=2))
    sys.exit(0)
