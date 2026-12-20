"""Pulse — a local YouTube / YouTube Music downloader with personal suggestions.

Run:  ./run.sh   (or: .venv/bin/python server.py)  then open http://localhost:8765
"""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, abort
import yt_dlp
from ytmusicapi import YTMusic, setup as ytm_setup
from requests.structures import CaseInsensitiveDict
from concurrent.futures import ThreadPoolExecutor

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PULSE_DATA_DIR") or APP_DIR / "data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
AUTH_FILE = DATA_DIR / "browser.json"
LIBRARY_FILE = DATA_DIR / "library.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
ACCOUNTS_DIR = DATA_DIR / "accounts"  # one saved login per connected account, for switching
SAVED_FILE = DATA_DIR / "saved.json"  # songs starred to download later

DEFAULT_SETTINGS = {"download_dir": str(Path.home() / "Downloads" / "Pulse")}

app = Flask(__name__, static_folder=str(APP_DIR / "static"), static_url_path="/static")

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
dl_slots = threading.Semaphore(3)  # parallel downloads; the rest wait in the queue
lib_lock = threading.Lock()


# ---------------------------------------------------------------- helpers
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save_json(path: Path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def settings() -> dict:
    return {**DEFAULT_SETTINGS, **load_json(SETTINGS_FILE, {})}


def download_dir() -> Path:
    d = Path(settings()["download_dir"]).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def library() -> list[dict]:
    return load_json(LIBRARY_FILE, [])


def downloaded_ids() -> set[str]:
    return {e.get("videoId") for e in library() if e.get("videoId")}


_anon_headers: dict | None = None      # anonymous headers incl. visitor id, fetched once
_login_refresh_lock = threading.Lock()
_last_login_refresh = 0.0


def maybe_refresh_login() -> None:
    """Every hour, re-read the browser login in the background (never blocks a request).
    Chrome keeps rotating its Google cookies, and an old copy stops working after a while."""
    global _last_login_refresh
    try:
        src = settings().get("auth_source")
        if not src or not AUTH_FILE.exists() or time.time() - AUTH_FILE.stat().st_mtime < 3600:
            return
    except OSError:
        return
    if time.time() - _last_login_refresh < 1800 or not _login_refresh_lock.acquire(blocking=False):
        return  # tried recently, or already running
    _last_login_refresh = time.time()

    def run():
        try:
            connect_from_browser(src["browser"], src.get("authuser", 0))
        except Exception:
            pass
        finally:
            _login_refresh_lock.release()
    threading.Thread(target=run, daemon=True).start()


def remember_visitor_id(client: YTMusic) -> None:
    """Save the visitor id into the login file so later clients skip that extra request."""
    try:
        vid = client.base_headers.get("X-Goog-Visitor-Id")
        data = json.loads(AUTH_FILE.read_text())
        if vid and data.get("X-Goog-Visitor-Id") != vid:
            st = AUTH_FILE.stat()
            data["X-Goog-Visitor-Id"] = vid
            AUTH_FILE.write_text(json.dumps(data, indent=2))
            os.utime(AUTH_FILE, (st.st_atime, st.st_mtime))  # keep the refresh clock unchanged
    except Exception:
        pass


_login_check = {"at": 0.0, "ok": True, "mtime": 0.0}
_last_sync_refresh = 0.0


def login_works(force: bool = False) -> bool:
    """Is YouTube still treating the saved login as signed in? (cached for 5 minutes)"""
    try:
        mtime = AUTH_FILE.stat().st_mtime
    except OSError:
        return False
    c = _login_check
    if not force and c["mtime"] == mtime and time.time() - c["at"] < 300:
        return c["ok"]
    try:
        ok = bool(YTMusic(str(AUTH_FILE)).get_account_info().get("accountName"))
    except KeyError:
        ok = False  # YouTube answered as if signed out: the copied cookies have expired
    except Exception:
        ok = c["ok"]  # network trouble: don't call the login dead over it
    c.update(at=time.time(), ok=ok, mtime=mtime)
    return ok


def ensure_login() -> bool:
    """True if signed in and working. An expired login is refreshed from the browser at once (at most once a minute)."""
    global _last_sync_refresh
    if not is_authed():
        return False
    if login_works():
        return True
    src = settings().get("auth_source")
    if not src or time.time() - _last_sync_refresh < 60:
        return False
    _last_sync_refresh = time.time()
    with _login_refresh_lock:
        try:
            connect_from_browser(src["browser"], src.get("authuser", 0))
        except Exception:
            return False
    ok = login_works(force=True)
    if ok:
        clear_suggestions_cache()
    return ok


def ytm(anon: bool = False) -> YTMusic:
    """Authenticated client if the user connected their account, else anonymous.
    anon=True always gives the signed-out client (charts: a signed-in account gets its own region's charts back).
    Creating clients is cheap; the slow part (a visitor-id request) is done only once."""
    global _anon_headers
    if not anon:
        maybe_refresh_login()
    if AUTH_FILE.exists() and not anon:
        try:
            c = YTMusic(str(AUTH_FILE))
            remember_visitor_id(c)
            return c
        except Exception:
            pass
    c = YTMusic()
    if _anon_headers:
        c.__dict__["base_headers"] = CaseInsensitiveDict(_anon_headers)  # pre-fill the cached property
    else:
        try:
            _anon_headers = dict(c.base_headers)
        except Exception:
            pass
    return c


# ---------------------------------------------------------------- browser sign-in
BROWSERS = [  # (id, display name)
    ("chrome", "Chrome"), ("safari", "Safari"), ("firefox", "Firefox"), ("edge", "Edge"),
    ("brave", "Brave"), ("opera", "Opera"), ("vivaldi", "Vivaldi"), ("chromium", "Chromium"),
]


def browser_installed(bid: str) -> bool:
    from yt_dlp import cookies as yc
    try:
        if bid == "safari":
            return sys.platform == "darwin"
        if bid == "firefox":
            return any(Path(d).is_dir() for d in yc._firefox_browser_dirs())
        return Path(yc._get_chromium_based_browser_settings(bid)["browser_dir"]).is_dir()
    except Exception:
        return False


def connect_from_browser(bid: str, authuser: int = 0) -> None:
    """Read the YouTube login the user already has in their browser and save it for ytmusicapi."""
    from yt_dlp import cookies as yc
    name = dict(BROWSERS)[bid]

    # The browser's folder exists but this process may not be allowed to look inside it
    # (e.g. Pulse was started from a sandboxed tool instead of your own Terminal).
    if bid not in ("safari", "firefox"):
        try:
            os.listdir(yc._get_chromium_based_browser_settings(bid)["browser_dir"])
        except PermissionError:
            raise RuntimeError(f"macOS hasn't allowed Pulse to read {name}'s sign-in yet. Click ⏻ Quit Pulse, then open "
                               "Pulse again from its icon. When macOS asks whether Pulse may access data from other apps, "
                               "click Allow. If it doesn't ask, turn Pulse on in System Settings › Privacy & Security.")
        except FileNotFoundError:
            pass

    class Capture(yc.YDLLogger):  # yt-dlp reports keychain problems as warnings, not errors
        def __init__(self):
            super().__init__(None)
            self.warnings = []

        def warning(self, message, only_once=False):
            self.warnings.append(str(message))

        def progress_bar(self):
            return None

    log = Capture()
    try:
        jar = yc.extract_cookies_from_browser(bid, logger=log)
    except Exception as e:
        msg = str(e)
        if bid == "safari" and ("Operation not permitted" in msg or "Permission" in msg):
            raise RuntimeError("macOS blocked access to Safari's cookies. Give your Terminal app Full Disk Access "
                               "(System Settings → Privacy & Security), restart Pulse, or pick another browser.")
        if "decrypt" in msg.lower() or "keyring" in msg.lower() or "keychain" in msg.lower():
            raise RuntimeError("Couldn't unlock the browser's cookies. If a Mac popup asked for access, click "
                               "“Always Allow” and try again. On Windows, Chrome and Edge lock them: try Firefox.")
        if "could not find" in msg.lower():
            raise RuntimeError(f"{dict(BROWSERS)[bid]} doesn't seem to be set up on this computer. Pick the browser you use for YouTube.")
        raise RuntimeError(f"Couldn't read {name}'s cookies: {msg.splitlines()[0][:200]}")

    yt = {}
    for c in jar:
        if c.domain.lstrip(".").endswith("youtube.com") and c.value is not None:
            yt[c.name] = c.value
    if "__Secure-3PAPISID" not in yt and "SAPISID" not in yt:
        if any("keychain" in w.lower() or "generic-password" in w.lower() or "decrypt" in w.lower() for w in log.warnings):
            raise RuntimeError(f"Your Mac didn't let Pulse unlock {name}'s login. Try again, and when macOS asks "
                               f"about “{name} Safe Storage”, enter your Mac password and click Always Allow.")
        raise RuntimeError(f"You're not signed in to YouTube in {dict(BROWSERS)[bid]}. Open music.youtube.com there, "
                           "sign in, then try again.")
    yt.setdefault("__Secure-3PAPISID", yt.get("SAPISID", ""))
    cookie = "; ".join(f"{k}={v}" for k, v in yt.items())

    from ytmusicapi.helpers import get_authorization, initialize_headers
    origin = "https://music.youtube.com"
    headers = dict(initialize_headers())
    headers.update({
        "cookie": cookie,
        "x-goog-authuser": str(int(authuser)),
        "origin": origin,
        "x-origin": origin,
        "authorization": get_authorization(yt["__Secure-3PAPISID"] + " " + origin),
    })
    tmp = AUTH_FILE.with_suffix(".new")
    tmp.write_text(json.dumps(headers, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(AUTH_FILE)
    store_active_login()


def account_file(key: str) -> Path:
    return ACCOUNTS_DIR / f"{re.sub(r'[^A-Za-z0-9_-]', '', key)[:60] or 'account'}.json"


def store_active_login() -> None:
    """Copy the login in use into the active account's own file (it gets refreshed from the browser now and then)."""
    key = settings().get("active_account")
    if key and AUTH_FILE.exists():
        ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
        dest = account_file(key)
        shutil.copy2(AUTH_FILE, dest)
        os.chmod(dest, 0o600)


def saved_accounts() -> list[dict]:
    return [a for a in settings().get("accounts", []) if account_file(a["key"]).exists()]


def is_authed() -> bool:
    return AUTH_FILE.exists()


def best_thumb(thumbs) -> str:
    if isinstance(thumbs, str):
        return thumbs
    if not thumbs:
        return ""
    t = max(thumbs, key=lambda x: (x.get("width") or 0))
    url = t.get("url", "")
    # YouTube Music art URLs carry a size suffix; ask for a crisp 544px version
    return re.sub(r"=w\d+-h\d+", "=w544-h544", url) if "googleusercontent" in url else url


def norm_track(t: dict) -> dict | None:
    vid = t.get("videoId")
    if not vid:
        return None
    artists = t.get("artists") or []
    artist = ", ".join(a.get("name", "") for a in artists if a.get("name")) if artists else (t.get("author") or "")
    return {
        "videoId": vid,
        "title": t.get("title", "Unknown"),
        "artist": artist,
        "thumb": best_thumb(t.get("thumbnails") or t.get("thumbnail")),
        "duration": t.get("duration") or t.get("length") or "",
        "url": f"https://music.youtube.com/watch?v={vid}",
    }


def dedupe(items, seen: set):
    out = []
    for it in items:
        if it and it["videoId"] not in seen:
            seen.add(it["videoId"])
            out.append(it)
    return out


def js_runtime_opts() -> dict:
    """Newer yt-dlp needs an external JS runtime to unlock YouTube formats."""
    for name in ("deno", "node", "bun"):
        path = shutil.which(name) or (f"/opt/homebrew/bin/{name}" if Path(f"/opt/homebrew/bin/{name}").exists() else None)
        if path:
            return {"js_runtimes": {name: {"path": path}}}
    return {}


def ffmpeg_location() -> str | None:
    for p in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if p and Path(p).exists():
            return p
    return None


def base_ydl_opts() -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True}
    opts.update(js_runtime_opts())
    ff = ffmpeg_location()
    if ff:
        opts["ffmpeg_location"] = ff
    return opts


# ---------------------------------------------------------------- pages
@app.get("/")
def index():
    return send_from_directory(APP_DIR / "static", "index.html")


# ---------------------------------------------------------------- info / search
from urllib.parse import urlparse, parse_qs

SPECIAL_LISTS = {"LM": "your Liked Music", "LL": "your Liked videos", "WL": "Watch later"}
PRIVATE_LISTS = {"LM", "LL", "WL"}


def split_link(url: str) -> tuple[str | None, str | None, bool]:
    """(video id, playlist id, is YouTube Music) for a YouTube link."""
    try:
        u = urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return None, None, False
    host = (u.hostname or "").lower()
    if not (host == "youtu.be" or host.endswith("youtube.com")):
        return None, None, False
    q = parse_qs(u.query)
    vid = (q.get("v") or [None])[0]
    if not vid and host == "youtu.be":
        vid = u.path.strip("/").split("/")[0] or None
    if not vid:
        m = re.match(r"^/(shorts|live|embed)/([\w-]{6,})", u.path)
        vid = m.group(2) if m else None
    lst = (q.get("list") or [None])[0]
    return vid, lst, host.startswith("music.")


def list_name(lst: str) -> str | None:
    if lst in SPECIAL_LISTS:
        return SPECIAL_LISTS[lst]
    if lst.startswith("RD"):
        return "a Mix"
    try:
        return ytm().get_playlist(lst, limit=1).get("title")
    except Exception:
        return None


def ytm_playlist_preview(lst: str, url: str):
    """Playlists yt-dlp can't open (private ones like Liked Music) via the YouTube Music account."""
    p = ytm().get_playlist(lst, limit=1)
    author = p.get("author")
    return jsonify(kind="playlist", list_id=lst, pick_only=True,
                   title=p.get("title") or SPECIAL_LISTS.get(lst, "Playlist"),
                   uploader=(author.get("name") if isinstance(author, dict) else author) or "",
                   count=p.get("trackCount"),
                   thumb=best_thumb(p.get("thumbnails")) or "", url=url)


@app.post("/api/info")
def api_info():
    body = request.json or {}
    url = (body.get("url") or "").strip()
    if not url:
        return jsonify(error="Paste a YouTube link first."), 400
    vid, lst, music = split_link(url)
    single = bool(vid and lst and not body.get("whole"))  # a song opened from inside a playlist: just that song
    fetch_url = f"https://{'music' if music else 'www'}.youtube.com/watch?v={vid}" if single else url
    opts = {**base_ydl_opts(), "skip_download": True, "extract_flat": "in_playlist", "noplaylist": single}
    if lst and lst.startswith("RD") and not single:
        opts["playlistend"] = 50  # Mixes go on forever: take the first 50
    pool = ThreadPoolExecutor(1) if single else None
    name_job = pool.submit(list_name, lst) if pool else None  # look up the playlist's name while yt-dlp works
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(fetch_url, download=False)
    except Exception as e:
        if pool:
            pool.shutdown(wait=False)
        if lst and not vid:  # a playlist link yt-dlp can't open: try through YouTube Music
            try:
                return ytm_playlist_preview(lst, url)
            except Exception:
                if lst in PRIVATE_LISTS:
                    return jsonify(error=f"That's {SPECIAL_LISTS[lst]}, which is private. Connect YouTube Music in Pulse to open it."), 400
        return jsonify(error=clean_err(e)), 400

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        return jsonify(
            kind="playlist",
            list_id=lst,
            title=info.get("title"),
            uploader=info.get("uploader") or info.get("channel") or "",
            count=len(entries),
            thumb=best_thumb(info.get("thumbnails")) or (best_thumb(entries[0].get("thumbnails")) if entries else ""),
            url=url,
            # a song link opened as its whole playlist: hand over the songs, because downloading the link itself gets one song
            tracks=[{"videoId": e.get("id"), "title": e.get("title") or "", "artist": e.get("uploader") or e.get("channel") or "",
                     "thumb": best_thumb(e.get("thumbnails")) or ""} for e in entries if e.get("id")] if vid else None,
        )
    heights = sorted({f.get("height") for f in info.get("formats") or [] if f.get("height")}, reverse=True)
    from_list = None
    if single:
        try:
            nm = name_job.result(timeout=4)
        except Exception:
            nm = None
        pool.shutdown(wait=False)
        from_list = {"id": lst, "name": nm, "mix": lst.startswith("RD"), "url": url}
    return jsonify(
        kind="video",
        id=info.get("id"),
        title=info.get("track") or info.get("title"),
        uploader=info.get("artist") or info.get("uploader") or info.get("channel") or "",
        duration=info.get("duration_string") or "",
        thumb=info.get("thumbnail") or best_thumb(info.get("thumbnails")),
        views=info.get("view_count"),
        heights=heights,
        url=info.get("webpage_url") or fetch_url,
        downloaded=info.get("id") in downloaded_ids(),
        from_list=from_list,
    )


@app.get("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    kind = request.args.get("kind", "songs")  # songs | videos
    if not q:
        return jsonify(results=[])
    try:
        res = ytm().search(q, filter=kind if kind in ("songs", "videos") else "songs", limit=24)
    except Exception as e:
        return jsonify(error=clean_err(e)), 500
    have = downloaded_ids()
    out = dedupe([norm_track(r) for r in res], set())
    for it in out:
        it["downloaded"] = it["videoId"] in have
    return jsonify(results=out)


# ---------------------------------------------------------------- suggestions
def radio_for(video_id: str, limit: int = 20) -> list[dict]:
    try:
        wp = ytm().get_watch_playlist(videoId=video_id, limit=limit, radio=True)
    except Exception:
        return []
    return [norm_track(t) for t in wp.get("tracks", [])[1:]]


def compute_suggestions(seed: str | None) -> list[dict]:
    """Build suggestion sections. All YouTube Music requests run in parallel."""
    seen = set(downloaded_ids())
    if seed:  # "More like this"
        return [{"title": "More like this", "subtitle": "YouTube Music radio from your pick",
                 "items": dedupe(radio_for(seed, 30), seen)}]

    authed = is_authed()
    lib, seen_seed = [], set()
    for e in sorted(library(), key=lambda e: e.get("date", 0), reverse=True):
        if e.get("videoId") and e["videoId"] not in seen_seed:
            seen_seed.add(e["videoId"]); lib.append(e)
    recent = lib[:12]
    lib_seeds = random.sample(recent, min(3, len(recent)))

    with ThreadPoolExecutor(max_workers=8) as ex:
        f_home = ex.submit(lambda: ytm().get_home(limit=6)) if authed else None
        f_hist = ex.submit(lambda: ytm().get_history()) if authed else None
        f_lib = [(e, ex.submit(radio_for, e["videoId"], 20)) for e in lib_seeds]
        f_histradio = []
        if f_hist:
            try:
                hist = [h for h in f_hist.result() if h.get("videoId")][:30]
                f_histradio = [(h, ex.submit(radio_for, h["videoId"], 20)) for h in random.sample(hist, min(2, len(hist)))]
            except Exception:
                pass

        sections: list[dict] = []
        if f_home:
            try:
                try:
                    home = f_home.result()
                except Exception:  # login may have expired: re-read it from the browser once
                    src = settings().get("auth_source")
                    if not src:
                        raise
                    connect_from_browser(src["browser"], src.get("authuser", 0))
                    home = ytm().get_home(limit=6)
                for sec in home:
                    items = dedupe([norm_track(c) for c in sec.get("contents", []) if isinstance(c, dict)], seen)
                    if len(items) >= 3:
                        sections.append({"title": sec.get("title", "For you"), "subtitle": "From your YouTube Music home", "items": items[:20]})
            except Exception as e:
                sections.append({"title": "Couldn't read your home feed", "subtitle": clean_err(e), "items": []})
        for h, f in f_histradio:
            items = dedupe(f.result(), seen)
            if items:
                sections.append({"title": f"Because you played {h.get('title')}", "subtitle": "Based on your listening history", "items": items})
        for e, f in f_lib:
            items = dedupe(f.result(), seen)
            if items:
                sections.append({"title": f"Because you downloaded {e.get('title')}", "subtitle": "YouTube Music radio", "items": items})
    return sections


# Suggestions cache: answer instantly from the last result, refresh quietly in the background.
SUG_FILE = DATA_DIR / "suggestions_cache.json"
SUG_FRESH, SUG_MAX_AGE = 10 * 60, 24 * 3600
_sug_cache: dict[str, tuple[float, list]] = {}
_sug_locks: dict[str, threading.Lock] = {}
_sug_meta_lock = threading.Lock()


def _sug_lock(key: str) -> threading.Lock:
    with _sug_meta_lock:
        return _sug_locks.setdefault(key, threading.Lock())


def _sug_store(key: str, data: list):
    _sug_cache[key] = (time.time(), data)
    if key.startswith("home:"):
        try:
            save_json(SUG_FILE, {k: v for k, v in _sug_cache.items() if k.startswith("home:")})
        except Exception:
            pass


def clear_suggestions_cache():
    _sug_cache.clear()
    SUG_FILE.unlink(missing_ok=True)


def get_suggestions(seed: str | None, fresh: bool) -> tuple[float, list]:
    key = f"seed:{seed}" if seed else f"home:{'auth' if is_authed() else 'anon'}"
    if key not in _sug_cache and not seed:  # survive restarts: load the last home result from disk
        disk = load_json(SUG_FILE, {})
        if key in disk:
            _sug_cache[key] = tuple(disk[key])
    started = time.time()
    hit = _sug_cache.get(key)
    if hit and not fresh and started - hit[0] < SUG_MAX_AGE:
        if started - hit[0] > SUG_FRESH:
            lock = _sug_lock(key)
            if lock.acquire(blocking=False):  # one background refresh at a time
                def bg():
                    try:
                        _sug_store(key, compute_suggestions(seed))
                    except Exception:
                        pass
                    finally:
                        lock.release()
                threading.Thread(target=bg, daemon=True).start()
        return hit
    with _sug_lock(key):  # if another request is already building this, wait for its result
        hit = _sug_cache.get(key)
        if hit and hit[0] >= started - (0 if fresh else SUG_MAX_AGE):
            return hit
        _sug_store(key, compute_suggestions(seed))
        return _sug_cache[key]


@app.get("/api/suggestions")
def api_suggestions():
    seed = request.args.get("seed")
    updated, sections = get_suggestions(seed, fresh=request.args.get("fresh") == "1")
    have = downloaded_ids()
    for s in sections:
        for it in s["items"]:
            it["downloaded"] = it["videoId"] in have
    return jsonify(authed=is_authed(), updated=updated, sections=sections)


# ---------------------------------------------------------------- trending (charts)
TREND_FILE = DATA_DIR / "trending_cache.json"
_trend_cache: dict[str, tuple[float, dict]] = load_json(TREND_FILE, {}) if TREND_FILE.exists() else {}
_trend_locks: dict[str, threading.Lock] = {}


CHART_VERSION = 2  # bump to throw away charts cached by older versions


def compute_trending(country: str) -> dict:
    yt = ytm(anon=True)  # charts are the same for everyone; signed in, YouTube ignores the country asked for
    charts = yt.get_charts(country=country)
    lists = [(v.get("title") or "", v.get("playlistId")) for v in charts.get("videos") or [] if v.get("playlistId")]
    pick = lambda *starts: next((pid for t, pid in lists if t.startswith(starts)), None)
    trending_id = pick("Trending")
    top_ids = [pid for pid in (pick("Daily Top"), pick("Top 100 Music Videos", "Top 100 Songs"),
                               next((pid for t, pid in lists if "Top" in t and "Live" not in t), None)) if pid]

    def playlist_tracks(pid, limit):
        out = []
        for attempt in range(2):  # YouTube now and then answers with an empty list: ask once more
            try:
                for t in yt.get_playlist(pid, limit=limit).get("tracks") or []:
                    n = norm_track(t)
                    if n:
                        n["rank"] = len(out) + 1
                        out.append(n)
            except Exception:
                out = []
            if out:
                break
        return out[:limit]

    def top_tracks():  # daily chart, else the weekly Top 100, else any other top chart
        for pid in dict.fromkeys(top_ids):
            got = playlist_tracks(pid, 100)
            if got:
                return got
        return []

    def explore_trending():  # fallback when a country has no "Trending 20" chart (e.g. Global)
        items = yt.get_explore().get("trending", {}).get("items") or []
        out = []
        for t in items:
            n = norm_track(t)
            if n:
                n["rank"] = len(out) + 1
                out.append(n)
        return out

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_trend = ex.submit(playlist_tracks, trending_id, 20) if trending_id else ex.submit(explore_trending)
        f_daily = ex.submit(top_tracks)
        trending, daily = f_trend.result(), f_daily.result()
    if not trending:
        trending = daily[:20]

    artists = [{"name": a.get("title"), "thumb": best_thumb(a.get("thumbnails")), "trend": a.get("trend", "neutral"),
                "rank": a.get("rank")} for a in (charts.get("artists") or [])[:14] if a.get("title")]
    return {"v": CHART_VERSION, "country": country,
            "country_name": (charts.get("countries") or {}).get("selected", {}).get("text", ""),
            "countries": (charts.get("countries") or {}).get("options") or [],
            "artists": artists, "trending": trending, "top": daily}


def chart_usable(hit) -> bool:
    """A cached chart from an older version, or one that came back without top songs, gets rebuilt now."""
    return bool(hit and hit[1].get("v") == CHART_VERSION and hit[1].get("top"))


@app.get("/api/trending")
def api_trending():
    country = (request.args.get("country") or "ZZ").upper()[:2]
    fresh = request.args.get("fresh") == "1"
    hit = _trend_cache.get(country)
    now = time.time()
    if not chart_usable(hit) or fresh or now - hit[0] > 24 * 3600:
        lock = _trend_locks.setdefault(country, threading.Lock())
        with lock:  # one build per country at a time
            hit = _trend_cache.get(country)
            if not chart_usable(hit) or (fresh and hit[0] < now) or now - hit[0] > 24 * 3600:
                try:
                    _trend_cache[country] = hit = (time.time(), compute_trending(country))
                    save_json(TREND_FILE, _trend_cache)
                except Exception as e:
                    if not hit:
                        return jsonify(error="Couldn't load the charts: " + clean_err(e)), 502
    elif now - hit[0] > 3600:  # older than an hour: answer now, refresh in the background
        lock = _trend_locks.setdefault(country, threading.Lock())
        if lock.acquire(blocking=False):
            def bg():
                try:
                    _trend_cache[country] = (time.time(), compute_trending(country))
                    save_json(TREND_FILE, _trend_cache)
                except Exception:
                    pass
                finally:
                    lock.release()
            threading.Thread(target=bg, daemon=True).start()
    updated, data = hit
    have = downloaded_ids()
    for t in data["trending"] + data["top"]:
        t["downloaded"] = t["videoId"] in have
    return jsonify({**data, "updated": updated})


# ---------------------------------------------------------------- account
def account_info() -> dict | None:
    try:
        a = YTMusic(str(AUTH_FILE)).get_account_info()
        return {"name": a.get("accountName"), "handle": a.get("channelHandle"), "photo": a.get("accountPhotoUrl")}
    except Exception:
        return None


def finish_connect(source: dict | None):
    """Verify the saved login really works, remember where it came from, return status."""
    try:
        YTMusic(str(AUTH_FILE)).get_history()
    except Exception as e:
        AUTH_FILE.unlink(missing_ok=True)
        raise RuntimeError("YouTube didn't accept that login (" + clean_err(e) + "). Try signing out and back in "
                           "on music.youtube.com, then connect again.")
    clear_suggestions_cache()
    s = settings()
    info = account_info()
    src = source or {}
    key = re.sub(r"[^A-Za-z0-9_-]", "", (info or {}).get("handle") or (info or {}).get("name") or "") \
        or f"{src.get('browser', 'headers')}-{src.get('authuser', 0)}-{int(time.time())}"
    accounts = [a for a in s.get("accounts", []) if a["key"] != key]
    accounts.append({"key": key, "account": info, "source": source, "added": time.time()})
    s.update(auth_source=source, auth_account=info, active_account=key, accounts=accounts)
    save_json(SETTINGS_FILE, s)
    store_active_login()
    _login_check["mtime"] = 0.0
    return auth_status()


def use_account(key: str) -> None:
    """Make a saved account the one in use (no signing in again)."""
    s = settings()
    acc = next((a for a in s.get("accounts", []) if a["key"] == key), None)
    if not acc or not account_file(key).exists():
        raise RuntimeError("That account isn't saved any more. Add it again with +.")
    store_active_login()  # keep the current one's latest login
    shutil.copy2(account_file(key), AUTH_FILE)  # copy2 keeps its age, so an old login still gets refreshed on time
    s.update(active_account=key, auth_source=acc.get("source"), auth_account=acc.get("account"))
    save_json(SETTINGS_FILE, s)
    _login_check["mtime"] = 0.0
    clear_suggestions_cache()


def migrate_single_login() -> None:
    """Pulse 1.1 and older kept one login only: turn it into the first saved account."""
    s = settings()
    if not AUTH_FILE.exists() or s.get("active_account") or s.get("accounts"):
        return
    info = s.get("auth_account") or {}
    src = s.get("auth_source") or {}
    key = re.sub(r"[^A-Za-z0-9_-]", "", info.get("handle") or info.get("name") or "") \
        or f"{src.get('browser', 'headers')}-{src.get('authuser', 0)}"
    s.update(active_account=key, accounts=[{"key": key, "account": info or None, "source": src or None, "added": time.time()}])
    save_json(SETTINGS_FILE, s)
    store_active_login()


def auth_status(check: bool = False) -> dict:
    migrate_single_login()
    s = settings()
    active = s.get("active_account") if is_authed() else None
    st = {"authed": is_authed(), "account": s.get("auth_account") if is_authed() else None,
          "source": (s.get("auth_source") or {}).get("browser") if is_authed() else None,
          "active": active,
          "accounts": [{"key": a["key"], "account": a.get("account"), "source": (a.get("source") or {}).get("browser"),
                        "authuser": (a.get("source") or {}).get("authuser", 0), "active": a["key"] == active}
                       for a in saved_accounts()]}
    if check and st["authed"]:
        st["expired"] = not ensure_login()
    return st


@app.get("/api/auth")
def api_auth_status():
    return jsonify(auth_status(check=True))


@app.get("/api/browser-access")
def api_browser_access():
    """Can this Pulse process read the browser's data? Asked by the launcher while the Pulse icon is still open,
    so macOS can show its "access data from other apps" question (it stays silent once the icon has quit)."""
    from yt_dlp import cookies as yc
    bid = (settings().get("auth_source") or {}).get("browser") or "chrome"
    if bid in ("safari", "firefox"):
        return jsonify(ok=None, browser=bid)
    try:
        os.listdir(yc._get_chromium_based_browser_settings(bid)["browser_dir"])
        ok = True
    except PermissionError:
        ok = False
    except Exception:
        ok = None  # browser not installed
    if ok:
        threading.Thread(target=ensure_login, daemon=True).start()  # access is there now: fix an expired login straight away
    return jsonify(ok=ok, browser=bid, name=dict(BROWSERS).get(bid, bid))


@app.get("/api/auth/browsers")
def api_auth_browsers():
    return jsonify(browsers=[{"id": b, "name": n, "installed": browser_installed(b)} for b, n in BROWSERS])


@app.post("/api/auth/browser")
def api_auth_browser():
    body = request.json or {}
    bid = body.get("browser", "")
    authuser = int(body.get("authuser") or 0)
    if bid not in dict(BROWSERS):
        return jsonify(error="Unknown browser."), 400
    prev = settings().get("active_account")
    _set_active(None)  # the new sign-in must not overwrite the current account's saved login
    try:
        connect_from_browser(bid, authuser)
        return jsonify(finish_connect({"browser": bid, "authuser": authuser}))
    except Exception as e:
        _restore_account(prev)
        return jsonify(error=str(e)), 400


@app.post("/api/auth")
def api_auth_connect():
    raw = (request.json or {}).get("headers", "")
    if "cookie" not in raw.lower():
        return jsonify(error="Those headers don't include a Cookie line. Copy the full request headers (see steps)."), 400
    prev = settings().get("active_account")
    _set_active(None)
    try:
        ytm_setup(filepath=str(AUTH_FILE), headers_raw=raw)
        return jsonify(finish_connect(None))
    except Exception as e:
        _restore_account(prev)
        return jsonify(error="Couldn't connect: " + clean_err(e)), 400


def _set_active(key: str | None) -> None:
    s = settings(); s["active_account"] = key; save_json(SETTINGS_FILE, s)


def _restore_account(prev: str | None) -> None:
    """Adding an account failed: go back to the one that was in use."""
    AUTH_FILE.unlink(missing_ok=True)
    if prev:
        try:
            use_account(prev)
            return
        except Exception:
            pass
    s = settings(); s.pop("auth_source", None); s.pop("auth_account", None); s["active_account"] = None
    save_json(SETTINGS_FILE, s)


@app.post("/api/accounts/switch")
def api_account_switch():
    try:
        use_account((request.json or {}).get("key", ""))
    except Exception as e:
        return jsonify(error=str(e)), 400
    return jsonify(auth_status())


@app.delete("/api/accounts/<key>")
def api_account_remove(key):
    """Forget one saved account. If it was the one in use, switch to another saved one (if any)."""
    s = settings()
    was_active = s.get("active_account") == key
    s["accounts"] = [a for a in s.get("accounts", []) if a["key"] != key]
    save_json(SETTINGS_FILE, s)
    account_file(key).unlink(missing_ok=True)
    if was_active:
        rest = saved_accounts()
        if rest:
            _set_active(None)
            use_account(rest[-1]["key"])
        else:
            api_auth_disconnect()
    return jsonify(auth_status())


@app.delete("/api/auth")
def api_auth_disconnect():
    """Sign out of everything: the login in use and every saved account."""
    AUTH_FILE.unlink(missing_ok=True)
    clear_suggestions_cache()
    s = settings()
    for a in s.get("accounts", []):
        account_file(a["key"]).unlink(missing_ok=True)
    for k in ("auth_source", "auth_account", "accounts", "active_account"):
        s.pop(k, None)
    save_json(SETTINGS_FILE, s)
    return jsonify(auth_status())


# ---------------------------------------------------------------- downloads
def build_opts(fmt: str, quality: str, job: dict) -> dict:
    outdir = download_dir()
    opts = {
        **base_ydl_opts(),
        "outtmpl": str(outdir / "%(artist,uploader,channel)s - %(track,title)s.%(ext)s"),
        "windowsfilenames": True,
        "noplaylist": True,
        "writethumbnail": fmt in ("mp3", "m4a"),
        "progress_hooks": [lambda d: on_progress(job, d)],
        "postprocessor_hooks": [lambda d: on_pp(job, d)],
        "ignoreerrors": "only_download",
    }
    if fmt in ("mp3", "m4a"):
        opts["format"] = "bestaudio[ext=m4a]/bestaudio/best" if fmt == "m4a" else "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": fmt, "preferredquality": "320" if quality == "high" else "192"},
            {"key": "FFmpegMetadata", "add_metadata": True},
            {"key": "EmbedThumbnail"},
        ]
    else:  # mp4
        # Highest resolution up to the chosen cap; at equal resolution prefer H.264 + AAC,
        # which plays everywhere (QuickTime, iPhone, TVs). 1440p/4K only exist as VP9/AV1.
        res = "res" if quality in ("best", "", None) else f"res:{int(quality)}"
        opts["format"] = "bv*+ba/b"
        opts["format_sort"] = [res, "vcodec:h264", "acodec:aac"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegMetadata", "add_metadata": True}]
    return opts


def on_progress(job, d):
    with jobs_lock:
        info = d.get("info_dict") or {}
        job["title"] = info.get("track") or info.get("title") or job["title"]
        job["thumb"] = info.get("thumbnail") or job["thumb"]
        if info.get("playlist_count"):
            job["item"] = f"{info.get('playlist_index')}/{info.get('playlist_count')}"
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            job["status"] = "downloading"
            job["progress"] = round(100 * d.get("downloaded_bytes", 0) / total, 1) if total else job["progress"]
            job["speed"] = d.get("speed") or 0
            job["eta"] = d.get("eta")
        elif d["status"] == "finished":
            job["progress"] = 100
            job["status"] = "processing"


def on_pp(job, d):
    with jobs_lock:
        if d["status"] == "started":
            job["status"] = "processing"
        if d["status"] == "finished":
            fp = (d.get("info_dict") or {}).get("filepath")
            if fp:
                job["file"] = fp


def run_job(job_id: str):
    with dl_slots:
        _run_job(job_id)


def _run_job(job_id: str):
    job = jobs[job_id]
    try:
        opts = build_opts(job["format"], job["quality"], job)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(job["url"], download=True)
        entries = [e for e in (info.get("entries") or [info]) if e] if info else []
        if not entries:
            raise RuntimeError("Nothing could be downloaded from that link.")
        with lib_lock:
            lib = library()
            for e in entries:
                fp = e.get("filepath") or (e.get("requested_downloads") or [{}])[0].get("filepath") or job.get("file")
                lib = [x for x in lib if not (x.get("videoId") == e.get("id") and x.get("format") == job["format"])]
                lib.insert(0, {
                    "videoId": e.get("id"),
                    "title": e.get("track") or e.get("title"),
                    "artist": e.get("artist") or e.get("uploader") or e.get("channel") or "",
                    "thumb": e.get("thumbnail") or "",
                    "format": job["format"],
                    "file": fp,
                    "duration": e.get("duration"),
                    "date": time.time(),
                })
            save_json(LIBRARY_FILE, lib)
        with jobs_lock:
            job["status"] = "done"
            job["progress"] = 100
            if entries[0].get("requested_downloads"):
                job["file"] = entries[0]["requested_downloads"][0].get("filepath") or job.get("file")
    except Exception as e:
        with jobs_lock:
            job["status"] = "error"
            job["error"] = clean_err(e)


def new_job(url: str, fmt: str, quality: str, title: str = "", thumb: str = "") -> dict:
    job_id = uuid.uuid4().hex[:10]
    job = {
        "id": job_id, "url": url, "format": fmt, "quality": str(quality or "best"),
        "title": title or url, "thumb": thumb or "",
        "status": "queued", "progress": 0, "speed": 0, "eta": None, "error": None,
        "file": None, "item": None, "created": time.time(),
    }
    with jobs_lock:
        jobs[job_id] = job
    threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
    return job


def check_download_request(fmt: str):
    if fmt not in ("mp3", "m4a", "mp4"):
        return "Unknown format."
    if not ffmpeg_location():
        return "ffmpeg isn't installed. Run: brew install ffmpeg"
    return None


@app.post("/api/download")
def api_download():
    body = request.json or {}
    url = (body.get("url") or "").strip()
    fmt = body.get("format", "mp3")
    if not url:
        return jsonify(error="No link given."), 400
    if err := check_download_request(fmt):
        return jsonify(error=err), 400
    return jsonify(new_job(url, fmt, body.get("quality", "best"), body.get("title"), body.get("thumb")))


@app.post("/api/download-many")
def api_download_many():
    """Queue a whole list of tracks (e.g. a playlist). Already-downloaded ones are skipped."""
    body = request.json or {}
    fmt = body.get("format", "mp3")
    if err := check_download_request(fmt):
        return jsonify(error=err), 400
    have = {(e.get("videoId"), e.get("format")) for e in library()}
    queued = skipped = 0
    for t in (body.get("tracks") or [])[:500]:
        vid = t.get("videoId")
        if not vid or (vid, fmt) in have:
            skipped += 1
            continue
        title = f"{t['artist']} – {t['title']}" if t.get("artist") else t.get("title", "")
        new_job(f"https://music.youtube.com/watch?v={vid}", fmt, "1080" if fmt == "mp4" else "high", title, t.get("thumb"))
        queued += 1
    return jsonify(queued=queued, skipped=skipped)


# ---------------------------------------------------------------- playlists
@app.get("/api/playlists")
def api_playlists():
    if not is_authed():
        return jsonify(authed=False, playlists=[])
    if not ensure_login():
        return jsonify(authed=True, expired=True, playlists=[], error="Your YouTube Music sign-in has expired.")
    try:
        raw = ytm().get_library_playlists(limit=100)
    except Exception as e:
        return jsonify(authed=True, playlists=[], error=clean_err(e))
    out = []
    for p in raw:
        pid = p.get("playlistId")
        if not pid:
            continue
        count = p.get("count")
        out.append({"id": pid, "title": p.get("title", "Playlist"), "thumb": best_thumb(p.get("thumbnails")),
                    "count": str(count) if count not in (None, "") else "", "liked": pid == "LM"})
    out.sort(key=lambda x: not x["liked"])  # Liked Music first
    return jsonify(authed=True, playlists=out)


@app.get("/api/playlist/<pid>")
def api_playlist(pid):
    try:
        p = ytm().get_playlist(pid, limit=500)
    except Exception as e:
        if pid in PRIVATE_LISTS:
            return jsonify(error=f"That's {SPECIAL_LISTS[pid]}, which is private. Connect YouTube Music in Pulse to open it."), 400
        return jsonify(error="Couldn't open that playlist: " + clean_err(e)), 400
    have = downloaded_ids()
    tracks = []
    for t in p.get("tracks") or []:
        if t.get("isAvailable") is False:
            continue
        n = norm_track(t)
        if n:
            n["downloaded"] = n["videoId"] in have
            tracks.append(n)
    author = p.get("author")
    return jsonify(id=pid, title=p.get("title", "Playlist"),
                   author=(author.get("name") if isinstance(author, dict) else author) or "",
                   thumb=best_thumb(p.get("thumbnails")) or (tracks[0]["thumb"] if tracks else ""),
                   count=len(tracks), tracks=tracks)


@app.get("/api/jobs")
def api_jobs():
    with jobs_lock:
        return jsonify(jobs=sorted(jobs.values(), key=lambda j: j["created"], reverse=True))


@app.delete("/api/jobs")
def api_clear_jobs():
    with jobs_lock:
        for k in [k for k, j in jobs.items() if j["status"] in ("done", "error")]:
            del jobs[k]
    return jsonify(ok=True)


@app.get("/api/library")
def api_library():
    lib = library()
    for e in lib:
        e["exists"] = bool(e.get("file") and Path(e["file"]).exists())
    return jsonify(items=lib, dir=str(download_dir()))


def allowed_path(fp: Path) -> bool:
    """Only serve/reveal files in the save folder, or files Pulse downloaded (even if the folder changed since)."""
    root = download_dir().resolve()
    if fp == root or root in fp.parents:
        return True
    return any(e.get("file") and Path(e["file"]).resolve() == fp for e in library())


def media_seconds(path: str) -> float | None:
    try:
        import mutagen
        m = mutagen.File(path)
        return float(m.info.length) if m and m.info else None
    except Exception:
        return None


@app.get("/api/stats")
def api_stats():
    """Numbers for the Download page dashboard."""
    with lib_lock:
        lib = library()
        changed = False
        for e in lib:  # older entries have no length yet: read it from the file once and remember it
            if e.get("duration") is None and e.get("file") and Path(e["file"]).is_file():
                e["duration"] = media_seconds(e["file"]) or 0
                changed = True
        if changed:
            save_json(LIBRARY_FILE, lib)

    import datetime as dt
    today = dt.date.today()
    days = {(today - dt.timedelta(days=i)).isoformat(): 0 for i in range(13, -1, -1)}
    formats = {"mp3": 0, "m4a": 0, "mp4": 0}
    artists: dict[str, int] = {}
    size = seconds = 0
    for e in lib:
        d = dt.date.fromtimestamp(e.get("date") or 0).isoformat()
        if d in days:
            days[d] += 1
        formats[e.get("format", "mp3")] = formats.get(e.get("format", "mp3"), 0) + 1
        names: list[str] = []
        for part in (e.get("artist") or "").split(","):  # "A, B" = two artists, but keep "Tyler, The Creator" whole
            part = part.strip()
            if part.startswith("The ") and names:
                names[-1] += ", " + part
            elif part:
                names.append(part)
        for a in names:
            artists[a] = artists.get(a, 0) + 1
        f = Path(e.get("file") or "")
        if f.is_file():
            size += f.stat().st_size
            seconds += e.get("duration") or 0
    root = download_dir()
    try:
        du = shutil.disk_usage(root)
        disk = {"free": du.free, "total": du.total}
    except Exception:
        disk = None
    parts = root.resolve().parts
    drive = parts[2] if len(parts) > 2 and parts[1] == "Volumes" else "this Mac"
    return jsonify(total=len(lib), size=size, seconds=round(seconds), formats=formats,
                   days=[{"date": k, "count": v} for k, v in days.items()],
                   artists=sorted(({"name": k, "count": v} for k, v in artists.items()), key=lambda x: -x["count"])[:5],
                   disk=disk, drive=drive)


@app.post("/api/download-urls")
def api_download_urls():
    """Batch: queue several pasted links at once."""
    body = request.json or {}
    fmt = body.get("format", "mp3")
    if err := check_download_request(fmt):
        return jsonify(error=err), 400
    urls, seen = [], set()
    for line in re.split(r"[\s,]+", body.get("text") or ""):
        line = line.strip()
        if re.match(r"^https?://([a-z0-9-]+\.)*(youtube\.com|youtu\.be)/", line, re.I) and line not in seen:
            seen.add(line); urls.append(line)
    if not urls:
        return jsonify(error="No YouTube links found. Paste one link per line."), 400
    for u in urls[:200]:
        new_job(u, fmt, "1080" if fmt == "mp4" else "high")
    return jsonify(queued=min(len(urls), 200))


@app.get("/api/file")
def api_file():
    fp = Path(request.args.get("path", "")).resolve()
    if not fp.is_file() or not allowed_path(fp):
        abort(404)
    return send_from_directory(fp.parent, fp.name, conditional=True)


@app.post("/api/reveal")
def api_reveal():
    fp = (request.json or {}).get("path")
    target = Path(fp).resolve() if fp else download_dir().resolve()
    if not allowed_path(target):
        abort(400)
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
    elif os.name == "nt":
        subprocess.Popen(["explorer", "/select,", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target.parent if target.is_file() else target)])
    return jsonify(ok=True)


@app.post("/api/choose-folder")
def api_choose_folder():
    """Open the Mac's own folder picker and return the chosen path."""
    if sys.platform != "darwin":
        return jsonify(unsupported=True)
    start = download_dir()
    # "activate" brings the picker in front of the Pulse window without needing extra permissions
    script = ('activate\n'
              f'set f to choose folder with prompt "Choose where Pulse saves your music and videos" '
              f'default location (POSIX file "{str(start).replace(chr(34), "")}")\n'
              'return POSIX path of f')
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return jsonify(cancelled=True)
    if r.returncode != 0:
        return jsonify(cancelled=True)
    return jsonify(path=r.stdout.strip().rstrip("/") or "/")


def unique_dest(folder: Path, name: str) -> Path:
    dest = folder / name
    stem, ext, n = dest.stem, dest.suffix, 2
    while dest.exists():
        dest = folder / f"{stem} ({n}){ext}"; n += 1
    return dest


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    result = {}
    if request.method == "POST":
        body = request.json or {}
        s = settings()
        if body.get("reset"):
            s.pop("download_dir", None)
            target = Path(DEFAULT_SETTINGS["download_dir"])
        elif body.get("download_dir"):
            target = Path(body["download_dir"]).expanduser()
            if not target.is_absolute():
                return jsonify(error="Please choose a full folder path, like /Users/you/Music/Pulse."), 400
            s["download_dir"] = str(target)
        else:
            target = None
        if target is not None:
            try:  # make sure we can actually write there before switching
                target.mkdir(parents=True, exist_ok=True)
                probe = target / ".pulse-write-test"
                probe.write_text("ok"); probe.unlink()
            except Exception as e:
                return jsonify(error=f"Pulse can't save to that folder ({e.__class__.__name__}). Pick another one."), 400
            save_json(SETTINGS_FILE, s)
            if body.get("move"):
                moved = failed = 0
                with lib_lock:
                    lib = library()
                    for e in lib:
                        f = Path(e.get("file") or "")
                        if not f.is_file() or f.parent.resolve() == target.resolve():
                            continue
                        try:
                            dest = unique_dest(target, f.name)
                            shutil.move(str(f), str(dest))
                            e["file"] = str(dest); moved += 1
                        except Exception:
                            failed += 1
                    save_json(LIBRARY_FILE, lib)
                result.update(moved=moved, failed=failed)
    return jsonify({**settings(), **result, "default_dir": DEFAULT_SETTINGS["download_dir"],
                    "ffmpeg": bool(ffmpeg_location())})


# ---------------------------------------------------------------- song previews
# A 10-second clip of a song, cut from the song's most replayed part (usually the
# chorus). The "visionos" YouTube client hands out audio that ffmpeg may read right
# away, so a new clip takes about 1-2 s; clips are kept on disk, so a repeat is instant.
PREVIEW_DIR = DATA_DIR / "previews"
PREVIEW_SECONDS = 10
PREVIEW_KEEP = 400  # newest clips kept (about 160 KB each)
_preview_lock = threading.Lock()
_preview_jobs: dict = {}
_preview_errors: dict[str, tuple[float, str]] = {}
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def preview_start(info: dict) -> int:
    dur = int(info.get("duration") or 0)
    if dur <= PREVIEW_SECONDS + 4:
        return 0
    latest = dur - PREVIEW_SECONDS - 2
    start = dur * 0.33
    heat = [h for h in info.get("heatmap") or [] if dur * 0.15 <= h.get("start_time", 0) <= latest]
    if heat:  # the peak of "most replayed", skipping the intro and the ending
        start = max(heat, key=lambda h: h.get("value", 0))["start_time"]
    return int(max(0, min(start, latest)))


_preview_local = threading.local()


def _preview_ydl() -> yt_dlp.YoutubeDL:
    """One yt-dlp per thread, kept warm: a reused one looks a song up about 0.7 s faster."""
    y = getattr(_preview_local, "ydl", None)
    if y is None or time.time() - _preview_local.made > 3600:
        y = _preview_local.ydl = yt_dlp.YoutubeDL({
            **base_ydl_opts(), "skip_download": True, "noplaylist": True, "format": "140/139/bestaudio[ext=m4a]/bestaudio",
            "extractor_args": {"youtube": {"player_client": ["visionos"]}}})
        _preview_local.made = time.time()
    return y


def _quick_cut(vid: str, tmp: Path, ff: str, fade: str) -> None:
    info = _preview_ydl().extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    hdr = "".join(f"{k}: {v}\r\n" for k, v in (info.get("http_headers") or {}).items())
    r = subprocess.run([ff, "-v", "error", "-headers", hdr, "-ss", str(preview_start(info)), "-t", str(PREVIEW_SECONDS),
                        "-i", info["url"], "-vn", "-c:a", "aac", "-b:a", "128k", "-af", fade,
                        "-movflags", "+faststart", "-f", "ipod", "-y", str(tmp)], capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 10_000:
        raise RuntimeError(r.stderr.strip()[:200] or "empty clip")


def _slow_cut(vid: str, tmp: Path, ff: str, fade: str) -> None:
    """yt-dlp's own default way in: about 8 s, used only if the quick route fails twice."""
    from yt_dlp.utils import download_range_func
    url = f"https://www.youtube.com/watch?v={vid}"
    for f in PREVIEW_DIR.glob(f"{vid}.raw*"):
        f.unlink(missing_ok=True)
    o = {**base_ydl_opts(), "noplaylist": True, "format": "bestaudio[ext=m4a]/bestaudio",
         "outtmpl": str(PREVIEW_DIR / f"{vid}.raw") + ".%(ext)s"}
    with yt_dlp.YoutubeDL({**o, "skip_download": True}) as y:
        st = preview_start(y.extract_info(url, download=False))
    with yt_dlp.YoutubeDL({**o, "download_ranges": download_range_func(None, [(st, st + PREVIEW_SECONDS)])}) as y:
        y.download([url])
    got = next(iter(PREVIEW_DIR.glob(f"{vid}.raw.*")), None)
    if not got:
        raise RuntimeError("YouTube didn't send the audio")
    r = subprocess.run([ff, "-v", "error", "-i", str(got), "-vn", "-c:a", "aac", "-b:a", "128k", "-af", fade,
                        "-movflags", "+faststart", "-f", "ipod", "-y", str(tmp)], capture_output=True, text=True, timeout=30)
    got.unlink(missing_ok=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:200])


def _cut_preview(vid: str, out: Path) -> None:
    ff = ffmpeg_location()
    if not ff:
        raise RuntimeError("ffmpeg isn't installed")
    tmp = PREVIEW_DIR / f"{vid}.part.m4a"
    fade = f"afade=t=in:d=0.35,afade=t=out:st={PREVIEW_SECONDS - 1.4}:d=1.4"
    try:
        for attempt in range(3):  # Google now and then refuses a fresh link; another lookup usually gets a good one
            try:
                _quick_cut(vid, tmp, ff, fade)
                break
            except Exception as e:
                if "unavailable" in str(e).lower() or "private video" in str(e).lower():
                    raise
                if attempt == 2:
                    print(f"  preview {vid}: quick route failed ({clean_err(e)[:120]}), using the slower one", file=sys.stderr)
                    _slow_cut(vid, tmp, ff, fade)
                else:
                    time.sleep(0.3 + attempt * 0.5)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)


def _prune_previews() -> None:
    clips = sorted(PREVIEW_DIR.glob("*.m4a"), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in [c for c in clips if not c.name.endswith(".part.m4a")][PREVIEW_KEEP:]:
        f.unlink(missing_ok=True)


# Clicks get their own workers, so a click never waits behind songs being got ready on hover.
_play_pool = ThreadPoolExecutor(max_workers=3)
_warm_pool = ThreadPoolExecutor(max_workers=2)


class _PreviewJob:
    def __init__(self):
        self.done = threading.Event()
        self.started = False


def _run_preview(vid: str, job: _PreviewJob) -> None:
    with _preview_lock:
        if job.started:  # a click already took this one over
            return
        job.started = True
    out = PREVIEW_DIR / f"{vid}.m4a"
    try:
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        if not out.exists():
            _cut_preview(vid, out)
            _prune_previews()
        _preview_errors.pop(vid, None)
    except Exception as e:
        _preview_errors[vid] = (time.time(), clean_err(e))
    finally:
        with _preview_lock:
            _preview_jobs.pop(vid, None)
        job.done.set()


def ensure_preview(vid: str, wait: bool = True) -> Path | None:
    """Returns the clip's path once it exists. Requests for the same song share one cut."""
    out = PREVIEW_DIR / f"{vid}.m4a"
    if out.exists():
        os.utime(out)  # keep recently heard clips
        return out
    with _preview_lock:
        job = _preview_jobs.get(vid)
        if job is None:
            err = _preview_errors.get(vid)
            if err and time.time() - err[0] < 120:
                if not wait:
                    return None
                raise RuntimeError(err[1])
            job = _preview_jobs[vid] = _PreviewJob()
            (_play_pool if wait else _warm_pool).submit(_run_preview, vid, job)
        elif wait and not job.started:  # waiting in the hover queue: start it now
            _play_pool.submit(_run_preview, vid, job)
    if not wait:
        return None
    job.done.wait(60)
    if out.exists():
        return out
    raise RuntimeError(_preview_errors.get(vid, (0, "The preview took too long"))[1])


@app.get("/api/preview/<vid>")
def api_preview(vid):
    if not VIDEO_ID.match(vid):
        abort(404)
    try:
        path = ensure_preview(vid)
    except Exception as e:
        return jsonify(error=f"No preview for this song: {e}"), 502
    resp = send_from_directory(PREVIEW_DIR, path.name, mimetype="audio/mp4", conditional=True)
    resp.headers["Cache-Control"] = "private, max-age=604800"
    return resp


@app.post("/api/preview/warm")
def api_preview_warm():
    """Starts cutting clips in the background (the page asks when you point at a song)."""
    ids = [v for v in (request.get_json(silent=True) or {}).get("ids", []) if isinstance(v, str) and VIDEO_ID.match(v)][:6]
    for vid in ids:
        try:
            ensure_preview(vid, wait=False)
        except Exception:
            pass
    return jsonify(ok=True)


# ---------------------------------------------------------------- saved for later
SAVED_FIELDS = ("videoId", "title", "artist", "thumb", "duration", "album")


def saved_list() -> list[dict]:
    items = load_json(SAVED_FILE, [])
    have = downloaded_ids()
    return [{**t, "downloaded": t["videoId"] in have} for t in items if t.get("videoId")]


@app.get("/api/saved")
def api_saved():
    return jsonify(items=saved_list())


@app.post("/api/saved")
def api_saved_add():
    t = request.json or {}
    vid = t.get("videoId", "")
    if not VIDEO_ID.match(vid or ""):
        return jsonify(error="That song can't be saved."), 400
    items = [x for x in load_json(SAVED_FILE, []) if x.get("videoId") != vid]
    entry = {k: t[k] for k in SAVED_FIELDS if isinstance(t.get(k), str)}
    entry["saved_at"] = time.time()
    items.insert(0, entry)  # newest first
    save_json(SAVED_FILE, items[:2000])
    return jsonify(items=saved_list())


@app.delete("/api/saved/<vid>")
def api_saved_remove(vid):
    save_json(SAVED_FILE, [x for x in load_json(SAVED_FILE, []) if x.get("videoId") != vid])
    return jsonify(items=saved_list())


@app.post("/api/saved/clear-downloaded")
def api_saved_clear():
    have = downloaded_ids()
    save_json(SAVED_FILE, [x for x in load_json(SAVED_FILE, []) if x.get("videoId") not in have])
    return jsonify(items=saved_list())


@app.post("/api/quit")
def api_quit():
    # Answer first, then exit, so the page can show "Pulse has stopped".
    threading.Timer(0.4, lambda: os._exit(0)).start()
    return jsonify(ok=True)


def clean_err(e: Exception) -> str:
    msg = str(e).replace("ERROR: ", "")
    return msg.split("\n")[0][:300]


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8765))
    print(f"\n  ♪ Pulse is running → http://localhost:{port}\n")
    app.run(host="127.0.0.1", port=port, threaded=True, debug=False)
