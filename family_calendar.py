#!/usr/bin/env python3
"""The family calendar on the Frame: read the calendars, decide what belongs on the wall,
and draw it over the art.

Three steps, kept apart on purpose:

1. Read. On macOS the events come straight from the Calendar app's store (EventKit), so
   no password or account is involved. Anywhere else (and in the tests) they come from a
   JSON file in the same shape.
2. Decide. Plain rules choose what appears: calendars switched off, calendars shrunk to one
   line a day ("Alex at work 08:00 to 14:30"), words that keep an event off the wall,
   duplicates across calendars, and stretches of days that become bars. Rules, not a model,
   so nothing private turns up because a model made a judgement call.
3. Word. Claude only rewrites the surviving titles into short labels and says how much
   each one matters to a family glancing at the wall. Labels are cached by title, so a
   recurring event costs one call ever, and the raw title is used if the API is down.

Then the pictures: a morning layout (today in detail), and two daytime layouts that
alternate across the pieces the TV's slideshow rotates (the week at a glance, and the next
next two weeks as a grid, every event in its day). Everything is drawn at the Frame's 3840x2160.
"""

import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")
W, H = 3840, 2160
S = 3                                     # the designs were drawn at 1280x720; 4K is 3x

LABEL_MODEL = "claude-opus-5-5"
LABEL_CACHE_NAME = "calendar_labels.json"

# The colours a person gets, in order, when the config doesn't name one. Light enough to
# read dark text on, and different in lightness as well as hue.
PALETTE = ["#6FA8E8", "#F0A04B", "#5CC08A", "#B994E3", "#E57F86", "#7FD1C7"]
HOME_COLOUR = "#D9CFC0"                   # shared, unassigned events
HOME_KEY = "home"

CAL_DEFAULTS = {
    "calendar_enabled": False,
    "calendar_source": "eventkit",        # or a path to a JSON file of events
    "calendar_people": [],                # [{"key","name","aliases":[],"colour"}]
    "calendar_settings": {},              # calendar title -> {"show": all|line|off, "person", "line_label"}
    "calendar_keep_off": ["surprise", "secret"],
    "calendar_birthday_hide": [],         # people whose contact birthdays stay off the wall
    "calendar_line_exceptions": ["day off", "leave"],
    "calendar_line_until": "17:00",       # a shrunk calendar's events from this time on show as themselves
    "calendar_schedule": [{"at": "06:30", "layout": "morning"},
                          {"at": "08:30", "layout": "day"},
                          {"at": "21:00", "layout": "art"}],
    "calendar_weekend_morning": False,    # weekends skip straight to the day layout
    "calendar_labels": "claude",          # or "off": tidy the raw titles instead
    "calendar_model": LABEL_MODEL,
    "calendar_weather": True,
}

LAYOUTS = ("morning", "day", "art")


# ----------------------------------------------------------------------------- reading

def _parse_when(s):
    """'2026-12-08' -> date; '2026-12-08T13:00[:00][+10:30]' -> naive local datetime."""
    s = str(s)
    if len(s) == 10:
        return dt.date.fromisoformat(s)
    d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def normalise(raw):
    """One event in the shape everything else uses. All-day ranges are inclusive of
    their last day (the Calendar app's own convention); timed events keep their clock
    times. Returns None for an event that can't be read."""
    try:
        title = " ".join(str(raw.get("title") or "").split())
        if not title:
            return None
        start, end = _parse_when(raw["start"]), _parse_when(raw.get("end") or raw["start"])
        all_day = bool(raw.get("all_day"))
        if all_day:
            first = start if isinstance(start, dt.date) and not isinstance(start, dt.datetime) else start.date()
            last = end if isinstance(end, dt.date) and not isinstance(end, dt.datetime) else end.date()
            last = max(first, last)
            out = {"title": title, "cal": str(raw.get("calendar") or ""), "all_day": True,
                   "first": first, "last": last, "start": None, "end": None}
            if raw.get("birthday"):           # a contact's birthday, from the Birthdays calendar
                out["bday"] = True
            return out
        if not isinstance(start, dt.datetime):
            start = dt.datetime.combine(start, dt.time())
        if not isinstance(end, dt.datetime):
            end = dt.datetime.combine(end, dt.time())
        end = max(start, end)
        last = (end - dt.timedelta(seconds=1)).date() if end > start else start.date()
        return {"title": title, "cal": str(raw.get("calendar") or ""), "all_day": False,
                "first": start.date(), "last": max(start.date(), last), "start": start, "end": end}
    except Exception:
        return None


def read_file(path, first, last):
    """Events from a JSON list (tests, Linux, Docker)."""
    with open(path) as f:
        data = json.load(f)
    out = [e for e in (normalise(r) for r in data) if e]
    return [e for e in out if e["last"] >= first and e["first"] <= last]


def read_eventkit(first, last, timeout=20, calendars=None, birthdays=None):
    """Events from the Calendar app's store on this Mac. Needs pyobjc's EventKit and, once,
    the macOS calendar permission: run `python3 frame_push.py --calendar-check` by hand in
    Terminal and allow it, because a background job can't answer the prompt. A `birthdays`
    list is filled with the coming year of contact birthdays: [{"title", "date"}]."""
    import EventKit                       # pyobjc-framework-EventKit, macOS only
    from Foundation import NSDate, NSRunLoop

    store = EventKit.EKEventStore.alloc().init()
    status = EventKit.EKEventStore.authorizationStatusForEntityType_(EventKit.EKEntityTypeEvent)
    # 3 = full access (called "authorized" before macOS 14). 4 is write-only, which can't read.
    granted = {"done": False, "ok": status == 3}
    if not granted["ok"]:
        def done(ok, err):
            granted["ok"], granted["done"] = bool(ok), True
        if hasattr(store, "requestFullAccessToEventsWithCompletion_"):       # macOS 14+
            store.requestFullAccessToEventsWithCompletion_(done)
        else:
            store.requestAccessToEntityType_completion_(EventKit.EKEntityTypeEvent, done)
        waited = 0.0
        while not granted["done"] and waited < timeout:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.2))
            waited += 0.2
    if not granted["ok"]:
        now = EventKit.EKEventStore.authorizationStatusForEntityType_(EventKit.EKEntityTypeEvent)
        why = {1: "restricted on this Mac", 2: "turned off for Frame Calendar",
               4: "add-only, which can't read"}.get(now, "not answered")
        raise PermissionError(f"No calendar access ({why}). Run `python3 frame_push.py --calendar-check` "
                              "on this Mac and click Allow, or turn on Frame Calendar in System "
                              "Settings > Privacy & Security > Calendars (Full Access).")
    if status != 3:                       # a store made before access was given sees only part
        store = EventKit.EKEventStore.alloc().init()        # of the accounts: start a fresh one
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(3))
    store.refreshSourcesIfNecessary()
    if calendars is not None:                 # the caller wants every calendar's name as well
        calendars.extend(sorted({c.title() for c in store.calendarsForEntityType_(EventKit.EKEntityTypeEvent) or []}))
    s = dt.datetime.combine(first, dt.time())
    e = dt.datetime.combine(last + dt.timedelta(days=1), dt.time())
    ns = lambda d: NSDate.dateWithTimeIntervalSince1970_(d.timestamp())
    # The Birthdays calendar macOS makes from Contacts has a type of its own (4).
    bday_type = getattr(EventKit, "EKCalendarTypeBirthday", 4)
    is_bday = lambda cal: bool(cal) and cal.type() == bday_type
    if birthdays is not None:
        cals = [c for c in store.calendarsForEntityType_(EventKit.EKEntityTypeEvent) or [] if is_bday(c)]
        if cals:
            today = dt.datetime.combine(dt.date.today(), dt.time())
            year = store.predicateForEventsWithStartDate_endDate_calendars_(
                ns(today), ns(today + dt.timedelta(days=366)), cals)
            for ev in store.eventsMatchingPredicate_(year) or []:
                day = dt.datetime.fromtimestamp(ev.startDate().timeIntervalSince1970()).date()
                birthdays.append({"title": ev.title() or "", "date": day.isoformat()})
    pred = store.predicateForEventsWithStartDate_endDate_calendars_(ns(s), ns(e), None)
    out = []
    for ev in store.eventsMatchingPredicate_(pred) or []:
        all_day = bool(ev.isAllDay())
        sd = dt.datetime.fromtimestamp(ev.startDate().timeIntervalSince1970())
        ed = dt.datetime.fromtimestamp(ev.endDate().timeIntervalSince1970())
        if all_day:                       # EventKit ends an all-day event at the next midnight
            raw = {"start": sd.date().isoformat(),
                   "end": (ed - dt.timedelta(seconds=1)).date().isoformat()}
        else:
            raw = {"start": sd.isoformat(), "end": ed.isoformat()}
        raw.update(title=ev.title() or "", calendar=ev.calendar().title() if ev.calendar() else "",
                   all_day=all_day, birthday=is_bday(ev.calendar()))
        n = normalise(raw)
        if n:
            out.append(n)
    return out


# The calendar reader app. macOS only asks for calendar access on behalf of an app that says
# why it wants it (NSCalendarsFullAccessUsageDescription); Terminal and python.org's Python say
# nothing, so their request is silently never answered. This tiny AppleScript applet says why,
# runs this file with --export as its child (so macOS asks about the applet, once), and the same
# grant then serves the panel and the 15-minute background job, which go through it too.
HELPER_NAME = "FrameCalendar.app"
HELPER_ID = "com.frameart.calendar-reader"
HELPER_WHY = "The Frame Machine reads your calendars to draw the family calendar on your TV."
EXPORT_NAME = "calendar_events.json"
EXPORT_BACK, EXPORT_AHEAD = 7, 40          # days either side of today the reader exports (back to
                                           # this Monday, for the crossed-off days in the month)


def helper_path(cfg_dir):
    return os.path.join(cfg_dir, HELPER_NAME)


def _as_str(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def install_helper(cfg_dir, python=None, script=None):
    """Build (or rebuild) the reader applet in cfg_dir. macOS only. Returns its path."""
    import shlex
    import shutil
    python = python or sys.executable
    script = script or os.path.abspath(__file__)
    app = helper_path(cfg_dir)
    cmd = " ".join(shlex.quote(x) for x in (python, script, "--export", cfg_dir))
    stamp = os.path.join(app, "Contents", "Resources", "frame-command.txt")
    try:            # Rebuilding changes the app's signature, which makes macOS forget the access
        with open(stamp) as f:    # it was given, so keep it unless the code moved or its Python is gone.
            lines = f.read().splitlines()
        if len(lines) == 1:                   # the first builds stored the whole command line
            lines = shlex.split(lines[0])
        old_py, old_script = (lines + ["", ""])[:2]
        if old_script == script and os.path.exists(old_py):
            return app
    except OSError:
        pass
    source = f"try\n  do shell script {_as_str(cmd)}\nend try\n"
    shutil.rmtree(app, ignore_errors=True)
    subprocess.run(["osacompile", "-o", app, "-e", source], check=True, capture_output=True, timeout=60)
    plist = os.path.join(app, "Contents", "Info.plist")
    with open(plist, "rb") as f:
        info = plistlib.load(f)
    info.update({"CFBundleIdentifier": HELPER_ID, "CFBundleName": "Frame Calendar",
                 "CFBundleDisplayName": "Frame Calendar", "LSUIElement": True,
                 "NSCalendarsFullAccessUsageDescription": HELPER_WHY,
                 "NSCalendarsUsageDescription": HELPER_WHY})
    with open(plist, "wb") as f:
        plistlib.dump(info, f)
    with open(stamp, "w") as f:
        f.write(f"{python}\n{script}\n")
    # Editing Info.plist breaks osacompile's signature; an ad-hoc one gives macOS a stable identity.
    signed = subprocess.run(["codesign", "--force", "--deep", "-s", "-", app], capture_output=True, timeout=60)
    if signed.returncode:
        os.remove(stamp)                      # so the next check builds it again
        raise RuntimeError("Couldn't sign the calendar reader: " + signed.stderr.decode(errors="replace")[:200])
    return app


def run_helper(cfg_dir, timeout=180):
    """Run the reader applet and return its export: {"events": [...], "calendars": [...]}.
    One reader at a time (the panel and the background job can ask together)."""
    import fcntl
    out = os.path.join(cfg_dir, EXPORT_NAME)
    with open(os.path.join(cfg_dir, "calendar_reader.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            os.remove(out)
        except FileNotFoundError:
            pass
        try:
            subprocess.run(["open", "-W", "-g", "-n", "-a", helper_path(cfg_dir)],
                           capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:     # stop the applet's reader so it can't write late
            subprocess.run(["pkill", "-f", f"family_calendar.py --export {cfg_dir}"], capture_output=True)
        try:
            with open(out) as f:
                data = json.load(f)
        except Exception:
            data = None
    if data is None:
        raise PermissionError("The calendar reader didn't answer. Run `python3 frame_push.py "
                              "--calendar-check` on this Mac and click Allow when macOS asks.")
    if data.get("error"):
        raise PermissionError(data["error"])
    return data


def export(cfg_dir):
    """--export (run by the reader applet): write the events around today and the calendar
    names as JSON. The first run waits up to two minutes for someone to answer macOS."""
    today = dt.date.today()
    try:
        names, birthdays = [], []
        events = read_eventkit(today - dt.timedelta(days=EXPORT_BACK),
                               today + dt.timedelta(days=EXPORT_AHEAD), timeout=120, calendars=names,
                               birthdays=birthdays)
        raw = []
        for e in events:
            if e["all_day"]:
                raw.append({"title": e["title"], "calendar": e["cal"], "all_day": True,
                            "start": e["first"].isoformat(), "end": e["last"].isoformat()})
                if e.get("bday"):
                    raw[-1]["birthday"] = True
            else:
                raw.append({"title": e["title"], "calendar": e["cal"], "all_day": False,
                            "start": e["start"].isoformat(), "end": e["end"].isoformat()})
        data = {"events": raw, "calendars": names, "birthdays": birthdays}
    except Exception as e:
        data = {"error": f"{type(e).__name__}: {e}"[:300]}
    tmp = os.path.join(cfg_dir, EXPORT_NAME + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(cfg_dir, EXPORT_NAME))


def _use_helper(cfg_dir):
    return sys.platform == "darwin" and cfg_dir and os.path.isdir(helper_path(cfg_dir))


def calendar_names_eventkit():
    """Every calendar this Mac can see, for the panel's list."""
    import EventKit
    if EventKit.EKEventStore.authorizationStatusForEntityType_(EventKit.EKEntityTypeEvent) != 3:
        raise PermissionError("No calendar access yet. Run `python3 frame_push.py --calendar-check` "
                              "in Terminal on this Mac and allow it.")
    store = EventKit.EKEventStore.alloc().init()
    return sorted({c.title() for c in store.calendarsForEntityType_(EventKit.EKEntityTypeEvent) or []})


def read_events(cfg, first, last, cfg_dir=None):
    src = cfg.get("calendar_source") or "eventkit"
    if src == "eventkit":
        if _use_helper(cfg_dir):
            data = run_helper(cfg_dir)
            out = [e for e in (normalise(r) for r in data.get("events", [])) if e]
            return [e for e in out if e["last"] >= first and e["first"] <= last]
        return read_eventkit(first, last)
    return read_file(os.path.expanduser(src), first, last)


def calendar_names(cfg, cfg_dir=None):
    """Every calendar the events come from, for the panel's list."""
    return overview(cfg, cfg_dir)["calendars"]


def overview(cfg, cfg_dir=None):
    """What the panel lists: {"calendars": every calendar's name, "birthdays": the people
    with a contact birthday in the coming year, [{"name", "date"}] by name}."""
    src = cfg.get("calendar_source") or "eventkit"
    today = dt.date.today()
    if src == "eventkit":
        if _use_helper(cfg_dir):
            data = run_helper(cfg_dir)
            return {"calendars": sorted(data.get("calendars", [])),
                    "birthdays": birthday_people(data.get("birthdays", []))}
        return {"calendars": calendar_names_eventkit(), "birthdays": []}   # no reader app: names only
    year = read_file(os.path.expanduser(src), today, today + dt.timedelta(days=366))
    return {"calendars": sorted({e["cal"] for e in year if e["first"] <= today + dt.timedelta(days=60)}),
            "birthdays": birthday_people({"title": e["title"], "date": e["first"].isoformat()}
                                         for e in year if is_birthday(e))}


# ----------------------------------------------------------------------------- birthdays

# Contacts gives every card with a birth date an event on the Birthdays calendar, so a long
# address book puts strangers' birthdays on the wall. The panel lists those people with a
# tick each; the unticked ones are named in calendar_birthday_hide.
BIRTHDAY_CALENDAR = "birthdays"           # a calendar called this counts when nothing flags the event
_BDAY_TITLE = re.compile(r"^(?P<name>.+?)(?:['’]s|['’])?\s+(?:\d+\w*\s+)?birthday$", re.I)


def is_birthday(e):
    """A contact's birthday (not a party someone typed into the family calendar)."""
    return bool(e.get("bday")) or (e["all_day"] and e["cal"].strip().lower() == BIRTHDAY_CALENDAR)


def birthday_name(title):
    """Whose birthday: 'Alex Example’s 41st Birthday' -> 'Alex Example'. A title in another
    shape (another language) is kept, less the age, so it is still the same every year."""
    t = " ".join(str(title).split())
    m = _BDAY_TITLE.match(t)
    return m.group("name").strip() if m else re.sub(r"\s*\b\d+\w*\b", "", t).strip()


def _name_key(name):
    return " ".join(str(name).replace("’", "'").lower().split())


def birthday_people(birthdays):
    """[{"title", "date"}] -> one entry a person, by name: [{"name", "date"}] with the
    soonest date (two contact cards for one person are one line)."""
    seen = {}
    for b in birthdays:
        name = birthday_name(b.get("title") or "")
        k = _name_key(name)
        if k and (k not in seen or str(b.get("date") or "") < seen[k]["date"]):
            seen[k] = {"name": name, "date": str(b.get("date") or "")}
    return sorted(seen.values(), key=lambda p: _name_key(p["name"]))


CALLS_NAME = "birthday_calls.json"
APPLE_EPOCH = 978307200                   # Apple's databases count seconds from 2001-01-01


def _phone_key(address):
    """A number as its last nine digits (so +61 4xx and 04xx agree); anything else, such as
    a FaceTime email address, in lower case."""
    if isinstance(address, bytes):
        address = address.decode("utf-8", "ignore")
    address = str(address or "").strip()
    digits = re.sub(r"\D", "", address)
    return digits[-9:] if len(digits) >= 8 and "@" not in address else address.lower()


def recent_calls(days=730, now=None, call_db=None, contact_dbs=None):
    """Who has been spoken to on the phone lately, from this Mac's own copies of the call
    history and Contacts: {name key: {"name", "calls", "last"}} for every contact with a call
    that connected in the past `days`. Nothing leaves the computer. macOS only, and only for
    a program allowed to read those files (Full Disk Access): a background job usually isn't,
    so this runs by hand (`python3 frame_push.py --birthday-scan`)."""
    import glob
    import sqlite3
    home = os.path.expanduser("~")
    call_db = call_db or os.path.join(home, "Library/Application Support/CallHistoryDB/CallHistory.storedata")
    if contact_dbs is None:
        contact_dbs = glob.glob(os.path.join(
            home, "Library/Application Support/AddressBook/Sources/*/AddressBook-v22.abcddb"))
    now = now or dt.datetime.now()
    since = (now - dt.timedelta(days=days)).timestamp() - APPLE_EPOCH
    ro = lambda path: sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        con = ro(call_db)
        rows = con.execute("select ZADDRESS, ZDATE from ZCALLRECORD where ZDURATION > 0 and ZDATE >= ?",
                           (since,)).fetchall()
        con.close()
        calls = {}
        for address, when in rows:
            calls.setdefault(_phone_key(address), []).append(when)
        out = {}
        for path in contact_dbs:
            con = ro(path)
            # The Birthdays calendar writes a name the way Contacts shows it ("Dr Dana May
            # Quill"), so each card answers to every way of putting its name together.
            have = {r[1] for r in con.execute("pragma table_info(ZABCDRECORD)")}
            parts = [c for c in ("ZTITLE", "ZFIRSTNAME", "ZMIDDLENAME", "ZLASTNAME", "ZSUFFIX") if c in have]
            names = {}
            for row in con.execute(f"select Z_PK, {', '.join(parts)} from ZABCDRECORD"):
                n = dict(zip(parts, row[1:]))
                ways = [[n.get(c) for c in pick] for pick in (
                    ("ZTITLE", "ZFIRSTNAME", "ZMIDDLENAME", "ZLASTNAME", "ZSUFFIX"),
                    ("ZFIRSTNAME", "ZMIDDLENAME", "ZLASTNAME"), ("ZTITLE", "ZFIRSTNAME", "ZLASTNAME"),
                    ("ZFIRSTNAME", "ZLASTNAME"))]
                names[row[0]] = list(dict.fromkeys(w for w in (" ".join(x for x in way if x).strip()
                                                               for way in ways) if w))
            reach = [(o, a) for o, a in con.execute("select ZOWNER, ZFULLNUMBER from ZABCDPHONENUMBER")]
            reach += [(o, a) for o, a in con.execute("select ZOWNER, ZADDRESS from ZABCDEMAILADDRESS")]
            con.close()
            for owner, address in reach:
                ways, times = names.get(owner), calls.get(_phone_key(address))
                if not ways or not times or not _phone_key(address):
                    continue
                keys = [_name_key(w) for w in ways]
                p = next((out[k] for k in keys if k in out), None) or {"name": ways[-1], "times": set()}
                p["times"].update(times)              # a second card for the same person adds to the first
                for k in keys:
                    out.setdefault(k, p)
    except sqlite3.Error as e:
        raise PermissionError("Couldn't read this Mac's call history or Contacts "
                              f"({e}). The program running this needs Full Disk Access "
                              "(System Settings > Privacy & Security).")
    for p in {id(p): p for p in out.values()}.values():
        times = p.pop("times")
        p["calls"] = len(times)
        p["last"] = dt.datetime.fromtimestamp(max(times) + APPLE_EPOCH).date().isoformat()
    return out


def scan_calls(cfg, cfg_dir, days=730):
    """Match the birthday people against recent calls and save it for the panel:
    {"scanned", "days", "people": {name key: {"name", "calls", "last"}}} with only the
    birthday people who were called. Returns (birthday people, that dict)."""
    folk = overview(cfg, cfg_dir)["birthdays"]
    calls = recent_calls(days)
    found = {_name_key(p["name"]): calls[_name_key(p["name"])] for p in folk if _name_key(p["name"]) in calls}
    data = {"scanned": dt.datetime.now().isoformat(timespec="minutes"), "days": days, "people": found}
    path = os.path.join(cfg_dir, CALLS_NAME)
    with open(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".tmp", path)
    return folk, data


def saved_calls(cfg_dir):
    """The last scan_calls result, or {} when there has been none."""
    try:
        with open(os.path.join(cfg_dir, CALLS_NAME)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------- deciding

def people(cfg):
    """The configured people, each with a key, name, aliases and colour."""
    out = []
    for i, p in enumerate(cfg.get("calendar_people") or []):
        if not isinstance(p, dict) or not p.get("name"):
            continue
        out.append({"key": str(p.get("key") or p["name"]), "name": p["name"],
                    "aliases": [a for a in (p.get("aliases") or []) if a],
                    "colour": p.get("colour") or PALETTE[i % len(PALETTE)]})
    return out


def colour_for(who, folks):
    for p in folks:
        if p["key"] == who:
            return p["colour"]
    return HOME_COLOUR


def person_in(title, folks):
    """The first configured person named anywhere in a title, as a whole word."""
    for p in folks:
        for n in [p["name"]] + p["aliases"]:
            if re.search(rf"(?<![\w']){re.escape(n)}(?:'s|’s)?(?![\w])", title, re.I):
                return p["key"]
    return None


def _norm_title(t):
    """Titles compared across calendars: case, curly quotes, punctuation and bracketed region
    notes ("New Year's Eve (NT, SA)") ignored. Letters in any script are kept."""
    t = re.sub(r"\([^)]*\)", "", t.lower()).replace("’", "'")
    t = re.sub(r"[^\w']+", " ", t).strip()
    return t


def _setting(cfg, cal):
    s = (cfg.get("calendar_settings") or {}).get(cal) or {}
    return s if isinstance(s, dict) else {}


def _hm(d):
    return d.strftime("%H:%M")


def build_items(events, cfg):
    """Apply the rules. Returns wall items: dicts with first, last, title, who, cal, kind
    ('span' across days, 'allday' on one day, 'timed', or 'line' for a shrunk calendar)
    and, for timed and line items, a `time` string and `sort` key."""
    folks = people(cfg)
    keep_off = [w.lower() for w in (cfg.get("calendar_keep_off") or []) if str(w).strip()]
    exceptions = [w.lower() for w in (cfg.get("calendar_line_exceptions") or []) if str(w).strip()]
    no_bday = {_name_key(n) for n in (cfg.get("calendar_birthday_hide") or []) if str(n).strip()}
    try:
        hh, mm = (int(x) for x in str(cfg.get("calendar_line_until") or "17:00").split(":"))
        until = dt.time(hh, mm)
    except Exception:
        until = dt.time(17, 0)
    items, lines = [], {}
    for e in events:
        st = _setting(cfg, e["cal"])
        show = st.get("show", "all")
        if show == "off":
            continue
        low = e["title"].lower()
        if any(w in low for w in keep_off):
            continue
        if no_bday and is_birthday(e) and _name_key(birthday_name(e["title"])) in no_bday:
            continue
        who = st.get("person") or person_in(e["title"], folks) or HOME_KEY
        long_timed = (not e["all_day"]) and (e["end"] - e["start"]) >= dt.timedelta(hours=20)
        span = (e["last"] > e["first"]) and (e["all_day"] or long_timed)
        base = {"title": e["title"], "cal": e["cal"], "who": who, "first": e["first"], "last": e["last"]}
        if span:
            items.append({**base, "kind": "span"})
        elif e["all_day"]:
            items.append({**base, "kind": "allday"})
        elif show == "line" and not any(w in low for w in exceptions) and e["start"].time() < until:
            k = (e["cal"], e["first"])
            cur = lines.get(k)
            lines[k] = {"who": who, "cal": e["cal"], "first": e["first"],
                        "start": min(cur["start"], e["start"]) if cur else e["start"],
                        "end": max(cur["end"], e["end"]) if cur else e["end"],
                        "label": st.get("line_label")}
        else:
            items.append({**base, "kind": "timed", "time": _hm(e["start"]),
                          "end_time": _hm(e["end"]), "sort": e["start"].time()})
    # A day marked off or on leave replaces that calendar's work line for the day.
    off_days = {(i["cal"], d) for i in items for d in _days(i["first"], i["last"])
                if any(w in i["title"].lower() for w in exceptions)}
    for (cal, day), ln in sorted(lines.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if (cal, day) in off_days:
            continue
        name = next((p["name"] for p in folks if p["key"] == ln["who"]), "")
        label = ln["label"] or (f"{name} at work" if name else "At work")
        items.append({"title": label, "label": label, "cal": cal, "who": ln["who"], "first": day,
                      "last": day, "kind": "line", "time": f"{_hm(ln['start'])} to {_hm(ln['end'])}",
                      "sort": ln["start"].time(), "weight": 1})
    # The same event on several calendars (three holiday calendars, two birthday ones).
    # Only across calendars: two events on one calendar are two events, whatever their titles.
    # A copy on two people's calendars ("School holidays" on Alex's and on the school's) is
    # the household's, not either person's.
    seen, out = {}, []
    for i in items:
        k = (_norm_title(i["title"]) or i["title"], i["first"], i["last"], i.get("time"))
        if k in seen and seen[k]["cal"] != i["cal"]:
            if seen[k]["who"] != i["who"]:
                seen[k]["who"] = HOME_KEY
            continue
        if k in seen and seen[k]["title"] == i["title"]:     # the very same event twice on one
            continue                                         # calendar (two "Birthdays" calendars)
        seen.setdefault(k, i)
        out.append(i)
    return out


def _days(first, last):
    d = first
    while d <= last:
        yield d
        d += dt.timedelta(days=1)


# ----------------------------------------------------------------------------- wording

def tidy(title):
    """The no-model label: a shortened, capitalised title."""
    full = " ".join(title.split())
    head = re.split(r"\s+[-–—]\s+|\s*/{3,}\s*", full)[0].strip()
    t = head if len(head) >= 12 else full        # "Mia - swimming lesson" keeps its tail
    t = t[:1].upper() + t[1:]
    return t if len(t) <= 28 else t[:27].rstrip() + "…"


BIG_DAY = re.compile(r"birthday|bday|\b\d{2}(st|nd|rd|th)\b|christmas|new year|easter|holiday", re.I)


def fallback_weight(item):
    """Weights without the model: holidays and birthdays are big days, other all-day
    events and stretches are notable, everything else is routine."""
    if item["kind"] == "allday" and (BIG_DAY.search(item["title"]) or BIG_DAY.search(item["cal"])):
        return 3
    return 2 if item["kind"] in ("span", "allday") else 1


LABEL_VERSION = 3            # bump when LABEL_PROMPT changes, so titles are labelled afresh


def _cache_key(item, household=""):
    """Labels depend on the prompt, the household's names and the title."""
    return hashlib.sha1(f"{LABEL_VERSION}\n{household}\n{item['cal']}\n{item['title']}".encode()).hexdigest()[:16]


def _household(cfg):
    return ", ".join(p["name"] + "".join(f"/{a}" for a in p["aliases"]) for p in people(cfg))


def _api_key(cfg_dir):
    key = os.environ.get("ANTHROPIC_API_KEY")
    kf = os.path.join(cfg_dir, "anthropic_key.txt")
    if not key and os.path.exists(kf):
        with open(kf) as f:
            key = f.read().strip()
    return key


LABEL_PROMPT = """You label events for a family calendar shown on a picture-frame TV in the \
living room. People glance at it from the couch for a broad sense of the week, not detail.

The household: {people}.

For each event below, reply with a short label and a weight.
- label: at most 24 characters, plain and warm, sentence case. Keep whose it is when the \
title says ("Alex's club show"). Keep names of guests and places when they are the point \
("Aunt Jo here", "Piano at the hall"). Drop admin words, room names, "TBC", \
times and dates. Never change what a title means: "Mia with Grandma" says whom Mia is \
with, so keep both names and don't call it "away" unless the title does. Call each person \
by the first name given in the household list.
- short: the same at most 12 characters, for narrow spaces ("Alex away", "Sam's 40th").
- weight: 3 = a big day the whole family plans around (a family birthday, a public holiday, \
guests staying, a trip or a parent away); 2 = a notable family event (a party, a visit, \
an outing); 1 = routine (bins, a regular lesson, a weekly visit); 0 = least important \
(work admin, reminders to self). Every event is shown; the weight only orders them.

Reply with only a JSON array, one object per event, in this form:
[{{"id": "...", "label": "...", "short": "...", "weight": 2}}]

Events:
{events}"""


def label_items(items, cfg, cfg_dir, post=None):
    """Give every item a `label` and a `weight`. Cached labels are reused; new titles go to
    Claude in one call; anything the call doesn't cover falls back to tidy(). `post` is the
    HTTP function (requests.post), injectable for tests."""
    path = os.path.join(cfg_dir, LABEL_CACHE_NAME)
    use_claude = cfg.get("calendar_labels", "claude") == "claude"
    cache = {}
    if use_claude:                               # labels off means Claude's labels too
        try:
            with open(path) as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    todo = {}
    household = _household(cfg)
    for it in items:
        if it["kind"] == "line":
            continue
        k = _cache_key(it, household)
        if k not in cache:
            todo[k] = it
    if todo and use_claude:
        got = _ask_claude(list(todo.items()), cfg, cfg_dir, post)
        for k, v in got.items():
            cache[k] = v
        if got:
            try:
                os.makedirs(cfg_dir, exist_ok=True)
                with open(path, "w") as f:
                    json.dump(cache, f, indent=1)
            except Exception as e:
                print(f"  ! calendar labels not saved: {str(e)[:80]}", file=sys.stderr)
    for it in items:
        if it["kind"] == "line":
            continue
        c = cache.get(_cache_key(it, household)) or {}
        it["label"] = c.get("label") or tidy(it["title"])
        it["short"] = c.get("short") or it["label"]
        it["weight"] = c.get("weight", fallback_weight(it))
    return items


# The model may think before it answers, and thinking counts against max_tokens: 60 events and
# 4000 tokens ran out mid-list (2026-12-08). 25 events need about 1000 tokens of answer.
LABEL_BATCH = 25
LABEL_MAX_TOKENS = 16000


def _reply_objects(text):
    """The labelled events in a reply. Usually one JSON list; now and then the model sends
    two lists, or one object a line, so anything but a clean list is read object by object."""
    try:
        arr = json.loads(text[text.index("["): text.rindex("]") + 1])
        if isinstance(arr, list):
            return [o for o in arr if isinstance(o, dict)]
    except ValueError:
        pass
    out, at, read = [], 0, json.JSONDecoder()
    while True:
        at = text.find("{", at)
        if at < 0:
            break
        try:
            o, at = read.raw_decode(text, at)
        except ValueError:
            at += 1
            continue
        if isinstance(o, dict):
            out.append(o)
    if not out:
        raise ValueError(f"couldn't read the reply ({len(text)} characters of text)")
    return out


def _ask_claude(pairs, cfg, cfg_dir, post=None):
    key = _api_key(cfg_dir)
    if not key:
        return {}
    if post is None:
        import requests
        post = requests.post
    folks = people(cfg)
    who = ", ".join(p["name"] + (f" (also {', '.join(p['aliases'])})" if p["aliases"] else "")
                    for p in folks) or "not given"
    lines = []
    for k, it in pairs:                     # titles and calendar names only: nothing else leaves
        span = "" if it["first"] == it["last"] else f", {(it['last'] - it['first']).days + 1} days"
        lines.append(json.dumps({"id": k, "title": it["title"], "calendar": it["cal"],
                                 "kind": it["kind"] + span}, ensure_ascii=False))
    out = {}
    for n in range(0, len(lines), LABEL_BATCH):     # keep each reply comfortably short
        prompt = LABEL_PROMPT.format(people=who, events="\n".join(lines[n:n + LABEL_BATCH]))
        try:
            r = post("https://api.anthropic.com/v1/messages",
                     headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                              "content-type": "application/json"},
                     json={"model": cfg.get("calendar_model") or LABEL_MODEL, "max_tokens": LABEL_MAX_TOKENS,
                           "messages": [{"role": "user", "content": prompt}]},
                     timeout=240)
            body = r.json()
            if "content" not in body:
                raise ValueError((body.get("error") or {}).get("message") or f"HTTP {r.status_code}")
            # Take the text blocks only: a reply can also hold other kinds, such as thinking.
            text = "".join(b.get("text", "") for b in body["content"] if b.get("type") == "text")
            if "[" not in text or "]" not in text:
                kinds = ",".join(str(b.get("type")) for b in body["content"])
                raise ValueError(f"no list in the reply (stop: {body.get('stop_reason')}, "
                                 f"blocks: {kinds or 'none'}, {len(text)} characters of text)")
            for o in _reply_objects(text):
                k, label = str(o.get("id", "")), " ".join(str(o.get("label") or "").split())
                if not k or not label:
                    continue
                try:
                    weight = max(0, min(3, int(o.get("weight", 1))))
                except (TypeError, ValueError):
                    weight = 1
                short = " ".join(str(o.get("short") or "").split())[:20]
                out[k] = {"label": label[:40], "short": short or label[:20], "weight": weight}
        except Exception as e:
            print(f"  ! calendar labels: {str(e)[:100]}", file=sys.stderr)
    return out


# ----------------------------------------------------------------------------- choosing views

def layout_at(cfg, now):
    """Which layout the schedule gives for this moment."""
    sched = []
    for s in cfg.get("calendar_schedule") or CAL_DEFAULTS["calendar_schedule"]:
        try:
            h, m = (int(x) for x in str(s["at"]).split(":"))
            if s.get("layout") in LAYOUTS:
                sched.append((h * 60 + m, s["layout"]))
        except Exception:
            continue
    if not sched:
        return "art"
    sched.sort()
    mins = now.hour * 60 + now.minute
    current = sched[-1][1]                 # before the first slot: the last one from yesterday
    for at, layout in sched:
        if mins >= at:
            current = layout
    if current == "morning" and now.weekday() >= 5 and not cfg.get("calendar_weekend_morning"):
        current = "day"
    return current


def on_day(items, day):
    return [i for i in items if i["first"] <= day <= i["last"]]


def _rank(i):
    return (-i.get("weight", 1), 0 if i["kind"] in ("span", "allday") else 1, i.get("sort") or dt.time())


MORNING_COLUMNS = 5
MORNING_BOTTOM = 560                      # compact columns stop here, leaving room for tomorrow


def morning_view(items, cfg, today):
    folks = people(cfg)
    todays = on_day(items, today)
    cols = []
    for p in folks:
        mine = sorted((i for i in todays if i["who"] == p["key"]),
                      key=lambda i: (i["kind"] not in ("span", "allday"), i.get("sort") or dt.time()))
        cols.append({"name": p["name"], "key": p["key"], "colour": p["colour"], "items": mine})
    shown = {p["key"] for p in folks[:MORNING_COLUMNS]}
    cols = cols[:MORNING_COLUMNS]
    home = sorted((i for i in todays if i["who"] not in shown),     # shared, or past the last column
                  key=lambda i: (i["kind"] not in ("span", "allday"), i.get("sort") or dt.time()))
    tomorrow = today + dt.timedelta(days=1)
    nxt = sorted((i for i in on_day(items, tomorrow) if i["kind"] != "line"
                  and not (i["kind"] == "span" and i["first"] < tomorrow)), key=_rank)
    nxt.sort(key=lambda i: (i["kind"] == "timed", i.get("sort") or dt.time()))
    return {"date": today, "columns": cols, "home": home, "tomorrow": nxt}


def _backdrop(i, start, end):
    """A stretch covering the whole window ('School holidays') says nothing as a bar."""
    return i["first"] <= start and i["last"] >= end


# Every stay and every event is shown. The week picture grows upwards to fit what the week
# holds (taller is fine: a child's stays between homes are always there), and past this many
# rows of events it tightens the rows instead of growing further.
WEEK_LANES, WEEK_ROWS = 6, 6
WEEK_MIN_ROW = 15                         # past this the rows stop shrinking and "+N more" appears


def _fit_count(items, n):
    """At most n entries; when some don't fit, the last one says how many more there are."""
    n = max(1, int(n))
    if len(items) <= n:
        return items
    more = len(items) - n + 1
    return items[:n - 1] + [{"label": f"+{more} more", "short": f"+{more}", "who": HOME_KEY,
                              "kind": "more", "title": ""}]


def _day_order(i):
    """Within a day: all-day things first, then by time."""
    return (0 if i["kind"] in ("span", "allday") else 1, i.get("sort") or dt.time(), -i.get("weight", 1))


def week_view(items, today, days=7):
    end = today + dt.timedelta(days=days - 1)
    live = [i for i in items if i["kind"] == "span" and i["last"] >= today and i["first"] <= end]
    notes = [i for i in live if _backdrop(i, today, end)]
    spans = sorted((i for i in live if not _backdrop(i, today, end)),
                   key=lambda i: (-i.get("weight", 1), i["first"]))
    bars = _pack(spans, WEEK_LANES)
    cols = []
    for n in range(days):
        d = today + dt.timedelta(days=n)
        picks = sorted((i for i in on_day(items, d) if i["kind"] in ("allday", "timed")),
                       key=_day_order)
        cols.append({"date": d, "items": picks, "lines": [i for i in on_day(items, d) if i["kind"] == "line"]})
    return {"start": today, "days": cols, "spans": [s for _, s in bars], "bars": bars, "notes": notes,
            "hidden_stays": len(spans) - len(bars)}


def _pack(spans, lanes_n):
    """Put spans into lanes without overlaps, most important first; a person keeps one
    lane where they can. Returns [(lane, span)]; spans that don't fit are left out."""
    lanes, placed, by_who = [[] for _ in range(lanes_n)], [], {}
    for s in spans:
        order = ([by_who[s["who"]]] if s["who"] in by_who else []) + list(range(lanes_n))
        for ln in order:
            if all(s["first"] > o["last"] or s["last"] < o["first"] for o in lanes[ln]):
                lanes[ln].append(s)
                by_who.setdefault(s["who"], ln)
                placed.append((ln, s))
                break
    return placed


MONTH_LANES = 4
MONTH_WEEKS = 2      # this week and next: a whole month was too much for the wall


def month_view(items, today, weeks=MONTH_WEEKS):
    """Picture B: a calendar grid of `weeks` weeks from this Monday, every event in its day.
    Days already gone keep their events and get a red stroke through them, like a paper calendar."""
    start = today - dt.timedelta(days=today.weekday())
    end = start + dt.timedelta(days=7 * weeks - 1)
    live = [i for i in items if i["kind"] == "span" and i["last"] >= start and i["first"] <= end]
    notes = [i for i in live if _backdrop(i, start, end)]
    spans = sorted((i for i in live if not _backdrop(i, start, end)),
                   key=lambda i: (-i.get("weight", 1), i["first"]))
    rows = []
    for w in range(weeks):
        w0 = start + dt.timedelta(days=7 * w)
        w1 = w0 + dt.timedelta(days=6)
        lo = w0
        here = [dict(s_, first=max(s_["first"], lo), last=min(s_["last"], w1))
                for s_ in spans if s_["last"] >= lo and s_["first"] <= w1]
        days = []
        for k in range(7):
            d = w0 + dt.timedelta(days=k)
            evs = sorted((i for i in on_day(items, d) if i["kind"] in ("allday", "timed")), key=_day_order)
            lines = [i for i in on_day(items, d) if i["kind"] == "line"]
            days.append({"date": d, "items": evs, "lines": lines, "past": d < today})
        bars = _pack(here, MONTH_LANES)
        rows.append({"start": w0, "days": days, "bars": bars, "hidden_stays": len(here) - len(bars)})
    return {"start": start, "today": today, "rows": rows, "notes": notes}


# ----------------------------------------------------------------------------- drawing helpers

_fonts = {}
FONT_FILES = {
    ("serif", 500): "CormorantGaramond-Medium.ttf", ("serif", 600): "CormorantGaramond-SemiBold.ttf",
    ("serif-italic", 500): "CormorantGaramond-MediumItalic.ttf",
    ("sans", 400): "Inter-Regular.ttf", ("sans", 600): "Inter-SemiBold.ttf", ("sans", 700): "Inter-Bold.ttf",
}


def font(kind, size, weight=400):
    """A bundled font at `size` design pixels (scaled to 4K here)."""
    k = (kind, weight, size)
    if k not in _fonts:
        name = FONT_FILES.get((kind, weight)) or FONT_FILES[(kind, 500 if kind.startswith("serif") else 400)]
        try:
            _fonts[k] = ImageFont.truetype(os.path.join(FONT_DIR, name), round(size * S))
        except OSError:
            _fonts[k] = ImageFont.load_default()
    return _fonts[k]


def rgb(hexstr, alpha=255):
    """'#6FA8E8' -> RGBA. Anything unreadable ("navy", "#fff") gets the home colour."""
    try:
        h = str(hexstr).lstrip("#")
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha) if len(h) == 6 else rgb(HOME_COLOUR, alpha)
    except ValueError:
        return rgb(HOME_COLOUR, alpha)


def fit(draw, text, f, max_w):
    """`text`, cut with an ellipsis to fit `max_w` real pixels."""
    if draw.textlength(text, font=f) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def fit_label(draw, item, f, max_w, suffix=""):
    """The item's label if it fits, else its short form, else the short form cut."""
    for s in (item["label"] + suffix, item.get("short", item["label"]) + suffix):
        if draw.textlength(s, font=f) <= max_w:
            return s
    return fit(draw, item.get("short", item["label"]) + suffix, f, max_w)


def frost(img, box, radius=18, tint=(12, 16, 24, 168)):
    """A frosted-glass panel: the picture behind it blurred and darkened, rounded corners.
    `box` and `radius` are in design pixels."""
    x0, y0, x1, y1 = (round(v * S) for v in box)
    region = img.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(18 * S))
    layer = Image.new("RGBA", region.size, tint)
    region = Image.alpha_composite(region.convert("RGBA"), layer)
    mask = Image.new("L", region.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, region.size[0] - 1, region.size[1] - 1),
                                           radius=round(radius * S), fill=255)
    img.paste(region.convert("RGB"), (x0, y0), mask)


def text(draw, xy, s, f, fill, anchor="la"):
    draw.text((round(xy[0] * S), round(xy[1] * S)), s, font=f, fill=fill, anchor=anchor)


def rrect(draw, box, r, fill):
    draw.rounded_rectangle(tuple(round(v * S) for v in box), radius=round(r * S), fill=fill)


def caption(draw, xy, s):
    """The aerial's own caption (Apple's place name), quiet, with a soft shadow."""
    if not s:
        return
    f = font("sans", 12)
    text(draw, (xy[0] + 0.5, xy[1] + 0.7), s, f, (0, 0, 0, 120))
    text(draw, xy, s, f, (233, 238, 242, 255))


CREAM, INK, MUTED_DARK = (246, 241, 232, 255), (20, 20, 26, 255), (201, 192, 179, 255)


def _base(art):
    img = art.convert("RGB")
    if img.size != (W, H):
        img = img.resize((W, H), Image.LANCZOS)
    return img


# ----------------------------------------------------------------------------- the three pictures

def draw_week(art, view, folks, place=""):
    """Picture A: the week at a glance, along the bottom over the art. The panel is as tall
    as the week needs: up to WEEK_LANES rows of stays and WEEK_ROWS events a day."""
    img = _base(art)
    n = len(view["days"])
    lanes = 1 + max([-1] + [ln for ln, _ in view["bars"]])
    room = 680 - 10 - 40 - 18 - 36 - lanes * 30 - 4            # the panel may reach y=40
    fits = max(1, int(room // WEEK_MIN_ROW))
    view = dict(view, days=[dict(day, items=_fit_count(day["items"], fits)) for day in view["days"]])
    rows = max([1] + [len(day["items"]) for day in view["days"]])
    row_h = 26 if rows <= WEEK_ROWS else max(WEEK_MIN_ROW, 26 * WEEK_ROWS / rows)
    f_item = font("sans", 15 if row_h >= 26 else max(10, round(row_h * 0.58)))
    items_y = 680 - rows * row_h - 10        # with two of each this is the original layout
    spans_y = items_y - lanes * 30 - 4
    head_y = spans_y - 36
    top = head_y - 18
    frost(img, (24, top, 1256, 696))
    d = ImageDraw.Draw(img, "RGBA")
    caption(d, (40, top - 24), place)
    note = _note(view["notes"])
    if note:
        caption(d, (1240 - d.textlength(note, font=font("sans", 12)) / S, top - 24), note)
    left, width = 44, 1192
    colw = width / n
    for k, day in enumerate(view["days"]):
        x = left + k * colw
        if k:
            d.line([(round(x * S), round((head_y - 2) * S)), (round(x * S), round(680 * S))],
                   fill=(246, 241, 232, 36), width=S)
        today = k == 0
        name = "Today" if today else day["date"].strftime("%a")
        date = day["date"].strftime("%a %-d") if today else str(day["date"].day)
        fs = font("serif", 24, 600)
        text(d, (x + 8, head_y), name, fs, (255, 255, 255, 255) if today else (233, 226, 214, 255))
        nx = x + 8 + d.textlength(name, font=fs) / S + 8
        text(d, (nx, head_y + 8), date, font("sans", 13), MUTED_DARK)
        if day.get("lines"):                 # work lines ("Alex at work") ride beside the date
            lx = nx + d.textlength(date, font=font("sans", 13)) / S + 8
            f_ln = font("sans", 11, 600)
            words = " · ".join(i["label"] for i in day["lines"])
            text(d, (lx, head_y + 10), fit(d, words, f_ln, (x + colw - 6 - lx) * S), f_ln,
                 rgb(colour_for(day["lines"][0]["who"], folks)))
        y = items_y
        for it in day["items"]:
            rrect(d, (x + 8, y + 2, x + 12, y + row_h * 0.7), 2, rgb(colour_for(it["who"], folks)))
            text(d, (x + 19, y), fit_label(d, it, f_item, (colw - 30) * S), f_item, CREAM)
            y += row_h
    if view.get("hidden_stays"):
        text(d, (1236, spans_y - 18), f"+{view['hidden_stays']} more stays", font("sans", 12, 600),
             MUTED_DARK, anchor="ra")
    for lane, sp in view["bars"]:
        a = max(0, (sp["first"] - view["start"]).days)
        b = min(n - 1, (sp["last"] - view["start"]).days)
        x0, x1 = left + a * colw + 4, left + (b + 1) * colw
        y0 = spans_y + lane * 30
        open_right = (sp["last"] - view["start"]).days >= n
        rrect(d, (x0, y0, x1 - (0 if open_right else 4), y0 + 24), 6, rgb(colour_for(sp["who"], folks)))
        suffix = f", until {sp['last'].strftime('%a %-d')}"
        f = font("sans", 14, 600)
        text(d, (x0 + 10, y0 + 4), fit_label(d, sp, f, (x1 - x0 - 20) * S, suffix), f, INK)
    return img


def _note(spans):
    if not spans:
        return ""
    s = spans[0]
    return f"{s['label']} until {s['last'].strftime('%-d %B')}"


def draw_month(art, view, folks, place=""):
    """Picture B: this week and next as a calendar grid along the bottom, every event in its
    day, past days crossed off. The panel grows upwards to fit, up to the full picture."""
    img = _base(art)
    bottom, left, width = 704, 44, 1192
    today, rows = view["today"], view["rows"]
    BAR, HEAD, HEADER = 22, 32, 64          # a stay's row, the date row, the title and weekdays
    lanes_of = [1 + max([-1] + [ln for ln, _ in r["bars"]]) for r in rows]
    most_of = [max([1] + [len(day["items"]) for day in r["days"]]) for r in rows]
    fixed = sum(HEAD + 6 + ln * BAR for ln in lanes_of)
    room = bottom - 8 - 12 - HEADER                        # the most the grid can have
    step = max(12, min(26, (room - fixed) / sum(most_of)))
    needs = [HEAD + 6 + ln * BAR + m * step for ln, m in zip(lanes_of, most_of)]
    if sum(needs) > room:                    # very busy: shrink to fit, then cells say "+N more"
        needs = [h * room / sum(needs) for h in needs]
    top = bottom - 8 - sum(needs) - HEADER
    frost(img, (24, top, 1256, bottom))
    d = ImageDraw.Draw(img, "RGBA")
    caption(d, (40, top - 24), place) if top > 40 else None
    months = []
    for r in rows:
        for day in r["days"]:
            if not day["past"] and day["date"].strftime("%B") not in months:
                months.append(day["date"].strftime("%B"))
    text(d, (left, top + 10), " · ".join(months[:2]), font("serif", 24, 600), (255, 255, 255, 255))
    note = " · ".join(x for x in (_note(view["notes"]), "" if top > 40 else place) if x)
    if note:
        text(d, (left + width, top + 18), fit(d, note, font("sans", 12), 600 * S), font("sans", 12),
             MUTED_DARK, anchor="ra")
    colw = width / 7
    for k, name in enumerate(("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")):
        text(d, (left + k * colw + 8, top + 46), name, font("sans", 11, 600), MUTED_DARK)
    f_ev = font("sans", max(10, min(15, round(step * 0.6))))
    f_bar, f_ln = font("sans", 13, 600), font("sans", 12, 600)
    line = (246, 241, 232, 36)
    ry = top + HEADER
    for n, r in enumerate(rows):
        rh = needs[n]
        if n:
            ry += needs[n - 1]
        d.line([(round(left * S), round(ry * S)), (round((left + width) * S), round(ry * S))], fill=line, width=S)
        for k, day in enumerate(r["days"]):
            x = left + k * colw
            if k:
                d.line([(round(x * S), round(ry * S)), (round(x * S), round((ry + rh) * S))], fill=line, width=S)
            if day["date"] == today:
                rrect(d, (x + 2, ry + 2, x + colw - 2, ry + rh - 2), 6, (246, 241, 232, 34))
            num = day["date"].strftime("%-d %b") if day["date"].day == 1 else str(day["date"].day)
            colour = (150, 144, 136, 255) if day["past"] else ((255, 255, 255, 255) if day["date"] == today else CREAM)
            f_num = font("sans", 16, 700 if day["date"] == today else 600)
            text(d, (x + 8, ry + 6), num, f_num, colour)
            if day["lines"]:                 # work lines ("Alex at work") ride beside the date
                nx = x + 8 + d.textlength(num, font=f_num) / S + 8
                words = " · ".join(i["label"] for i in day["lines"])
                text(d, (nx, ry + 10), fit(d, words, f_ln, (x + colw - 6 - nx) * S), f_ln,
                     rgb(colour_for(day["lines"][0]["who"], folks), 110 if day["past"] else 255))
        lanes = 1 + max([-1] + [ln for ln, _ in r["bars"]])
        for ln, sp in r["bars"]:
            a = (sp["first"] - r["start"]).days
            b = (sp["last"] - r["start"]).days
            x0, x1 = left + a * colw + 3, left + (b + 1) * colw - 3
            y0 = ry + HEAD + ln * BAR
            rrect(d, (x0, y0, x1, y0 + BAR - 3), 5, rgb(colour_for(sp["who"], folks)))
            text(d, (x0 + 7, y0 + 2), fit_label(d, sp, f_bar, (x1 - x0 - 14) * S), f_bar, INK)
        ey = ry + HEAD + 4 + lanes * BAR
        if r.get("hidden_stays"):
            text(d, (left + width - 6, ry + 8), f"+{r['hidden_stays']} more stays", font("sans", 11, 600),
                 MUTED_DARK, anchor="ra")
        for k, day in enumerate(r["days"]):
            x = left + k * colw
            dim = 110 if day["past"] else 255
            for m, it in enumerate(_fit_count(day["items"], (ry + rh - 2 - ey) // step)):
                y = ey + m * step
                rrect(d, (x + 8, y + 3, x + 12, y + step * 0.75), 2, rgb(colour_for(it["who"], folks), dim))
                text(d, (x + 19, y), fit_label(d, it, f_ev, (colw - 26) * S), f_ev, CREAM[:3] + (dim,))
            if day["past"]:                  # crossed off: one red stroke, like a pen on paper
                d.line([(round((x + 12) * S), round((ry + rh - 10) * S)),
                        (round((x + colw - 12) * S), round((ry + 10) * S))],
                       fill=(214, 69, 58, 215), width=round(4 * S))
    return img


def draw_morning(art, view, folks, place="", weather=None):
    """06:30 to 08:30: today in detail on a paper panel beside a slice of the art."""
    img = _base(art)
    d = ImageDraw.Draw(img, "RGBA")
    d.rectangle((500 * S, 0, W, H), fill=(245, 241, 234, 255))
    if place:
        pill = d.textlength(place, font=font("sans", 12, 600)) / S + 30
        rrect(d, (24, 678, 24 + pill, 708), 15, (12, 16, 24, 158))
        text(d, (39, 685), place, font("sans", 12, 600), CREAM)
    ink, muted, rule = (42, 38, 34, 255), (107, 98, 87, 255), (214, 206, 194, 255)
    x, y, width = 556, 50, 668
    day = view["date"]
    text(d, (x, y), "GOOD MORNING · THE PLAN FOR", font("sans", 13, 600), muted)
    text(d, (x, y + 18), day.strftime("%A %-d %B"), font("serif", 60, 500), ink)
    y += 104
    bits = [((i["time"] + " ") if i["kind"] in ("timed", "line") else "") + i["label"] for i in view["home"]]
    if weather:
        bits.append(weather)
    line = " · ".join(b for b in bits if b)
    f = font("sans", 18)
    for n, ln in enumerate(_wrap2(d, line, f, width * S)):
        text(d, (x, y + n * 26), ln, f, (74, 68, 61, 255))
    y += 64
    d.line([(x * S, y * S), ((x + width) * S, y * S)], fill=rule, width=S)
    y += 30
    cols = view["columns"] or [{"name": "Everyone", "colour": HOME_COLOUR, "items": view["home"], "key": HOME_KEY}]
    gap = 22
    cw = (width - gap * (len(cols) - 1)) / len(cols)
    col_bottom = y
    # Every event shows. Up to four a person fit the roomy layout; more switch everyone to
    # one line each, with the time in front.
    compact = max([0] + [len(col["items"]) for col in cols]) > 4
    for c, col in enumerate(cols):
        cx = x + c * (cw + gap)
        rrect(d, (cx, y, cx + 26, y + 26), 13, rgb(col["colour"]))
        text(d, (cx + 13, y + 13), col["name"][:1], font("sans", 13, 700), INK, anchor="mm")
        text(d, (cx + 34, y + 1), col["name"], font("sans", 19, 600), ink)
        yy = y + 44
        shown = col["items"] or [{"label": "Nothing booked", "time": "", "kind": "none"}]
        if compact:
            shown = _fit_count(shown, (MORNING_BOTTOM - yy) // 30)
        for it in shown:
            t = it.get("time") or ("All day" if it["kind"] in ("allday", "span") else "")
            if compact:
                f = font("sans", 16)
                s_ = (t.split(" to ")[0] + "  " if t and t != "All day" else "") + it["label"]
                d.rectangle((round(cx * S), round(yy * S), round((cx + 4) * S), round((yy + 20) * S)),
                            fill=rgb(col["colour"]))
                text(d, (cx + 12, yy), fit(d, s_, f, (cw - 14) * S), f, ink)
                yy += 30
                continue
            f = font("sans", 19)
            lines = _wrap2(d, it["label"], f, (cw - 16) * S)
            h = (20 if t else 0) + 25 * len(lines)
            d.rectangle((round(cx * S), round(yy * S), round((cx + 4) * S), round((yy + h) * S)), fill=rgb(col["colour"]))
            if t:
                text(d, (cx + 15, yy), t, font("sans", 15), muted)
            for n, ln in enumerate(lines):
                text(d, (cx + 15, yy + (20 if t else 0) + n * 25), ln, f, ink)
            yy += h + 18
        col_bottom = max(col_bottom, yy)
    y = col_bottom + 10
    d.line([(x * S, y * S), ((x + width) * S, y * S)], fill=rule, width=S)
    y += 26
    if view["tomorrow"]:
        text(d, (x, y), "Tomorrow", font("serif-italic", 28, 500), ink)
        parts = [((i.get("time") + " ") if i["kind"] == "timed" else "") + i["label"] for i in view["tomorrow"]]
        f = font("sans", 18)
        for n, ln in enumerate(_wrap2(d, " · ".join(parts), f, width * S, max_lines=3)):
            text(d, (x, y + 40 + n * 26), ln, f, (74, 68, 61, 255))
    return img


def _wrap2(draw, s, f, max_w, max_lines=2):
    words, lines, cur = s.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if draw.textlength(trial, font=f) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = fit(draw, lines[-1] + " …", f, max_w)
    return lines


# ----------------------------------------------------------------------------- weather

def forecast_line(lat, lon, get=None):
    """'31° and sunny: hats and water bottles' for today, from open-meteo (keyless)."""
    if lat is None or lon is None:
        return None
    if get is None:
        import requests
        get = requests.get
    try:
        r = get("https://api.open-meteo.com/v1/forecast",
                params={"latitude": lat, "longitude": lon, "daily": "temperature_2m_max,weathercode",
                        "timezone": "auto", "forecast_days": 1}, timeout=15).json()
        hi = round(r["daily"]["temperature_2m_max"][0])
        code = int(r["daily"]["weathercode"][0])
    except Exception:
        return None
    sky = ("sunny" if code <= 1 else "partly cloudy" if code <= 3 else "foggy" if code <= 48
           else "showers" if code <= 67 or 80 <= code <= 82 else "snow" if code <= 86 else "storms")
    wear = ("raincoats" if sky in ("showers", "storms") else "hats and water bottles" if hi >= 30
            else "warm layers" if hi <= 12 else "")
    return f"{hi}° and {sky}" + (f": {wear}" if wear else "")


# ----------------------------------------------------------------------------- the whole job

DRAW_VERSION = 5     # bump when the pictures' design changes, so the TV is redrawn


def signature(layout, today, items):
    """Changes when what the wall should show changes, so a refresh can skip re-uploading."""
    blob = json.dumps([DRAW_VERSION, layout, today.isoformat()] + sorted(
        [i.get("label", i["title"]), i["who"], i["first"].isoformat(), i["last"].isoformat(),
         i.get("time", ""), i.get("weight", 1)] for i in items), default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


def prepare(cfg, cfg_dir, now=None, events=None, post=None):
    """Read, decide and word: everything the pictures need, plus the layout for `now`."""
    now = now or dt.datetime.now()
    today = now.date()
    layout = layout_at(cfg, now)
    if layout == "art":
        return {"layout": "art", "today": today, "items": [], "sig": signature("art", today, [])}
    if events is None:
        monday = today - dt.timedelta(days=today.weekday())     # the month shows this week whole
        events = read_events(cfg, monday, today + dt.timedelta(days=35), cfg_dir)
    items = label_items(build_items(events, cfg), cfg, cfg_dir, post)
    return {"layout": layout, "today": today, "items": items, "sig": signature(layout, today, items)}


def overlay(art, plan, cfg, index=0, place="", weather=None):
    """Draw the planned layout over one piece. Daytime pieces alternate the week (even index)
    and the two-week grid (odd index), so the rotation shows both."""
    folks = people(cfg)
    if plan["layout"] == "morning":
        return draw_morning(art, morning_view(plan["items"], cfg, plan["today"]), folks, place, weather)
    if plan["layout"] == "day":
        if index % 2 == 0:
            return draw_week(art, week_view(plan["items"], plan["today"]), folks, place)
        return draw_month(art, month_view(plan["items"], plan["today"]), folks, place)
    return _base(art)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--export":
        export(sys.argv[2])
