#!/usr/bin/env python3
"""
frame_push.py — fetch free art (museums, Wikimedia, NASA, Unsplash) and push it to a Samsung The Frame.

Finds the TV by MAC (DHCP-proof), wakes it (Wake-on-LAN), and uploads one fresh piece,
optionally matted with a museum-style label + caption. Reads ~/.config/frame/config.json
for its defaults (written by the web panel, app.py); any flag below overrides it.

Examples:
    python3 frame_push.py                                          # uses config.json
    python3 frame_push.py --theme museum --describe made-up        # a random piece + a tall tale
    python3 frame_push.py --source cleveland --subject cats        # Cleveland, cats only
    python3 frame_push.py --preview /tmp/out.jpg --no-placard      # render only, don't touch the TV
"""

import argparse, atexit, io, os, re, json, math, random, shutil, socket, subprocess, sys, time, warnings, datetime, html, platform
import plistlib, tarfile
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat
try:
    from wakeonlan import send_magic_packet
except Exception:
    send_magic_packet = None
try:
    import qrcode
except Exception:
    qrcode = None
try:                                    # optional: face detection for --googly (opencv)
    import cv2, numpy as np
except Exception:
    cv2 = None
import family_calendar as fcal

warnings.filterwarnings("ignore")

CANVAS, MARGIN, JPEG_Q = (3840, 2160), 0.86, 90
# Met Museum Collection API — keyless, public-domain, images download cleanly.
# (Switched off the Art Institute of Chicago in 2026-06: its IIIF image host
#  started returning 403 to all programmatic requests, even with a browser UA.)
MET_SEARCH = "https://collectionapi.metmuseum.org/public/collection/v1/search"
MET_OBJECT = "https://collectionapi.metmuseum.org/public/collection/v1/objects/{id}"
MET_OBJECTS = "https://collectionapi.metmuseum.org/public/collection/v1/objects"  # every object id
HEADERS = {"User-Agent": "frame-art/1.0 (https://github.com/s3lfish/the-frame-machine)"}
# Full browser-ish header set — the Met's public www site sits behind a Vercel bot
# check that 403/429s a bare User-Agent, but lets a complete header set through.
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.metmuseum.org/art/collection",
    "Upgrade-Insecure-Requests": "1",
}
# Default "wall art" filter (used when no specific types are chosen and all_types is off).
CLASS_OK = ("painting", "print", "drawing", "woodblock", "watercolor", "pastel")
# Selectable object-type families -> classification keywords matched against the Met
# object's classification. The GUI shows one checkbox per label; --types picks a subset.
TYPE_FILTERS = {
    "Paintings":    ("painting",),
    "Prints":       ("print", "woodblock"),
    "Drawings":     ("drawing", "watercolor", "pastel"),
    "Photographs":  ("photograph",),
    "Sculpture":    ("sculpture",),
    "Ceramics":     ("ceramic", "porcelain"),
    "Glass":        ("glass",),
    "Metalwork":    ("metal",),
    "Textiles":     ("textile",),
    "Furniture":    ("furniture", "woodwork"),
    "Jewelry":      ("jewel",),
    "Arms & Armor": ("arms", "armor"),
}
# "blur" isn't a colour: the piece sits on a blurred, dimmed copy of itself, so a portrait or
# odd shape still fills the screen edge to edge. It's carried as None through mat_rgb.
MAT_COLORS = {"blur": None, "off_white": (242,240,234), "linen": (228,222,210), "charcoal": (38,38,40), "black": (12,12,12)}
PLACARD_FALLBACK_MAT = (38,38,40)       # the label needs a flat colour; blur falls back to charcoal
TERM_POOL = ["Monet","van Gogh","Cezanne","Caillebotte","Seurat","Renoir","Pissarro","Sisley",
             "Degas","Manet","Gauguin","Cassatt","Morisot","Whistler","Homer","Turner","Constable",
             "Hiroshige","Hokusai","ukiyo-e","Rembrandt","Vermeer","landscape","still life",
             "Corot","Gericault","Delacroix","Bonnard","Vuillard","Klimt","Schiele","Bruegel"]
# Named style pools — artist surnames only. The Met's text search is fuzzy (a
# search for "Hiroshige" also returns Monet, tagged with Japanese influence), so
# for a themed run we ALSO require the fetched object's artist to be one of these
# names. That makes each genre clean. --theme cycle walks THEME_CYCLE one step per
# calendar day, so the Frame marches through a different genre each day.
THEMES = {
    "impressionist": ["Monet","Renoir","Pissarro","Sisley","Degas","Manet","Caillebotte",
                      "Morisot","Cassatt","Seurat","van Gogh","Cezanne","Gauguin","Bonnard",
                      "Vuillard","Signac"],
    "ukiyo-e":       ["Hiroshige","Hokusai","Utamaro","Kuniyoshi","Kunisada","Yoshitoshi",
                      "Kiyonaga","Toyokuni","Sharaku","Eisen"],
    "old-masters":   ["Rembrandt","Vermeer","Hals","Rubens","Titian","Ruisdael","Steen",
                      "Bruegel","Poussin","Velazquez","Murillo","El Greco"],
    "landscape":     ["Corot","Turner","Constable","Church","Bierstadt","Cole","Cropsey",
                      "Inness","Daubigny","Durand","Kensett","Rousseau"],
    "mix":           TERM_POOL,
}
THEME_CYCLE = ["impressionist", "ukiyo-e", "old-masters", "landscape"]
# Seasonal search bias (hemisphere-aware) — picked when --seasonal is on.
SEASON_TERMS = {"winter": ["snow", "winter", "ice", "frost"],
                "spring": ["blossom", "spring", "flowers", "cherry blossom"],
                "summer": ["summer", "sea", "beach", "garden"],
                "autumn": ["autumn", "harvest", "leaves", "moon"]}
def seasonal_terms(hemisphere="north"):
    m = datetime.date.today().month
    if hemisphere == "south":
        m = (m + 5) % 12 + 1
    season = ("winter", "spring", "summer", "autumn")[((m % 12) // 3)]
    return SEASON_TERMS[season]

# Date-ranged holiday search bias (month,day) inclusive; last range wraps the year end.
# The holiday's own name leads the list so a typed subject can combine into e.g. "cats christmas".
HOLIDAYS = [
    ((10, 24), (10, 31), ["halloween", "skeleton", "witch", "ghost", "skull"]),   # Halloween
    ((12, 20), (12, 27), ["christmas", "nativity", "angel", "snow"]),             # Christmas
    ((2, 10),  (2, 15),  ["valentine", "lovers", "cupid", "romance"]),            # Valentine's
    ((12, 30), (1, 2),   ["new year", "feast", "celebration", "fireworks"]),      # New Year
]
def holiday_terms():
    md = (datetime.date.today().month, datetime.date.today().day)
    for start, end, terms in HOLIDAYS:
        within = (start <= md <= end) if start <= end else (md >= start or md <= end)
        if within:
            return terms
    return None

# Live weather -> search bias. open-meteo is keyless; it reports a WMO weather code
# which we bucket into a handful of moods, each with its own art search terms.
WEATHER_TERMS = {
    "clear": ["sunshine", "sunny", "blue sky", "summer"],
    "cloud": ["clouds", "overcast", "grey sky"],
    "fog":   ["fog", "mist", "haze"],
    "rain":  ["rain", "storm", "umbrella", "rainy day"],
    "snow":  ["snow", "winter", "frost", "blizzard"],
    "storm": ["storm", "lightning", "tempest", "thunder"],
}
def _wmo_bucket(code):
    if code in (1, 2, 3):                       return "cloud"
    if code in (45, 48):                        return "fog"
    if code in (71, 73, 75, 77, 85, 86):        return "snow"
    if code in (95, 96, 99):                    return "storm"
    if 51 <= code <= 82:                        return "rain"   # drizzle/rain/showers
    return "clear"                              # 0 clear, and anything unexpected

def _geolocate():
    """Best-effort (lat, lon) from the machine's public IP, cached ~7 days. Keyless."""
    cache = os.path.join(CFG, "geo.json")
    try:
        if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 7*86400:
            g = json.load(open(cache)); return g.get("lat"), g.get("lon")
    except Exception:
        pass
    j = met_json("https://ipapi.co/json/", timeout=10)
    lat, lon = j.get("latitude"), j.get("longitude")
    if lat is not None and lon is not None:
        try:
            os.makedirs(CFG, exist_ok=True); json.dump({"lat": lat, "lon": lon}, open(cache, "w"))
        except Exception:
            pass
        return lat, lon
    return None, None

def weather_terms(latitude=None, longitude=None):
    """Search terms matching the current weather at (lat,lon) via open-meteo (keyless).
    Falls back to IP geolocation when no coordinates are configured; None if it can't tell."""
    lat, lon = latitude, longitude
    if lat is None or lon is None:
        lat, lon = _geolocate()
    if lat is None or lon is None:
        return None
    j = met_json("https://api.open-meteo.com/v1/forecast",
                 params={"latitude": lat, "longitude": lon, "current_weather": "true"}, timeout=15)
    code = (j.get("current_weather") or {}).get("weathercode")
    if code is None:
        return None
    bucket = _wmo_bucket(int(code))
    print(f"  weather: code {code} -> {bucket}")
    return WEATHER_TERMS.get(bucket)

def on_this_day_terms():
    """Search terms from real historical events on today's calendar date (Wikipedia's
    'On this day', keyless). Prefers OLDER events (they map to museum collections far
    better than modern news) and returns several candidate titles, or None."""
    t = datetime.date.today()
    j = met_json(f"https://en.wikipedia.org/api/rest_v1/feed/onthisday/events/{t.month:02d}/{t.day:02d}",
                 timeout=15)
    events = j.get("events") or []
    if not events:
        return None
    events.sort(key=lambda e: e.get("year") or 9999)     # oldest first
    pool = events[:max(6, len(events)//2)]               # from the older half
    random.shuffle(pool)
    terms = []
    for ev in pool:
        for pg in (ev.get("pages") or []):               # one salient page title per event
            name = (pg.get("normalizedtitle") or pg.get("title") or "").replace("_", " ").strip()
            if name and not re.fullmatch(r"\d{1,4}", name) and "List of" not in name:
                terms.append(name); break
        if len(terms) >= 6:
            break
    if terms:
        print(f"  on this day: {'; '.join(terms)}")
    return terms or None

def bias_terms(subject="", holidays=False, seasonal=False, hemisphere="north",
               weather=False, on_this_day=False, latitude=None, longitude=None):
    """Search terms a special mode wants, or None for 'normal'. A typed subject COMBINES
    with an active bias (e.g. 'cats' in December -> 'cats christmas'). When several biases
    are on, the most specific wins: holiday > on-this-day > weather > season."""
    base = (holiday_terms() if holidays else None) \
        or (on_this_day_terms() if on_this_day else None) \
        or (weather_terms(latitude, longitude) if weather else None) \
        or (seasonal_terms(hemisphere) if seasonal else None)
    subject = (subject or "").strip()
    if subject and base:
        return [f"{subject} {t}" for t in base]
    if subject:
        return [subject]
    return base
TMP = "/tmp/frame_art"
# Your Frame's wireless MAC — set it here or via the FRAME_MAC env var / --mac.
# Find it on the TV: Settings > General/Support > About This TV (or your router).
FRAME_MAC = os.environ.get("FRAME_MAC", "")
HOME = os.path.expanduser("~")
CFG = os.path.join(HOME, ".config/frame")
HEARTBEAT = os.path.join(CFG, "last_run.txt")
STATE = os.path.join(CFG, "uploaded.json")
CONFIG = os.path.join(CFG, "config.json")   # written by the web GUI, read here for defaults

# Defaults the GUI can override via config.json.
DEFAULTS = {"mac": "", "ip": None, "description": "made-up", "content": "museum",
            "all_types": True, "types": [], "placard": False, "qr": True, "mat": "blur",
            "fetch": 1, "replace": True, "frequency": "daily", "time": "07:30",
            "every": 1, "every_unit": "days",
            "ntfy_topic": "", "tone": ["whimsical"], "source": "modern", "orientation": "landscape",
            "pinned": False, "seasonal": False, "hemisphere": "north",
            "subject": "", "holidays": False, "weather": False, "on_this_day": False,
            "seasonal_chance": 0.0, "holidays_chance": 0.0, "weather_chance": 0.0, "on_this_day_chance": 0.0,
            "googly": False, "googly_chance": 0.0, "googly_strictness": 0.5,
            "latitude": None, "longitude": None, "tone_weights": {},
            "watch_on_fail": True, "watch_interval": 60, "watch_timeout": 180,
            "fill": True, "fill_tolerance": 0.2, "fill_mat": True, "max_upscale": 1.6,
            "exclude_terms": ["church", "temple", "cathedral", "mosque", "protest", "homeless", "portrait"],
            "layout_version": 2}
DEFAULTS.update(fcal.CAL_DEFAULTS)
# layout_version 2 (2026-11): fullscreen by default. A config saved before it is moved over
# once: label off, smart fill on a blurred backdrop, and modern sources instead of museums.
LAYOUT_VERSION = 2
FULLSCREEN_LAYOUT = {"placard": False, "fill": True, "fill_mat": True, "fill_tolerance": 0.2, "mat": "blur"}
_TONE_WEIGHTS = None   # per-run override for made-up-voice weights (set from --tone-weights), else config's
STATUS = os.path.join(CFG, "status.json")   # last-run outcome, for alerts + the dashboard
HISTORY = os.path.join(CFG, "history.json") # recently displayed pieces (for no-repeats + dashboard)
BLOCKLIST = os.path.join(CFG, "blocklist.json")  # ids the user has banned
PENDING_DELETE = os.path.join(CFG, "pending_delete.json")  # TV uploads of banned pieces still to remove
CURRENT_IMG = os.path.join(CFG, "current.jpg")   # a copy of what's on the TV now (dashboard thumb)
HIST_IMG_DIR = os.path.join(CFG, "history_imgs") # recent renders, kept so you can step back/forward
NAV = os.path.join(CFG, "nav.json")              # where you currently are when browsing history
FAVS_DIR = os.path.join(CFG, "favourites")       # saved favourite images
FAVOURITES = os.path.join(CFG, "favourites.json")  # favourite metadata
HISTORY_MAX = 40                            # how many past pieces (and their images) to keep
# Every piece put on the TV, oldest first. History records one piece per run (the one
# displayed), so with fetch 5 the other four were never avoided and came back within hours.
SHOWN = os.path.join(CFG, "shown.json")
SHOWN_MAX = 1000
LAST_PIECES = []                            # meta of pieces prepped this run (for status)
# The family calendar: clean (calendar-free) copies of the pieces on the TV, so the calendar
# can be redrawn on them without fetching new art, and what was last drawn.
CAL_STATE = os.path.join(CFG, "calendar_state.json")
CAL_TICK = os.path.join(CFG, "calendar_tick.json")  # when the last full check ran, and whether the TV was up
CAL_EVERY_SEC = 15 * 60                              # a full check (redraw or next picture) this often
CAL_JOB_LIMIT = 300                                  # a full check gives up after this long (seconds)
STAY_ON = os.path.join(CFG, "stay_on.json")          # armed by a picture change: wake the TV if it then switches off
STAY_ON_SEC = 5 * 60                                 # ...within this long (it goes about 90 s after the change)
CAL_LOG = os.path.join(CFG, "calendar_log.tsv")      # one line per calendar job, for judging how
                                                     # dependable the TV is (config calendar_log moves it)
CAL_CLEAN = os.path.join(CFG, "calendar_clean")

def history_navlist():
    """History entries whose saved image still exists — the pieces you can browse back to."""
    return [h for h in _load_list(HISTORY) if h.get("file") and os.path.exists(h["file"])]

def nav_get():
    try:
        return int(json.load(open(NAV)).get("index", -1))
    except Exception:
        return -1

def nav_set(i):
    _save_list(NAV, {"index": i})

def _load_list(path):
    try:
        return json.load(open(path)) if os.path.exists(path) else []
    except Exception:
        return []

def _save_list(path, data):
    try:
        os.makedirs(CFG, exist_ok=True); json.dump(data, open(path, "w"))
    except Exception:
        pass

def record_shown(ids):
    """Add `ids` to the shown list as the newest, keeping each id once."""
    ids = [str(i) for i in ids if i]
    if not ids:
        return
    new = set(ids)
    shown = [i for i in _load_list(SHOWN) if str(i) not in new] + ids
    _save_list(SHOWN, shown[-SHOWN_MAX:])

def shown_order():
    """Ids already put on the TV, oldest first: history (which predates the shown list), then
    the shown list. An id appears once, at its latest position."""
    order = [str(h.get("id")) for h in _load_list(HISTORY) if h.get("id")] + [str(i) for i in _load_list(SHOWN)]
    latest = {cid: n for n, cid in enumerate(order)}
    return [cid for n, cid in enumerate(order) if latest[cid] == n]

def ban_piece(pid, content_ids=()):
    """Never show `pid` again. Blocklisting alone only stops it being fetched: its upload
    stays among the pieces the TV's own slideshow cycles, so it kept coming back (2026-11).
    So also queue every TV upload of it for deletion (done on the next connection, since the
    TV may be asleep) and drop it from the Back/Forward history and the favourites.
    Returns the upload ids queued."""
    pid = str(pid)
    bl = _load_list(BLOCKLIST)
    if pid not in bl:
        bl.append(pid)
        _save_list(BLOCKLIST, bl)
    hist = _load_list(HISTORY)
    cids = [str(c) for c in content_ids if c]
    cids += [str(h["content_id"]) for h in hist if str(h.get("id")) == pid and h.get("content_id")]
    cids = list(dict.fromkeys(cids))
    pend = _load_list(PENDING_DELETE)
    _save_list(PENDING_DELETE, list(dict.fromkeys([str(c) for c in pend] + cids)))
    kept = [h for h in hist if str(h.get("id")) != pid]
    if len(kept) != len(hist):
        _save_list(HISTORY, kept)
        nav_set(len(history_navlist()) - 1)          # indices shifted: back to the newest
    favs = _load_list(FAVOURITES)
    left = [f for f in favs if str(f.get("id")) != pid]
    if len(left) != len(favs):
        for f in favs:
            if str(f.get("id")) == pid and f.get("file"):
                try: os.remove(f["file"])
                except OSError: pass
        _save_list(FAVOURITES, left)
    return cids

def banned_upload_ids():
    """TV uploads that have to go: the queue from ban_piece, plus any upload in history of a
    banned piece (which also catches bans made before the queue existed)."""
    banned = {str(x) for x in _load_list(BLOCKLIST)}
    ids = [str(c) for c in _load_list(PENDING_DELETE)]
    ids += [str(h["content_id"]) for h in _load_list(HISTORY)
            if h.get("content_id") and str(h.get("id")) in banned]
    return list(dict.fromkeys(i for i in ids if i))

def migrate_config(saved):
    """Bring a saved config.json dict up to LAYOUT_VERSION in place. True if it changed."""
    if not isinstance(saved, dict):
        return False
    try:                                          # a hand-edited value must not break loading
        version = int(saved.get("layout_version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version >= LAYOUT_VERSION:
        return False
    saved.update(FULLSCREEN_LAYOUT)
    if saved.get("source") in (None, "met", "cleveland", "any"):
        saved["source"] = "modern"
    saved["layout_version"] = LAYOUT_VERSION
    return True

def load_config():
    cfg = dict(DEFAULTS)
    try:
        if os.path.exists(CONFIG):
            with open(CONFIG) as f:
                saved = json.load(f)
            if migrate_config(saved):
                try:
                    with open(CONFIG, "w") as f:
                        json.dump(saved, f, indent=2)
                    print("  config moved to the fullscreen layout (label off, modern sources)")
                except Exception as e:
                    print(f"  ! config migration not saved: {str(e)[:80]}", file=sys.stderr)
            cfg.update({k: v for k, v in saved.items() if v is not None})
    except Exception as e:
        print(f"  ! config read: {str(e)[:80]}", file=sys.stderr)
    return cfg

def read_status():
    """The last recorded run outcome — what the panel believes is currently on the TV."""
    try:
        return json.load(open(STATUS))
    except Exception:
        return {}

def write_status(ok, message, extra=None):
    """Record the last run's outcome (the dashboard + alerts read this)."""
    d = {"ok": ok, "when": datetime.datetime.now().isoformat(timespec="seconds"), "message": message}
    if extra:
        d.update(extra)
    try:
        os.makedirs(CFG, exist_ok=True); json.dump(d, open(STATUS, "w"), indent=2)
    except Exception:
        pass

def ntfy_alert(title, message):
    """Push a phone notification via ntfy.sh if a topic is configured (headless-friendly)."""
    topic = load_config().get("ntfy_topic")
    if not topic:
        return
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                      headers={"Title": title, "Priority": "high", "Tags": "framed_picture"}, timeout=10)
    except Exception:
        pass

# ---------- polite, cached HTTP (avoids hammering / rate-limit 403s) ----------
CACHE_DIR = os.path.join(CFG, "cache")

def http_get(url, params=None, headers=None, tries=4, timeout=30):
    """GET with exponential backoff on 403/429/5xx and transient errors. Returns a
    Response or None."""
    delay = 1.5
    for _ in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers or HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r
            if r.status_code not in (403, 429, 500, 502, 503, 504):
                return r
        except Exception:
            pass
        time.sleep(delay); delay *= 2
    return None

def met_json(url, params=None, timeout=30):
    r = http_get(url, params=params, timeout=timeout)
    try:
        return r.json() if r is not None else {}
    except Exception:
        return {}

def met_object(oid):
    """A single object record, cached on disk forever (records are immutable)."""
    p = os.path.join(CACHE_DIR, f"obj_{oid}.json")
    try:
        if os.path.exists(p):
            return json.load(open(p))
    except Exception:
        pass
    o = met_json(MET_OBJECT.format(id=oid))
    if o.get("objectID"):
        try:
            os.makedirs(CACHE_DIR, exist_ok=True); json.dump(o, open(p, "w"))
        except Exception:
            pass
    return o

# ---------- locate the TV by MAC (verify reachability, avoid stale ARP) ----------
_MAC_RE = re.compile(r"\b(?:[0-9a-fA-F]{1,2}[:-]){5}[0-9a-fA-F]{1,2}\b")

def _norm_mac(mac):
    """A MAC as lowercase zero-padded octets, or None if it isn't one. Both sides need this
    before they're compared: macOS/BSD `arp` prints octets unpadded (ether_ntoa), so a TV
    whose MAC is a0:d0:5b:01:23:56 shows up as a0:d0:5b:1:23:56 and never matches raw."""
    parts = re.split(r"[:-]", (mac or "").strip().lower())
    if len(parts) != 6 or not all(re.fullmatch(r"[0-9a-f]{1,2}", p) for p in parts):
        return None
    return ":".join(p.zfill(2) for p in parts)

def _arp_ips_for_mac(mac):
    """Every IP the ARP table maps to `mac`, best candidate first. One device commonly has
    two entries — a routable lease and a self-assigned 169.254.x link-local — and the
    link-local one can't be connected to, so it sorts last rather than winning on table
    order. (On a real LAN this is not rare: 3 of 31 entries on the machine this was found
    on were such duplicates.)"""
    want = _norm_mac(mac)
    if not want:
        return []
    try:
        out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []                                    # no `arp` command (see _net_tools_missing)
    ips = []
    for line in out.splitlines():
        m = re.search(r"\((\d+\.\d+\.\d+\.\d+)\)", line)
        if not m:
            continue
        if any(_norm_mac(c) == want for c in _MAC_RE.findall(line)) and m.group(1) not in ips:
            ips.append(m.group(1))
    return sorted(ips, key=lambda ip: ip.startswith("169.254."))

def _arp_ip_for_mac(mac):
    """The best IP the ARP table maps to `mac`, or None."""
    ips = _arp_ips_for_mac(mac)
    return ips[0] if ips else None

# 1-second timeout flag differs by OS: -t on macOS is seconds, but on Linux -t is TTL,
# so Linux needs -W. (Getting this wrong makes a /24 sweep hang on every dead IP.)
_PING = ["ping", "-c1"] + (["-t", "1"] if platform.system() == "Darwin" else ["-W", "1"])

def _net_tools_missing():
    """Which discovery commands this machine hasn't got. Slim containers (python:*-slim) and
    minimal distros ship neither; without them a MAC can't be mapped to an IP at all."""
    return [t for t in ("ping", "arp") if not shutil.which(t)]

APT_FOR = {"ping": "iputils-ping", "arp": "net-tools"}

def _reachable(ip):
    try:
        return subprocess.run(_PING + [ip], capture_output=True).returncode == 0
    except Exception:
        return False                                 # no `ping` command — fall back to ARP

def resolve_frame_ip(preferred, mac):
    # trust preferred only if it actually answers and maps to the MAC (it may not be the
    # table's first entry for that MAC, so check every address the MAC resolves to)
    if preferred and _reachable(preferred) and preferred in _arp_ips_for_mac(mac):
        return preferred
    # otherwise sweep to populate the ARP table, then take a *reachable* ARP match
    base = ".".join((preferred or "192.168.1.1").split(".")[:3])
    if shutil.which("ping"):
        procs = [subprocess.Popen(_PING + [f"{base}.{i}"],
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for i in range(1, 255)]
        for p in procs:
            p.wait()
    # Actually verify, which this never did despite the comment above: a MAC with both a
    # lease and a link-local entry could hand back the address that can't be connected to.
    # A Frame in standby still answers ping even with its art port shut, so ping is enough.
    candidates = _arp_ips_for_mac(mac)
    for ip in candidates:
        if _port_open(ip) or _reachable(ip):
            return ip
    return candidates[0] if candidates else None

# ---------- wake + art-channel readiness ----------
def _no_token(text):
    """The TV echoes each client's pairing token in its channel events; keep it out of logs."""
    return re.sub(r"(['\"]token['\"]\s*:\s*)['\"][^'\"]*['\"]", r"\1'...'", str(text))

def wake(mac):
    if send_magic_packet:
        try:
            send_magic_packet(mac)
        except Exception:
            pass

def ensure_art_ready(art, mac, wait, retries):
    """WoL (only if mac is given), wait, then probe the art channel. Raises if it never answers.
    WoL is opt-in: a magic packet powers a switched-off Frame up into live TV, not art mode."""
    last = None
    for i in range(1, retries + 1):
        if mac:
            wake(mac)
        if mac or i > 1:
            time.sleep(wait)
        for probe in ("get_artmode", "get_current", "available"):
            fn = getattr(art, probe, None)
            if fn:
                try:
                    fn()
                    return
                except Exception as e:
                    last = e
                    break
        print(f"  art channel not ready ({i}/{retries}): {_no_token(last)}", file=sys.stderr)
    raise RuntimeError(f"Frame art channel unresponsive after {retries} wake attempts ({_no_token(last)}). "
                       "Enable 'Power On with Mobile' / Wake-on-LAN on the TV, or run when it's awake.")

# ---------- auto-watch: when the TV is asleep, retry the push once it wakes ----------
WATCH_PID = os.path.join(CFG, "watcher.pid")
WATCH_LOG = os.path.join(CFG, "watcher.log")

class _Unreachable(RuntimeError):
    """The push can't happen right now — TV asleep, off the LAN, or being watched."""

def _port_open(ip, port=8002, timeout=3):
    """True if a TCP connection to ip:port succeeds — i.e. the art API is actually up
    (the TV can answer pings in standby while this port stays closed)."""
    if not ip:
        return False
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False

def tv_ready(preferred, mac, deep=False):
    """The TV's IP if its art channel (port 8002) is accepting connections, else None.
    Fast path probes the known IP; `deep` re-resolves by MAC in case the IP changed."""
    if _port_open(preferred):
        return preferred
    if deep:
        ip = resolve_frame_ip(preferred, mac)
        if ip and _port_open(ip):
            return ip
    return None

def tv_in_use(art):
    """True if the TV is switched on with art mode OFF — i.e. someone is actually
    watching it. In art mode, asleep, or unreachable all return False."""
    try:
        return str(art.get_artmode()).strip().lower() == "off"
    except Exception:
        return False                                     # can't tell — don't block the push

def ensure_art_mode(art):
    """--art-mode (only the panel's Change-now button): if the TV is on but showing TV or an
    input, switch it to Art Mode so the new piece is seen. A TV that's off or asleep can't be
    reached at all, so this never turns one on. Never fails the push. True if it switched."""
    try:
        if str(art.get_artmode()).strip().lower() == "on":
            return False
        art.set_artmode("on")
        print("Switched the TV to Art Mode.")
        return True
    except Exception as e:
        print(f"  ! couldn't switch to Art Mode: {str(e)[:100]}", file=sys.stderr)
        return False

TOKEN = os.path.join(CFG, "token.txt")           # the TV's remote-control pairing, if it has one

def art_mode_after_wake(ip, token_file=None, tries=4, gap=5):
    """After WE woke the TV: check it came up in Art Mode, and if the art channel says it is
    showing TV instead (Wake-on-LAN can do that), ask for Art Mode. Returns a few words for the
    log ("" = it was in Art Mode). A channel that doesn't answer is reported and left alone: a
    silent channel has been seen with Art Mode on the screen, so it is no reason to press power.
    Only call this straight after our own wake: at any other time a TV out of Art Mode is being
    watched."""
    def mode():
        for i in range(tries):
            try:
                art = connect_art(ip, token_file or TOKEN, 8)
                return art, str(art.get_artmode()).strip().lower()
            except Exception:
                if i < tries - 1:
                    time.sleep(gap)
        return None, None
    art, was = mode()
    if was == "on":
        return ""
    if was is None:
        return "; the art channel isn't answering"
    try:
        art.set_artmode("on")
    except Exception as e:
        return f"; it came up showing TV and wouldn't switch ({str(e)[:60]})"
    time.sleep(gap)
    return ("; it came up showing TV, switched to Art Mode" if mode()[1] == "on"
            else "; it came up showing TV and is still not in Art Mode")

def _pid_is_watcher(pid):
    """True if `pid` really is one of our watchers. A pid file outlives a SIGKILLed watcher, so
    without this a recycled pid wedges every later run into 'a watcher is already waiting' —
    and /stop-watch would signal an unrelated process."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"frame_push" in f.read()
    except FileNotFoundError:
        pass                                             # no /proc (macOS) — ask ps instead
    except Exception:
        return True
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return "frame_push" in out if out else False
    except Exception:
        return True                                      # can't tell — don't spawn a duplicate

def _watcher_running():
    """True if a watcher process from a previous run is still alive (avoid duplicates)."""
    try:
        with open(WATCH_PID) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)                                  # signal 0 only checks the pid exists
    except Exception:
        return False
    return _pid_is_watcher(pid)

def _spawn_watcher(argv):
    """Relaunch this script in --watch mode, detached, so it outlives a quick
    scheduler/panel invocation and keeps polling for the TV."""
    cmd = [sys.executable, os.path.abspath(__file__), "--watch"] + [a for a in argv if a != "--watch"]
    try:
        os.makedirs(CFG, exist_ok=True)
        log = open(WATCH_LOG, "a")
        p = subprocess.Popen(cmd, start_new_session=True, stdout=log, stderr=subprocess.STDOUT)
        open(WATCH_PID, "w").write(str(p.pid))
        return True
    except Exception as e:
        print(f"  ! couldn't start watcher: {str(e)[:100]}", file=sys.stderr)
        return False

def _maybe_watch(args, reason):
    """Handle a 'TV unreachable' outcome: hand off to a background watcher that retries
    when the TV wakes, or (if we ARE the watcher, or it's disabled/interactive) fail."""
    if load_config().get("calendar_enabled") and not getattr(args, "_watching", False):
        _cal_log("art change deferred", reason)
    if getattr(args, "_watching", False):
        raise _Unreachable(reason)                       # we're the watcher — keep polling
    if not getattr(args, "watch_on_fail", True) or getattr(args, "no_record", False) or getattr(args, "files", None):
        raise RuntimeError(reason)                       # auto-watch off, or interactive nav/files
    if _watcher_running():
        print("  a watcher is already waiting for the TV.")
        write_status(False, reason + " A watcher is already waiting to retry.", {"waiting": True})
        return
    if _spawn_watcher(getattr(args, "_argv", [])):
        msg = reason + " Watching in the background — the art will change once the TV is free."
        print("  " + msg); write_status(False, msg, {"waiting": True}); ntfy_alert("Frame art waiting", msg)
    else:
        raise RuntimeError(reason)

def _watch_loop(args):
    """Poll until the TV's art channel is up, then do the real push. Gives up after
    watch_timeout minutes."""
    args._watching = True
    args.watch = False
    # Once the TV wakes, be extra patient about the art channel warming up (and about
    # someone accepting the on-TV pairing prompt) — more than a snappy foreground run.
    args.retries = max(int(getattr(args, "retries", 4) or 4), 6)
    args.wake_wait = max(int(getattr(args, "wake_wait", 12) or 12), 15)
    interval = max(10, int(getattr(args, "watch_interval", 60) or 60))
    mins = max(1, int(getattr(args, "watch_timeout", 180) or 180))
    deadline = time.time() + mins * 60
    print(f"Watcher up (pid {os.getpid()}): polling every {interval}s for up to {mins} min.")
    try:
        os.makedirs(CFG, exist_ok=True); open(WATCH_PID, "w").write(str(os.getpid()))
    except Exception:
        pass
    write_status(False, "Waiting for the TV to be free (awake, not being watched), then it'll change the art.", {"waiting": True})
    i = 0
    try:
        while time.time() < deadline:
            ip = tv_ready(args.ip, args.mac, deep=(i % 5 == 0))
            if ip:
                args.ip = ip
                print("TV art channel is up — trying the push.")
                try:
                    return run(args)
                except _Unreachable as e:
                    print(f"  deferred: {e}")            # asleep again, or being watched; keep waiting
                    hang_up()                            # don't hold the line until the next try
            i += 1
            time.sleep(interval)
        gave = "Gave up — the TV didn't wake within the watch window."
        print(gave); write_status(False, gave); ntfy_alert("Frame art gave up", gave)
    finally:
        try:
            os.remove(WATCH_PID)
        except Exception:
            pass

# ---------- talking to the TV ----------
def locate_frame(args):
    """The Frame's IP, or None if it simply isn't answering. Raises with the fix when the
    machine is missing the commands discovery needs — no amount of retrying helps there."""
    if not args.mac:
        raise RuntimeError("No TV MAC set. Pass --mac AA:BB:CC:DD:EE:FF, or set FRAME_MAC in "
                           "the environment. Find it on the Frame under About This TV, or your router.")
    print("Locating the Frame...")
    ip = resolve_frame_ip(args.ip, args.mac)
    if ip:
        print(f"Frame at {ip}")
        return ip
    missing = _net_tools_missing()
    if missing:
        raise RuntimeError(
            f"Can't locate the Frame: this machine has no {' or '.join(missing)} command, "
            "which is how a MAC address is mapped to an IP. Install it (Debian/Ubuntu: "
            f"sudo apt install {' '.join(APT_FOR[t] for t in missing)}).")
    return None

_open_channels = []                              # art connections this process hasn't hung up yet

def hang_up():
    """Close every art connection this process opened. The 2022 Frame's art service stops
    answering after a while (samsung-tv-ws-api blames a memory leak) and only a power cut brings it
    back, so don't leave the TV holding connections nobody is using."""
    while _open_channels:
        try:
            _open_channels.pop().close()
        except Exception:
            pass                                         # already gone

atexit.register(hang_up)

def connect_art(ip, token_file, timeout):
    """A new art connection, hanging up any earlier one first (a closed one that gets used
    again simply reconnects)."""
    from samsungtvws import SamsungTVWS
    hang_up()
    art = SamsungTVWS(host=ip, port=8002, token_file=token_file, timeout=timeout).art()
    _open_channels.append(art)
    return art

def open_art(args, ip):
    return connect_art(ip, args.token_file, args.timeout)

# ---------- wiping the TV's uploaded images ----------
# The Frame files everything uploaded to it under "My Photos", and those content ids start
# with MY (e.g. MY_F2205). Samsung's own bundled and store pieces start SAM- and are left
# alone on purpose: they can't be re-downloaded once removed.
UPLOAD_ID_PREFIX = "MY"

def user_upload_ids(art):
    """Content ids of every uploaded image on the TV, Samsung's own art excluded."""
    try:
        items = art.available() or []
    except Exception as e:
        raise RuntimeError(f"Couldn't read the TV's image list: {str(e)[:120]}")
    ids = []
    for it in items:
        cid = str((it or {}).get("content_id") or "")
        if cid.upper().startswith(UPLOAD_ID_PREFIX) and cid not in ids:
            ids.append(cid)
    return ids

def wipe_uploads(art, batch=20):
    """Delete every uploaded image from the TV. Returns (attempted_ids, deleted_ids).

    What actually went is confirmed by re-reading the TV's list rather than trusting
    delete_list's return value: that compares the echoed payload to what was sent and
    reports False whenever the TV replies in a different order, which would understate
    a deletion that did happen."""
    attempted = user_upload_ids(art)
    if not attempted:
        return [], []
    for i in range(0, len(attempted), batch):
        chunk = attempted[i:i + batch]
        try:
            art.delete_list(chunk)
        except Exception as e:
            print(f"  ! batch delete failed ({str(e)[:80]}) — falling back to one at a time",
                  file=sys.stderr)
            for cid in chunk:                    # one bad id must not strand the rest
                try:
                    art.delete(cid)
                except Exception as e2:
                    print(f"  ! {cid}: {str(e2)[:80]}", file=sys.stderr)
    left = set(user_upload_ids(art))
    return attempted, [cid for cid in attempted if cid not in left]

def _upload_no(cid):
    """MY_F2598 -> 2598: the TV numbers uploads in order, so this sorts them newest-last."""
    m = re.search(r"(\d+)$", cid)
    return int(m.group(1)) if m else -1

def _delete_ids(art, ids, batch=20):
    """Delete `ids` from the TV in batches, one at a time if a batch fails. Callers re-read
    the TV's list to see what really went."""
    ids = list(ids)
    for i in range(0, len(ids), batch):
        chunk = ids[i:i + batch]
        try:
            art.delete_list(chunk)
        except Exception:
            for cid in chunk:
                try: art.delete(cid)
                except Exception: pass

def purge_banned(art, batch=20):
    """Delete the TV uploads of banned pieces. Ones that wouldn't go stay queued for the next
    run; ones already off the TV leave the queue. Never fails the push. Returns ids removed."""
    want = banned_upload_ids()
    if not want:
        return []
    try:
        doomed = [c for c in want if c in set(user_upload_ids(art))]
        _delete_ids(art, doomed, batch)
        left = set(user_upload_ids(art)) if doomed else set()
        _save_list(PENDING_DELETE, [str(c) for c in _load_list(PENDING_DELETE) if str(c) in left])
        gone = [c for c in doomed if c not in left]
        if gone:
            print(f"Removed {len(gone)} banned upload(s) from the TV")
        if left & set(doomed):
            print(f"  ! {len(left & set(doomed))} banned upload(s) wouldn't delete, will retry next run",
                  file=sys.stderr)
        return gone
    except Exception as e:
        print(f"  ! banned uploads not removed yet: {str(e)[:120]}", file=sys.stderr)
        return []

def prune_uploads(art, keep, recent=1, batch=20):
    """After a replace push: delete every uploaded image except `keep` and the newest others
    up to `recent` in all (so the TV's own slideshow has a few to cycle through if this
    script, the Mac or the internet goes down), then re-read the TV's list to report what
    really went. Pruning against the TV's own list (not the one id saved
    in uploaded.json) is what stops strays piling up: panel pushes, history browsing and
    half-finished runs each overwrote that id, so 450+ old pieces built up in the rotation."""
    try:
        spare = max(0, recent - len(set(keep)))
        banned = set(banned_upload_ids())        # never spared for the slideshow
        older = sorted((c for c in user_upload_ids(art) if c not in set(keep)), key=_upload_no, reverse=True)
        spared = set([c for c in older if c not in banned][:spare])
        old = [c for c in older if c not in spared]
        _delete_ids(art, old, batch)
        if old:
            stuck = [cid for cid in user_upload_ids(art) if cid in set(old)]
            print(f"Removed {len(old) - len(stuck)} older upload(s)"
                  + (f"; {len(stuck)} wouldn't delete, will retry next run" if stuck else ""))
    except Exception as e:
        print(f"  ! prune skipped: {str(e)[:120]}", file=sys.stderr)

def ensure_slideshow(art, minutes, shuffle=True):
    """Keep the TV's own slideshow over My Photos at `minutes` (0 = off). It runs on the TV
    itself, so the kept pieces keep changing when nothing else is working. Shuffled, except
    while the family calendar is on: in order, the week and month pictures (uploaded
    alternately) take turns. Only set when it differs, so a push doesn't restart the TV's
    timer. (No auto-rotation fallback: that call hangs on the QA43LS03B.)"""
    want = str(minutes) if minutes and minutes > 0 else "off"
    kind = "shuffleslideshow" if shuffle else "slideshow"
    try:
        cur = art.get_slideshow_status() or {}
        if str(cur.get("value")) == want and (want == "off" or (cur.get("category_id") == "MY-C0002"
                                                                 and cur.get("type", kind) == kind)):
            return True
        art.set_slideshow_status(duration=max(0, minutes or 0), type=shuffle, category=2)
        print("Slideshow " + (f"every {minutes} min over the kept pieces"
                              + ("" if shuffle else ", in order") if want != "off" else "off"))
        return True
    except Exception as e:
        print(f"  ! slideshow not set: {str(e)[:100]}", file=sys.stderr)
        return False

def do_wipe(args):
    """--wipe: remove every uploaded image from the TV. Irreversible."""
    ip = locate_frame(args)
    if not ip:                                   # a wipe is a deliberate, immediate action:
        raise RuntimeError(                      # never hand it to a background watcher
            f"Frame (MAC {args.mac}) not found on the network. Wake the TV and try again.")
    os.makedirs(CFG, exist_ok=True)
    art = open_art(args, ip)
    if not args.no_wake:
        print("Waking the Frame and waiting for the art channel...")
        ensure_art_ready(art, args.mac if args.wol else None, args.wake_wait, args.retries)
        print("Art channel is up.")

    ids = user_upload_ids(art)
    print(f"uploads: {len(ids)}")                # machine-readable; the panel parses this
    if args.dry_run:
        return
    if not ids:
        print("Nothing to wipe — the TV has no uploaded images.")
        return
    print(f"Deleting {len(ids)} uploaded image(s)...")
    attempted, deleted = wipe_uploads(art)
    print(f"deleted: {len(deleted)} of {len(attempted)}")

    # Local state that named those ids is now stale. History and favourites are kept: they
    # are local image files, and browsing back re-uploads one, so they still work.
    try:
        if os.path.exists(STATE):
            os.remove(STATE)                     # the "previous batch" to prune no longer exists
        if os.path.exists(CURRENT_IMG):
            os.remove(CURRENT_IMG)               # nothing of ours is on the TV to show a thumb of
    except Exception as e:
        print(f"  ! couldn't clear local state: {str(e)[:80]}", file=sys.stderr)

    missed = len(attempted) - len(deleted)
    msg = f"Wiped {len(deleted)} image(s) from the TV."
    if missed:
        msg += f" {missed} could not be deleted."
    write_status(bool(deleted) or not attempted, msg)
    print(msg)

# ---------- image prep ----------
def slug(s, n=50):
    s = re.sub(r"[^\w\s-]", "", s).strip().lower()
    return re.sub(r"[\s_-]+", "-", s)[:n] or "art"

# Placard geometry: outer margin, label column width, gap between art and label.
PLACARD_M, PLACARD_TEXT_W, PLACARD_GAP = 165, 1040, 130

def fill_target(placard):
    """The (w, h) the artwork has to fill in 'fill the screen' mode: the whole
    canvas, or the art region left of the label when the placard is on."""
    cw, ch = CANVAS
    if placard:
        return cw - 2*PLACARD_M - PLACARD_TEXT_W - PLACARD_GAP, ch - 2*PLACARD_M
    return cw, ch

def crop_loss(aw, ah, tw, th):
    """Fraction of an aw x ah image that is trimmed away when it is centre-cropped
    to the tw x th shape (0 = exact fit, 0.5 = half the picture gone)."""
    if not aw or not ah:
        return 1.0
    r, t = aw/ah, tw/th
    return 1 - t/r if r > t else 1 - r/t

def display_scale(aw, ah, placard, fill):
    """How much an aw x ah source gets enlarged on screen under the current layout
    (1.0 = shown at its own size). Old, small museum scans blown up 4-5x look awful."""
    if fill:
        tw, th = fill_target(placard)
        return max(tw/aw, th/ah)               # cover-crop: the tighter axis sets the scale
    if placard:
        rw, rh = fill_target(True)
        return min(rw/aw, rh/ah)
    return min(CANVAS[0]*MARGIN/aw, CANVAS[1]*MARGIN/ah)

def too_small(aw, ah, placard, fill, max_upscale):
    """True if showing an aw x ah source would enlarge it more than `max_upscale`."""
    return not aw or not ah or display_scale(aw, ah, placard, fill) > max_upscale

def fills_screen(aw, ah, tw, th, fill, fill_tol):
    """Whether a piece is shown edge to edge: fill mode is on and trimming it to the
    tw x th shape loses no more than fill_tol of the picture."""
    return bool(fill) and bool(aw) and bool(ah) and crop_loss(aw, ah, tw, th) <= fill_tol

def crop_start(art, keep, horizontal, centre_pull=0.5):
    """Where a crop window `keep` px long should start along the trimmed axis: the stretch
    with the most detail (edge energy), pulled gently toward the centre so a busy frame or
    a colour bar at the edge of a museum scan doesn't win. Keeps faces and subjects in
    shot where a blind centre-crop slices them off."""
    aw, ah = art.size
    full = aw if horizontal else ah
    if keep >= full:
        return 0
    k = 400 / max(aw, ah)
    small = art.convert("L").resize((max(8, int(aw*k)), max(8, int(ah*k))), Image.BILINEAR)
    edges = small.filter(ImageFilter.FIND_EDGES).crop((1, 1, small.width-1, small.height-1))
    prof = list(edges.resize((edges.width, 1) if horizontal else (1, edges.height), Image.BOX).getdata())
    n = len(prof); w = max(1, min(n, round(n*keep/full)))
    total = sum(prof) or 1
    span = max(1, n - w)
    run = sum(prof[:w])
    best_i, best = 0, None
    for i in range(0, n - w + 1):
        if i:
            run += prof[i+w-1] - prof[i-1]
        score = run/total - centre_pull*abs(i - span/2)/span
        if best is None or score > best:
            best_i, best = i, score
    return min(full - keep, round(best_i * full / n))

def cover_crop(art, tw, th):
    """Crop `art` to the tw:th shape, keeping its most detailed part, and scale it to tw x th."""
    aw, ah = art.size
    r, t = aw/ah, tw/th
    if r > t:                                   # too wide -> trim the sides
        nw = max(1, int(round(ah*t))); x0 = crop_start(art, nw, True)
        art = art.crop((x0, 0, x0+nw, ah))
    elif r < t:                                 # too tall -> trim top and bottom
        nh = max(1, int(round(aw/t))); y0 = crop_start(art, nh, False)
        art = art.crop((0, y0, aw, y0+nh))
    return art.resize((tw, th), Image.LANCZOS)

def blur_backdrop(art):
    """A screen-sized, blurred and dimmed cover of `art` to sit the whole piece on. Blurred
    at 1/8 scale: far cheaper than blurring 4K, and the upscale smooths it further."""
    cw, ch = CANVAS
    small = art.copy()
    small.thumbnail((cw // 4, ch // 4))
    bg = cover_crop(small, cw // 8, ch // 8).filter(ImageFilter.GaussianBlur(6))
    bg = bg.resize(CANVAS, Image.BILINEAR)
    return Image.eval(bg, lambda v: int(v * 0.55))   # dim it so the sharp piece stands out

def mat_image(art, mat_rgb, fill=False):
    """The piece on the screen-sized canvas: edge to edge (fill), or whole and centred on a
    flat mat colour, or on a blurred copy of itself when mat_rgb is None."""
    if fill:                                    # edge to edge, no mat
        return cover_crop(art, *CANVAS)
    cw, ch = CANVAS
    aw, ah = art.size
    scale = min(int(cw*MARGIN)/aw, int(ch*MARGIN)/ah)
    canvas = blur_backdrop(art) if mat_rgb is None else Image.new("RGB", CANVAS, mat_rgb)
    art = art.resize((max(1,int(aw*scale)), max(1,int(ah*scale))), Image.LANCZOS)
    canvas.paste(art, ((cw-art.width)//2, (ch-art.height)//2))
    return canvas

# ---------- googly eyes (optional silliness) ----------
def _draw_googly(draw, box):
    """Draw one wobbly cartoon eye filling `box` (x, y, w, h) in image coords."""
    x, y, w, h = box
    cx, cy, r = x + w/2, y + h/2, max(w, h) * 0.55
    draw.ellipse([cx-r, cy-r, cx+r, cy+r], fill=(255, 255, 255),
                 outline=(20, 20, 20), width=max(2, int(r*0.09)))
    pr, off, ang = r*0.42, r*0.4, random.uniform(0, 2*math.pi)   # pupil, offset for the "googly" wobble
    px, py = cx + off*math.cos(ang), cy + off*math.sin(ang)
    draw.ellipse([px-pr, py-pr, px+pr, py+pr], fill=(12, 12, 12))

def add_googly_eyes(img, strictness=0.5):
    """Stick cartoon googly eyes on every detected face. Uses opencv Haar cascades; returns
    the image unchanged if opencv isn't installed or nothing face-like is found.
    `strictness` (0..1) sets how fussy detection is: 0 = eyes on anything vaguely face-ish
    (false "faces" are half the fun), 1 = only clear, unmistakable faces."""
    if cv2 is None:
        print("  ! googly eyes need opencv — run: pip install opencv-python-headless", file=sys.stderr)
        return img
    try:
        s = min(1.0, max(0.0, strictness))
        gray = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2GRAY)
        base = cv2.data.haarcascades
        # Strictness scales every knob the cascade has: more corroborating neighbours,
        # a bigger minimum face, and a harsher "speck vs biggest face" cut.
        min_div = int(round(30 - 18*s))             # min face = 1/30th of the image (lax) .. 1/12th (strict)
        faces = list(cv2.CascadeClassifier(base + "haarcascade_frontalface_default.xml").detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=3 + int(round(9*s)),
            minSize=(max(24, img.width//min_div), max(24, img.height//min_div))))
        if len(faces) > 1:
            biggest = max(fw*fh for (fx, fy, fw, fh) in faces)
            faces = [f for f in faces if f[2]*f[3] >= (0.06 + 0.44*s)*biggest]
        eye_cc = cv2.CascadeClassifier(base + "haarcascade_eye.xml")
        draw, n = ImageDraw.Draw(img), 0
        for (fx, fy, fw, fh) in faces:
            eyes = eye_cc.detectMultiScale(gray[fy:fy+fh, fx:fx+fw], scaleFactor=1.1,
                                           minNeighbors=6, minSize=(max(8, fw//12),)*2)
            eyes = sorted(eyes, key=lambda e: e[2]*e[3], reverse=True)[:2]
            if eyes:
                boxes = [(fx+ex, fy+ey, ew, eh) for (ex, ey, ew, eh) in eyes]
            elif s >= 0.75:                         # strict: a "face" with no findable eyes is probably a smudge
                continue
            else:                                   # no eyes detected — fake a pair in the upper face
                ew = fw // 5; ey = fy + int(fh*0.32)
                boxes = [(fx + int(fw*0.24) - ew//2, ey, ew, ew),
                         (fx + int(fw*0.66) - ew//2, ey, ew, ew)]
            for b in boxes:
                _draw_googly(draw, b)
            n += 1
        print(f"  googly eyes: {n} face(s) (strictness {s:.2f})")
        return img
    except Exception as e:
        print(f"  ! googly eyes: {str(e)[:100]}", file=sys.stderr)
        return img

# ---------- museum-placard layout (artwork + caption panel) ----------
# Serif fonts by style, with cross-platform fallbacks (macOS Georgia, else common
# Linux serifs) so the placard renders in Docker / on a Pi too.
_MAC = "/System/Library/Fonts/Supplemental"
_LIN = "/usr/share/fonts/truetype"
_FONT_CANDIDATES = {
    "Georgia.ttf":             [f"{_MAC}/Georgia.ttf", f"{_LIN}/liberation/LiberationSerif-Regular.ttf", f"{_LIN}/dejavu/DejaVuSerif.ttf"],
    "Georgia Bold.ttf":        [f"{_MAC}/Georgia Bold.ttf", f"{_LIN}/liberation/LiberationSerif-Bold.ttf", f"{_LIN}/dejavu/DejaVuSerif-Bold.ttf"],
    "Georgia Italic.ttf":      [f"{_MAC}/Georgia Italic.ttf", f"{_LIN}/liberation/LiberationSerif-Italic.ttf", f"{_LIN}/dejavu/DejaVuSerif-Italic.ttf"],
    "Georgia Bold Italic.ttf": [f"{_MAC}/Georgia Bold Italic.ttf", f"{_LIN}/liberation/LiberationSerif-BoldItalic.ttf", f"{_LIN}/dejavu/DejaVuSerif-BoldItalic.ttf"],
}
_font_cache = {}
def _font(name, size):
    key = (name, size)
    if key not in _font_cache:
        f = None
        for path in _FONT_CANDIDATES.get(name, [f"{_MAC}/{name}"]):
            if os.path.exists(path):
                f = ImageFont.truetype(path, size); break
        _font_cache[key] = f or ImageFont.load_default()
    return _font_cache[key]

def _wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in str(text).split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur); cur = word
    if cur:
        lines.append(cur)
    return lines

def _truncate_prose(text, limit=620):
    """Trim to whole sentences up to ~limit chars, so the panel stays readable."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    out = ""
    for sent in re.split(r"(?<=[.!?]) ", text):
        if len(out) + len(sent) + 1 > limit:
            break
        out = (out + " " + sent).strip()
    if out:
        return out
    # Nothing fit whole: either the first sentence is longer than the whole budget, or the
    # prose has no sentence breaks at all. The old `if out and ...` accepted that first
    # segment regardless of length, so a caption could run to any length — past ~1600
    # characters it collides with the QR code, and past ~3000 it runs off the canvas.
    return text[:limit].rsplit(" ", 1)[0] + "…"

def met_prose(object_url):
    """The Met's own curatorial description, scraped from the public object page
    (the JSON API doesn't carry it). Returns trimmed prose, or None if there's none."""
    if not object_url:
        return None
    r = http_get(object_url, headers=BROWSER_HEADERS)
    if r is None:
        return None
    h = r.text
    best = ""
    for m in re.finditer(r"read-more-wrapper[^>]*>", h):   # description lives in this block
        end = h.find("</div>", m.end())
        if end < 0:
            continue
        inner = re.sub(r"<br\s*/?>", "\n", h[m.end():end])
        inner = html.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        if len(inner) > len(best):
            best = inner
    return _truncate_prose(best) if len(best) >= 40 else None

# Caption "tones/voices" for the made-up tale — one instruction each. The GUI lists
# them as checkboxes (add one here and it appears automatically); one is picked per run.
TONES = {
    "whimsical":    "a joyfully absurd, tongue-in-cheek tall tale (secret purposes, imagined former owners, unlikely adventures)",
    "noir":         "a hard-boiled film-noir vignette, all shadows, betrayal and cigarette smoke",
    "epic":         "a grandiose, mock-heroic legend in the breathless voice of an ancient epic",
    "haiku":        "exactly two lines of vivid, evocative imagery (haiku-like, no need to count syllables)",
    "limerick":     "a single cheeky limerick (five lines, AABBA rhyme) — you may exceed two sentences for this one",
    "conspiracy":   "a paranoid conspiracy theory connecting it to secret societies and cover-ups, delivered deadpan",
    "pirate":       "a swashbuckling pirate's yarn — 'arr', grog, cursed doubloons and buried treasure",
    "shakespeare":  "a dramatic mock-Shakespearean soliloquy, all thee, thou, forsooth and anguished asides",
    "corporate":    "soulless corporate-speak — synergy, deliverables, circling back, leveraging learnings",
    "genz":         "chaotic Gen-Z internet slang — no cap, unserious, it's giving, lowkey iconic, core",
    "attenborough": "a hushed David-Attenborough nature-documentary narration, observing it like rare wildlife",
    "sarcastic":    "a dry, deadpan, sarcastic remark — mock-unimpressed, heavy eye-roll, faux boredom",
    "topical":      "a wry, tongue-in-cheek link to current events",
    "firstperson":  "narrated in first person BY the main subject of the artwork, describing their day",
    "trailer":      "a booming movie-trailer voiceover — 'In a world…', dramatic pauses, high stakes",
    "gossip":       "breathless tabloid gossip about the artwork and everyone supposedly in it",
    "dadjoke":      "groan-worthy dad jokes and puns inspired by the artwork's subject",
    "fairytale":    "the opening of a storybook fairy tale — 'Once upon a time…' — cosy and enchanted",
}

def _headline():
    """A recent news headline (BBC RSS, keyless) so the 'topical' tone is actually topical."""
    r = http_get("https://feeds.bbci.co.uk/news/rss.xml", timeout=10)
    if not r:
        return None
    titles = re.findall(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", r.text)
    heads = [t.strip() for t in titles[1:] if t.strip()]   # [0] is the feed's own title
    return random.choice(heads[:10]) if heads else None

def _weighted_tone(tones):
    """Pick one voice from `tones`, honouring per-voice relative weights (from the
    --tone-weights override or config['tone_weights']; default 1.0 each). A weight of 0
    excludes a voice; if every weight is 0 or none are set, it's a plain uniform pick.
    Weights only bias which of the *enabled* voices comes up — turning a voice fully off
    is still done by removing it from the list, so there's no feedback loop."""
    tones = list(tones)
    if not tones:
        return "whimsical"
    tw = _TONE_WEIGHTS if _TONE_WEIGHTS is not None else (load_config().get("tone_weights") or {})
    weights = [max(0.0, float(tw.get(t, 1.0))) for t in tones]
    if sum(weights) <= 0:
        return random.choice(tones)
    return random.choices(tones, weights=weights, k=1)[0]

def ai_blurb(meta, tone="whimsical"):
    """Fallback when there's no real prose: a deliberately fake, self-evidently invented
    mini-tale from Claude. `tone` may be one tone or a weighted list — one is picked.
    Returns (text, tone_used) so the caller can show/act on which voice was chosen."""
    if isinstance(tone, (list, tuple)):
        tone = _weighted_tone(tone) if tone else "whimsical"
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        kf = os.path.join(CFG, "anthropic_key.txt")
        if os.path.exists(kf):
            key = open(kf).read().strip()
    if not key:
        return None, None
    facts = ", ".join(f"{k}: {meta[k]}" for k in ("artist", "title", "date", "medium",
             "culture", "objectName") if meta.get(k))
    style = TONES.get(tone, TONES["whimsical"])
    if tone == "topical":
        head = _headline()
        if head:
            style = ("a witty, tongue-in-cheek connection between this artwork and a REAL recent "
                     f'news headline. The headline is: "{head}". Riff on it with a knowing wink')
    try:
        r = requests.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": "claude-haiku-4-5-20251001", "max_tokens": 220,
                  "messages": [{"role": "user", "content":
                    f"This museum object has no real description, so invent one as {style}. "
                    "Keep it warm and PG, nod to the object's name/date/material, then run wild. "
                    "Two sentences (unless the style says otherwise). Output only the text — no "
                    "title, heading, markdown, preamble, or disclaimer.\n" + facts}]},
            timeout=30)
        text = r.json()["content"][0]["text"].strip()
        text = re.sub(r"^\s*#+.*$", "", text, flags=re.M).strip()   # drop any stray heading line
        text = _truncate_prose(text) or None
        return text, (tone if text else None)
    except Exception as e:
        print(f"  ! ai_blurb: {str(e)[:80]}", file=sys.stderr)
        return None, None

def mat_with_placard(art, meta, mat_rgb, desc=None, link=None, fill=False):
    """Fit the artwork on the left and render a gallery-label panel on the right,
    so photographed sculpture/objects (and paintings) all look intentional.
    With fill=True the art is cropped to fill the whole left region instead."""
    cw, ch = CANVAS
    M, TEXT_W, GAP = PLACARD_M, PLACARD_TEXT_W, PLACARD_GAP
    mat_rgb = mat_rgb or PLACARD_FALLBACK_MAT
    canvas = Image.new("RGB", CANVAS, mat_rgb)
    draw = ImageDraw.Draw(canvas)

    # --- artwork, fitted into the left region, with a thin keyline ---
    region_w, region_h = fill_target(True)
    aw, ah = art.size
    if fill:
        nw, nh = region_w, region_h
        art_r = cover_crop(art, nw, nh)
    else:
        scale = min(region_w/aw, region_h/ah)
        nw, nh = max(1, int(aw*scale)), max(1, int(ah*scale))
        art_r = art.resize((nw, nh), Image.LANCZOS)
    ax, ay = M + (region_w - nw)//2, M + (region_h - nh)//2
    canvas.paste(art_r, (ax, ay))
    draw.rectangle([ax-1, ay-1, ax+nw, ay+nh], outline=(92, 92, 94), width=2)

    # --- caption text on the right ---
    ink, sub, dim = (236, 233, 226), (178, 174, 166), (140, 136, 129)
    tx = cw - M - TEXT_W
    maker = (meta.get("artist") or meta.get("culture") or meta.get("objectName") or "Unknown").strip()
    title = (meta.get("title") or "Untitled").strip()
    body = (198, 195, 187)
    # (font_file, size, colour, text, gap_below) — empties are skipped
    rows = [("Georgia Bold.ttf", 60, ink, maker, 6),
            ("Georgia Italic.ttf", 33, sub, meta.get("bio"), 44),
            ("Georgia Italic.ttf", 50, ink, title, 4),
            ("Georgia.ttf", 37, sub, meta.get("date"), 40),
            ("Georgia.ttf", 31, body, desc, 40),
            ("Georgia.ttf", 33, dim, meta.get("medium"), 6),
            ("Georgia.ttf", 33, dim, meta.get("culture_period"), 6),
            ("Georgia.ttf", 29, dim, meta.get("dimensions"), 40),
            ("Georgia Italic.ttf", 28, dim, meta.get("credit"), 26),
            ("Georgia.ttf", 26, dim, meta.get("museum") or "The Metropolitan Museum of Art", 0)]

    # measure, then vertically centre the whole block
    laid = []
    total = 0
    for fname, size, colour, text, gap in rows:
        if not text or not str(text).strip():
            continue
        font = _font(fname, size)
        lines = _wrap(draw, text, font, TEXT_W)
        lh = int(size * 1.32)
        laid.append((font, colour, lines, lh, gap))
        total += lh * len(lines) + gap
    y = max(M, (ch - total)//2)
    for font, colour, lines, lh, gap in laid:
        for ln in lines:
            draw.text((tx, y), ln, font=font, fill=colour)
            y += lh
        y += gap

    # QR to the real Met page (the tale above is invented), bottom-right of the panel
    if link and qrcode:
        try:
            qr = qrcode.QRCode(border=2, box_size=10)
            qr.add_data(link); qr.make(fit=True)
            S = 200
            q = qr.make_image(fill_color=(30, 30, 32), back_color=(214, 210, 202)).convert("RGB").resize((S, S), Image.NEAREST)
            qx, qy = cw - M - S, ch - M - S
            canvas.paste(q, (qx, qy))
        except Exception as e:
            print(f"  ! qr: {str(e)[:80]}", file=sys.stderr)
    return canvas

def _render_piece(art, meta, mat_rgb, path, placard, describe, qr, tone, page_url, real_text=None, scrape=False, googly_chance=0.0, googly_strict=0.5, fill=False):
    """Render one artwork to `path`: plain art, or a placard with an optional caption + QR.
    'real' captions come from `real_text` (Cleveland) or by scraping the Met page (scrape=True).
    Googly eyes are applied at random with probability `googly_chance` (0..1); `googly_strict`
    sets how fussy the face detection is."""
    if googly_chance and random.random() < googly_chance:
        art = add_googly_eyes(art, googly_strict)
    desc, caption_style = None, None
    if placard and describe == "real":
        desc = _truncate_prose(real_text) if real_text else (met_prose(page_url) if scrape else None)
    elif placard and describe == "made-up":
        desc, caption_style = ai_blurb(meta, tone)
    if desc:
        print(f"    + {describe}{f' ({caption_style})' if caption_style else ''}: {desc[:60]}...")
    link = page_url if (placard and describe != "off" and qr) else None
    canvas = mat_with_placard(art, meta, mat_rgb, desc, link, fill) if placard else mat_image(art, mat_rgb, fill)
    canvas.save(path, "JPEG", quality=JPEG_Q)
    return caption_style, desc   # voice used (None for real/off) + the caption text, for the panel

def plan_search(query, theme):
    """Return (terms_to_search, required_artists). required_artists is a lowercased
    list the fetched object's artist must match (None = no artist filtering)."""
    if query:
        return [query], None
    if theme:
        name = theme
        if theme == "cycle":
            name = THEME_CYCLE[datetime.date.today().toordinal() % len(THEME_CYCLE)]
        pool = THEMES.get(name, TERM_POOL)
        print(f"  theme: {name}")
        terms = random.sample(pool, k=min(6, len(pool)))
        # For a named genre, keep only works actually by one of its artists.
        require = [a.lower() for a in pool] if name != "mix" else None
        return terms, require
    return random.sample(TERM_POOL, k=min(6, len(TERM_POOL))), None

def all_object_ids():
    """Every object id in the collection (~half a million), cached locally for a
    week. Used by --theme museum to pull a true random piece from the whole Met."""
    cache = os.path.join(CFG, "met_object_ids.json")
    try:
        if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 7*86400:
            return json.load(open(cache))
    except Exception:
        pass
    ids = met_json(MET_OBJECTS, timeout=90).get("objectIDs") or []
    try:
        json.dump(ids, open(cache, "w"))
    except Exception:
        pass
    return ids

def met_size_hint(o):
    """(width, height) in cm from a Met object's measurements, or None. The 'Overall'
    element is the artwork itself (others are frame/mount/sheet); a rough screen for
    'fill' mode so obviously wrong shapes are skipped before their image is fetched."""
    els = o.get("measurements") or []
    for pick in (lambda e: (e.get("elementName") or "").lower() == "overall", lambda e: True):
        for e in els:
            m = e.get("elementMeasurements") or {}
            if pick(e) and m.get("Width") and m.get("Height"):
                return float(m["Width"]), float(m["Height"])
    return None

def fetch_matted(count, query, mat_rgb, theme=None, placard=False, all_types=False, describe="off", types=None, qr=True, tone="whimsical", avoid=None, seasonal=False, hemisphere="north", subject="", holidays=False, weather=False, on_this_day=False, latitude=None, longitude=None, googly_chance=0.0, googly_strict=0.5, fill=False, fill_tol=0.2, max_upscale=1.6, fill_mat=False):
    os.makedirs(TMP, exist_ok=True)
    LAST_PIECES.clear()
    avoid = avoid or set()
    tw, th = fill_target(placard)
    if fill:
        print(f"  fill: {tw}x{th}, " + ("cropping anything to fit" if fill_tol >= 1.0
              else f"smart: fill if it loses under {int(fill_tol*100)}%, else matted" if fill_mat
              else f"only art that loses under {int(fill_tol*100)}%"))
    bias = bias_terms(subject, holidays, seasonal, hemisphere, weather, on_this_day, latitude, longitude)
    # Gather candidate object IDs, then pull each object's record and download its
    # public-domain image until we have enough.
    if bias and not query:
        print(f"  bias: {'/'.join(bias)}")
        require_artists = None
        oids = []
        for kw in bias:
            hits = met_json(MET_SEARCH, params={"q": kw, "hasImages": "true"}).get("objectIDs") or []
            random.shuffle(hits); oids.extend(hits[:60])
        random.shuffle(oids)
    elif theme == "museum" and types and not all_types:
        # Targeted: search the collection for the chosen type families (dense pool,
        # far fewer fetches than random-sampling 500k ids). The per-object
        # classification check below still confirms each hit really is that type.
        print(f"  source: whole collection, types: {', '.join(types)}")
        require_artists = None
        oids = []
        for kw in (k for t in types for k in TYPE_FILTERS.get(t, ())):
            hits = met_json(MET_SEARCH, params={"q": kw, "hasImages": "true"}).get("objectIDs") or []
            random.shuffle(hits); oids.extend(hits[:80])
        random.shuffle(oids)
    elif theme == "museum":
        print("  source: whole collection (surprise me)")
        require_artists = None               # no artist lock — but the type filter still applies
        pool = all_object_ids()
        oids = random.sample(pool, min(1500 if fill and not fill_mat else 600, len(pool))) if pool else []
    else:
        terms, require_artists = plan_search(query, theme)
        oids = []
        for q in terms:
            hits = met_json(MET_SEARCH, params={"q": q, "hasImages": "true"}).get("objectIDs") or []
            random.shuffle(hits)
            oids.extend(hits[:60])           # cap per term so one term can't dominate
        random.shuffle(oids)
    seen = set()
    paths = []
    for oid in oids:
        if len(paths) >= count:
            break
        if oid in seen or f"met:{oid}" in avoid:
            continue
        seen.add(oid)
        try:
            o = met_object(oid)
            if not o.get("isPublicDomain"):
                continue
            cls = (o.get("classification") or "").lower()
            if not all_types:
                if types:
                    allowed = tuple(k for t in types for k in TYPE_FILTERS.get(t, ()))
                else:
                    allowed = CLASS_OK
                if not any(k in cls for k in allowed):
                    continue
            if require_artists:
                artist = (o.get("artistDisplayName") or "").lower()
                if not any(a in artist for a in require_artists):
                    continue
            img_url = o.get("primaryImage") or ""
            if not img_url:
                continue
            if fill and not fill_mat:
                hint = met_size_hint(o)          # catalogue dims ≠ photo dims, so be lenient here
                if hint and crop_loss(*hint, tw, th) > fill_tol + 0.12:
                    continue
            img = requests.get(img_url, headers=HEADERS, timeout=60)
            img.raise_for_status()
            art = Image.open(io.BytesIO(img.content)).convert("RGB")
            pf = fills_screen(*art.size, tw, th, fill, fill_tol)
            if fill and not pf and not fill_mat:
                print(f"  - shape {art.width}x{art.height} loses {int(100*crop_loss(*art.size, tw, th))}%: {o.get('title','?')[:40]}")
                continue
            if too_small(*art.size, placard, pf, max_upscale):
                print(f"  - too small ({art.width}x{art.height}, would be enlarged {display_scale(*art.size, placard, pf):.1f}x): {o.get('title','?')[:40]}")
                continue
            artist_s, culture, period = (o.get("artistDisplayName") or ""), (o.get("culture") or ""), (o.get("period") or "")
            cp = " · ".join(x for x in [culture, period] if x.strip()) if artist_s else period.strip()
            meta = {"title": o.get("title"), "artist": artist_s, "bio": o.get("artistDisplayBio"),
                    "date": o.get("objectDate"), "medium": o.get("medium"), "dimensions": o.get("dimensions"),
                    "culture": culture, "objectName": o.get("objectName"), "culture_period": cp,
                    "credit": o.get("creditLine"), "museum": "The Metropolitan Museum of Art"}
            p = os.path.join(TMP, f"{len(paths)+1:02d}_{slug(o.get('title','art'))}.jpg")
            caption_style, caption = _render_piece(art, meta, mat_rgb, p, placard, describe, qr, tone, o.get("objectURL"), scrape=True, googly_chance=googly_chance, googly_strict=googly_strict, fill=pf)
            paths.append(p)
            LAST_PIECES.append({"title": o.get("title") or "", "source": o.get("_source_name", "The Met"),
                                "artist": o.get("artistDisplayName") or o.get("culture") or "Unknown",
                                "url": o.get("objectURL") or "", "id": f"met:{o.get('objectID')}",
                                "caption_style": caption_style or "", "caption": caption or "",
                                "date": meta.get("date") or "", "medium": meta.get("medium") or "",
                                "dimensions": meta.get("dimensions") or "", "credit": meta.get("credit") or "",
                                "culture": meta.get("culture_period") or meta.get("culture") or ""})
            print(f"  prepped: {o.get('title','?')} — {o.get('artistDisplayName') or o.get('culture') or 'Unknown'}")
        except Exception as e:
            print(f"  ! skip {oid}: {str(e)[:120]}", file=sys.stderr)
    return paths

CLE_API = "https://openaccess-api.clevelandart.org/api/artworks/"
CLE_NAME = "Cleveland Museum of Art"

def fetch_cleveland(count, query, mat_rgb, theme=None, placard=False, describe="off", types=None, qr=True, tone="whimsical", avoid=None, seasonal=False, hemisphere="north", all_types=True, subject="", holidays=False, weather=False, on_this_day=False, latitude=None, longitude=None, googly_chance=0.0, googly_strict=0.5, fill=False, fill_tol=0.2, max_upscale=1.6, fill_mat=False):
    """Second source: Cleveland Museum of Art open access (keyless, CC0). Its API carries
    a real 'description', so 'real' captions need no scraping."""
    os.makedirs(TMP, exist_ok=True); LAST_PIECES.clear()
    avoid = avoid or set()
    params = {"has_image": "1", "cc0": "1", "limit": "100", "indent": "1"}
    q = query
    _bias = bias_terms(subject, holidays, seasonal, hemisphere, weather, on_this_day, latitude, longitude)
    if not q and _bias:
        q = random.choice(_bias)
    elif not q and theme == "cycle":
        q = random.choice(THEMES[THEME_CYCLE[datetime.date.today().toordinal() % len(THEME_CYCLE)]])
    elif not q and theme in THEMES and theme != "mix":
        q = random.choice(THEMES[theme])
    elif not q and theme == "mix":
        q = random.choice(TERM_POOL)
    tw, th = fill_target(placard)
    if fill:
        print(f"  fill: {tw}x{th}, " + ("cropping anything to fit" if fill_tol >= 1.0
              else f"smart: fill if it loses under {int(fill_tol*100)}%, else matted" if fill_mat
              else f"only art that loses under {int(fill_tol*100)}%"))
    if q:
        params["q"] = q; print(f"  cleveland: {q}")
    else:
        print("  cleveland: whole collection")
    def _cle_total():                        # `info` can come back null, not just absent
        return ((met_json(CLE_API, params={**params, "limit": "1"}).get("info") or {}).get("total") or 0)
    # Without a total the whole-collection branch below can't jump to a random page, and would
    # hand back the same first 100 records on every run — so it's worth one retry.
    total = _cle_total()
    if not total and not q:
        total = _cle_total()
    data = []
    for i in range(4 if fill and not fill_mat else 1):            # fill mode rejects most shapes: pull a few pages
        page = dict(params)
        if not q and total > 120:                # whole collection: jump to a random page
            page["skip"] = str(random.randint(0, total - 100))
        elif i:                                  # a search: walk its pages in order
            page["skip"] = str(i*100)
        data += met_json(CLE_API, params=page).get("data") or []
    random.shuffle(data)
    paths = []
    for o in data:
        if len(paths) >= count:
            break
        try:
            if o.get("share_license_status") != "CC0" or f"cle:{o.get('id')}" in avoid:
                continue
            typ = (o.get("type") or "").lower()
            if not all_types:
                allowed = tuple(k for t in types for k in TYPE_FILTERS.get(t, ())) if types else CLASS_OK
                if not any(k in typ for k in allowed):
                    continue
            imgs = o.get("images") or {}
            best = imgs.get("print") or imgs.get("web") or {}
            img_url = best.get("url")
            if not img_url:
                continue
            try:                                 # Cleveland lists each image's own pixel size
                w, h = float(best.get("width")), float(best.get("height"))
            except (TypeError, ValueError):
                w = h = None
            if w and h:
                hpf = fills_screen(w, h, tw, th, fill, fill_tol)
                if fill and not hpf and not fill_mat:
                    continue
                if too_small(w, h, placard, hpf, max_upscale):
                    continue
            cr = ((o.get("creators") or [{}])[0].get("description") or "")
            name, bio = cr, ""
            if "(" in cr:
                name, bio = cr.split("(")[0].strip(), cr[cr.find("(") + 1:].rstrip(")").strip()
            meta = {"title": o.get("title") or "Untitled", "artist": name, "bio": bio,
                    "date": o.get("creation_date"), "medium": o.get("technique"),
                    "dimensions": (o.get("measurements") or "").split(";")[0].strip(),
                    "culture": "; ".join(o.get("culture") or []), "objectName": o.get("type"),
                    "culture_period": ("; ".join(o.get("culture") or []) if not name else ""),
                    "credit": o.get("creditline"), "museum": CLE_NAME}
            r = http_get(img_url)
            if r is None:
                continue
            art = Image.open(io.BytesIO(r.content)).convert("RGB")
            pf = fills_screen(*art.size, tw, th, fill, fill_tol)
            if fill and not pf and not fill_mat:
                continue
            if too_small(*art.size, placard, pf, max_upscale):
                print(f"  - too small ({art.width}x{art.height}): {meta['title'][:40]}")
                continue
            p = os.path.join(TMP, f"{len(paths)+1:02d}_{slug(meta['title'])}.jpg")
            caption_style, caption = _render_piece(art, meta, mat_rgb, p, placard, describe, qr, tone, o.get("url"), real_text=o.get("description"), googly_chance=googly_chance, googly_strict=googly_strict, fill=pf)
            paths.append(p)
            LAST_PIECES.append({"title": meta["title"], "artist": name or meta["culture"] or "Unknown",
                                "url": o.get("url") or "", "source": CLE_NAME, "id": f"cle:{o.get('id')}",
                                "caption_style": caption_style or "", "caption": caption or "",
                                "date": meta.get("date") or "", "medium": meta.get("medium") or "",
                                "dimensions": meta.get("dimensions") or "", "credit": meta.get("credit") or "",
                                "culture": meta.get("culture_period") or meta.get("culture") or ""})
            print(f"  prepped: {meta['title']} — {name or meta['culture'] or 'Unknown'}")
        except Exception as e:
            print(f"  ! skip {o.get('id')}: {str(e)[:120]}", file=sys.stderr)
    return paths

# ---------- modern sources: Wikimedia featured pictures, NASA, Unsplash ----------
# Museum open access is almost all pre-1929 (that's what public domain means). These three
# are recent, high-resolution and free to display at home: Commons featured pictures (CC
# licences, mostly modern photography), NASA's image library (US-government work, public
# domain) and Unsplash (Unsplash Licence; needs a free access key). Genres, object types and
# the season/holiday/weather/on-this-day biases are museum ideas and don't apply here: those
# biases turned "grey sky" into street photography and "1880 Zagreb earthquake" into nothing.
# A modern source searches its own curated terms below, or the user's query or subject.
MUSEUM_SOURCES = ("met", "cleveland")
MODERN_SOURCES = ("wikimedia", "nasa", "unsplash")
SOURCE_POOLS = {"any": MUSEUM_SOURCES, "modern": MODERN_SOURCES,
                "everything": MUSEUM_SOURCES + MODERN_SOURCES}
FAVOURITES_SOURCE = "favourites"        # curated only: cycle through the saved favourites
AERIAL_SOURCE = "aerial"                # Apple TV aerial stills: opt-in, never part of a mix
SOURCE_CHOICES = (MUSEUM_SOURCES + MODERN_SOURCES + (AERIAL_SOURCE,) + tuple(SOURCE_POOLS)
                  + (FAVOURITES_SOURCE,))
# Where a retry goes when a source comes back empty (or, for Unsplash, has no key).
SOURCE_FALLBACK = {"met": "cleveland", "cleveland": "met", "wikimedia": "nasa",
                   "nasa": "wikimedia", "unsplash": "wikimedia", AERIAL_SOURCE: "nasa"}
SOURCE_NAMES = {"met": "The Met", "cleveland": CLE_NAME, "wikimedia": "Wikimedia Commons",
                "nasa": "NASA", "unsplash": "Unsplash", AERIAL_SOURCE: "Apple TV aerials"}

WM_API = "https://commons.wikimedia.org/w/api.php"
WM_FEATURED = "Featured_pictures_on_Wikimedia_Commons"   # a category, searched with incategory:
# Featured means technically excellent, not wall-friendly (it includes drilling rigs and
# insect macros), so with no subject set the search sticks to scenery.
WM_OLDEST_YEAR = 1950                   # older dates are scanned artworks, not photographs
WM_TERMS = ["landscape", "sunset", "mountains", "coast", "waterfall", "night sky", "forest",
            "lake", "aurora", "canyon", "cityscape", "desert", "glacier", "autumn", "fog"]
NASA_API = "https://images-api.nasa.gov/search"
NASA_TERMS = ["nebula", "galaxy", "Hubble", "Webb NIRCam", "aurora", "star cluster",
              "supernova remnant", "Milky Way", "Saturn", "Jupiter", "Earth limb"]
# NASA's library is half press photos: launches, briefings, people in clean rooms. Those come
# from these centres; the science imagery comes from JPL, Goddard, STScI and the station (JSC).
NASA_SKIP_CENTRES = {"KSC", "HQ", "MSFC", "ARC", "AFRC", "GRC", "LARC", "SSC"}
# Charts, cutaways and labelled illustrations look like a slide on the wall, not a picture;
# JPL's spacecraft-in-the-clean-room shots slip past NASA_SKIP_CENTRES. The title list is
# broad; the description (its opening, where NASA says "This graphic shows…" or "Engineers
# work on…") gets only the words that never describe a picture for the wall.
_NASA_GRAPHIC = (r"illustration|infographic|graphic|diagram|chart|graph|cutaway|schematic|"
                 r"artist'?s? concept(ion)?")
NASA_SKIP_TITLE = re.compile(rf"\b({_NASA_GRAPHIC}|map|poster|comparison|timeline|labell?ed|annotated)s?\b", re.I)
NASA_SKIP_DESC = re.compile(rf"\b({_NASA_GRAPHIC}|labell?ed|annotated|engineers?|technicians?|"
                            r"clean ?room|assembly facility)s?\b", re.I)
NASA_DESC_CHARS = 300
# NASA ranks by relevance: the first few pages of "Jupiter" are Juno and Voyager science
# images, page 20 is wind-tunnel models and team meetings. Stay near the top.
NASA_MAX_PAGE = 5

def nasa_is_graphic(title, description):
    """True for a NASA hit that is a chart, diagram or illustration rather than an image."""
    return bool(NASA_SKIP_TITLE.search(title or "")
                or NASA_SKIP_DESC.search(_strip_html(description)[:NASA_DESC_CHARS]))
MAX_FAILED_DOWNLOADS = 5                # then give up on the source: a 429 isn't worth hammering
UNSPLASH_API = "https://api.unsplash.com/photos/random"
UNSPLASH_TERMS = ["landscape", "mountains", "ocean", "forest", "architecture", "abstract",
                  "desert", "night sky", "aerial view", "waterfall", "minimal", "coastline",
                  "autumn", "snow", "city lights", "flowers"]
MAX_DOWNLOAD = 80 * 1024 * 1024         # skip anything bigger than this rather than choke a Pi

def unsplash_key():
    """The Unsplash access key: UNSPLASH_ACCESS_KEY, else ~/.config/frame/unsplash_key.txt.
    Kept out of config.json because the panel embeds that in its page."""
    key = os.environ.get("UNSPLASH_ACCESS_KEY", "").strip()
    if key:
        return key
    try:
        with open(os.path.join(CFG, "unsplash_key.txt")) as f:
            return f.read().strip()
    except OSError:
        return ""

def pick_source(choice):
    """One concrete source for this run from a source or pool name. Unsplash is left out of
    a pool while there's no key for it, so a mix never wastes its run on it."""
    pool = list(SOURCE_POOLS.get(choice, (choice,)))
    if len(pool) > 1 and not unsplash_key():
        pool = [s for s in pool if s != "unsplash"] or pool
    return random.choice(pool)

def _strip_html(text):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()

def download_image(url, headers=None):
    """Fetch and decode an image, or None. Huge JPEGs are decoded at a reduced scale (draft)
    so a 15000px telescope mosaic doesn't need gigabytes of memory."""
    try:
        with requests.get(url, headers=headers or HEADERS, timeout=90, stream=True) as r:
            r.raise_for_status()
            if int(r.headers.get("Content-Length") or 0) > MAX_DOWNLOAD:
                return None
            buf = io.BytesIO()
            for chunk in r.iter_content(1 << 20):
                buf.write(chunk)
                if buf.tell() > MAX_DOWNLOAD:
                    return None
        im = Image.open(io.BytesIO(buf.getvalue()))
        if im.format == "JPEG":
            im.draft("RGB", (CANVAS[0] * 2, CANVAS[1] * 2))
        return im.convert("RGB")
    except Exception as e:
        print(f"  ! download failed: {str(e)[:100]}", file=sys.stderr)
        return None

def trim_white_border(im, min_trim=0.02):
    """`im` without a flat near-white border (a press graphic padded out to 16:9), so it is
    judged and shown by its real shape instead of filling the screen with white bars. Black
    borders are kept: space around a planet is part of the picture."""
    small = im.copy(); small.thumbnail((400, 400))
    corners = [small.getpixel(p) for p in ((0, 0), (small.width-1, 0), (0, small.height-1),
                                            (small.width-1, small.height-1))]
    if not all(min(c) >= 250 for c in corners):          # padding is pure white; fog and snow are not
        return im
    mask = small.convert("L").point(lambda v: 255 if v < 245 else 0)
    box = mask.getbbox()
    if not box:
        return im
    kx, ky = im.width / small.width, im.height / small.height
    box = (int(box[0]*kx), int(box[1]*ky), min(im.width, round(box[2]*kx)), min(im.height, round(box[3]*ky)))
    if (box[2]-box[0]) > im.width*(1-min_trim) and (box[3]-box[1]) > im.height*(1-min_trim):
        return im
    return im.crop(box)

def is_grayscale(im, threshold=0.06):
    """True for a (near) black-and-white image: raw probe frames that look dull on a wall."""
    small = im.copy(); small.thumbnail((64, 64))
    sat = small.convert("HSV").getchannel("S")
    return sum(sat.getdata()) / (255 * small.width * small.height) < threshold

def _search_term(query, bias, pool):
    """The term to search for: an explicit query, else a spice-mode/subject term, else a
    random pick from the source's own pool (None = no term)."""
    if query:
        return query
    if bias:
        return random.choice(bias)
    return random.choice(pool) if pool else None

def _wm_title(name, file_title):
    """A readable title. Artwork pages carry Wikidata markup in ObjectName
    ('Aurora title QS:P1476,en:"Aurora" label QS:Len,...'): take the English label from it,
    and fall back to the file name."""
    if "QS:" in (name or ""):
        m = re.search(r'en:"([^"]+)"', name)
        name = m.group(1).strip() if m else ""
    return name or re.sub(r"^File:|\.\w+$", "", file_title or "") or "Untitled"

WM_MAX_QUERY = 300                      # CirrusSearch rejects longer search strings

def _quote_term(t):
    t = re.sub(r'["\\]', "", t).strip()
    return f'"{t}"' if " " in t else t

def wikimedia_query(term, exclude=()):
    """The Commons search string: `term` inside Featured pictures, without paintings and old
    prints (the museums' job), and without anything mentioning an excluded word. Exclusions
    that would push the query past CirrusSearch's length limit are dropped from the end."""
    q = f'{term} -painting -"oil on canvas" -engraving' if term else '-painting -"oil on canvas" -engraving'
    tail = f" incategory:{WM_FEATURED}"
    for t in exclude:
        neg = f" -{_quote_term(t)}"
        if len(neg) > 2 and len(q) + len(neg) + len(tail) <= WM_MAX_QUERY:
            q += neg
    return q + tail

def wikimedia_candidates(term, exclude=()):
    """Candidates from a search for `term` inside Commons' Featured pictures. A random offset
    into the results (falling back to the top) keeps the same term from repeating itself."""
    params = {"action": "query", "format": "json", "prop": "imageinfo",
              "iiprop": "url|size|mime|extmetadata", "iiurlwidth": str(CANVAS[0]),
              "iiextmetadatafilter": "Artist|LicenseShortName|ImageDescription|DateTimeOriginal|ObjectName",
              "generator": "search", "gsrnamespace": "6", "gsrlimit": "50",
              "gsrsearch": wikimedia_query(term, exclude)}
    pages = {}
    for offset in dict.fromkeys((random.choice((0, 50, 100)), 0)):
        pages = (met_json(WM_API, params={**params, "gsroffset": str(offset)}).get("query") or {}).get("pages") or {}
        if pages:
            break
    pages = pages.values()
    out = []
    for pg in pages:
        ii = (pg.get("imageinfo") or [{}])[0]
        if ii.get("mime") not in ("image/jpeg", "image/png") or not ii.get("width"):
            continue
        em = ii.get("extmetadata") or {}
        val = lambda k: _strip_html((em.get(k) or {}).get("value"))
        date = re.search(r"\b(\d{4})(-\d\d-\d\d)?\b", val("DateTimeOriginal"))
        if date and int(date.group(1)) < WM_OLDEST_YEAR:
            continue
        out.append({"id": f"wm:{pg.get('pageid')}", "img_url": ii.get("thumburl") or ii.get("url"),
                    "w": ii.get("width"), "h": ii.get("height"),
                    "page_url": ii.get("descriptionurl") or "", "real_text": val("ImageDescription"),
                    "meta": {"title": _wm_title(val("ObjectName"), pg.get("title")), "artist": val("Artist"),
                             "date": date.group(0) if date else "",
                             "credit": val("LicenseShortName"), "museum": "Wikimedia Commons"}})
    return out

def nasa_candidates(term, exclude=()):
    """Candidates from NASA's image library for `term`, from a random one of its first
    NASA_MAX_PAGE pages of hits.
    Each hit lists its original's pixel size, so small ones are skipped unseen."""
    def page(n):
        return (met_json(NASA_API, params={"q": term, "media_type": "image", "page": str(n)})
                .get("collection") or {})
    first = page(1)
    pages = min(NASA_MAX_PAGE, -(-int((first.get("metadata") or {}).get("total_hits") or 0) // 100))
    n = random.randint(1, max(1, pages))
    col = first if n == 1 else page(n)
    out = []
    for it in col.get("items") or []:
        d = (it.get("data") or [{}])[0]
        if (d.get("center") or "").upper() in NASA_SKIP_CENTRES or nasa_is_graphic(d.get("title"), d.get("description")):
            continue
        orig = next((l for l in it.get("links") or [] if l.get("rel") == "canonical"), None)
        if not orig or not re.search(r"\.(jpe?g|png)$", orig.get("href") or "", re.I):
            continue
        nid = d.get("nasa_id") or ""
        out.append({"id": f"nasa:{nid}", "img_url": orig["href"].replace("http://", "https://", 1),
                    "w": orig.get("width"), "h": orig.get("height"),
                    "page_url": f"https://images.nasa.gov/details/{nid}",
                    "real_text": _strip_html(d.get("description")),
                    "meta": {"title": d.get("title") or "Untitled",
                             "artist": d.get("photographer") or d.get("secondary_creator") or d.get("center") or "NASA",
                             "date": (d.get("date_created") or "")[:10], "credit": "NASA", "museum": "NASA"}})
    return out

def unsplash_candidates(term, exclude=()):
    """Candidates from Unsplash's random endpoint (30 landscape photos, safe-search high).
    Using one has to ping its download_location, per Unsplash's API guidelines."""
    key = unsplash_key()
    if not key:
        print("  unsplash: no access key (panel → Source, or ~/.config/frame/unsplash_key.txt)")
        return []
    auth = {**HEADERS, "Authorization": f"Client-ID {key}", "Accept-Version": "v1"}
    params = {"count": "30", "orientation": "landscape", "content_filter": "high"}
    if term:
        params["query"] = term
    r = http_get(UNSPLASH_API, params=params, headers=auth, tries=2)
    if r is None or r.status_code != 200:
        print(f"  ! unsplash: HTTP {getattr(r, 'status_code', 'no answer')}", file=sys.stderr)
        return []
    try:
        photos = r.json()
    except ValueError:
        return []
    out = []
    for ph in photos if isinstance(photos, list) else []:
        raw = (ph.get("urls") or {}).get("raw")
        if not raw:
            continue
        ping = (ph.get("links") or {}).get("download_location") or ""
        if not ping.startswith("https://api.unsplash.com/"):   # the key only goes to Unsplash
            ping = ""
        user = (ph.get("user") or {}).get("name") or "Unsplash"
        out.append({"id": f"us:{ph.get('id')}",
                    "img_url": raw + ("&" if "?" in raw else "?") + f"w={CANVAS[0]}&fm=jpg&q=88",
                    "w": ph.get("width"), "h": ph.get("height"),
                    "page_url": (ph.get("links") or {}).get("html") or "",
                    "real_text": ph.get("description") or ph.get("alt_description") or "",
                    "on_use": (lambda u=ping: u and http_get(u, headers=auth, tries=1)),
                    "meta": {"title": (ph.get("description") or ph.get("alt_description") or "Untitled").strip()[:120],
                             "artist": user, "date": (ph.get("created_at") or "")[:10],
                             "credit": f"Photo by {user} on Unsplash", "museum": "Unsplash"}})
    return out

# ---------- Apple TV aerials ----------
# The aerial films Apple TV and macOS use as screen savers. Apple lists them in an
# undocumented manifest on sylvan.apple.com, the same one the Aerial screen saver for macOS
# and Aerial Views on Android TV read. Art Mode only shows stills, so this grabs one 4K SDR
# frame with ffmpeg, which seeks with HTTP range requests and pulls a few MB rather than the
# whole 300 MB–1 GB film. Apple can rename or withdraw the manifest at any time (resources-15
# became resources-16), and the footage is Apple's, made for its own screen savers. That's
# why it is a source you pick, never part of a mix.
AERIAL_MANIFEST = "https://sylvan.apple.com/Aerials/resources-16.tar"
AERIAL_HOST = "https://sylvan.apple.com/"
AERIAL_STRINGS = "TVIdleScreenStrings.bundle/en.lproj/Localizable.nocache.strings"
AERIAL_URL_KEYS = ("url-4K-SDR", "url-1080-SDR", "url-1080-H264")   # never HDR: Art Mode is SDR
AERIAL_LEAD_IN = 8          # seconds past a point of interest: shots open mid-turn or on a fade
AERIAL_BLANK_STDDEV = 4     # a frame flatter than this is a fade to black, not a night shot
AERIAL_TIMEOUT = 180
# sylvan.apple.com chains to Apple's own root, which macOS trusts but certifi (requests) and
# most Linux stores don't. Pinning it here verifies the host without trusting anything else.
# "Apple Root CA", SHA-256 B0:B1:73:0E:CB:C7:FF:45:05:14:2C:49:F1:29:5E:6E:DA:6B:CA:ED:7E:2C:68:C5:BE:91:B5:A1:10:01:F0:24
APPLE_ROOT_CA = """-----BEGIN CERTIFICATE-----
MIIEuzCCA6OgAwIBAgIBAjANBgkqhkiG9w0BAQUFADBiMQswCQYDVQQGEwJVUzET
MBEGA1UEChMKQXBwbGUgSW5jLjEmMCQGA1UECxMdQXBwbGUgQ2VydGlmaWNhdGlv
biBBdXRob3JpdHkxFjAUBgNVBAMTDUFwcGxlIFJvb3QgQ0EwHhcNMDYwNDI1MjE0
MDM2WhcNMzUwMjA5MjE0MDM2WjBiMQswCQYDVQQGEwJVUzETMBEGA1UEChMKQXBw
bGUgSW5jLjEmMCQGA1UECxMdQXBwbGUgQ2VydGlmaWNhdGlvbiBBdXRob3JpdHkx
FjAUBgNVBAMTDUFwcGxlIFJvb3QgQ0EwggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAw
ggEKAoIBAQDkkakJH5HbHkdQ6wXtXnmELes2oldMVeyLGYne+Uts9QerIjAC6Bg+
+FAJ039BqJj50cpmnCRrEdCju+QbKsMflZ56DKRHi1vUFjczy8QPTc4UadHJGXL1
XQ7Vf1+b8iUDulWPTV0N8WQ1IxVLFVkds5T39pyez1C6wVhQZ48ItCD3y6wsIG9w
tj8BMIy3Q88PnT3zK0koGsj+zrW5DtleHNbLPbU6rfQPDgCSC7EhFi501TwN22IW
q6NxkkdTVcGvL0Gz+PvjcM3mo0xFfh9Ma1CWQYnEdGILEINBhzOKgbEwWOxaBDKM
aLOPHd5lc/9nXmW8Sdh2nzMUZaF3lMktAgMBAAGjggF6MIIBdjAOBgNVHQ8BAf8E
BAMCAQYwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUK9BpR5R2Cf70a40uQKb3
R01/CF4wHwYDVR0jBBgwFoAUK9BpR5R2Cf70a40uQKb3R01/CF4wggERBgNVHSAE
ggEIMIIBBDCCAQAGCSqGSIb3Y2QFATCB8jAqBggrBgEFBQcCARYeaHR0cHM6Ly93
d3cuYXBwbGUuY29tL2FwcGxlY2EvMIHDBggrBgEFBQcCAjCBthqBs1JlbGlhbmNl
IG9uIHRoaXMgY2VydGlmaWNhdGUgYnkgYW55IHBhcnR5IGFzc3VtZXMgYWNjZXB0
YW5jZSBvZiB0aGUgdGhlbiBhcHBsaWNhYmxlIHN0YW5kYXJkIHRlcm1zIGFuZCBj
b25kaXRpb25zIG9mIHVzZSwgY2VydGlmaWNhdGUgcG9saWN5IGFuZCBjZXJ0aWZp
Y2F0aW9uIHByYWN0aWNlIHN0YXRlbWVudHMuMA0GCSqGSIb3DQEBBQUAA4IBAQBc
NplMLXi37Yyb3PN3m/J20ncwT8EfhYOFG5k9RzfyqZtAjizUsZAS2L70c5vu0mQP
y3lPNNiiPvl4/2vIB+x9OYOLUyDTOMSxv5pPCmv/K/xZpwUJfBdAVhEedNO3iyM7
R6PVbyTi69G3cN8PReEnyvFteO3ntRcXqNx+IjXKJdXZD9Zr1KIkIxH3oayPc4Fg
xhtbCS+SsvhESPBgOJ4V9T0mZyCKM2r3DYLP3uujL/lTaltkwGMzd/c6ByxW69oP
IQ7aunMZT7XZNn/Bh1XZp5m5MkL72NVxnn6hUrcbvZNCJBIqxw8dtk2cXmPIS4AX
UKqK1drk/NAJBzewdXUh
-----END CERTIFICATE-----
"""

def apple_ca_file():
    """A file holding APPLE_ROOT_CA, for requests' `verify` and ffmpeg's -ca_file."""
    os.makedirs(TMP, exist_ok=True)
    path = os.path.join(TMP, "apple_root_ca.pem")
    try:
        with open(path) as f:
            if f.read() == APPLE_ROOT_CA:
                return path
    except OSError:
        pass
    with open(path, "w") as f:
        f.write(APPLE_ROOT_CA)
    return path

def ffmpeg_path():
    """ffmpeg, or None. launchd and cron run with a bare PATH, so Homebrew's folders are tried too."""
    found = os.environ.get("FRAME_FFMPEG") or shutil.which("ffmpeg")
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        p = os.path.join(d, "ffmpeg")
        if os.access(p, os.X_OK):
            return p
    return None

def aerial_manifest():
    """(assets, captions) from Apple's manifest: entries.json's assets and the English
    point-of-interest captions ("A114_C001_0305OT_95" -> "The Gulf of California…")."""
    r = requests.get(AERIAL_MANIFEST, headers=HEADERS, timeout=60, verify=apple_ca_file())
    r.raise_for_status()
    tar = tarfile.open(fileobj=io.BytesIO(r.content))      # read in memory, nothing extracted
    assets = json.load(tar.extractfile("entries.json")).get("assets") or []
    try:
        captions = plistlib.load(tar.extractfile(AERIAL_STRINGS))
    except Exception:                                       # captions are a nicety
        captions = {}
    return assets, (captions if isinstance(captions, dict) else {})

def aerial_frame(url, seconds, ffmpeg=None):
    """One RGB frame `seconds` into the film at `url`, or None. Only https to Apple's host,
    verified against APPLE_ROOT_CA, and only the network protocols that needs."""
    ffmpeg = ffmpeg or ffmpeg_path()
    if not ffmpeg or not url.startswith(AERIAL_HOST):
        return None
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-protocol_whitelist", "https,tls,tcp", "-tls_verify", "1", "-ca_file", apple_ca_file(),
           "-ss", str(seconds), "-i", url, "-frames:v", "1",
           # Apple's SDR films are BT.709; say so, or swscale converts with BT.601 and the
           # greens and reds shift.
           "-vf", "scale=in_color_matrix=bt709:in_range=tv:out_range=pc,format=rgb24",
           "-f", "image2pipe", "-c:v", "png", "-"]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=AERIAL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"  ! ffmpeg: {str(e)[:100]}", file=sys.stderr)
        return None
    if done.returncode or not done.stdout:
        err = done.stderr.decode("utf-8", "replace").strip().splitlines()
        print(f"  ! ffmpeg: {(err[-1] if err else 'no frame')[:100]}", file=sys.stderr)
        return None
    try:
        im = Image.open(io.BytesIO(done.stdout)).convert("RGB")
    except Exception:
        return None
    small = im.convert("L"); small.thumbnail((160, 90))
    if ImageStat.Stat(small).stddev[0] < AERIAL_BLANK_STDDEV:
        print(f"  - blank frame at {seconds}s")
        return None
    return im

def aerial_candidates(term, exclude=()):
    """One candidate per aerial film, each at a random point of interest (Apple's own
    marks for where the view changes). With a term, only films whose name or captions
    mention it, at a point whose caption does where there is one."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        print("  aerial: needs ffmpeg (brew install ffmpeg / sudo apt install ffmpeg)")
        return []
    assets, captions = aerial_manifest()
    t = " ".join((term or "").split()).lower()
    out = []
    for a in assets:
        url = next((a[k].strip() for k in AERIAL_URL_KEYS
                    if isinstance(a.get(k), str) and a[k].strip().startswith(AERIAL_HOST)), None)
        if not url or not a.get("id"):
            continue
        label = " ".join(str(a.get("accessibilityLabel") or "Aerial").split())
        pois = {}
        for sec, key in (a.get("pointsOfInterest") or {}).items():
            try:
                pois[int(sec)] = " ".join(str(captions.get(key) or "").split())   # Apple uses NBSPs
            except (TypeError, ValueError):
                continue
        pois = pois or {0: ""}
        if t:
            hits = [s for s, c in pois.items() if t in c.lower()]
            if not hits and t not in label.lower():
                continue
            pois = {s: pois[s] for s in hits} or pois
        sec = random.choice(sorted(pois))
        caption = pois[sec]
        out.append({"id": f"aerial:{a['id']}", "img_url": url, "w": CANVAS[0], "h": CANVAS[1],
                    "page_url": "", "real_text": caption,
                    "grab": (lambda u=url, s=sec + AERIAL_LEAD_IN: aerial_frame(u, s, ffmpeg)),
                    "meta": {"title": label, "artist": "Apple TV aerial", "date": "",
                             "credit": "Apple TV aerial screen saver, © Apple", "museum": "Apple TV"}})
    return out

def active_exclusions(exclude, term):
    """The exclusion words that apply to a search for `term`: a word the user is asking for
    ('cathedral' typed as the subject) is not also left out."""
    t = (term or "").lower()
    return [x.strip() for x in exclude or () if x and x.strip() and x.strip().lower() not in t]

def is_excluded(title, exclude):
    """True if `title` names an excluded word (whole word, plural too: 'temples', 'churches')."""
    return any(re.search(rf"\b{re.escape(x)}(e?s)?\b", title or "", re.I) for x in exclude)

def fit_rank(w, h, tw, th, fill_tol):
    """Sort key putting screen-shaped candidates first: 0 = fills tw x th within fill_tol,
    1 = size unknown, 2 = would sit on the backdrop. Most Commons and NASA hits are portrait
    or square, so without this a shuffle usually picked one of those."""
    try:
        w, h = float(w or 0), float(h or 0)
    except (TypeError, ValueError):
        return 1
    if not w or not h:
        return 1
    return 0 if crop_loss(w, h, tw, th) <= fill_tol else 2

def fetch_modern(src, count, query, mat_rgb, placard=False, describe="off", qr=True, tone="whimsical",
                 avoid=None, bias=None, googly_chance=0.0, googly_strict=0.5, fill=False, fill_tol=0.2,
                 max_upscale=1.6, fill_mat=False, exclude=(), shown=()):
    """Fetch from one of MODERN_SOURCES (or the aerials) and render like the museum fetchers do. `exclude` is a
    list of words to leave out: negated in the Wikimedia search, and matched against every
    source's titles. `shown` (oldest first) puts never-shown candidates first and then the
    longest-ago shown, so a small pool like the aerials goes all the way round before
    anything comes back."""
    os.makedirs(TMP, exist_ok=True); LAST_PIECES.clear()
    avoid = avoid or set()
    pool, finder = {"wikimedia": (WM_TERMS, wikimedia_candidates), "nasa": (NASA_TERMS, nasa_candidates),
                    "unsplash": (UNSPLASH_TERMS, unsplash_candidates),
                    AERIAL_SOURCE: ((), aerial_candidates)}[src]
    term = _search_term(query, bias, pool)
    exclude = active_exclusions(exclude, term)
    try:                                         # an API changing shape must mean "try another
        cands = finder(term, exclude)            # source", not a failed run
    except Exception as e:
        print(f"  ! {src}: {str(e)[:120]}", file=sys.stderr)
        cands = []
    print(f"  {src}: {term or 'anything'} — {len(cands)} candidate(s)")
    tw, th = fill_target(placard)
    random.shuffle(cands)                        # stable sort: still random within each rank
    cands.sort(key=lambda c: fit_rank(c.get("w"), c.get("h"), tw, th, fill_tol))
    if shown:
        rank = {cid: n for n, cid in enumerate(shown)}
        cands.sort(key=lambda c: (c["id"] in rank, rank.get(c["id"], -1)))
    paths, failed = [], 0
    for c in cands:
        if len(paths) >= count or failed >= MAX_FAILED_DOWNLOADS:
            break
        if c["id"] in avoid:
            continue
        if is_excluded(c["meta"].get("title"), exclude):
            print(f"  - excluded: {(c['meta'].get('title') or '?')[:40]}")
            continue
        meta, title = c["meta"], (c["meta"].get("title") or "?")[:40]
        try:
            w, h = float(c.get("w") or 0), float(c.get("h") or 0)
        except (TypeError, ValueError):
            w = h = 0.0
        if w and h:                              # screen on the listed size before downloading
            hpf = fills_screen(w, h, tw, th, fill, fill_tol)
            if (fill and not hpf and not fill_mat) or too_small(w, h, placard, hpf, max_upscale):
                continue
        art = c["grab"]() if c.get("grab") else download_image(c["img_url"])
        if art is None:
            failed += 1
            continue
        if src == "nasa" and is_grayscale(art):
            print(f"  - black and white: {title}")
            continue
        art = trim_white_border(art)
        pf = fills_screen(*art.size, tw, th, fill, fill_tol)
        if fill and not pf and not fill_mat:
            continue
        if too_small(*art.size, placard, pf, max_upscale):
            print(f"  - too small ({art.width}x{art.height}): {title}")
            continue
        p = os.path.join(TMP, f"{len(paths)+1:02d}_{slug(meta.get('title') or src)}.jpg")
        caption_style, caption = _render_piece(art, meta, mat_rgb, p, placard, describe, qr, tone,
                                               c["page_url"], real_text=c.get("real_text"),
                                               googly_chance=googly_chance, googly_strict=googly_strict, fill=pf)
        if c.get("on_use"):
            try:
                c["on_use"]()
            except Exception:
                pass
        paths.append(p)
        LAST_PIECES.append({"title": meta.get("title") or "", "artist": meta.get("artist") or "Unknown",
                            "url": c["page_url"], "source": SOURCE_NAMES[src], "id": c["id"],
                            "caption_style": caption_style or "", "caption": caption or "",
                            "date": meta.get("date") or "", "medium": "", "dimensions": "",
                            "credit": meta.get("credit") or "", "culture": ""})
        print(f"  prepped: {meta.get('title')} — {meta.get('artist') or 'Unknown'}")
    return paths

def prep_local(files, mat_rgb, googly_chance=0.0, googly_strict=0.5, fill=False, fill_tol=1.0, fill_mat=False):
    os.makedirs(TMP, exist_ok=True)
    out = []
    for f in files:
        im = Image.open(f).convert("RGB")
        googlied = bool(googly_chance) and random.random() < googly_chance
        if googlied:
            im = add_googly_eyes(im, googly_strict)
        if googlied or im.size != CANVAS:
            p = os.path.join(TMP, f"local_{slug(os.path.basename(f))}.jpg")
            # A CANVAS-sized input is already frame-shaped (a history image, a favourite, a 4K
            # photo); matting it again would shrink it to 86% inside a second mat.
            pf = fills_screen(*im.size, *CANVAS, fill, fill_tol if fill_mat else 1.0)
            done = im if im.size == CANVAS else mat_image(im, mat_rgb, pf)
            done.save(p, "JPEG", quality=JPEG_Q); out.append(p)
        else:
            out.append(f)
    return out

def notify(msg):
    try:
        subprocess.run(["osascript", "-e",
            f'display notification "{msg}" with title "Frame art"'], capture_output=True)
    except Exception:
        pass

# ---------- main ----------
# A piece's id says where it came from; a reshown favourite has to come from the configured
# source. Without this a Met favourite saved in the museum days kept turning up among the
# aerials (2026-11-13: Hiroshige's "Hamamatsu", twice in one day).
SOURCE_ID_PREFIX = {"met": "met:", "cleveland": "cle:", "wikimedia": "wm:", "nasa": "nasa:",
                    "unsplash": "us:", AERIAL_SOURCE: "aerial:"}

def source_prefixes(choice):
    """The id prefixes of the sources a configured source or pool name covers."""
    return tuple(SOURCE_ID_PREFIX[s] for s in SOURCE_POOLS.get(choice, (choice,)) if s in SOURCE_ID_PREFIX)

def favourite_pick(cycle=False, prefixes=None):
    """A saved favourite image path (and set it as the 'prepped' piece), or None. Random, or
    with cycle=True the one shown longest ago (never-shown first), so 'favourites only' works
    through them all before repeating. `prefixes` limits it to favourites whose id starts with
    one of them (None = any)."""
    favs = [f for f in _load_list(FAVOURITES) if os.path.exists(f.get("file", ""))
            and (prefixes is None or str(f.get("id", "")).startswith(tuple(prefixes)))]
    if not favs:
        return None
    if cycle:
        last = {str(h.get("id")): i for i, h in enumerate(_load_list(HISTORY))}
        random.shuffle(favs)                    # ties (never shown) in random order
        fav = min(favs, key=lambda f: last.get(str(f.get("id")), -1))
    else:
        fav = random.choice(favs)
    LAST_PIECES.clear()
    LAST_PIECES.append({k: fav.get(k, "") for k in ("title", "artist", "url", "source", "id")})
    return fav["file"]

def _roll(chance):
    """True with probability `chance` (0..1) — how a per-run bias mode fires."""
    return random.random() < (chance or 0.0)

def _fetch_source(args, mat_rgb, count, relax=0, src=None):
    """One fetch attempt. relax=0 is exactly as configured; relax>=1 switches the
    season/holiday/weather/on-this-day biases off (a bias term like an obscure
    'on this day' event can easily match nothing at a museum). `src` forces a museum."""
    avoid = {str(x) for x in _load_list(BLOCKLIST)} | {str(h.get("id")) for h in _load_list(HISTORY)[-40:]}
    shown = shown_order()
    src = src or pick_source(args.source)
    # Each bias mode is rolled once per run against its configured chance.
    seasonal    = not relax and _roll(args.seasonal_chance)
    holidays    = not relax and _roll(args.holidays_chance)
    weather     = not relax and _roll(args.weather_chance)
    on_this_day = not relax and _roll(args.on_this_day_chance)
    if src in MODERN_SOURCES + (AERIAL_SOURCE,):
        # Only the subject carries over: the date/weather biases are for museum collections.
        bias = bias_terms(args.subject)
        if bias:
            print(f"  subject: {'/'.join(bias)}")
        paths = fetch_modern(src, count, args.query, mat_rgb, args.placard, args.describe, args.qr,
                             args.tone, avoid, bias, args.googly_chance, args.googly_strict, args.fill,
                             args.fill_tolerance, args.max_upscale, fill_mat=args.fill_mat,
                             exclude=getattr(args, "exclude", ()), shown=shown)
    elif src == "cleveland":
        paths = fetch_cleveland(count, args.query, mat_rgb, args.theme, args.placard,
                                args.describe, args.types, args.qr, args.tone, avoid | set(shown),
                                seasonal, args.hemisphere, args.all_types, args.subject, holidays,
                                weather, on_this_day, args.latitude, args.longitude, args.googly_chance,
                                args.googly_strict, args.fill, args.fill_tolerance, args.max_upscale,
                             fill_mat=args.fill_mat)
    else:
        paths = fetch_matted(count, args.query, mat_rgb, args.theme, args.placard, args.all_types,
                             args.describe, args.types, args.qr, args.tone, avoid | set(shown), seasonal,
                             args.hemisphere, args.subject, holidays,
                             weather, on_this_day, args.latitude, args.longitude, args.googly_chance,
                             args.googly_strict, args.fill, args.fill_tolerance, args.max_upscale,
                             fill_mat=args.fill_mat)
    return paths, src

def _fetch_with_retries(args, mat_rgb, count):
    """Keep trying until something comes back: the configured search first, then the same
    search without the date/weather biases (fresh random terms each time), then the other
    museum, then the whole collection with the subject/genre dropped. Object-type and
    screen-fit settings are kept throughout — they're about what looks right, not what's on."""
    paths, src = _fetch_source(args, mat_rgb, count)
    if paths:
        return paths
    other = SOURCE_FALLBACK.get(src, "met")
    steps = [("same search again, without season/holiday/weather/on-this-day terms", args, src),
             (f"another source ({SOURCE_NAMES[other]})", args, other)]
    if args.query or args.subject or args.theme != "museum":
        loose = argparse.Namespace(**vars(args)); loose.query = None; loose.subject = ""; loose.theme = "museum"
        steps.append(("anything from the whole collection", loose, None))
    for why, a, forced in steps:
        print(f"  ↻ nothing found — trying {why}")
        try:
            paths, _ = _fetch_source(a, mat_rgb, count, relax=1, src=forced)
        except Exception as e:
            print(f"  ! retry failed: {str(e)[:120]}", file=sys.stderr); paths = []
        if paths:
            return paths
    return []

FAV_CHANCE = 0.2   # chance a scheduled run re-shows a favourite instead of fresh art

def _gather(args, mat_rgb, count):
    """Fetch `count` rendered images (local files or any source), with favourites mixed in
    and used as a graceful fallback if fresh art can't be fetched. Preview and an explicit
    'change now' (--force) always fetch fresh; only automatic runs re-show favourites, and
    only ones from the configured source."""
    if args.files:
        return prep_local(args.files, mat_rgb, args.googly_chance, args.googly_strict, args.fill,
                          args.fill_tolerance, args.fill_mat)
    if args.source == FAVOURITES_SOURCE:
        fav = favourite_pick(cycle=True)
        if fav:
            print("  ★ favourites only"); return [fav]
        print("  favourites only, but none are saved yet — using the modern mix")
        args = argparse.Namespace(**vars(args)); args.source = "modern"
    mine = source_prefixes(args.source)
    if not args.preview and not args.force and random.random() < FAV_CHANCE:
        fav = favourite_pick(prefixes=mine)
        if fav:
            print("  ★ reshowing a favourite"); return [fav]
    paths = _fetch_with_retries(args, mat_rgb, count)
    if not paths and not args.preview:         # couldn't get new art -> fall back to a favourite
        fav = favourite_pick(prefixes=mine)
        if fav:
            print("  ★ no fresh art — reshowing a favourite"); return [fav]
    return paths

# ---------- family calendar ----------
def _cal_lock(wait=True):
    """An exclusive lock shared by art changes and calendar refreshes, so one can't delete
    the clean copies the other is drawing on. Returns the open lock file, or None if `wait`
    is False and the other holds it. The lock goes when the file is closed or the process ends."""
    try:
        import fcntl
    except ImportError:                          # not on macOS/Linux: no contention to guard
        return open(os.devnull, "w")
    os.makedirs(CFG, exist_ok=True)
    f = open(os.path.join(CFG, "calendar.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        return f
    except OSError:
        f.close()
        return None

def _cal_log(event, detail="", started=None):
    """Append one tab-separated line: when, what happened, how long it took, detail."""
    try:
        path = os.path.expanduser(load_config().get("calendar_log") or CAL_LOG)
        took = f"{time.time() - started:.1f}s" if started else ""
        with open(path, "a") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')}\t{event}\t{took}\t"
                    f"{' '.join(_no_token(detail).split())[:200]}\n")
    except Exception:
        pass

def _cal_state():
    try:
        st = json.load(open(CAL_STATE))
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}

def _cal_save(st):
    try:
        os.makedirs(CFG, exist_ok=True)
        json.dump(st, open(CAL_STATE, "w"), indent=1)
    except Exception as e:
        print(f"  ! calendar state not saved: {str(e)[:80]}", file=sys.stderr)

def _place(piece):
    """The caption shown under the calendar: an aerial's place name, a short title otherwise."""
    t = " ".join(str((piece or {}).get("title") or "").split())
    return t if 0 < len(t) <= 40 else ""

def calendar_plan(cfg):
    """Read, decide and word the calendar for now; None (and the art goes up plain) if the
    calendar can't be read, so a calendar problem never stops the art changing."""
    try:
        return fcal.prepare(cfg, CFG)
    except Exception as e:
        print(f"  ! calendar skipped: {str(e)[:200]}", file=sys.stderr)
        return None

def _weather_line(cfg):
    if not cfg.get("calendar_weather", True):
        return None
    lat, lon = cfg.get("latitude"), cfg.get("longitude")
    if lat is None or lon is None:
        try:
            lat, lon = _geolocate()
        except Exception:
            return None
    return fcal.forecast_line(lat, lon)

def _flip(plan, n_pieces, now=None):
    """With a single piece there is nothing to alternate across, so the day layout swaps
    between the week and the month every hour instead."""
    now = now or datetime.datetime.now()
    return (now.hour % 2) if (n_pieces == 1 and plan["layout"] == "day") else 0

def calendar_render(clean, plan, cfg, flip=0):
    """Draw the plan on each clean piece; returns the paths to upload."""
    os.makedirs(TMP, exist_ok=True)
    weather = _weather_line(cfg) if plan["layout"] == "morning" else None
    out = []
    for n, c in enumerate(clean):
        img = fcal.overlay(Image.open(c["file"]), plan, cfg, index=n + flip, place=c.get("place", ""),
                           weather=weather)
        p = os.path.join(TMP, f"calendar_{n}.jpg")
        img.save(p, "JPEG", quality=JPEG_Q)
        out.append(p)
    return out

def calendar_uploads(paths, pieces, cfg, keep):
    """For a normal art change: keep clean copies of the new pieces (plus the newest older
    ones, up to `keep`, so the TV's slideshow still has several), and return
    (paths to upload, state to save once they're up). Older uploads can't simply be left on
    the TV, because their calendar would go out of date; they're redrawn and re-sent."""
    if not cfg.get("calendar_enabled"):
        return paths, None
    plan = calendar_plan(cfg)
    if not plan:
        return paths, None
    os.makedirs(CAL_CLEAN, exist_ok=True)
    stamp = time.time_ns()                      # unique even for two runs in one second
    fresh = []
    for n, p in enumerate(paths):
        c = os.path.join(CAL_CLEAN, f"{stamp}_{n}.jpg")
        shutil.copy(p, c)
        fresh.append({"file": c, "place": _place(pieces[n] if n < len(pieces) else {})})
    older = [c for c in _cal_state().get("clean", []) if os.path.exists(c.get("file", ""))]
    clean = (fresh + older)[:max(keep, len(fresh))]
    flip = _flip(plan, len(clean))
    try:
        out = calendar_render(clean, plan, cfg, flip)
    except Exception as e:                       # a drawing problem never stops the art changing
        print(f"  ! calendar not drawn: {str(e)[:200]}", file=sys.stderr)
        calendar_discard({"clean": fresh})
        return paths, None
    return out, {"sig": f"{plan['sig']}:{flip}", "layout": plan["layout"], "clean": clean,
                 "fresh": [c["file"] for c in fresh]}

def calendar_discard(state):
    """An upload that didn't fully go up: remove the clean copies made for it, keeping any
    the TV still has from before."""
    keep = {c.get("file") for c in _cal_state().get("clean", [])}
    for c in (state or {}).get("clean", []):
        f = c.get("file")
        if f and f not in keep and os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass

def calendar_abandon(art, ids, state, wanted):
    """An art change whose upload only partly went through while the calendar is on: delete
    the pieces that did go up (best effort), drop their clean copies, and log it. The TV keeps
    the set it had, so the calendar job carries on rotating it until the next art change."""
    if ids:
        _delete_ids(art, ids)
    calendar_discard(state)
    print(f"Only {len(ids)} of {wanted} pieces went up; keeping the ones already on the TV.",
          file=sys.stderr)
    _cal_log("art change failed", f"{len(ids)} of {wanted} uploaded; kept the pieces already on the TV")

def calendar_commit(state):
    """After a successful upload: remember what's on the TV and drop clean copies it no longer has."""
    if not state:
        return
    state = {k: v for k, v in state.items() if k != "fresh"}
    _cal_save(state)
    keep = {c["file"] for c in state["clean"]}
    try:
        for f in os.listdir(CAL_CLEAN):
            full = os.path.join(CAL_CLEAN, f)
            if full not in keep:
                os.remove(full)
    except Exception:
        pass

# ---------- staying on in the daytime ----------
# Measured 2026-12-09 on a 2022 Frame (QA43LS03B) with Night Mode on: about 90 seconds after
# select_image(show=True) the TV switches itself off whenever it judges the room dark, which in
# some rooms is all day with the lights off. Left alone it stays on; uploads, reads and
# show=False don't set it off; and a Wake-on-LAN packet brings it back to Art Mode, on the new
# picture, in about 5 seconds, where it stays. So inside the hours config gives as
# stay_on_from..stay_on_until, a picture change arms a short watch and the every-minute knock
# wakes the TV if it goes off. Outside those hours nothing is armed, so it still goes off at night.
#
# The wake waits STAY_ON_SETTLE seconds first. The same afternoon a packet sent 5 seconds after
# the TV went off brought the screen back with its Art Mode service dead (the art channel never
# answered again, and with it went Night Mode: the TV stayed on all evening until it was switched
# off by hand). Every wake from a TV that had been off for a minute or more came back healthy.
STAY_ON_SETTLE = 60
# If the art channel is silent after one of our wakes, waking is doing harm on this TV: stop.
# Delete this file to allow wakes again.
STAY_ON_OFF = os.path.join(CFG, "stay_on_off.json")

def _sun_time(day, latitude, longitude, rising=False):
    """Sunrise or sunset on `day` at a place, as an aware UTC datetime (to a few minutes);
    None where the sun doesn't rise or set that day."""
    rad, deg = math.radians, math.degrees
    noon = datetime.datetime(day.year, day.month, day.day, 12, tzinfo=datetime.timezone.utc)
    n = (noon.timestamp() / 86400 + 2440587.5) - 2451545.0     # whole days since J2000, at 12:00 UTC
    j = n - longitude / 360                                     # about solar noon at this longitude
    m = (357.5291 + 0.98560028 * j) % 360
    c = 1.9148 * math.sin(rad(m)) + 0.02 * math.sin(rad(2 * m)) + 0.0003 * math.sin(rad(3 * m))
    lam = (m + c + 180 + 102.9372) % 360
    transit = 2451545.0 + j + 0.0053 * math.sin(rad(m)) - 0.0069 * math.sin(rad(2 * lam))
    dec = math.asin(math.sin(rad(lam)) * math.sin(rad(23.4397)))
    cos_w = (math.sin(rad(-0.833)) - math.sin(rad(latitude)) * math.sin(dec)) / (math.cos(rad(latitude)) * math.cos(dec))
    if not -1 <= cos_w <= 1:
        return None
    jd = transit + (-1 if rising else 1) * deg(math.acos(cos_w)) / 360
    return datetime.datetime.fromtimestamp((jd - 2440587.5) * 86400, datetime.timezone.utc)

def _clock_time(spec, now=None, cfg=None):
    """The time of day a setting means: "HH:MM", or "sunset" / "sunrise" with optional minutes
    ("sunset+60" is an hour after sunset), worked out for config's latitude/longitude (else the
    machine's rough location). None if it can't be read."""
    text = str(spec or "").strip().lower()
    sun = re.fullmatch(r"(sunset|sunrise)\s*(?:([+-])\s*(\d+))?", text)
    try:
        if not sun:
            return datetime.time(*map(int, text.split(":")[:2]))
        cfg = load_config() if cfg is None else cfg
        lat, lon = cfg.get("latitude"), cfg.get("longitude")
        if lat is None or lon is None:
            lat, lon = _geolocate()
        when = _sun_time((now or datetime.datetime.now()).date(), float(lat), float(lon), sun.group(1) == "sunrise")
        shift = int(sun.group(3) or 0) * (-1 if sun.group(2) == "-" else 1)
        return (when.astimezone() + datetime.timedelta(minutes=shift)).time()
    except Exception:
        return None

def _in_window(start, end, now=None, cfg=None):
    """True if the time now is within start..end (see _clock_time; may run past midnight)."""
    a, b = _clock_time(start, now, cfg), _clock_time(end, now, cfg)
    if a is None or b is None:
        return False
    t = (now or datetime.datetime.now()).time()
    return a <= t < b if a <= b else (t >= a or t < b)

def stay_on_arm(cfg=None, now=None):
    """Call after showing a picture: arm the watch if we're inside the stay-on hours."""
    cfg = load_config() if cfg is None else cfg
    if os.path.exists(STAY_ON_OFF):
        return False
    if not _in_window(cfg.get("stay_on_from"), cfg.get("stay_on_until"), now, cfg):
        return False
    try:
        os.makedirs(CFG, exist_ok=True)
        with open(STAY_ON, "w") as f:
            json.dump({"until": time.time() + STAY_ON_SEC}, f)
        return True
    except OSError:
        return False

def _stay_on_disarm():
    try:
        os.remove(STAY_ON)
    except OSError:
        pass

def stay_on_watch(ip, mac, linger=50, patience=60, settle=STAY_ON_SETTLE):
    """If a picture change armed the watch: keep knocking for up to `linger` seconds and, if the
    TV goes off, let it finish switching off (`settle` seconds) and wake it. None = nothing to
    do (not armed, or it stayed on); True = it went off and is back; False = it wouldn't wake."""
    try:
        until = float(json.load(open(STAY_ON)).get("until", 0))
    except Exception:
        return None
    if time.time() >= until:
        _stay_on_disarm()
        return None
    end = min(until, time.time() + linger)
    while True:
        if not _port_open(ip, timeout=2):
            time.sleep(2)
            if not _port_open(ip, timeout=2):      # twice, so one dropped knock isn't "off"
                break
        if time.time() >= end:
            return None
        time.sleep(3)
    _stay_on_disarm()                              # one wake per picture change, never a loop
    if not (mac and send_magic_packet):
        _cal_log("rewake failed", "no MAC or no wakeonlan module")
        return False
    off = time.time()
    time.sleep(settle)                             # a wake sent mid-switch-off can freeze Art Mode
    if _port_open(ip, timeout=2):                  # someone or something else already has it back
        return None
    woke = time.time()
    while time.time() - woke < patience:
        wake(mac)
        try:
            send_magic_packet(mac, ip_address=".".join(ip.split(".")[:3] + ["255"]))
        except Exception:
            pass
        time.sleep(3)
        if _port_open(ip, timeout=2):
            took = time.time() - off
            how = art_mode_after_wake(ip)
            _cal_log("rewake", f"the TV switched off after a picture change; back on after {took:.0f}s{how}")
            if "isn't answering" in how:
                try:
                    with open(STAY_ON_OFF, "w") as f:
                        json.dump({"since": datetime.datetime.now().isoformat(timespec="seconds")}, f)
                except OSError:
                    pass
                _cal_log("rewake disabled", "the art channel was silent after a wake; no more wakes "
                                            f"until {os.path.basename(STAY_ON_OFF)} is deleted")
            return True
    _cal_log("rewake failed", f"no answer to Wake-on-LAN in {patience}s")
    return False

# ---------- restarting a TV whose art service has stopped ----------
# The 2022 Frame's art service can stop answering while the rest of the TV works: the screen
# keeps showing the last picture and nothing new gets through. Switching the TV off and on
# doesn't clear it. A restart does, and the TV's "IP Remote" setting (Settings > All Settings >
# Connection > Network > Expert Settings) offers one over the network: JSON-RPC over HTTPS on
# port 1516, behind a token the TV hands out once someone presses Allow on its screen.
IPR_PORT = 1516
IPR_TOKEN = os.path.join(CFG, "ip_remote_token.txt")
RESTART_STATE = os.path.join(CFG, "restart.json")    # silent checks in a row, and when we restarted
RESTART_AFTER = 2                                    # this many silent checks in a row, then restart
RESTART_PER_DAY = 3                                  # never more restarts than this in 24 hours

def ip_remote(ip, method, params=None, token=None, timeout=8):
    """One IP Remote request. Returns the reply's "result"; raises if the TV refuses or is silent."""
    import http.client, ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE                  # the TV signs its own certificate
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except Exception:
        pass
    body = {"jsonrpc": "2.0", "method": method, "id": 1}
    args = dict(params or {})
    if token:
        args = {"AccessToken": token, **args}
    if args:
        body["params"] = args
    conn = http.client.HTTPSConnection(ip, IPR_PORT, timeout=timeout, context=ctx)
    try:
        conn.request("POST", "/", json.dumps(body),
                     {"Accept": "application/json", "Content-Type": "application/json"})
        reply = json.loads(conn.getresponse().read().decode(errors="replace"))
    finally:
        conn.close()
    if not isinstance(reply, dict) or not isinstance(reply.get("result"), dict):
        raise RuntimeError(f"IP Remote {method}: {str(reply).replace(token or chr(0), '...')[:120]}")
    return reply["result"]

def _ipr_token():
    try:
        return open(IPR_TOKEN).read().strip() or None
    except OSError:
        return None

def pair_ip_remote(args):
    """--pair-ip-remote: ask the TV for an IP Remote token (someone presses Allow) and keep it."""
    ip = locate_frame(args)
    if not ip:
        raise RuntimeError("The Frame isn't on the network. Turn it on and try again.")
    if not _port_open(ip, IPR_PORT):
        raise RuntimeError("The TV's IP Remote is off. Turn it on under Settings > All Settings > "
                           "Connection > Network > Expert Settings > IP Remote, then try again.")
    print("Asking the TV for access: press Allow on its screen (it must be showing TV, not Art Mode)...")
    token = ip_remote(ip, "createAccessToken", timeout=60).get("AccessToken")
    if not token:
        raise RuntimeError("The TV didn't hand over a token. Try again and press Allow.")
    os.makedirs(CFG, exist_ok=True)
    fd = os.open(IPR_TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    print("Paired. The TV can now be restarted from here.")

def art_silent(event, detail):
    """True if a calendar check found the TV on but its art service saying nothing useful."""
    return event == "unreachable" and any(sign in detail for sign in
                                          ("isHost", "{'data'", "Websocket Time out", "gave up after"))

def restart_blocker(silent, restarts, now, enabled, paired, in_hours, picture_mode):
    """Why NOT to restart the TV now ("" = go ahead). `silent` is how many checks in a row found
    the art service silent; `restarts` the times (epoch seconds) of our earlier restarts."""
    if silent < RESTART_AFTER:
        return "waiting for a second silent check"
    if not enabled:
        return "restart_when_stuck is off"
    if not paired:
        return "not paired with the TV's IP Remote"
    if not in_hours:
        return "outside the stay-on hours"
    if len([t for t in restarts if now - t < 86400]) >= RESTART_PER_DAY:
        return f"already restarted {RESTART_PER_DAY} times in a day"
    if picture_mode != "Ambient":            # "Ambient" = Art Mode is on the screen: nobody is watching TV
        return f"the TV isn't showing art (picture mode {picture_mode})"
    return ""

def restart_tv(ip, token, down=60, up=240):
    """Restart the TV and put it straight back in Art Mode. Returns a few words for the log."""
    began = time.time()
    ip_remote(ip, "powerControl", {"power": "reboot"}, token, timeout=15)
    while _port_open(ip, timeout=2) and time.time() - began < down:
        time.sleep(2)
    if _port_open(ip, timeout=2):
        return "the TV took the restart command but never went off"
    while not _port_open(ip, timeout=2) and time.time() - began < up:
        time.sleep(2)
    if not _port_open(ip, timeout=2):
        return f"the TV went off and didn't come back within {up}s"
    took = time.time() - began
    how = art_mode_after_wake(ip, tries=20, gap=3)   # it can come back showing TV: get the art back fast
    return f"back after {took:.0f}s{how or '; in Art Mode'}"

def restart_if_stuck(event, detail, ip=None, cfg=None, now=None):
    """Call after each full calendar check. Counts silent checks and, when everything allows it
    (see restart_blocker), restarts the TV. True if it restarted and the art service answers."""
    try:
        st = json.load(open(RESTART_STATE))
    except Exception:
        st = {}
    if not art_silent(event, detail):
        if event != "skip" and st.get("silent"):
            st["silent"] = 0
            _save_restart(st)
        return False
    now = time.time() if now is None else now
    st["silent"] = int(st.get("silent", 0)) + 1
    st["restarts"] = [t for t in st.get("restarts", []) if now - t < 7 * 86400]
    _save_restart(st)
    cfg = load_config() if cfg is None else cfg
    token = _ipr_token()
    mode = None
    if ip and token and st["silent"] >= RESTART_AFTER and cfg.get("restart_when_stuck"):
        try:
            mode = ip_remote(ip, "getTVStates", token=token).get("pictureMode")
        except Exception as e:
            mode = f"unreadable: {str(e)[:60]}"
    why = restart_blocker(st["silent"], st["restarts"], now, bool(cfg.get("restart_when_stuck")), bool(token and ip),
                          _in_window(cfg.get("stay_on_from") or "06:00", cfg.get("stay_on_until") or "21:00", cfg=cfg),
                          mode)
    if why:
        if st["silent"] >= RESTART_AFTER and cfg.get("restart_when_stuck"):
            _cal_log("restart skipped", why)
        return False
    st["restarts"].append(now)
    st["silent"] = 0
    _save_restart(st)                                # recorded first, so a crash can't make a restart loop
    started = time.time()
    try:
        how = restart_tv(ip, token)
    except Exception as e:
        _cal_log("restart failed", f"{type(e).__name__}: {str(e)[:120]}", started)
        return False
    _cal_log("restart", f"the art service had stopped; {how}", started)
    return "isn't answering" not in how and how.startswith("back after")

def _save_restart(st):
    try:
        os.makedirs(CFG, exist_ok=True)
        with open(RESTART_STATE, "w") as f:
            json.dump(st, f)
    except OSError:
        pass

def show_piece(art, cid):
    """Put `cid` on the screen, and arm the stay-on watch (see above)."""
    art.select_image(cid, show=True)
    stay_on_arm()

_seen_ip = None                                       # set by _calendar_refresh once it finds the TV


def calendar_refresh(args):
    """--calendar-refresh (run every minute): a cheap knock on the TV's art port. The full
    check (redraw when what it should show has changed, otherwise the next picture) runs every
    15 minutes, and straight away when the TV wakes up, so a TV that slept through the night
    doesn't show yesterday for long. Never interrupts someone watching, and wakes the TV only
    when it switched off straight after one of our own picture changes (see stay_on_watch)."""
    try:
        tick = json.load(open(CAL_TICK))
    except Exception:
        tick = {}
    now = time.time()
    due = args.force or now - tick.get("last_job", 0) >= CAL_EVERY_SEC - 30
    ip = tick.get("ip")
    if ip and not args.force:
        back = stay_on_watch(ip, getattr(args, "mac", None))
        if back:                             # it went off after our picture change and is on again:
            tick["up"] = True                # not a wake-up, so no extra picture change
            _save_tick(tick)
        up, was_up = _port_open(ip, 8002, timeout=2), tick.get("up", True)
        if up != was_up:
            _cal_log("awake" if up else "asleep", "art port open" if up else "art port closed")
            tick["up"] = up
            _save_tick(tick)
        if up and not was_up:
            due = True                       # just woke: bring the wall up to date now
        elif not up and not due:
            return                           # asleep: the 15-minute check still tries, in case its IP moved
        elif up and not due:
            return
    elif not due:
        return
    tick["last_job"] = now
    _save_tick(tick)
    _calendar_job(args)
    if _seen_ip:
        tick.update(ip=_seen_ip, up=True)
        _save_tick(tick)


def _showing(event):
    """For the log, when the TV is on but not in Art Mode: what it says it is showing (needs the
    IP Remote pairing; "" without it). Helps explain a TV that came on by itself."""
    token, ip = _ipr_token(), _tick_ip()
    if event != "in use" or not (token and ip):
        return ""
    try:
        st = ip_remote(ip, "getTVStates", token=token, timeout=4)
        return f"; source {st.get('inputSource')}, picture mode {st.get('pictureMode')}"
    except Exception:
        return ""

def _tick_ip():
    """The TV's address as the every-minute check last knew it."""
    try:
        return json.load(open(CAL_TICK)).get("ip")
    except Exception:
        return None

def _save_tick(tick):
    try:
        with open(CAL_TICK, "w") as f:
            json.dump(tick, f)
    except OSError:
        pass


def _calendar_job(args):
    lock = _cal_lock(wait=False)
    if lock is None:
        print("An art change is under way; the calendar waits for the next check.")
        _cal_log("skip", "an art change is under way")
        return
    started = time.time()
    _job_limit(CAL_JOB_LIMIT)
    try:
        event, detail = _calendar_refresh(args) or ("skip", "")
        _cal_log(event, detail + _showing(event), started)
        _job_limit(CAL_JOB_LIMIT + 180)              # a restart gets its own time: the TV takes ~75 s to come back
        if restart_if_stuck(event, detail, _tick_ip()):
            started = time.time()
            _job_limit(CAL_JOB_LIMIT)
            event, detail = _calendar_refresh(args) or ("skip", "")   # bring the wall up to date now
            _cal_log(event, detail, started)
    except Exception as e:
        _cal_log("error", f"{type(e).__name__}: {e}", started)
        raise
    finally:
        _job_limit(0)
        lock.close()

def _job_limit(seconds, again=30):
    """Give up on a full check that takes longer than `seconds` (0 = call it off). A TV that
    accepts a connection and then says nothing once held a check for 76 minutes, and nothing
    else can reach the TV while a check holds the lock. If the first interruption is caught and
    retried, another follows every `again` seconds."""
    import signal
    def stop(signum, frame):
        signal.alarm(again)
        raise TimeoutError(f"gave up after {int(seconds)}s")
    try:
        if seconds:
            signal.signal(signal.SIGALRM, stop)
        signal.alarm(int(seconds))
    except (ValueError, AttributeError):      # not the main thread, or no alarms on this system
        pass

def _calendar_refresh(args):
    cfg = load_config()
    if not cfg.get("calendar_enabled"):
        print("The family calendar is off.")
        return ("off", "")
    st = _cal_state()
    clean = [c for c in st.get("clean", []) if os.path.exists(c.get("file", ""))]
    if not clean:
        print("No pieces to draw on yet: the next art change adds the calendar.")
        return ("skip", "no pieces yet")
    plan = calendar_plan(cfg)
    if not plan:
        return ("skip", "no calendar plan (reading the calendars failed)")
    flip = _flip(plan, len(clean))
    sig = f"{plan['sig']}:{flip}"
    redraw = sig != st.get("sig") or args.force
    ip = locate_frame(args)
    if not ip:
        print("The Frame isn't answering (off or asleep); trying again next time.")
        return ("unreachable", "not on the network")
    try:
        art = open_art(args, ip)
        mode = str(art.get_artmode()).strip().lower()
        global _seen_ip
        _seen_ip = ip
    except Exception as e:               # can't tell what's on screen: change nothing
        return ("unreachable", f"art channel: {e}")
    if mode != "on" and not args.force:
        print("The TV is being watched right now; trying again next time.")
        return ("in use", f"art mode {mode}")
    if not redraw:
        return _calendar_rotate(art, st)
    paths = calendar_render(clean, plan, cfg, flip)
    ids = []
    for p in paths:
        for attempt in range(1, args.upload_retries + 1):
            try:
                ids.append(art.upload(open(p, "rb").read(), file_type="JPEG", matte="none"))
                break
            except Exception as e:
                print(f"  ! upload retry {attempt}/{args.upload_retries}: {str(e)[:120]}", file=sys.stderr)
                time.sleep(2)
                try:
                    art = open_art(args, ip)
                except Exception:
                    pass
        time.sleep(0.5)
    if len(ids) < len(paths):
        print("Not every piece went up; leaving the old ones and trying again next time.", file=sys.stderr)
        if ids:
            _delete_ids(art, ids)
        return ("redraw failed", f"{len(ids)} of {len(paths)} uploaded")
    show_piece(art, ids[0])
    prune_uploads(art, keep=ids, recent=len(ids))
    ensure_slideshow(art, 0)              # the job changes the picture itself (see _calendar_rotate)
    _cal_save({"sig": sig, "layout": plan["layout"], "clean": clean, "shown": 0})
    json.dump(ids, open(STATE, "w"))
    try:
        shutil.copy(paths[0], CURRENT_IMG)
    except Exception:
        pass
    print(f"Calendar redrawn ({plan['layout']}) on {len(ids)} piece(s).")
    return ("redraw", f"{plan['layout']} on {len(ids)} pieces")

def _calendar_rotate(art, st):
    """Show the next of the kept pieces. While the calendar is on, this job changes the
    picture instead of the TV's own slideshow, because the TV's slideshow pops a "date
    uploaded" badge on every change (2022 Frame firmware, no setting to turn it off)."""
    try:
        ids = json.load(open(STATE))
    except Exception:
        ids = []
    if not ids:
        return ("skip", "no pieces on the TV")
    n = (int(st.get("shown", 0)) + 1) % len(ids)
    _cal_save(dict(st, shown=n))          # saved first, so a piece the TV refuses is skipped next time
    show_piece(art, ids[n])
    ensure_slideshow(art, 0)
    print(f"Showing piece {n + 1} of {len(ids)}.")
    return ("rotate", f"piece {n + 1} of {len(ids)}")

def calendar_check(args):
    """--calendar-check: run by hand on the Mac to build the Frame Calendar reader app, let
    macOS ask once for calendar access, and see what the wall would show."""
    cfg = load_config()
    now = datetime.datetime.now()
    first, last = now.date(), now.date() + datetime.timedelta(days=35)
    if sys.platform == "darwin" and (cfg.get("calendar_source") or "eventkit") == "eventkit":
        try:
            app = fcal.install_helper(CFG, sys.executable, os.path.abspath(fcal.__file__))
        except Exception as e:
            print(f"Couldn't build the calendar reader app: {e}")
            return 1
        print(f"Calendar reader ready: {app}")
        print("If macOS asks whether Frame Calendar may access your calendars, click Allow "
              "(it waits up to two minutes).")
    events = fcal.read_events(cfg, first, last, CFG)
    cals = sorted({e["cal"] for e in events})
    print(f"Calendar access OK. {len(events)} event(s) in the next five weeks, from: {', '.join(cals) or 'none'}")
    try:
        print("Calendars on this Mac: " + ", ".join(fcal.calendar_names(cfg, CFG)))
    except Exception:
        pass
    plan = fcal.prepare(cfg, CFG, now=now, events=events)
    print(f"Layout now: {plan['layout']}")
    for i in sorted(plan["items"], key=lambda i: (i["first"], i.get("sort") or datetime.time())):
        if i["first"] <= now.date() + datetime.timedelta(days=6):
            print(f"  {i['first']}  {i['kind']:6}  w{i.get('weight', 1)}  {i['who']:4}  {i.get('label', i['title'])}")

def calendar_list():
    """--calendar-list: the calendar names this machine can see, as JSON (for the panel), and
    the people with a contact birthday, each with their recent calls if --birthday-scan has run."""
    cfg = load_config()
    try:
        seen = fcal.overview(cfg, CFG)
        scan = fcal.saved_calls(CFG)
        called = scan.get("people") or {}
        folk = [dict(p, **{k: v for k, v in (called.get(fcal._name_key(p["name"])) or {}).items()
                           if k in ("calls", "last")}) for p in seen["birthdays"]]
        print(json.dumps({"ok": True, "calendars": seen["calendars"], "birthdays": folk,
                          "calls_scanned": scan.get("scanned"), "calls_days": scan.get("days")}))
    except Exception as e:
        print(json.dumps({"ok": False, "calendars": [], "message": str(e)[:300]}))

def birthday_scan():
    """--birthday-scan: run by hand on the Mac. Looks up which of the people with a birthday
    in Contacts have been spoken to on the phone in the past two years, and saves that for
    the panel's birthday list. Changes no setting, and nothing leaves this computer."""
    try:
        folk, scan = fcal.scan_calls(load_config(), CFG)
    except Exception as e:
        print(f"Couldn't look up the calls: {e}")
        return 1
    called = scan["people"]
    print(f"{len(folk)} people have a birthday in Contacts. {len(called)} of them were spoken to "
          f"on the phone in the past {scan['days']} days:")
    for p in folk:
        c = called.get(fcal._name_key(p["name"]))
        if c:
            print(f"  {p['name']}: {c['calls']} call(s), last {c['last']}")
    print("The panel's birthday list now shows these; untick the rest there and save.")

def calendar_preview(args, out):
    """--calendar-preview PATH: draw the calendar for now on the newest clean piece (or a
    plain background) without touching the TV. A second file, PATH with -2, shows the other
    daytime picture. --calendar-config JSON previews settings that aren't saved yet."""
    cfg = dict(load_config(), calendar_enabled=True)
    if getattr(args, "calendar_config", None):
        cfg.update({k: v for k, v in json.loads(args.calendar_config).items() if k.startswith("calendar_")})
    plan = fcal.prepare(cfg, CFG)
    if plan["layout"] == "art":                 # show what the day layout would look like
        plan = fcal.prepare(cfg, CFG, now=datetime.datetime.combine(datetime.date.today(), datetime.time(12)))
    clean = [c for c in _cal_state().get("clean", []) if os.path.exists(c.get("file", ""))][:1]
    if not clean:
        os.makedirs(TMP, exist_ok=True)
        blank = os.path.join(TMP, "calendar_blank.jpg")
        Image.new("RGB", CANVAS, (30, 52, 70)).save(blank, "JPEG", quality=JPEG_Q)
        clean = [{"file": blank, "place": ""}]
    clean = clean * 2
    paths = calendar_render(clean, plan, cfg)
    shutil.copy(paths[0], out)
    root, ext = os.path.splitext(out)
    shutil.copy(paths[1], f"{root}-2{ext or '.jpg'}")
    print(f"Calendar preview written: {out} ({plan['layout']})")

def run(args):
    if getattr(args, "watch", False):                     # watcher mode: wait for the TV, then push
        return _watch_loop(args)
    if getattr(args, "wipe", False):                      # destructive; renders and pushes nothing
        return do_wipe(args)
    if getattr(args, "pair_ip_remote", False):
        return pair_ip_remote(args)
    if getattr(args, "calendar_check", False):
        return calendar_check(args)
    if getattr(args, "calendar_preview", None):
        return calendar_preview(args, args.calendar_preview)
    if getattr(args, "calendar_refresh", False):
        return calendar_refresh(args)
    if getattr(args, "calendar_list", False):
        return calendar_list()
    if getattr(args, "birthday_scan", False):
        return birthday_scan()
    mat_rgb = MAT_COLORS[args.mat]
    if getattr(args, "tone_weights", None) is not None:   # live weights from the panel override config's
        global _TONE_WEIGHTS
        _TONE_WEIGHTS = args.tone_weights

    # Preview: render one image to a file and stop — never touches the TV.
    if args.preview:
        os.makedirs(CFG, exist_ok=True)
        paths = _gather(args, mat_rgb, 1)
        if not paths:
            raise RuntimeError("No image to preview.")
        cfg = load_config()
        if cfg.get("calendar_enabled"):
            plan = calendar_plan(cfg)
            if plan:
                paths = calendar_render([{"file": paths[0], "place": _place(LAST_PIECES[0] if LAST_PIECES else {})}],
                                        plan, cfg)
        import shutil
        shutil.copy(paths[0], args.preview)
        print(f"Preview written: {args.preview}")
        return

    if load_config().get("pinned") and not args.force and not args.files:
        print("Kept — leaving the current art in place.")
        # Nothing was prepped on this path, so LAST_PIECES is empty — carry the recorded piece
        # forward instead, or the panel loses what it knows is on the TV (thumbnail details,
        # Favourite, Drop-voice and Never-show-again all read this).
        keep = {k: v for k, v in read_status().items() if k not in ("ok", "when", "message")}
        write_status(True, "Kept — art left unchanged", keep)
        return
    ip = locate_frame(args)
    if not ip:
        return _maybe_watch(args, f"Frame (MAC {args.mac}) not found on the network.")

    os.makedirs(CFG, exist_ok=True)
    art = open_art(args, ip)

    if not args.no_wake:
        print("Waking the Frame and waiting for the art channel...")
        try:
            ensure_art_ready(art, args.mac if args.wol else None, args.wake_wait, args.retries)
        except RuntimeError as e:
            return _maybe_watch(args, str(e))
        print("Art channel is up.")

    # Never yank the TV away from someone actually watching it: automatic runs
    # (the daily job, watcher retries) defer until it's back in art mode or asleep.
    # --force (the panel's Change-now / back / forward buttons) still goes through.
    if not args.force and tv_in_use(art):
        return _maybe_watch(args, "The TV is being watched right now — leaving it alone.")

    purge_banned(art)                        # before anything else, so a banned piece is gone

    print("Preparing images...")
    paths = _gather(args, mat_rgb, args.fetch)
    if not paths:
        raise RuntimeError("No images to upload.")

    def fresh_art():
        # SamsungTVWS is only imported inside open_art: calling it here raised a NameError
        # that the retry's bare except swallowed, so every retry reused the dead socket.
        return open_art(args, ip)

    # Prep can take a minute (five aerial frame grabs), and the TV drops an art channel left
    # idle that long ("Invalid close opcode 1005", then "socket is already closed" for every
    # upload). Upload over a new connection, not the one opened before the prep.
    try:
        art = fresh_art()
    except Exception as e:
        print(f"  ! couldn't reopen the art channel, using the first one: {str(e)[:100]}", file=sys.stderr)

    cal_lock = _cal_lock(wait=True) if load_config().get("calendar_enabled") else None
    upaths, cal_state = calendar_uploads(paths, LAST_PIECES, load_config(), args.keep)
    print(f"Uploading {len(upaths)} image(s)...")
    ids, sent = [], []
    for n, p in enumerate(upaths):
        data = open(p, "rb").read()
        for attempt in range(1, args.upload_retries + 1):
            try:
                cid = art.upload(data, file_type="JPEG", matte="none")
                ids.append(cid); sent.append(n)
                print(f"  uploaded {os.path.basename(p)} -> {cid}")
                break
            except Exception as e:
                print(f"  ! upload retry {attempt}/{args.upload_retries} for {os.path.basename(p)}: {str(e)[:120]}", file=sys.stderr)
                time.sleep(2)
                try:
                    art = fresh_art()
                except Exception:
                    pass
        time.sleep(0.5)
    if cal_state and len(ids) < len(upaths):
        # A part set (the TV dropped out mid-upload) would leave fewer pieces than the calendar
        # job expects, and the plain-art branch below would switch the TV's own slideshow on.
        # Take back what went up, keep the set already on the TV, and let the next run retry.
        calendar_abandon(art, ids, cal_state, len(upaths))
        cal_lock.close()
        raise RuntimeError(f"Only {len(ids)} of {len(upaths)} pieces went up (the TV stopped answering); "
                           "kept the pieces already on the TV.")
    if not ids:
        raise RuntimeError("All uploads failed (intermittent art-channel errors). Try re-running.")

    json.dump(ids, open(STATE, "w"))
    record_shown([LAST_PIECES[n].get("id") for n in sent if n < len(LAST_PIECES)])

    if ids and not args.no_select:
        if getattr(args, "art_mode", False):
            ensure_art_mode(art)
        show_piece(art, ids[0])
        print(f"Displaying {ids[0]}")

    calendar_commit(cal_state)

    # With the calendar on, every kept piece was redrawn and re-sent, so older uploads carry an
    # out-of-date calendar and always go, --no-replace or not.
    if args.replace or cal_state:
        prune_uploads(art, keep=ids, recent=len(ids) if cal_state else args.keep)
    if cal_state:                         # still under the calendar lock, so a refresh can't
        ensure_slideshow(art, 0)          # rotate in between: the job changes the picture now
        _cal_save(dict(_cal_state(), shown=0))
        _cal_log("art change", f"{len(ids)} pieces uploaded")
    elif args.slideshow is not None:
        ensure_slideshow(art, args.slideshow)
    if cal_lock:
        cal_lock.close()

    with open(HEARTBEAT, "w") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')}  ip={ip}  uploaded={len(ids)}  replace={args.replace}\n")
    import shutil
    if args.no_record:                       # a history-browse display: don't extend history
        print(f"\nDone. {len(ids)} uploaded (browsing).")
        return
    piece = LAST_PIECES[0] if LAST_PIECES else {}
    histfile = ""
    try:
        os.makedirs(HIST_IMG_DIR, exist_ok=True)
        histfile = os.path.join(HIST_IMG_DIR, f"{int(time.time())}.jpg")
        shutil.copy(paths[0], histfile)
    except Exception:
        histfile = ""
    hist = _load_list(HISTORY)
    hist.append({**piece, "content_id": ids[0],
                 "when": datetime.datetime.now().isoformat(timespec="seconds"), "file": histfile})
    hist = hist[-HISTORY_MAX:]
    _save_list(HISTORY, hist)
    keep = {h.get("file") for h in hist}     # drop image files that aged out of history
    try:
        for f in os.listdir(HIST_IMG_DIR):
            if os.path.join(HIST_IMG_DIR, f) not in keep:
                os.remove(os.path.join(HIST_IMG_DIR, f))
    except Exception:
        pass
    nav_set(len(history_navlist()) - 1)      # cursor at the newest
    write_status(True, f"Displayed {piece.get('title','art')}", {"content_id": ids[0], **piece})
    try:
        shutil.copy(upaths[0], CURRENT_IMG)
    except Exception:
        pass
    print(f"\nDone. {len(ids)} uploaded. Heartbeat: {HEARTBEAT}")

def main():
    cfg = load_config()   # config.json supplies defaults; CLI flags override
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default=os.environ.get("FRAME_IP") or cfg["ip"],
                    help="optional IP hint; the TV is found by MAC regardless (DHCP-proof)")
    ap.add_argument("--mac", default=os.environ.get("FRAME_MAC") or cfg["mac"],
                    help="the Frame's wireless MAC (or set FRAME_MAC env / config); the TV is located by this")
    ap.add_argument("--token-file", default=TOKEN)
    ap.add_argument("--fetch", type=int, default=cfg["fetch"])
    ap.add_argument("--query", default=None, help="freeform search term (overrides --theme)")
    ap.add_argument("--theme", default=cfg["content"], choices=list(THEMES) + ["cycle", "museum"],
                    help="named style, 'cycle' to rotate one genre/day, or 'museum' for a random piece from the whole collection")
    ap.add_argument("--placard", action=argparse.BooleanOptionalAction, default=cfg["placard"],
                    help="compose artwork + a gallery-label caption panel (title/artist/details)")
    ap.add_argument("--all-types", action=argparse.BooleanOptionalAction, default=cfg["all_types"],
                    help="allow every object type (sculpture, photos, ceramics...), not just wall art")
    ap.add_argument("--types", default=cfg.get("types") or [],
                    type=lambda s: [x.strip() for x in s.split(",") if x.strip()],
                    help="with --no-all-types, comma-separated families to allow, e.g. 'Paintings,Prints'")
    ap.add_argument("--describe", choices=["off", "real", "made-up"], default=cfg["description"],
                    help="caption: off, the Met's real prose, or an invented tale (needs a key)")
    ap.add_argument("--qr", action=argparse.BooleanOptionalAction, default=cfg["qr"],
                    help="show a QR code linking to the real museum page (when a caption is shown)")
    ap.add_argument("--source", choices=SOURCE_CHOICES, default=cfg.get("source", "modern"),
                    help="where art comes from: a museum (met, cleveland), a modern source (wikimedia, "
                         "nasa, unsplash), a mix picked at random each run (any = both museums, "
                         "modern = the three modern ones, everything = all five), or favourites "
                         "(only your saved favourites, in turn)")
    _excl = cfg.get("exclude_terms")
    ap.add_argument("--exclude", default=_excl if isinstance(_excl, list) else [],
                    type=lambda s: [x.strip() for x in s.split(",") if x.strip()],
                    help="comma-separated words a modern source leaves out, e.g. 'church,protest' "
                         "('' for none)")
    _tone_default = cfg.get("tone") if isinstance(cfg.get("tone"), list) else [cfg.get("tone") or "whimsical"]
    ap.add_argument("--tone", default=_tone_default,
                    type=lambda s: [x.strip() for x in s.split(",") if x.strip() in TONES],
                    help="voice(s) for made-up captions, comma-separated; one is picked at random")
    ap.add_argument("--tone-weights", dest="tone_weights", type=json.loads, default=None,
                    help="JSON map of voice->relative weight, e.g. '{\"pirate\":2.5,\"noir\":0.35}'")
    ap.add_argument("--seasonal", action=argparse.BooleanOptionalAction, default=None,
                    help="always/never bias art to the current season (shortcut for --seasonal-chance 1/0)")
    ap.add_argument("--seasonal-chance", dest="seasonal_chance", type=float,
                    default=cfg.get("seasonal_chance", 1.0 if cfg.get("seasonal") else 0.0),
                    help="probability 0..1 that a run leans seasonal")
    ap.add_argument("--hemisphere", choices=["north", "south"], default=cfg.get("hemisphere", "north"),
                    help="which hemisphere's seasons to use")
    ap.add_argument("--subject", default=cfg.get("subject", ""),
                    help="only show art of this subject, e.g. 'cats' (overrides content/season)")
    ap.add_argument("--holidays", action=argparse.BooleanOptionalAction, default=None,
                    help="always/never theme art around nearby holidays (shortcut for --holidays-chance 1/0)")
    ap.add_argument("--holidays-chance", dest="holidays_chance", type=float,
                    default=cfg.get("holidays_chance", 1.0 if cfg.get("holidays") else 0.0),
                    help="probability 0..1 that a run leans to a nearby holiday (Halloween, Christmas…)")
    ap.add_argument("--weather", action=argparse.BooleanOptionalAction, default=None,
                    help="always/never bias art to the live local weather (shortcut for --weather-chance 1/0)")
    ap.add_argument("--weather-chance", dest="weather_chance", type=float,
                    default=cfg.get("weather_chance", 1.0 if cfg.get("weather") else 0.0),
                    help="probability 0..1 that a run matches the live local weather (open-meteo, keyless)")
    ap.add_argument("--on-this-day", dest="on_this_day", action=argparse.BooleanOptionalAction, default=None,
                    help="always/never bias to a historical event from today's date (shortcut for --on-this-day-chance 1/0)")
    ap.add_argument("--on-this-day-chance", dest="on_this_day_chance", type=float,
                    default=cfg.get("on_this_day_chance", 1.0 if cfg.get("on_this_day") else 0.0),
                    help="probability 0..1 that a run ties art to a historical event today (Wikipedia)")
    ap.add_argument("--latitude", type=float, default=cfg.get("latitude"),
                    help="latitude for --weather (falls back to IP geolocation if unset)")
    ap.add_argument("--longitude", type=float, default=cfg.get("longitude"),
                    help="longitude for --weather (falls back to IP geolocation if unset)")
    ap.add_argument("--googly", action=argparse.BooleanOptionalAction, default=None,
                    help="always/never add googly eyes to faces (shortcut for --googly-chance 1/0; needs opencv)")
    ap.add_argument("--googly-chance", dest="googly_chance", type=float,
                    default=cfg.get("googly_chance", 1.0 if cfg.get("googly") else 0.0),
                    help="probability 0..1 that a piece gets cartoon googly eyes on its faces")
    ap.add_argument("--googly-strictness", dest="googly_strict", type=float,
                    default=cfg.get("googly_strictness", 0.5),
                    help="how fussy face detection is, 0..1 (0 = eyes on anything vaguely "
                         "face-ish, 1 = only clear faces with findable eyes)")
    ap.add_argument("--preview", default=None, metavar="PATH",
                    help="render one image to PATH and exit — does not touch the TV")
    ap.add_argument("--force", action="store_true", help="change the art even if pinned")
    ap.add_argument("--art-mode", action="store_true",
                    help="switch a TV that's on but showing TV or an input to Art Mode before showing "
                         "the new piece (the panel's Change-now uses this; it can't wake a TV that's off)")
    ap.add_argument("--no-record", action="store_true",
                    help="display without adding to history (used when browsing back/forward)")
    ap.add_argument("--mat", choices=MAT_COLORS, default=cfg["mat"])
    ap.add_argument("--fill", action=argparse.BooleanOptionalAction, default=cfg.get("fill", False),
                    help="only pick art that (nearly) fills the screen, and show it edge to edge")
    ap.add_argument("--fill-tolerance", dest="fill_tolerance", type=float, default=cfg.get("fill_tolerance", 0.2),
                    help="max share of a picture that may be cropped away to fill the screen "
                         "(0.1 strict … 0.3 loose, 1.0 = crop anything rather than skip it)")
    ap.add_argument("--fill-mat", dest="fill_mat", action=argparse.BooleanOptionalAction,
                    default=cfg.get("fill_mat", False),
                    help="smart fill: art over the tolerance is shown whole on the mat instead of skipped")
    ap.add_argument("--max-upscale", dest="max_upscale", type=float, default=cfg.get("max_upscale", 1.6),
                    help="skip images that would need enlarging more than this on screen (1.6 = a 2400px-wide scan is the smallest that fills a 4K screen)")
    ap.add_argument("--files", nargs="*")
    ap.add_argument("--no-select", action="store_true")
    ap.add_argument("--slideshow", type=int, default=cfg.get("slideshow"),
                    help="minutes between pieces in the TV's own slideshow over the kept uploads (0 = off)")
    ap.add_argument("--keep", type=int, default=cfg.get("keep", 1),
                    help="how many of the newest uploads stay on the TV after a push (for its slideshow)")
    ap.add_argument("--replace", action=argparse.BooleanOptionalAction, default=cfg["replace"])
    ap.add_argument("--timeout", type=int, default=30, help="socket timeout (s) so it never hangs")
    ap.add_argument("--wake-wait", type=int, default=12, help="seconds to wait after WoL before probing")
    ap.add_argument("--retries", type=int, default=4, help="wake+probe attempts (the watcher is more patient still)")
    ap.add_argument("--no-wake", action="store_true", help="skip the wake/art-channel readiness step")
    ap.add_argument("--wol", action=argparse.BooleanOptionalAction, default=cfg.get("wake_on_lan", False),
                    help="send Wake-on-LAN when the TV doesn't answer (off by default: it powers a "
                         "switched-off Frame up into live TV)")
    ap.add_argument("--upload-retries", type=int, default=3, help="retries per image on transient errors")
    ap.add_argument("--calendar-refresh", dest="calendar_refresh", action="store_true",
                    help="redraw the family calendar on the pieces already on the TV, if it changed")
    ap.add_argument("--calendar-check", dest="calendar_check", action="store_true",
                    help="grant calendar access (run once by hand on the Mac) and list what the wall would show")
    ap.add_argument("--calendar-preview", dest="calendar_preview", default=None, metavar="PATH",
                    help="draw the calendar for now to PATH (and PATH-2) without touching the TV")
    ap.add_argument("--calendar-config", dest="calendar_config", default=None,
                    help="JSON of calendar_* settings to preview without saving them")
    ap.add_argument("--calendar-list", dest="calendar_list", action="store_true",
                    help="print the calendars this machine can see, as JSON")
    ap.add_argument("--birthday-scan", dest="birthday_scan", action="store_true",
                    help="look up which birthday contacts were phoned in the past two years (run by hand "
                         "on the Mac; needs Full Disk Access), for the panel's birthday list")
    ap.add_argument("--pair-ip-remote", dest="pair_ip_remote", action="store_true",
                    help="pair with the TV's IP Remote (turn the setting on first, then press Allow), so a "
                         "TV whose art service has stopped can be restarted (config restart_when_stuck)")
    ap.add_argument("--wipe", action="store_true",
                    help="DELETE every uploaded image from the TV and exit. Irreversible. "
                         "Samsung's own bundled art is left alone")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true",
                    help="with --wipe, only count what would be deleted")
    ap.add_argument("--watch", action="store_true",
                    help="poll until the TV's art channel is up, then push (used by auto-retry)")
    ap.add_argument("--watch-on-fail", dest="watch_on_fail", action=argparse.BooleanOptionalAction,
                    default=cfg.get("watch_on_fail", True),
                    help="if the TV is asleep, keep retrying in the background until it wakes")
    ap.add_argument("--watch-interval", dest="watch_interval", type=int, default=cfg.get("watch_interval", 60),
                    help="seconds between polls while waiting for the TV")
    ap.add_argument("--watch-timeout", dest="watch_timeout", type=int, default=cfg.get("watch_timeout", 180),
                    help="minutes to keep waiting for the TV before giving up")
    args = ap.parse_args()
    args._argv = sys.argv[1:]                          # preserved so a spawned watcher repeats this run
    for name in ("seasonal", "holidays", "weather", "on_this_day", "googly"):
        b = getattr(args, name)                       # the --x / --no-x boolean shortcut, if given
        if b is not None:
            setattr(args, name + "_chance", 1.0 if b else 0.0)
        setattr(args, name + "_chance", min(1.0, max(0.0, getattr(args, name + "_chance") or 0.0)))
    args.googly_strict = min(1.0, max(0.0, args.googly_strict if args.googly_strict is not None else 0.5))
    # 1.0 means "crop whatever it takes": crop_loss is always < 1, so nothing is ever
    # skipped for its shape. Anything lower skips art that would need more trimming.
    args.fill_tolerance = min(1.0, max(0.0, args.fill_tolerance if args.fill_tolerance is not None else 0.2))
    args.keep = max(1, args.keep or 1)
    args.max_upscale = max(1.0, args.max_upscale or 1.6)
    try:
        run(args)
    except Exception as e:
        print(f"FAILED: {e}", file=sys.stderr)
        write_status(False, str(e)[:300])
        notify(str(e)[:200])
        ntfy_alert("Frame art failed", str(e)[:300])
        sys.exit(1)

if __name__ == "__main__":
    main()
