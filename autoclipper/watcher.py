"""24/7 multi-platform live watcher and recorder.

* Every poll interval checks Twitch, Kick and YouTube liveness for every enabled streamer.
* Records up to `max_concurrent_recordings` live streamers (highest streamer weight first) with
  streamlink piped into ffmpeg, which stream-copies into rolling 5-minute MPEG-TS chunks (no transcoding,
  so 4 ARM cores can sustain many parallel recordings; the bottleneck is bandwidth and disk).
* Logs anonymous Twitch chat (read-only IRC, the same way the public web chat is read) per second so the
  detector can use chat velocity as a highlight signal.
"""
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time

import requests

from common import (CHUNK_DIR, ex, free_disk_gb, get_logger, get_setting, init_db, load_rules, load_streamers,
                    log_event, platform_label, q1, set_setting)

log = get_logger("watcher")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
TWITCH_WEB_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
STOP = threading.Event()


# ---------------------------------------------------------------- liveness checks
class TokenCache:
    def __init__(self):
        self.tokens = {}

    def get(self, name, fetch):
        tok, exp = self.tokens.get(name, (None, 0))
        if tok and time.time() < exp - 120:
            return tok
        tok, ttl = fetch()
        self.tokens[name] = (tok, time.time() + ttl)
        return tok


TOKENS = TokenCache()


def twitch_live(logins):
    """Return {login: info} for live logins. Uses official Helix API if credentials are set."""
    logins = [l for l in logins if l]
    if not logins:
        return {}
    cid, secret = get_setting("twitch_client_id"), get_setting("twitch_client_secret")
    live = {}
    if cid and secret:
        def fetch():
            r = requests.post("https://id.twitch.tv/oauth2/token", timeout=20, data={
                "client_id": cid, "client_secret": secret, "grant_type": "client_credentials"})
            r.raise_for_status()
            d = r.json()
            return d["access_token"], int(d.get("expires_in", 3600))

        token = TOKENS.get("twitch", fetch)
        for i in range(0, len(logins), 100):
            params = [("user_login", l) for l in logins[i:i + 100]]
            r = requests.get("https://api.twitch.tv/helix/streams", params=params, timeout=20,
                             headers={"Client-ID": cid, "Authorization": f"Bearer {token}"})
            r.raise_for_status()
            for s in r.json().get("data", []):
                if s.get("type") == "live":
                    live[s["user_login"].lower()] = {"title": s.get("title", ""), "viewers": s.get("viewer_count", 0)}
        return live
    query = "query($logins:[String!]){users(logins:$logins){login stream{id type title viewersCount}}}"
    r = requests.post("https://gql.twitch.tv/gql", timeout=20,
                      headers={"Client-ID": TWITCH_WEB_CLIENT_ID, "User-Agent": UA},
                      json={"query": query, "variables": {"logins": logins}})
    r.raise_for_status()
    users = ((r.json() or {}).get("data") or {}).get("users") or []
    for u in users:
        if u and u.get("stream") and u["stream"].get("type", "live") == "live":
            live[u["login"].lower()] = {"title": u["stream"].get("title") or "",
                                        "viewers": u["stream"].get("viewersCount") or 0}
    return live


_kick_fallback_last = {}


def kick_live(slugs, rules):
    slugs = [s for s in slugs if s]
    if not slugs:
        return {}
    live = {}
    cid, secret = get_setting("kick_client_id"), get_setting("kick_client_secret")
    if cid and secret:
        def fetch():
            r = requests.post("https://id.kick.com/oauth/token", timeout=20, data={
                "client_id": cid, "client_secret": secret, "grant_type": "client_credentials"})
            r.raise_for_status()
            d = r.json()
            return d["access_token"], int(d.get("expires_in", 3600))

        token = TOKENS.get("kick", fetch)
        params = [("slug", s) for s in slugs]
        r = requests.get("https://api.kick.com/public/v1/channels", params=params, timeout=20,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        r.raise_for_status()
        for ch in r.json().get("data", []):
            stream = ch.get("stream") or {}
            if stream.get("is_live"):
                live[(ch.get("slug") or "").lower()] = {"title": ch.get("stream_title", ""),
                                                        "viewers": stream.get("viewer_count", 0)}
        return live
    # Without official credentials: unofficial endpoint (often blocked by Cloudflare), then a slow streamlink probe.
    interval = int(rules["watcher"].get("kick_fallback_check_minutes", 5)) * 60
    for slug in slugs:
        try:
            r = requests.get(f"https://kick.com/api/v2/channels/{slug}/livestream", timeout=15,
                             headers={"User-Agent": UA, "Accept": "application/json"})
            if r.status_code == 200:
                data = (r.json() or {}).get("data")
                if data:
                    live[slug] = {"title": data.get("session_title", ""), "viewers": data.get("viewer_count", 0)}
                continue
        except Exception:
            pass
        last = _kick_fallback_last.get(slug, (0, False))
        if time.time() - last[0] < interval:
            if last[1]:
                live[slug] = {"title": "", "viewers": 0}
            continue
        try:
            p = subprocess.run(["streamlink", "--json", f"https://kick.com/{slug}"], capture_output=True, timeout=90)
            info = json.loads(p.stdout.decode() or "{}")
            is_live = bool(info.get("streams"))
        except Exception:
            is_live = False
        _kick_fallback_last[slug] = (time.time(), is_live)
        if is_live:
            live[slug] = {"title": "", "viewers": 0}
    return live


YT_CANON = re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"')


def youtube_live(handles):
    live = {}
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    session.cookies.set("SOCS", "CAI", domain=".youtube.com")
    session.cookies.set("CONSENT", "YES+cb", domain=".youtube.com")
    for handle in handles:
        if not handle:
            continue
        path = handle if handle.startswith(("@", "channel/", "c/", "user/")) else "@" + handle
        try:
            r = session.get(f"https://www.youtube.com/{path}/live", timeout=20)
            html = r.text
        except Exception:
            continue
        m = YT_CANON.search(html)
        if not m:
            continue
        if '"isLiveNow":true' in html or '"isLive":true' in html:
            title_m = re.search(r'<meta name="title" content="([^"]*)"', html)
            live[handle] = {"title": title_m.group(1) if title_m else "", "viewers": 0,
                            "url": f"https://www.youtube.com/watch?v={m.group(1)}"}
    return live


# ---------------------------------------------------------------- recording
def session_slug(streamer):
    return re.sub(r"[^A-Za-z0-9]+", "", streamer) or "streamer"


class Recorder:
    def __init__(self, streamer, platform, url, quality, chunk_seconds, channel_handle=""):
        self.streamer = streamer
        self.platform = platform
        self.url = url
        self.quality = quality
        self.chunk_seconds = chunk_seconds
        # The session id names the streamer and the platform. Phase 1 used only a timestamp, so two streamers whose
        # recordings started in the same second shared one session id and a clip could be cut from the other
        # streamer's chunks (wrong streamer on the clip). Chunk lookups now also filter by streamer.
        self.session_id = f"{session_slug(streamer)}-{platform}-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}"
        self.dir = CHUNK_DIR / session_slug(streamer) / self.session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "meta.json").write_text(json.dumps({
            "streamer": streamer, "platform": platform, "platform_label": platform_label(platform),
            "source_channel": channel_handle, "url": url, "session_id": self.session_id,
            "started": time.time()}), encoding="utf-8")
        self.proc = None
        self.started = 0.0
        self.log_fh = None

    def start(self):
        seg = self.dir / "%Y%m%d-%H%M%S.ts"
        extra = "--twitch-disable-ads --twitch-low-latency" if self.platform == "twitch" else ""
        cmd = (
            f"set -o pipefail; streamlink --stdout --retry-streams 10 --retry-max 3 --stream-segment-threads 2 "
            f"{extra} '{self.url}' '{self.quality}' 2>>'{self.dir}/streamlink.log' | "
            f"ffmpeg -nostdin -hide_banner -loglevel error -fflags +genpts+discardcorrupt -i pipe:0 "
            f"-map 0:v:0? -map 0:a:0? -c copy -f segment -segment_time {self.chunk_seconds} "
            f"-segment_format mpegts -reset_timestamps 1 -strftime 1 "
            f"-segment_list '{self.dir}/list.csv' -segment_list_type csv -segment_list_flags +live '{seg}' "
            f"2>>'{self.dir}/ffmpeg.log'"
        )
        self.log_fh = open(self.dir / "recorder.log", "ab")
        env = dict(os.environ, TZ="UTC")
        self.proc = subprocess.Popen(["bash", "-c", cmd], stdout=self.log_fh, stderr=self.log_fh,
                                     start_new_session=True, env=env)
        self.started = time.time()
        log.info("recording %s on %s -> %s (pid %s)", self.streamer, self.platform, self.dir, self.proc.pid)
        log_event("watcher", f"recording started: {self.streamer} ({self.platform})")

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGINT)
                self.proc.wait(timeout=25)
            except Exception:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        if self.log_fh:
            try:
                self.log_fh.close()
            except Exception:
                pass
        (self.dir / "ended").write_text(str(time.time()))
        log.info("recording stopped: %s", self.streamer)
        log_event("watcher", f"recording stopped: {self.streamer}")


# ---------------------------------------------------------------- twitch chat
class TwitchChat(threading.Thread):
    def __init__(self, streamer, login, hype_words):
        super().__init__(daemon=True)
        self.streamer = streamer
        self.login = login
        self.hype = [h.lower() for h in hype_words]
        self.stop_event = threading.Event()
        self.counts = {}
        self.lock = threading.Lock()

    def is_hype(self, text):
        t = text.lower()
        words = set(re.findall(r"[\w']+", t))
        for h in self.hype:
            if " " in h or not h.isalnum():
                if h in t:
                    return True
            elif h in words:
                return True
        return False

    def flush(self):
        with self.lock:
            items = list(self.counts.items())
            self.counts = {}
        for sec, (m, h) in items:
            ex("INSERT INTO chat_rate (streamer, sec, msgs, hype) VALUES (?,?,?,?) ON CONFLICT(streamer, sec) DO "
               "UPDATE SET msgs=msgs+excluded.msgs, hype=hype+excluded.hype", (self.streamer, sec, m, h))

    def run(self):
        backoff = 5
        while not self.stop_event.is_set() and not STOP.is_set():
            sock = None
            try:
                sock = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=30)
                nick = f"justinfan{int(time.time()) % 100000}"
                sock.sendall(f"NICK {nick}\r\nJOIN #{self.login}\r\n".encode())
                sock.settimeout(5)
                buf = b""
                last_flush = time.time()
                backoff = 5
                while not self.stop_event.is_set() and not STOP.is_set():
                    try:
                        data = sock.recv(65536)
                        if not data:
                            raise ConnectionError("chat socket closed")
                        buf += data
                    except socket.timeout:
                        pass
                    while b"\r\n" in buf:
                        line, buf = buf.split(b"\r\n", 1)
                        text = line.decode("utf-8", "replace")
                        if text.startswith("PING"):
                            sock.sendall(b"PONG :tmi.twitch.tv\r\n")
                        elif " PRIVMSG " in text:
                            rest = text.split(" PRIVMSG ", 1)[1]
                            msg = rest.split(" :", 1)[1] if " :" in rest else ""
                            sec = int(time.time())
                            with self.lock:
                                m, h = self.counts.get(sec, (0, 0))
                                self.counts[sec] = (m + 1, h + (1 if self.is_hype(msg) else 0))
                    if time.time() - last_flush > 10:
                        self.flush()
                        last_flush = time.time()
            except Exception as exc:
                log.warning("twitch chat %s: %s", self.login, exc)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)
            finally:
                try:
                    self.flush()
                except Exception:
                    pass
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass


# ---------------------------------------------------------------- rotating batches (Phase 3)
def batch_streamers(rules=None, now=None):
    """The streamers this run should check: a rotating batch of `watcher.batch_size` (default 5) out of all enabled
    streamers, moving to the next batch every `watcher.rotation_minutes` (default 60). With 18 streamers and hourly
    runs, every streamer is checked about every 4 hours, and no single job ever records more than 5 streams.
    AC_WATCH_BATCH (set by the precheck step) pins the batch for the whole job; "all" checks everyone.
    Returns (streamers, batch_index, batch_count)."""
    import math

    rules = rules or load_rules()
    w = rules.get("watcher", {})
    weights = rules.get("streamer_weights", {})
    pool = [s for s in load_streamers() if s.get("enabled", True) and float(weights.get(s["name"], 1.0)) > 0]
    size = max(1, int(w.get("batch_size", 5) or 5))
    if not pool:
        return [], 0, 0
    count = max(1, math.ceil(len(pool) / size))
    pinned = (os.environ.get("AC_WATCH_BATCH") or "").strip().lower()
    if pinned == "all":
        return pool, 0, 1
    if pinned.isdigit():
        idx = int(pinned) % count
    else:
        slot = int((now or time.time()) // (max(5, float(w.get("rotation_minutes", 60) or 60)) * 60))
        idx = slot % count
    return pool[idx * size:(idx + 1) * size], idx, count


# ---------------------------------------------------------------- main loop
class Watcher:
    def __init__(self):
        self.recorders = {}
        self.chats = {}
        self.fail_counts = {}
        self.cooldown_until = {}

    def platform_url(self, platform, streamer, info):
        if platform == "twitch":
            return f"https://www.twitch.tv/{streamer['twitch']}"
        if platform == "kick":
            return f"https://kick.com/{streamer['kick']}"
        return info.get("url") or f"https://www.youtube.com/{streamer['youtube']}/live"

    def check_all(self, streamers, rules):
        results = {s["name"]: {} for s in streamers}
        checks = [
            ("twitch", lambda: twitch_live([s["twitch"] for s in streamers]), "twitch"),
            ("kick", lambda: kick_live([s["kick"] for s in streamers], rules), "kick"),
            ("youtube", lambda: youtube_live([s["youtube"] for s in streamers]), "youtube"),
        ]
        for platform, fn, key in checks:
            try:
                live = fn()
            except Exception as exc:
                log.warning("%s liveness check failed: %s", platform, exc)
                continue
            for s in streamers:
                handle = s.get(key, "")
                if not handle:
                    continue
                info = live.get(handle.lower()) or live.get(handle)
                if info:
                    results[s["name"]][platform] = info
        return results

    def tick(self):
        rules = load_rules()
        w = rules["watcher"]
        weights = rules.get("streamer_weights", {})
        streamers, _idx, _n = batch_streamers(rules)
        status = self.check_all(streamers, rules)
        now = time.time()
        live_list = []
        for s in streamers:
            plats = status.get(s["name"], {})
            chosen = None
            for p in w.get("platform_priority", ["twitch", "kick", "youtube"]):
                if p in plats:
                    chosen = p
                    break
            if chosen:
                live_list.append((s, chosen, plats[chosen], list(plats.keys())))
            else:
                row = q1("SELECT name FROM streamer_status WHERE name=?", (s["name"],))
                if row:
                    ex("UPDATE streamer_status SET live=0, recording=0, last_checked=?, live_platforms='[]' WHERE name=?",
                       (now, s["name"]))
                else:
                    ex("INSERT INTO streamer_status (name, live, recording, last_checked, live_platforms) "
                       "VALUES (?,0,0,?,'[]')", (s["name"], now))
        live_list.sort(key=lambda t: float(weights.get(t[0]["name"], 1.0)), reverse=True)
        max_rec = int(w.get("max_concurrent_recordings", 8))
        disk_ok = free_disk_gb() >= float(w.get("min_free_disk_gb", 12))
        if not disk_ok:
            log.warning("free disk below threshold: not starting new recordings")
            log_event("watcher", "low disk space: new recordings paused", "warning")
        wanted = {}
        for s, plat, info, plats in live_list:
            if len(wanted) < max_rec:
                wanted[s["name"]] = (s, plat, info)
            ex("INSERT INTO streamer_status (name, platform, live, title, viewers, url, live_platforms, last_checked, "
               "last_live) VALUES (?,?,1,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET platform=excluded.platform, live=1, "
               "title=excluded.title, viewers=excluded.viewers, url=excluded.url, live_platforms=excluded.live_platforms, "
               "last_checked=excluded.last_checked, last_live=excluded.last_live",
               (s["name"], plat, info.get("title", ""), int(info.get("viewers") or 0),
                self.platform_url(plat, s, info), json.dumps(plats), now, now))
        # stop recorders no longer wanted
        for name in list(self.recorders):
            rec = self.recorders[name]
            if name not in wanted or not rec.alive():
                if not rec.alive() and name in wanted:
                    if time.time() - rec.started < 120:
                        self.fail_counts[name] = self.fail_counts.get(name, 0) + 1
                    else:
                        self.fail_counts[name] = 0
                    if self.fail_counts[name] >= 5:
                        self.cooldown_until[name] = time.time() + 1800
                        self.fail_counts[name] = 0
                        log_event("watcher", f"recorder for {name} keeps failing; pausing 30 min", "warning")
                    log.warning("recorder for %s exited; will restart", name)
                rec.stop()
                del self.recorders[name]
                ex("UPDATE streamer_status SET recording=0, pid=NULL WHERE name=?", (name,))
        # start wanted recorders
        for name, (s, plat, info) in wanted.items():
            if name in self.recorders:
                continue
            if not disk_ok:
                continue
            if self.cooldown_until.get(name, 0) > now:
                ex("UPDATE streamer_status SET last_error=? WHERE name=?",
                   ("recorder keeps failing (paused 30 min); check streamlink.log in the chunk folder", name))
                continue
            rec = Recorder(name, plat, self.platform_url(plat, s, info), w.get("quality", "best"),
                           int(w.get("chunk_seconds", 300)), s.get(plat, ""))
            try:
                rec.start()
                self.recorders[name] = rec
                ex("UPDATE streamer_status SET recording=1, pid=?, last_error=NULL WHERE name=?", (rec.proc.pid, name))
            except Exception as exc:
                log.error("failed to start recorder for %s: %s", name, exc)
                ex("UPDATE streamer_status SET last_error=? WHERE name=?", (str(exc)[:300], name))
        # twitch chat loggers for every live twitch streamer that is being recorded on twitch
        hype = rules["detector"].get("hype_keywords", [])
        want_chat = {name: s["twitch"] for name, (s, plat, _i) in wanted.items() if plat == "twitch" and s.get("twitch")}
        for name in list(self.chats):
            if name not in want_chat:
                self.chats[name].stop_event.set()
                del self.chats[name]
        for name, login in want_chat.items():
            if name not in self.chats or not self.chats[name].is_alive():
                t = TwitchChat(name, login, hype)
                t.start()
                self.chats[name] = t
        ex("DELETE FROM chat_rate WHERE sec < ?", (int(now) - 3 * 86400,))
        set_setting("watcher_heartbeat", str(now))

    def shutdown(self):
        STOP.set()
        for rec in self.recorders.values():
            rec.stop()
        for c in self.chats.values():
            c.stop_event.set()


def run_forever():
    init_db()
    w = Watcher()

    def handle(_sig, _frm):
        log.info("shutdown requested")
        w.shutdown()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    log.info("watcher started")
    while not STOP.is_set():
        started = time.time()
        try:
            w.tick()
        except Exception as exc:
            log.exception("watcher tick failed: %s", exc)
        poll = int(load_rules()["watcher"].get("poll_seconds", 60))
        STOP.wait(max(5, poll - (time.time() - started)))
    w.shutdown()


if __name__ == "__main__":
    run_forever()
