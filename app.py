import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

PLEX = os.environ.get("PLEX_URL", "http://localhost:32400").rstrip("/")
PLEX_TOKEN = os.environ["PLEX_TOKEN"]
PLEX_ACCOUNT = int(os.environ.get("PLEX_ACCOUNT", "1"))
TAUTULLI = os.environ.get("TAUTULLI_URL", "http://localhost:8181").rstrip("/")
TAUTULLI_KEY = os.environ.get("TAUTULLI_KEY", "")
TAUTULLI_USER = os.environ.get("TAUTULLI_USER", "")
TZ = ZoneInfo(os.environ.get("TZ", "UTC"))
PORT = int(os.environ.get("PORT", "8000"))
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DEFAULT_DURATION = 200
VARIOUS = "various artists"
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
cache = {}
cache_lock = threading.Lock()
compute_lock = threading.Lock()
CACHE_TTL = 600
IMG_PATH = re.compile(r"/library/metadata/\d+/(thumb|art)(/\d+)?")


def plex(path, **params):
    params["X-Plex-Token"] = PLEX_TOKEN
    url = PLEX + path + ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["MediaContainer"]


def plex_history():
    items, start = [], 0
    while True:
        page = plex("/status/sessions/history/all", sort="viewedAt:asc", **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": 1000})
        batch = page.get("Metadata", [])
        items += batch
        start += len(batch)
        if not batch or start >= page.get("totalSize", 0):
            return items


def library_index():
    by_key, by_name, title_artists = {}, {}, {}
    for section in plex("/library/sections").get("Directory", []):
        if section.get("type") != "artist":
            continue
        for t in plex(f"/library/sections/{section['key']}/all", type=10).get("Metadata", []):
            if t.get("duration"):
                s = t["duration"] / 1000
                by_key[t["ratingKey"]] = s
                by_name[(t.get("grandparentTitle", "").lower(), t.get("title", "").lower())] = s
                by_name.setdefault(("", t.get("title", "").lower()), s)
            artist = t.get("originalTitle") or t.get("grandparentTitle")
            if t.get("title") and artist and artist.lower() != VARIOUS:
                title_artists.setdefault(t["title"].lower(), set()).add(artist)
    artist_by_title = {k: next(iter(v)) for k, v in title_artists.items() if len(v) == 1}
    return by_key, by_name, artist_by_title


def tautulli(year):
    if not TAUTULLI_KEY:
        return None
    params = {"apikey": TAUTULLI_KEY, "cmd": "get_history", "media_type": "track", "length": 100000}
    if TAUTULLI_USER:
        params["user"] = TAUTULLI_USER
    try:
        with urllib.request.urlopen(TAUTULLI + "/api/v2?" + urllib.parse.urlencode(params), timeout=60) as r:
            data = json.load(r)["response"]["data"]["data"]
        rows = [x for x in data if datetime.fromtimestamp(x["started"], TZ).year == year]
    except Exception:
        return None
    if not rows:
        return None
    seconds = sum(played_seconds(x) for x in rows)
    skipped = sum(1 for x in rows if (x.get("percent_complete") or 0) < 50)
    players = Counter(x.get("player") or "?" for x in rows)
    return {
        "since": day_label(datetime.fromtimestamp(min(x["started"] for x in rows), TZ)),
        "plays": len(rows),
        "minutes": round(seconds / 60),
        "skipped_pct": round(100 * skipped / len(rows)),
        "player": players.most_common(1)[0][0],
    }


def played_seconds(x):
    v = x.get("play_duration")
    if v is None:
        v = x.get("duration")
    return v or 0


def valid_img_path(p):
    return bool(IMG_PATH.fullmatch(p)) and not any(c in p for c in ("..", "?", "&", "#"))


def parse_year(q):
    raw = q.get("year", [None])[0]
    if raw is None:
        return datetime.now(TZ).year
    if not re.fullmatch(r"\d{4}", raw):
        return None
    year = int(raw)
    return year if 1970 <= year <= 9999 else None


def time_of_day(h):
    if 5 <= h < 12:
        return "in the morning"
    if 12 <= h < 18:
        return "in the afternoon"
    if 18 <= h < 23:
        return "in the evening"
    return "at night"


def day_label(d):
    return f"{MONTHS[d.month - 1]} {d.day}"


def compute(year):
    hist = [x for x in plex_history() if x.get("type") == "track" and str(x.get("accountID")) == str(PLEX_ACCOUNT)]
    plays = [x for x in hist if datetime.fromtimestamp(x["viewedAt"], TZ).year == year]
    years = sorted({datetime.fromtimestamp(x["viewedAt"], TZ).year for x in hist}, reverse=True)
    if not plays:
        return {"year": year, "empty": True, "years": years}
    by_key, by_name, artist_by_title = library_index()

    def duration(x):
        return by_key.get(x.get("ratingKey")) or by_name.get((x.get("grandparentTitle", "").lower(), x.get("title", "").lower())) or by_name.get(("", x.get("title", "").lower())) or DEFAULT_DURATION

    def artist(x):
        a = x.get("grandparentTitle") or "Unknown"
        if a.lower() == VARIOUS:
            return artist_by_title.get((x.get("title") or "").lower(), a)
        return a

    artists, tracks, albums = Counter(), Counter(), Counter()
    artist_seconds = Counter()
    thumbs, per_day, per_hour, per_weekday = {}, Counter(), Counter(), Counter()
    per_month = [0] * 12
    track_day = Counter()
    total = 0
    for x in plays:
        t = datetime.fromtimestamp(x["viewedAt"], TZ)
        a = artist(x)
        tr = (x.get("title") or "?", a)
        al = (x.get("parentTitle") or "?", a)
        s = duration(x)
        total += s
        artists[a] += 1
        artist_seconds[a] += s
        tracks[tr] += 1
        albums[al] += 1
        per_month[t.month - 1] += 1
        per_day[t.date()] += 1
        per_hour[t.hour] += 1
        per_weekday[t.weekday()] += 1
        track_day[(tr, t.date())] += 1
        if x.get("grandparentThumb") and (x.get("grandparentTitle") or "").lower() != VARIOUS:
            thumbs[("artist", a)] = x["grandparentThumb"]
        if x.get("parentThumb") or x.get("thumb"):
            thumbs[("track", tr)] = x.get("parentThumb") or x.get("thumb")
            thumbs[("album", al)] = x.get("parentThumb") or x.get("thumb")

    days = sorted(per_day)
    streak, best, end = 1, 1, days[0]
    for p, c in zip(days, days[1:]):
        streak = streak + 1 if c - p == timedelta(days=1) else 1
        if streak > best:
            best, end = streak, c
    record_day, record_n = per_day.most_common(1)[0]
    (loop_track, loop_date), loop_n = track_day.most_common(1)[0]
    hour = per_hour.most_common(1)[0][0]
    first = plays[0]
    first_at = datetime.fromtimestamp(first["viewedAt"], TZ)
    top_month = max(range(12), key=lambda i: per_month[i])

    def img(kind, key):
        v = thumbs.get((kind, key))
        return "/img?p=" + urllib.parse.quote(v) if v else None

    return {
        "year": year,
        "years": years,
        "empty": False,
        "start": first_at.strftime("%Y-%m-%d"),
        "plays": len(plays),
        "minutes": round(total / 60),
        "distinct_artists": len(artists),
        "distinct_tracks": len(tracks),
        "first": {"track": first.get("title"), "artist": artist(first), "date": day_label(first_at)},
        "top_artists": [{"name": a, "plays": n, "minutes": round(artist_seconds[a] / 60), "image": img("artist", a)} for a, n in [i for i in artists.most_common() if i[0].lower() != VARIOUS][:5]],
        "top_tracks": [{"track": t, "artist": a, "plays": n, "image": img("track", (t, a))} for (t, a), n in tracks.most_common(5)],
        "top_albums": [{"album": t, "artist": a, "plays": n, "image": img("album", (t, a))} for (t, a), n in albums.most_common(5)],
        "per_month": per_month,
        "top_month": MONTHS[top_month],
        "hour": hour,
        "time_of_day": time_of_day(hour),
        "per_hour": [per_hour[h] for h in range(24)],
        "weekday": DAYS[per_weekday.most_common(1)[0][0]],
        "record": {"date": day_label(record_day), "plays": record_n},
        "streak": {"days": best, "end": day_label(end)},
        "loop": {"track": loop_track[0], "artist": loop_track[1], "times": loop_n, "date": day_label(loop_date)},
        "tautulli": tautulli(year),
    }


def cached(year):
    with cache_lock:
        c = cache.get(year)
    return c, bool(c) and time.time() - c[0] < CACHE_TTL


def wrapped(year):
    c, fresh = cached(year)
    if fresh:
        return c[1]
    with compute_lock:
        c, fresh = cached(year)
        if fresh:
            return c[1]
        try:
            r = compute(year)
        except Exception as e:
            if not c:
                raise
            log(f"compute {year} failed, serving stale data: {type(e).__name__}")
            return c[1]
        with cache_lock:
            cache[year] = (time.time(), r)
        return r


def log(msg):
    print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        try:
            if url.path == "/api/wrapped":
                year = parse_year(q)
                if year is None:
                    return self.send(400, json.dumps({"error": "invalid year"}).encode(), "application/json")
                self.send(200, json.dumps(wrapped(year), ensure_ascii=False).encode(), "application/json; charset=utf-8")
            elif url.path == "/img":
                p = q.get("p", [""])[0]
                if not valid_img_path(p):
                    return self.send(400, b"", "text/plain")
                params = urllib.parse.urlencode({"width": 600, "height": 600, "minSize": 1, "upscale": 1, "url": p, "X-Plex-Token": PLEX_TOKEN})
                try:
                    with urllib.request.urlopen(f"{PLEX}/photo/:/transcode?{params}", timeout=30) as r:
                        body = r.read()
                except OSError as e:
                    log(f"/img upstream error: {type(e).__name__}")
                    return self.send(502, b"", "text/plain")
                self.send_response(200)
                self.send_header("Content-Type", r.headers.get("Content-Type", "image/jpeg"))
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    self.send(200, f.read(), "text/html; charset=utf-8")
            else:
                self.send(404, b"", "text/plain")
        except Exception as e:
            log(f"{url.path} failed: {type(e).__name__}")
            self.send(500, json.dumps({"error": type(e).__name__}).encode(), "application/json")

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
