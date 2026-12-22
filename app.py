#!/usr/bin/env python3
"""
app.py — a tiny local web control panel for The Frame Machine.

Open it from any phone or laptop on your network (e.g. http://<host>.local:8080)
to choose what art shows, whether captions are real / made-up / off, how often the
art changes and when — plus Preview and "Change the art now" buttons.

It reads and writes ~/.config/frame/config.json (the same file frame_push.py reads
for its defaults) and, on macOS, manages the launchd schedule from the frequency/time
you pick. Run it with:  python3 app.py   (add --port 8080 to change the port)
"""

import argparse, json, os, platform, re, shutil, subprocess, sys, tempfile, threading, time
import secrets
from flask import Flask, request, jsonify, send_file, render_template_string, session, redirect

import frame_push as fp   # reuse CONFIG path, DEFAULTS, load_config

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "frame_push.py")
PYTHON = sys.executable
PREVIEW_PATH = os.path.join(tempfile.gettempdir(), "frame_preview.jpg")
LABEL = "com.frameart.daily"
PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
CAL_LABEL = "com.frameart.calendar"          # redraws the family calendar every 15 minutes
CAL_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{CAL_LABEL}.plist")
CAL_EVERY_MIN = 15
CAL_PREVIEW = os.path.join(tempfile.gettempdir(), "frame_calendar.jpg")
# macOS keeps user logs in ~/Library/Logs; that path doesn't exist anywhere else, and both
# the cron line and the launchd job REDIRECT into it — a redirect into a missing directory
# fails before the job runs at all, so on Linux nothing was ever scheduled successfully.
LOG = os.path.expanduser("~/Library/Logs/frameart.log" if platform.system() == "Darwin"
                         else "~/.local/state/frameart/frameart.log")

app = Flask(__name__)

# ---------- self-check: is our own code still readable? ----------
# Dropbox/iCloud can evict the project folder to "online-only", after which spawned
# processes (the scheduled job, the push subprocess, a watcher) can't read frame_push.py
# and silently fail. Detect that and alert, so it's obvious what to fix.
_files = {"alerted": False}

def _files_readable():
    try:
        with open(SCRIPT, "rb") as f:
            f.read(1)
        return True
    except Exception:
        return False

def _files_watchdog():
    while True:
        ok = _files_readable()
        if not ok and not _files["alerted"]:
            fp.ntfy_alert("Frame art: can't read its files",
                          "The project folder looks evicted to online-only (can't read frame_push.py). "
                          "Set the Dropbox/iCloud folder to 'Available offline' — scheduled art changes "
                          "will fail until then.")
            _files["alerted"] = True
        elif ok:
            _files["alerted"] = False
        time.sleep(600)

# stable secret for signed session cookies (generated once, stored locally)
_SK = os.path.join(fp.CFG, "secret_key.txt")
try:
    app.secret_key = open(_SK).read().strip() if os.path.exists(_SK) else None
    if not app.secret_key:
        app.secret_key = secrets.token_hex(16)
        os.makedirs(fp.CFG, exist_ok=True)
        with open(os.open(_SK, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(app.secret_key)
except Exception:
    app.secret_key = "frame-machine-dev-key"

LOGIN = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<body style="background:#1c1c1e;color:#ece9e2;font:16px -apple-system,sans-serif;display:flex;
min-height:90vh;align-items:center;justify-content:center">
<form method=post style="background:#262629;border:1px solid #3a3a3d;border-radius:14px;padding:28px;width:300px">
<h2 style="margin:0 0 14px">The Frame Machine</h2>
{% if error %}<p style="color:#e0704a">Wrong password.</p>{% endif %}
<input name=password type=password placeholder=Password autofocus
 style="width:100%;padding:11px;border-radius:10px;border:1px solid #3a3a3d;background:#303033;color:#ece9e2">
<button style="width:100%;margin-top:12px;padding:12px;border-radius:10px;border:0;background:#c9a24a;font-weight:600">Enter</button>
</form></body>"""

@app.before_request
def _auth():
    pw = fp.load_config().get("password") or ""
    if not pw or request.path == "/login" or session.get("auth"):
        return
    if request.method == "GET":
        return redirect("/login")
    return (jsonify(ok=False, message="Session expired — reload the page and log in again."), 401)

@app.route("/login", methods=["GET", "POST"])
def login():
    pw = fp.load_config().get("password") or ""
    if request.method == "POST":
        if request.form.get("password") == pw:
            session["auth"] = True
            return redirect("/")
        return render_template_string(LOGIN, error=True)
    return render_template_string(LOGIN, error=False)

# ---------- config helpers ----------
def save_config(updates):
    cfg = fp.load_config()
    cfg.update(updates)
    os.makedirs(fp.CFG, exist_ok=True)
    with open(fp.CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
    return cfg

def flags_from(cfg):
    """Turn a settings dict into frame_push.py CLI flags (so preview/now match the page)."""
    f = ["--theme", cfg["content"], "--mat", cfg["mat"], "--describe", cfg["description"],
         "--source", cfg.get("source", "modern")]
    tones = cfg.get("tone") or ["whimsical"]
    f += ["--tone", ",".join(tones if isinstance(tones, list) else [tones])]
    if cfg.get("tone_weights"):
        f += ["--tone-weights", json.dumps(cfg["tone_weights"])]
    if cfg.get("all_types"):
        f += ["--all-types"]
    else:
        f += ["--no-all-types"]
        if cfg.get("types"):
            f += ["--types", ",".join(cfg["types"])]
    f += ["--placard"] if cfg.get("placard") else ["--no-placard"]
    f += ["--fill"] if cfg.get("fill") else ["--no-fill"]
    f += ["--fill-tolerance", str(cfg.get("fill_tolerance", 0.2))]
    f += ["--fill-mat"] if cfg.get("fill_mat") else ["--no-fill-mat"]
    f += ["--qr"] if cfg.get("qr", True) else ["--no-qr"]
    f += ["--replace"] if cfg.get("replace", True) else ["--no-replace"]
    # per-run "chance" modes — fall back to the legacy on/off bool if no chance is stored yet
    for cli, key in (("--seasonal-chance", "seasonal"), ("--holidays-chance", "holidays"),
                     ("--weather-chance", "weather"), ("--on-this-day-chance", "on_this_day"),
                     ("--googly-chance", "googly")):
        ch = cfg.get(key + "_chance")
        if ch is None:
            ch = 1.0 if cfg.get(key) else 0.0
        f += [cli, str(ch)]
    f += ["--googly-strictness", str(cfg.get("googly_strictness", 0.5))]
    f += ["--watch-on-fail"] if cfg.get("watch_on_fail", True) else ["--no-watch-on-fail"]
    f += ["--hemisphere", cfg.get("hemisphere", "north")]
    if cfg.get("latitude") is not None and cfg.get("longitude") is not None:
        f += ["--latitude", str(cfg["latitude"]), "--longitude", str(cfg["longitude"])]
    if (cfg.get("subject") or "").strip():
        f += ["--subject", cfg["subject"].strip()]
    excl = cfg.get("exclude_terms")
    if isinstance(excl, list):                 # always sent, so an emptied list means "none"
        f += ["--exclude", ",".join(str(x).replace(",", " ").strip() for x in excl if str(x).strip())]
    f += ["--fetch", str(cfg.get("fetch", 1))]
    if cfg.get("mac"):
        f += ["--mac", cfg["mac"]]
    return f

# ---------- schedule (macOS launchd / Linux cron) ----------
# The schedule is an arbitrary interval: `every` N `every_unit` (minutes/hours/days).
# Exactly "1 day" anchors at a chosen time; everything else fires on a rolling interval.
_UNIT_MIN = {"minutes": 1, "hours": 60, "days": 1440}
# Map configs saved before the flexible interval (old `frequency`) to (every, unit).
_LEGACY_FREQ = {"daily": (1, "days"), "twice-daily": (12, "hours"),
                "every-8h": (8, "hours"), "every-6h": (6, "hours")}

def schedule_of(cfg):
    """(interval_minutes, every, unit) for a config, honouring the legacy `frequency`."""
    if cfg.get("every"):
        n, unit = int(cfg["every"]), cfg.get("every_unit", "days")
    else:
        n, unit = _LEGACY_FREQ.get(cfg.get("frequency", "daily"), (1, "days"))
    n = max(1, n)
    unit = unit if unit in _UNIT_MIN else "days"
    return n * _UNIT_MIN[unit], n, unit

def _every_label(n, unit):
    return "once a day" if (n == 1 and unit == "days") else f"every {n} {unit[:-1] if n == 1 else unit}"

# A cron step (*/N) only divides its own field evenly, so an interval that isn't a divisor
# drifts: */7 in the hours field fires at 0,7,14,21 and then waits three hours. Snap to a
# divisor instead, and report what was really scheduled rather than what was asked for.
_STEPS_MIN = (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)  # divisors of 60, plus hourly
_STEPS_HR = (1, 2, 3, 4, 6, 8, 12)                       # divisors of 24

def _nearest_step(n, options):
    """The option closest to n, preferring the longer interval on a tie (firing less often is
    a smaller surprise than firing twice as often)."""
    return min(options, key=lambda o: (abs(o - n), -o))

def _ordinal(n):
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"

def cron_spec(interval, hh, mm):
    """(spec, effective_minutes, description) for an interval in minutes. effective_minutes
    differs from `interval` whenever cron can't express it, which the caller reports."""
    if interval == 1440:
        return f"{mm} {hh} * * *", 1440, f"once a day at {hh:02d}:{mm:02d}"
    if interval < 60:
        n = _nearest_step(interval, _STEPS_MIN)
        if n == 60:                          # e.g. 45 min is nearer an hour than 30 minutes
            return f"{mm} * * * *", 60, f"every hour at {mm:02d} minutes past"
        return f"*/{n} * * * *", n, f"every {n} minute{'s' if n > 1 else ''}"
    if interval < 1440:
        h = _nearest_step(interval / 60, _STEPS_HR)
        return f"{mm} */{h} * * *", h * 60, (f"every {h} hour{'s' if h > 1 else ''} "
                                             f"at {mm:02d} minutes past")
    d = max(1, min(31, round(interval / 1440)))
    if d == 1:
        return f"{mm} {hh} * * *", 1440, f"once a day at {hh:02d}:{mm:02d}"
    return (f"{mm} {hh} */{d} * *", d * 1440,
            f"every {d} days at {hh:02d}:{mm:02d} — on the 1st, {_ordinal(1 + d)}, … of each month, "
            "since cron restarts the count when the month turns")

def _log_dir_ready():
    """Make sure LOG's directory exists. Both schedules redirect into it, and a redirect
    into a missing directory fails before the job itself ever starts."""
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        return True
    except Exception:
        return False

def write_calendar_schedule(cfg):
    """The family calendar's own job: every 15 minutes, redraw it if what it should show has
    changed. Installed while the calendar is on, removed when it's off. Returns a note."""
    on = bool(cfg.get("calendar_enabled"))
    sysname = platform.system()
    if sysname == "Darwin":
        if not on and not os.path.exists(CAL_PLIST):
            return ""                            # never installed: nothing to stop
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{CAL_LABEL}"], capture_output=True)
        if not on:
            os.remove(CAL_PLIST)
            return ""
        import plistlib                          # escapes paths with "&" or "<" properly
        os.makedirs(os.path.dirname(CAL_PLIST), exist_ok=True)
        with open(CAL_PLIST, "wb") as f:
            plistlib.dump({"Label": CAL_LABEL,
                           "ProgramArguments": [PYTHON, SCRIPT, "--calendar-refresh"],
                           "StartInterval": 60, "StandardOutPath": LOG,      # a cheap knock each minute
                           "StandardErrorPath": LOG, "RunAtLoad": True}, f)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", CAL_PLIST], capture_output=True, text=True)
        return " The calendar is checked every 15 minutes, and as soon as the TV wakes." if r.returncode == 0 \
            else f" (The calendar job didn't start: {r.stderr.strip()[:120]})"
    if sysname == "Linux":
        tag = "# calendar-of-frameart"          # must not contain the daily job's "# frameart"
        try:
            existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout.splitlines()
        except Exception:
            return ""
        if not on and not any(tag in l for l in existing):
            return ""                            # never installed: leave the crontab alone
        kept = [l for l in existing if tag not in l and l.strip()]
        if on:
            kept.append(f"* * * * * {PYTHON} {SCRIPT} --calendar-refresh >> {LOG} 2>&1  {tag}")
        try:
            subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, capture_output=True)
        except FileNotFoundError:
            return ""
        return " The calendar is checked every 15 minutes, and as soon as the TV wakes." if on else ""
    return ""

def write_schedule(cfg):
    """Regenerate + reload the recurring job for any interval (launchd on macOS, cron on Linux)."""
    interval, n, unit = schedule_of(cfg)
    log_note = "" if _log_dir_ready() else f" (couldn't create {os.path.dirname(LOG)} for the log)"
    try:
        hh, mm = map(int, cfg.get("time", "07:30").split(":"))
    except Exception:
        hh, mm = 7, 30
    daily_at_time = (interval == 1440)          # exactly once a day -> anchor at the chosen time
    when = f"once a day at {hh:02d}:{mm:02d}" if daily_at_time else f"{_every_label(n, unit)}, around the clock"
    sysname = platform.system()

    if sysname == "Darwin":
        if daily_at_time:
            sched = (f"<key>StartCalendarInterval</key><dict><key>Hour</key><integer>{hh}</integer>"
                     f"<key>Minute</key><integer>{mm}</integer></dict>")
        else:
            sched = f"<key>StartInterval</key><integer>{interval * 60}</integer>"
        plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{PYTHON}</string><string>{SCRIPT}</string></array>
  {sched}
  <key>StandardOutPath</key><string>{LOG}</string>
  <key>StandardErrorPath</key><string>{LOG}</string>
  <key>RunAtLoad</key><false/>
</dict></plist>
"""
        os.makedirs(os.path.dirname(PLIST), exist_ok=True)
        open(PLIST, "w").write(plist)
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", PLIST], capture_output=True, text=True)
        return f"Saved. The art will change {when}.{log_note}" if r.returncode == 0 \
            else f"Settings saved, but scheduling failed: {r.stderr.strip()[:160]}"

    if sysname == "Linux":
        spec, effective, actual = cron_spec(interval, hh, mm)
        tag = "# frameart"
        line = f"{spec} {PYTHON} {SCRIPT} >> {LOG} 2>&1  {tag}"
        try:
            existing = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout.splitlines()
        except Exception:
            existing = []
        kept = [l for l in existing if tag not in l and l.strip()]
        cron = "\n".join(kept + [line]) + "\n"
        try:
            r = subprocess.run(["crontab", "-"], input=cron, text=True, capture_output=True)
        except FileNotFoundError:
            return ("Settings saved, but this machine has no `crontab`, so nothing is scheduled. "
                    "Install cron (Debian/Ubuntu: sudo apt install cron) and save again, or run "
                    "frame_push.py on a timer yourself.")
        if r.returncode != 0:
            return f"Settings saved, but cron update failed: {r.stderr.strip()[:160]}"
        msg = f"Saved. Cron will change the art {actual}.{log_note}"
        if effective != interval:
            msg += f" (Cron can't express {_every_label(n, unit)} exactly, so it's rounded to that.)"
        return msg

    return "Settings saved. (Automatic scheduling isn't supported on this OS — run frame_push.py on a timer yourself.)"

def run_push(extra, timeout, what):
    """Run frame_push.py with `extra` flags. Returns (CompletedProcess, None) or (None, message)
    — a timeout or a missing interpreter has to come back as a message, because an uncaught
    exception here is a 500 and the page's fetch() only ever parses JSON."""
    try:
        return subprocess.run([PYTHON, SCRIPT] + extra, capture_output=True,
                              text=True, timeout=timeout), None
    except subprocess.TimeoutExpired:
        return None, (f"{what} took longer than {timeout}s and was stopped. The museum APIs may "
                      "be slow — try again, or loosen the screen-fit setting.")
    except Exception as e:
        return None, f"Couldn't run frame_push.py: {str(e)[:160]}"

# ---------- routes ----------
@app.route("/")
def index():
    cfg = fp.load_config(); cfg.pop("password", None)   # never expose the password in the page
    return render_template_string(PAGE, cfg=cfg, types=list(fp.TYPE_FILTERS), tones=list(fp.TONES),
                                  has_unsplash=bool(fp.unsplash_key()))

def _take_unsplash_key(d):
    """Pop the panel's Unsplash key field off a request and, if one was typed, save it to
    its own file (not config.json, which the page embeds). Blank = keep the current key."""
    key = (d.pop("unsplash_key", None) or "").strip()
    if key:
        os.makedirs(fp.CFG, exist_ok=True)
        path = os.path.join(fp.CFG, "unsplash_key.txt")
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(key + "\n")
    return d

@app.route("/save", methods=["POST"])
def save():
    updates = _take_unsplash_key(request.get_json(force=True))
    if not updates.get("password"):        # blank field = leave the password unchanged
        updates.pop("password", None)
    cfg = save_config(updates)
    return jsonify(ok=True, message=write_schedule(cfg) + write_calendar_schedule(cfg))

@app.route("/calendars")
def calendars():
    """The calendars the Mac can see, for the panel's list."""
    r, err = run_push(["--calendar-list"], 60, "Reading the calendars")
    if err:
        return jsonify(ok=False, calendars=[], message=err)
    try:
        return jsonify(json.loads((r.stdout or "").strip().splitlines()[-1]))
    except Exception:
        return jsonify(ok=False, calendars=[], message=(r.stderr or r.stdout or "failed").strip()[-300:])

@app.route("/calendar-preview", methods=["POST"])
def calendar_preview():
    d = request.get_json(force=True, silent=True)
    cal = {k: v for k, v in d.items() if str(k).startswith("calendar_")} if isinstance(d, dict) else {}
    r, err = run_push(["--calendar-preview", CAL_PREVIEW, "--calendar-config", json.dumps(cal)], 180,
                      "The calendar preview")
    if err:
        return jsonify(ok=False, message=err)
    if r.returncode == 0 and os.path.exists(CAL_PREVIEW):
        t = int(time.time())
        return jsonify(ok=True, message="Calendar preview: the two pictures that alternate.",
                       images=[f"/calendar-preview.jpg?n=1&t={t}", f"/calendar-preview.jpg?n=2&t={t}"])
    return jsonify(ok=False, message=(r.stderr or r.stdout or "preview failed").strip()[-300:])

@app.route("/calendar-preview.jpg")
def calendar_preview_jpg():
    root, ext = os.path.splitext(CAL_PREVIEW)
    path = CAL_PREVIEW if request.args.get("n") != "2" else f"{root}-2{ext}"
    return send_file(path, mimetype="image/jpeg") if os.path.exists(path) else ("", 404)

@app.route("/preview", methods=["POST"])
def preview():
    cfg = {**fp.load_config(), **_take_unsplash_key(request.get_json(force=True))}
    r, err = run_push(["--preview", PREVIEW_PATH] + flags_from(cfg), 180, "The preview")
    if err:
        return jsonify(ok=False, message=err)
    if os.path.exists(PREVIEW_PATH) and r.returncode == 0:
        return jsonify(ok=True, image=f"/preview.jpg?t={int(time.time())}")
    return jsonify(ok=False, message=(r.stderr or r.stdout or "preview failed").strip()[-300:])

@app.route("/preview.jpg")
def preview_jpg():
    if os.path.exists(PREVIEW_PATH):
        return send_file(PREVIEW_PATH, mimetype="image/jpeg")
    return ("", 404)

@app.route("/change-now", methods=["POST"])
def change_now():
    cfg = {**fp.load_config(), **_take_unsplash_key(request.get_json(force=True))}
    # Only this button switches the TV to Art Mode: you asked for new art now. Automatic runs
    # and back/forward never do, so nobody watching a show gets switched away from it.
    r, err = run_push(["--force", "--art-mode"] + flags_from(cfg), 300, "Changing the art")
    if err:
        return jsonify(ok=False, message=err)
    tail = (r.stdout or "").strip().splitlines()[-3:]
    if r.returncode == 0:
        return jsonify(ok=True, message="Done — " + " / ".join(tail))
    return jsonify(ok=False, message=(r.stderr or r.stdout or "failed").strip()[-300:])

def _read_status():
    return fp.read_status()

@app.route("/state")
def state():
    cfg = fp.load_config()
    return jsonify(status=_read_status(), pinned=bool(cfg.get("pinned")),
                   has_image=os.path.exists(fp.CURRENT_IMG), watching=fp._watcher_running(),
                   files_ok=_files_readable(),
                   history=fp._load_list(fp.HISTORY)[-8:][::-1])

@app.route("/stop-watch", methods=["POST"])
def stop_watch():
    """Stop a background watcher that's waiting for the TV to wake."""
    if not fp._watcher_running():
        return jsonify(ok=False, message="No watcher is running.")
    try:
        pid = int(open(fp.WATCH_PID).read().strip())
        os.kill(pid, 15)
        os.remove(fp.WATCH_PID)
    except Exception as e:
        return jsonify(ok=False, message=f"Couldn't stop it: {str(e)[:120]}")
    fp.write_status(False, "Stopped waiting for the TV.")
    return jsonify(ok=True, message="Stopped waiting for the TV.")

@app.route("/current.jpg")
def current_jpg():
    if os.path.exists(fp.CURRENT_IMG):
        return send_file(fp.CURRENT_IMG, mimetype="image/jpeg")
    return ("", 404)

@app.route("/pin", methods=["POST"])
def pin():
    newv = not fp.load_config().get("pinned")
    save_config({"pinned": newv})
    return jsonify(ok=True, pinned=newv,
                   message="Kept — this piece will stay up until you let it change." if newv
                           else "Off — the art will change on schedule again.")

@app.route("/ban", methods=["POST"])
def ban():
    pid = _read_status().get("id")
    if not pid:                            # nothing identifiable recorded — banning would be a
        return jsonify(ok=False,           # no-op, so don't change the art and pretend otherwise
                       message="Don't know which piece is on the TV, so there's nothing to ban. "
                               "Change the art once, then try again.")
    # the piece on the TV is the last upload (uploaded.json); a history-browse display
    # records no content_id in status, so take both
    cids = [_read_status().get("content_id")] + [str(c) for c in fp._load_list(fp.STATE)]
    fp.ban_piece(pid, cids)
    later = " Its copy on the TV is deleted as soon as the TV answers."
    r, err = run_push(["--force"] + flags_from(fp.load_config()), 300, "Finding a replacement")
    if err:
        return jsonify(ok=False, message="Banned, but " + err[0].lower() + err[1:] + later)
    return jsonify(ok=(r.returncode == 0),
                   message="Banned and replaced with something new." + later if r.returncode == 0
                           else "Banned; the replacement failed: " + (r.stderr or "")[-160:] + later)

def _navigate(step):
    """Step back (-1) / forward (+1) through the saved history images."""
    nav = fp.history_navlist()
    if len(nav) < 2:
        return jsonify(ok=False, message="No history to browse yet — change the art a few times first.")
    idx = fp.nav_get()
    if not (0 <= idx < len(nav)):
        idx = len(nav) - 1
    new = idx + step
    if new < 0:
        return jsonify(ok=False, message="You're already at the oldest piece.")
    if new >= len(nav):
        return jsonify(ok=False, message="You're already at the newest piece.")
    entry = nav[new]
    tmp = os.path.join(tempfile.gettempdir(), "frame_nav.jpg")
    shutil.copy(entry["file"], tmp)
    # --googly-chance 0: the saved image is a finished render, so a googly roll here would
    # draw eyes onto the placard and re-mat what was already shown.
    r, err = run_push(["--force", "--files", tmp, "--no-record", "--googly-chance", "0"],
                      300, "Switching the art")
    if err:
        return jsonify(ok=False, message=err)
    if r.returncode != 0:
        return jsonify(ok=False, message="Couldn't switch: " + (r.stderr or "")[-160:])
    fp.nav_set(new)
    shutil.copy(entry["file"], fp.CURRENT_IMG)
    fp.write_status(True, f"Showing {entry.get('title','art')}",
                    {k: entry.get(k, "") for k in ("id", "title", "artist", "url", "source", "caption_style",
                                                    "caption", "date", "medium", "dimensions", "credit", "culture")})
    return jsonify(ok=True, message=f"{entry.get('title','art')} — {new + 1} of {len(nav)}")

@app.route("/back", methods=["POST"])
def back():
    return _navigate(-1)

@app.route("/forward", methods=["POST"])
def forward():
    return _navigate(+1)

@app.route("/drop-voice", methods=["POST"])
def drop_voice():
    """Remove the made-up voice used for the current piece from the rotation, so a
    voice you didn't like won't come up again."""
    style = _read_status().get("caption_style")
    tones = fp.load_config().get("tone") or []
    if isinstance(tones, str):
        tones = [tones]
    if not style or style not in tones:
        return jsonify(ok=False, message="No made-up voice to drop for this piece.")
    if len(tones) <= 1:
        return jsonify(ok=False, message=f"“{style}” is your only voice — turn a few others on first, then drop it.")
    weights = {k: v for k, v in (fp.load_config().get("tone_weights") or {}).items() if k != style}
    save_config({"tone": [t for t in tones if t != style], "tone_weights": weights})
    return jsonify(ok=True, dropped=style, message=f"Dropped “{style}” — it won't be used again.")

WIPE_COUNT = re.compile(r"^uploads:\s*(\d+)\s*$", re.M)


@app.route("/wipe", methods=["POST"])
def wipe():
    """Count, or delete, every uploaded image on the TV.

    Two steps on purpose: the first call only counts, so the page can name the number
    before anything is destroyed, and nothing is deleted without `confirm`. Only the MAC
    is passed through — the art settings are irrelevant here and sending them would let a
    stray flag change what gets deleted."""
    body = request.get_json(silent=True) or {}
    cfg = fp.load_config()
    if not cfg.get("mac"):
        return jsonify(ok=False, message="No TV MAC set — add it under Advanced first.")
    base = ["--wipe", "--mac", cfg["mac"]]
    confirmed = bool(body.get("confirm"))

    r, err = run_push(base if confirmed else base + ["--dry-run"],
                      300 if confirmed else 120,
                      "Wiping the TV" if confirmed else "Counting the TV's images")
    if err:
        return jsonify(ok=False, message=err)
    out = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        return jsonify(ok=False, message=(r.stderr or r.stdout or "failed").strip()[-300:])

    m = WIPE_COUNT.search(out)
    count = int(m.group(1)) if m else None
    if not confirmed:
        if count == 0:
            return jsonify(ok=True, count=0, message="The TV has no uploaded images to wipe.")
        return jsonify(ok=True, count=count, armed=True,
                       message=f"{count} uploaded image(s) on the TV.")
    tail = [l for l in out.splitlines() if l.startswith("Wiped") or l.startswith("Nothing to wipe")]
    return jsonify(ok=True, count=0,
                   message=tail[-1] if tail else "Wipe finished.")


@app.route("/favourite", methods=["POST"])
def favourite():
    st = _read_status()
    if not st.get("id") or not os.path.exists(fp.CURRENT_IMG):
        return jsonify(ok=False, message="Nothing on the TV to favourite yet.")
    os.makedirs(fp.FAVS_DIR, exist_ok=True)
    dest = os.path.join(fp.FAVS_DIR, st["id"].replace(":", "_") + ".jpg")
    try:
        import shutil; shutil.copy(fp.CURRENT_IMG, dest)
    except Exception as e:
        return jsonify(ok=False, message=f"Couldn't save favourite: {str(e)[:120]}")
    favs = fp._load_list(fp.FAVOURITES)
    if not any(x.get("id") == st["id"] for x in favs):
        favs.append({"id": st["id"], "title": st.get("title", ""), "artist": st.get("artist", ""),
                     "url": st.get("url", ""), "source": st.get("source", ""), "file": dest})
        fp._save_list(fp.FAVOURITES, favs)
    return jsonify(ok=True, message="♥ Added to favourites — it'll turn up more often.")

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Frame Machine</title>
<style>
 :root{--bg:#1c1c1e;--panel:#262629;--ink:#ece9e2;--sub:#a8a49b;--line:#3a3a3d;--accent:#c9a24a}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--ink);
   font:16px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:24px}
 .wrap{max-width:640px;margin:0 auto}
 h1{font-weight:700;font-size:24px;margin:0 0 4px} .muted{color:var(--sub);margin:0 0 24px;font-size:14px}
 .card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:16px}
 label.f{display:block;font-weight:600;margin:0 0 8px} .sub{color:var(--sub);font-size:13px;font-weight:400}
 .seg{display:flex;gap:8px;flex-wrap:wrap} .seg button{flex:1;min-width:90px;background:#303033;color:var(--ink);
   border:1px solid var(--line);border-radius:10px;padding:10px;cursor:pointer;font-size:14px}
 .seg button.on{background:var(--accent);color:#1c1c1e;border-color:var(--accent);font-weight:600}
 select,input[type=time]{width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);
   border-radius:10px;padding:10px;font-size:15px}
 .row{display:flex;gap:14px;flex-wrap:wrap} .row>div{flex:1;min-width:160px}
 .chk{display:flex;align-items:center;gap:10px;cursor:pointer} .chk input{width:20px;height:20px}
 .typegrid{display:grid;grid-template-columns:1fr 1fr;gap:8px 14px;margin-top:12px;
   padding-top:12px;border-top:1px solid var(--line)} .typegrid.hidden{display:none}
 .tk input{width:18px;height:18px} .tk span{font-size:14px}
 .voicerow{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;
   padding:7px 0;border-bottom:1px solid var(--line)}
 .voicerow .vname{font-size:14px}
 .lvl{display:flex;gap:4px} .lvl button{background:#303033;color:var(--sub);border:1px solid var(--line);
   border-radius:8px;padding:5px 9px;font-size:12px;cursor:pointer}
 .lvl button.on{background:var(--accent);color:#1c1c1e;border-color:var(--accent);font-weight:600}
 .actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:4px}
 .actions button{flex:1;min-width:130px;border-radius:10px;padding:13px;font-size:15px;font-weight:600;cursor:pointer;border:1px solid var(--line)}
 #save{background:#303033;color:var(--ink)} #prev{background:#303033;color:var(--ink)}
 #now{background:var(--accent);color:#1c1c1e;border-color:var(--accent)}
 #status{min-height:20px;margin:12px 2px;color:var(--sub);font-size:14px}
 .spin{display:inline-block;width:1em;height:1em;border:2px solid currentColor;border-right-color:transparent;
   border-radius:50%;animation:spin .7s linear infinite;vertical-align:-2px;margin-right:7px;opacity:.85}
 @keyframes spin{to{transform:rotate(360deg)}}
 button:disabled{opacity:.7;cursor:progress}
 img#pv{width:100%;border-radius:12px;margin-top:12px;display:none;border:1px solid var(--line)}
 img.calpv{width:100%;border-radius:12px;margin-top:12px;display:none;border:1px solid var(--line)}
 input.txt{width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:15px}
 .calrow{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;
   padding:8px 0;border-bottom:1px solid var(--line)} .calrow .vname{font-size:14px}
 .calrow select{width:auto;padding:7px 8px;font-size:13px}
 #calbdays{max-height:340px;overflow-y:auto;border:1px solid var(--line);border-radius:10px;padding:2px 12px;margin-top:8px}
 #calbdays .chk{padding:7px 0;border-bottom:1px solid var(--line);font-size:14px} #calbdays .chk:last-child{border-bottom:0}
 .bdaybtns{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
 .bdaybtns button{background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font-size:13px;cursor:pointer}
 .bdaybtns button:disabled{opacity:.45;cursor:default}
 details summary{cursor:pointer;color:var(--sub)} details input{margin-top:8px}
 .nowrow{display:flex;gap:16px;align-items:flex-start}
 #cur{width:190px;border-radius:8px;border:1px solid var(--line);display:none}
 @media(max-width:520px){.nowrow{flex-direction:column}#cur{width:100%}}
</style></head><body><div class="wrap">
<h1>The Frame Machine</h1>
<p class="muted">Choose what your Frame shows, and when it changes.</p>
<div id="filewarn" style="display:none;background:#5a2d2d;border:1px solid #8a4a4a;color:#f3d6d6;padding:12px 14px;border-radius:10px;margin-bottom:16px;font-size:14px">
 ⚠ Can't read the app's own files — the project folder looks evicted to <b>online-only</b>. In Finder, set the Dropbox/iCloud folder to <b>“Available offline”</b>, or scheduled changes will keep failing.</div>

<div class="actions" style="margin-bottom:10px">
 <button id="back" style="background:#303033;color:var(--ink)">◀ Back</button>
 <button id="fwd" style="background:#303033;color:var(--ink)">Forward ▶</button>
</div>
<div class="actions" style="margin-bottom:16px">
 <button id="nowtop" style="background:var(--accent);color:#1c1c1e;border-color:var(--accent)">Change the art now</button>
</div>

<div class="card" id="nowcard">
 <div class="nowrow">
  <img id="cur">
  <div style="flex:1;min-width:0">
   <div class="sub" id="laststatus">Loading…</div>
   <div id="nowtitle" style="font-weight:600;margin-top:4px"></div>
   <div class="sub" id="nowmeta"></div>
   <div id="nowdetails" style="margin-top:8px;font-size:13px;line-height:1.5"></div>
   <div id="nowcaption" style="margin-top:10px;font-style:italic;font-size:14px;color:var(--ink);display:none"></div>
   <div class="sub" id="nowstyle" style="margin-top:8px"></div>
   <a id="nowlink" href="#" target="_blank" style="display:none;font-size:13px;color:var(--accent)">View at the museum ↗</a>
   <div class="actions" style="margin-top:12px">
    <button id="fav" style="background:#303033;color:var(--ink)">♥ Favourite</button>
    <button id="pin" style="background:#303033;color:var(--ink)">Stop this from changing</button>
    <button id="ban" style="background:#303033;color:var(--ink)">Never show again</button>
    <button id="dropvoice" style="background:#303033;color:var(--ink);display:none">Drop this voice</button>
    <button id="stopwatch" style="background:#303033;color:var(--ink);display:none">Stop waiting</button>
   </div>
  </div>
 </div>
</div>

<div class="card">
 <label class="f">Screen fit <span class="sub">— how the art sits on the screen</span></label>
 <select id="fill">
   <option value="off">Any shape — shown whole on the backdrop</option>
   <option value="smart">Smart — fill the screen when it fits (trim up to 20%), otherwise on the backdrop</option>
   <option value="0.1">Fill the screen — only near-perfect fits (trim up to 10%)</option>
   <option value="0.2">Fill the screen — close enough (trim up to 20%)</option>
   <option value="0.3">Fill the screen — be generous (trim up to 30%)</option>
   <option value="1">Fill the screen — always, cropping whatever it takes</option>
 </select>
 <p class="sub" id="fillhint" style="margin-top:8px"></p>
 <label class="chk" style="margin-top:14px"><input type="checkbox" id="placard">
   <span>Museum label <span class="sub">— artist, title &amp; details beside the art (off = just the artwork, no captions)</span></span></label>
 <div id="captionopts">
   <label class="f" style="margin-top:16px">Caption <span class="sub">— the story under each piece</span></label>
   <div class="seg" id="description">
     <button data-v="off">None</button>
     <button data-v="real">Real caption</button>
     <button data-v="made-up">Made-up tale</button>
   </div>
   <div id="tonerow" style="margin-top:14px"><label class="f">Made-up voice(s) <span class="sub">— one is picked each time; set how often each turns up</span></label>
     <div id="tonegrid" style="margin-top:4px">
       {% for t in tones %}<div class="voicerow" data-tone="{{t}}"><span class="vname">{{t|capitalize}}</span>
         <div class="lvl"><button data-w="0">Off</button><button data-w="0.35">Rarely</button><button data-w="1">Normal</button><button data-w="2.5">Often</button></div>
       </div>{% endfor %}
     </div></div>
   <label class="chk" style="margin-top:14px"><input type="checkbox" id="qr">
     <span>Show a QR code <span class="sub">— links to the real museum page for this piece</span></span></label>
 </div>
</div>

<div class="card">
 <label class="f">Source <span class="sub">— where the art comes from</span></label>
 <select id="source">
   <optgroup label="Modern">
     <option value="modern">Modern mix — Wikimedia, NASA &amp; Unsplash, a random pick each time</option>
     <option value="wikimedia">Wikimedia Commons featured pictures — landscapes, nature, cities</option>
     <option value="nasa">NASA — space and Earth from orbit</option>
     <option value="unsplash">Unsplash — curated photography (needs a free key, below)</option>
     <option value="aerial">Apple TV aerials — stills from Apple's screen-saver films (needs ffmpeg; not in the mixes)</option>
   </optgroup>
   <optgroup label="Museums (public domain, so mostly pre-1929)">
     <option value="met">The Met</option>
     <option value="cleveland">Cleveland Museum of Art</option>
     <option value="any">Either museum</option>
   </optgroup>
   <option value="everything">Everything — museums and modern, a random pick each time</option>
   <option value="favourites">Favourites only — just the pieces you've ♥'d, in turn</option>
 </select>
 <div id="unsplashrow" style="margin-top:12px">
   <label class="f" style="font-weight:400">Unsplash access key <span class="sub" id="unsplashstate">— {{ 'saved ✓ (type a new one to replace it)' if has_unsplash else 'not set: Unsplash is skipped in the mixes until you add one' }}</span></label>
   <input type="password" id="unsplash_key" placeholder="free from unsplash.com/developers → New Application → Access Key" autocomplete="off" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 </div>
 <label class="f" style="margin-top:16px">Leave out pictures of… <span class="sub">— modern sources only; comma-separated</span></label>
 <input type="text" id="exclude_terms" placeholder="church, temple, protest… — leave blank to allow anything" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 <label class="f" style="margin-top:16px">Museum content <span class="sub">— genre, when a museum is the source</span></label>
 <select id="content">
   <option value="museum">Whole museum — a random surprise</option>
   <option value="cycle">Genre cycle — a different style each day</option>
   <option value="impressionist">Impressionist</option>
   <option value="ukiyo-e">Japanese woodblock (ukiyo-e)</option>
   <option value="old-masters">Old Masters</option>
   <option value="landscape">Landscapes</option>
   <option value="mix">Mixed classics</option>
 </select>
 <label class="f" style="margin-top:16px">Only show art of… <span class="sub">— optional; combines with season/holidays (e.g. cats at Christmas → Christmas cats)</span></label>
 <input type="text" id="subject" placeholder="cats, dogs, dragons… — leave blank for none" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 <label class="f" style="margin-top:16px">How often to spice things up <span class="sub">— museum sources only; each rolls its own dice per change</span></label>
 <div class="voicerow chancerow" id="seasonal" data-w="0">
   <span class="vname">Match the season <span class="sub">— snow, blossom, harvest…</span></span>
   <div class="lvl"><button data-w="0">Never</button><button data-w="0.2">Rarely</button><button data-w="0.5">Sometimes</button><button data-w="1">Always</button></div>
 </div>
 <div class="voicerow chancerow" id="holidays" data-w="0">
   <span class="vname">Celebrate holidays <span class="sub">— spooky at Halloween, nativity at Christmas…</span></span>
   <div class="lvl"><button data-w="0">Never</button><button data-w="0.2">Rarely</button><button data-w="0.5">Sometimes</button><button data-w="1">Always</button></div>
 </div>
 <div class="voicerow chancerow" id="weather" data-w="0">
   <span class="vname">Match today's weather <span class="sub">— rain, snow or sunshine, from your forecast</span></span>
   <div class="lvl"><button data-w="0">Never</button><button data-w="0.2">Rarely</button><button data-w="0.5">Sometimes</button><button data-w="1">Always</button></div>
 </div>
 <div class="voicerow chancerow" id="on_this_day" data-w="0">
   <span class="vname">On this day <span class="sub">— a historical event from today's date</span></span>
   <div class="lvl"><button data-w="0">Never</button><button data-w="0.2">Rarely</button><button data-w="0.5">Sometimes</button><button data-w="1">Always</button></div>
 </div>
 <div class="voicerow chancerow" id="googly" data-w="0">
   <span class="vname">Googly eyes <span class="sub">— cartoon eyes on any faces, just for fun</span></span>
   <div class="lvl"><button data-w="0">Never</button><button data-w="0.2">Rarely</button><button data-w="0.5">Sometimes</button><button data-w="1">Always</button></div>
 </div>
 <div id="googlystrictrow" style="display:none;margin:6px 0 10px 12px">
   <label class="f" style="font-weight:400">Face detection fussiness <span class="sub">— slide right if eyes keep landing on things that aren't faces</span></label>
   <input type="range" id="googly_strict" min="0" max="100" step="5" style="width:100%;accent-color:var(--accent);margin-top:6px">
   <div class="sub" style="display:flex;justify-content:space-between;margin-top:2px">
     <span>Anything face-ish</span><span id="strictword" style="color:var(--ink)"></span><span>Only clear faces</span></div>
 </div>
 <label class="chk" style="margin-top:14px"><input type="checkbox" id="all_types">
   <span>All object types <span class="sub">— everything the museum has</span></span></label>
 <div id="typegrid" class="typegrid">
   {% for t in types %}<label class="chk tk"><input type="checkbox" class="tcheck" data-type="{{t}}"><span>{{t}}</span></label>{% endfor %}
 </div>
</div>

<div class="card">
 <label class="f">Change the art…</label>
 <div class="row" style="align-items:flex-end">
   <div style="flex:0 0 84px"><input type="number" id="every" min="1" step="1" value="1"
     style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px"></div>
   <div style="flex:0 0 130px"><select id="every_unit">
     <option value="minutes">minutes</option><option value="hours">hours</option><option value="days">days</option>
   </select></div>
   <div id="attimewrap"><label class="f" style="font-weight:400;color:var(--sub)">at</label><input type="time" id="time"></div>
 </div>
 <p class="sub" id="schedhint" style="margin-top:8px"></p>
 <div class="row" style="margin-top:14px">
   <div><label class="f">Backdrop <span class="sub">— behind pieces that don't fill the screen</span></label>
     <select id="mat"><option value="blur">Blurred copy of the art</option>
       <option value="off_white">Off-white mat</option><option value="linen">Linen mat</option>
       <option value="charcoal">Charcoal mat</option><option value="black">Black mat</option></select></div>
 </div>
</div>

<div class="card" id="calcard">
 <label class="chk"><input type="checkbox" id="calendar_enabled">
   <span><b>Family calendar</b> <span class="sub">— the family's week drawn over the art, read from the Calendar app on this Mac</span></span></label>
 <div id="calopts" style="display:none">
  <label class="f" style="margin-top:16px">Household <span class="sub">— a name in an event's title gives it that person's colour; other names for someone go in brackets</span></label>
  <input type="text" id="cal_people" class="txt" placeholder="e.g. Sam, Alex (Al), Riley, Mia">
  <label class="f" style="margin-top:16px">Calendars <span class="sub">— off, every event, or one line a day (“Alex at work 08:00 to 14:30”)</span></label>
  <div id="callist" class="sub">Loading…</div>
  <div id="calbdaywrap" style="display:none">
   <label class="f" style="margin-top:16px">Birthdays <span class="sub">— everyone in Contacts with a birth date; untick the ones to keep off the wall</span></label>
   <div id="calbdaynote" class="sub"></div>
   <div class="bdaybtns"><button type="button" id="calbdaycalled">Only people I've phoned</button><button type="button" id="calbdayall">Everyone</button><button type="button" id="calbdaynone">No one</button></div>
   <div id="calbdays"></div>
  </div>
  <label class="f" style="margin-top:16px">Keep off the wall <span class="sub">— events whose titles contain any of these, comma-separated</span></label>
  <input type="text" id="cal_keep_off" class="txt" placeholder="surprise, secret">
  <label class="f" style="margin-top:16px">Through the day</label>
  <div class="row">
   <div><label class="sub">Today in detail from (blank: none)</label><input type="time" id="cal_t_morning"></div>
   <div><label class="sub">Week and month from</label><input type="time" id="cal_t_day"></div>
   <div><label class="sub">Art only from</label><input type="time" id="cal_t_art"></div>
  </div>
  <label class="chk" style="margin-top:12px"><input type="checkbox" id="calendar_weekend_morning"><span>Today in detail on weekends too</span></label>
  <label class="chk" style="margin-top:8px"><input type="checkbox" id="calendar_weather"><span>Weather on the morning layout</span></label>
  <label class="chk" style="margin-top:8px"><input type="checkbox" id="cal_claude"><span>Short labels by Claude
    <span class="sub">— sends event titles and calendar names (nothing else) to Anthropic, once per new title; uses the same key as the made-up captions</span></span></label>
  <div class="actions" style="margin-top:14px"><button id="calprev" style="background:#303033;color:var(--ink)">Preview the calendar</button></div>
  <img id="calpv1" class="calpv" alt="Calendar preview, first picture"><img id="calpv2" class="calpv" alt="Calendar preview, second picture">
 </div>
</div>

<div class="actions">
 <button id="save">Save settings</button>
 <button id="prev">Preview</button>
 <button id="now">Change the art now</button>
</div>
<div id="status"></div>
<img id="pv">

<div class="card"><details><summary>Recent history</summary>
 <div id="historylist" class="sub" style="margin-top:10px">Loading…</div>
</details></div>

<div class="card" style="margin-top:16px"><details><summary>Advanced</summary>
 <label class="f" style="margin-top:12px">TV wireless MAC address</label>
 <input type="text" id="mac" placeholder="AA:BB:CC:DD:EE:FF" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 <p class="sub" style="margin-top:8px">Found on the TV under About This TV, or your router. Needed to find and control the Frame.</p>
 <label class="f" style="margin-top:16px">Phone alerts — ntfy topic</label>
 <input type="text" id="ntfy_topic" placeholder="e.g. my-frame-alerts-8b3" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 <p class="sub" style="margin-top:8px">Pick any hard-to-guess word, then subscribe to it in the free <b>ntfy</b> app to get a push if a run ever fails. Leave blank for none.</p>
 <label class="chk" style="margin-top:16px"><input type="checkbox" id="watch_on_fail">
   <span>Keep trying if the TV is asleep or in use <span class="sub">— if a change can't happen right now (TV asleep, or someone's watching it), keep watching in the background and push once it's free</span></span></label>
 <label class="f" style="margin-top:16px">Hemisphere <span class="sub">— for “Match the season”</span></label>
 <select id="hemisphere"><option value="north">Northern</option><option value="south">Southern</option></select>
 <label class="f" style="margin-top:16px">Location <span class="sub">— for “Match today's weather”</span></label>
 <div class="row">
   <div><input type="number" step="any" id="latitude" placeholder="latitude" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px"></div>
   <div><input type="number" step="any" id="longitude" placeholder="longitude" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px"></div>
 </div>
 <p class="sub" style="margin-top:8px">Leave blank to auto-detect from your internet connection. Set them for a precise local forecast.</p>
 <label class="f" style="margin-top:16px">Wipe the TV <span class="sub">— remove every image this app has uploaded</span></label>
 <button id="wipe" style="width:100%;margin-top:8px;padding:13px;border-radius:10px;font-size:15px;font-weight:600;cursor:pointer;border:1px solid #8a4a4a;background:#5a2d2d;color:#f3d6d6">Wipe all uploaded images from the TV</button>
 <p class="sub" id="wipehint" style="margin-top:8px">Deletes the art this app has put on the Frame. Samsung's own built-in art is left alone. This can't be undone — your saved favourites and history stay on this machine, so you can put them back.</p>
 <label class="f" style="margin-top:16px">Panel password</label>
 <input type="password" id="password" placeholder="leave blank to keep current" autocomplete="new-password" style="width:100%;background:#303033;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px">
 <p class="sub" style="margin-top:8px">Requires a login to open this panel. Blank leaves it unchanged; to remove it, clear it in config.json.</p>
</details></div>
</div>

<script>
const cfg = {{ cfg|tojson }};
const $ = id => document.getElementById(id);
const el = {content:$('content'), source:$('source'), all_types:$('all_types'), typegrid:$('typegrid'),
  placard:$('placard'), captionopts:$('captionopts'), qr:$('qr'), tonerow:$('tonerow'),
  seasonal:$('seasonal'), holidays:$('holidays'), subject:$('subject'), hemisphere:$('hemisphere'),
  weather:$('weather'), on_this_day:$('on_this_day'), googly:$('googly'),
  googly_strict:$('googly_strict'), googlystrictrow:$('googlystrictrow'), strictword:$('strictword'),
  latitude:$('latitude'), longitude:$('longitude'),
  ntfy_topic:$('ntfy_topic'), password:$('password'), watch_on_fail:$('watch_on_fail'),
  every:$('every'), every_unit:$('every_unit'), attimewrap:$('attimewrap'), schedhint:$('schedhint'),
  time:$('time'), mat:$('mat'), fill:$('fill'), fillhint:$('fillhint'), mac:$('mac'), status:$('status'), pv:$('pv'),
  save:$('save'), prev:$('prev'), now:$('now'), historylist:$('historylist'),
  cur:$('cur'), laststatus:$('laststatus'), nowtitle:$('nowtitle'), nowmeta:$('nowmeta'),
  nowdetails:$('nowdetails'), nowcaption:$('nowcaption'), nowlink:$('nowlink'),
  nowstyle:$('nowstyle'), dropvoice:$('dropvoice'), stopwatch:$('stopwatch'), filewarn:$('filewarn'),
  pin:$('pin'), ban:$('ban'), fav:$('fav'), nowtop:$('nowtop'), back:$('back'), fwd:$('fwd'),
  wipe:$('wipe'), wipehint:$('wipehint')};
function setSeg(val){document.querySelectorAll('#description button').forEach(b=>b.classList.toggle('on',b.dataset.v===val));
  el.tonerow.style.display = (val==='made-up') ? 'block' : 'none';}
document.querySelectorAll('#description button').forEach(b=>b.onclick=()=>setSeg(b.dataset.v));
function syncPlacard(){el.captionopts.style.display = el.placard.checked ? 'block' : 'none';
  if(typeof syncFill==='function') syncFill();}   // the label reintroduces a border in fill mode
el.placard.onchange=syncPlacard;
function syncTypes(){el.typegrid.classList.toggle('hidden', el.all_types.checked);}
el.all_types.onchange=syncTypes;
// hydrate from config
setSeg(cfg.description);
el.content.value=cfg.content; el.all_types.checked=!!cfg.all_types;
// schedule: any interval (every N minutes/hours/days), with legacy `frequency` fallback
const LEGACY={daily:[1,'days'],'twice-daily':[12,'hours'],'every-8h':[8,'hours'],'every-6h':[6,'hours']};
let _ev=cfg.every, _eu=cfg.every_unit;
if(!_ev){const m=LEGACY[cfg.frequency||'daily']||[1,'days']; _ev=m[0]; _eu=m[1];}
el.every.value=_ev; el.every_unit.value=_eu||'days';
function syncSched(){const n=Math.max(1,parseInt(el.every.value)||1), u=el.every_unit.value;
  const daily=(n===1&&u==='days');
  el.attimewrap.style.display=daily?'block':'none';
  el.schedhint.textContent=daily?('Once a day at '+(el.time.value||'07:30')+'.')
    :('Every '+n+' '+(n===1?u.slice(0,-1):u)+', around the clock.');}
el.every.oninput=syncSched; el.every_unit.onchange=syncSched;
el.time.value=cfg.time; el.mat.value=cfg.mat; el.mac.value=cfg.mac||''; el.qr.checked=cfg.qr!==false;
el.time.oninput=syncSched; syncSched();
el.source.value=cfg.source||'modern'; el.ntfy_topic.value=cfg.ntfy_topic||'';
el.hemisphere.value=cfg.hemisphere||'north'; el.subject.value=cfg.subject||'';
$('exclude_terms').value=(Array.isArray(cfg.exclude_terms)?cfg.exclude_terms:[]).join(', ');
el.watch_on_fail.checked=cfg.watch_on_fail!==false;
el.latitude.value=(cfg.latitude!=null?cfg.latitude:''); el.longitude.value=(cfg.longitude!=null?cfg.longitude:'');
el.placard.checked=cfg.placard!==false;
// per-voice frequency levels (Off/Rarely/Normal/Often -> weight 0/0.35/1/2.5)
const LVLS=[0,0.35,1,2.5];
function setVoice(row,w){row.dataset.w=w;row.querySelectorAll('.lvl button').forEach(b=>b.classList.toggle('on',parseFloat(b.dataset.w)===w));}
function voiceRow(t){return document.querySelector('.voicerow[data-tone="'+t+'"]');}
(function(){const tset=new Set(Array.isArray(cfg.tone)?cfg.tone:[cfg.tone||'whimsical']);
  const tw=cfg.tone_weights||{};
  document.querySelectorAll('#tonegrid .voicerow').forEach(row=>{const t=row.dataset.tone;
    let w = tset.has(t) ? (t in tw ? LVLS.reduce((a,b)=>Math.abs(b-tw[t])<Math.abs(a-tw[t])?b:a) : 1) : 0;
    setVoice(row,w);
    row.querySelectorAll('.lvl button').forEach(b=>b.onclick=()=>setVoice(row,parseFloat(b.dataset.w)));
  });})();
// per-run "chance" rows: Never/Rarely/Sometimes/Always -> 0/0.2/0.5/1
const CH=[0,0.2,0.5,1];
[['seasonal',cfg.seasonal_chance,cfg.seasonal],['holidays',cfg.holidays_chance,cfg.holidays],
 ['weather',cfg.weather_chance,cfg.weather],['on_this_day',cfg.on_this_day_chance,cfg.on_this_day],
 ['googly',cfg.googly_chance,cfg.googly]].forEach(([id,ch,legacy])=>{
  const c = ch!=null?ch:(legacy?1:0); const row=$(id);
  setVoice(row,CH.reduce((a,b)=>Math.abs(b-c)<Math.abs(a-c)?b:a));
  row.querySelectorAll('.lvl button').forEach(b=>b.onclick=()=>{setVoice(row,parseFloat(b.dataset.w));syncGoogly();});
});
// googly face-detection fussiness slider — only shown while googly eyes are in play
el.googly_strict.value=Math.round(100*(cfg.googly_strictness!=null?cfg.googly_strictness:0.5));
function syncGoogly(){
  el.googlystrictrow.style.display=parseFloat(el.googly.dataset.w||'0')>0?'block':'none';
  const v=parseInt(el.googly_strict.value);
  el.strictword.textContent=v<25?'anything goes':v<50?'relaxed':v<75?'balanced':'strict';}
el.googly_strict.oninput=syncGoogly; syncGoogly();
// screen fit: off, or a max-trim tolerance
(()=>{const tol=cfg.fill_tolerance!=null?cfg.fill_tolerance:0.2;
  el.fill.value=!cfg.fill?'off':cfg.fill_mat?'smart':['0.1','0.2','0.3','1'].reduce((a,b)=>Math.abs(b-tol)<Math.abs(a-tol)?b:a);})();
function syncFill(){const v=el.fill.value, on=v!=='off', always=(v==='1');
  let t;
  if(!on) t='Every piece is shown whole, centred on the backdrop.';
  else if(v==='smart') t='Screen-shaped pieces fill the screen edge to edge, trimmed where they have '
    +'the least detail; anything else (portraits, panoramas, odd shapes) is shown whole on the backdrop '
    +'(a blurred copy of itself, or a mat colour). Nothing is skipped for its shape.';
  else if(always) t='Never skips a piece for its shape — edges are trimmed (keeping the most detailed part) until it fits. '
    +'A portrait painting becomes a horizontal slice of itself (a tall 2:3 canvas loses about 62% '
    +'of its area), so expect cropped-off heads on some pieces.';
  else t='Skips anything that would need more trimming than that, so only wide, screen-shaped pieces '
    +'get picked; the trim keeps the most detailed part.';
  if(on&&el.placard.checked) t+=' The museum label is on, so the art fills only the space beside it '
    +'and the mat colour still shows around the label — turn the label off for true edge to edge.';
  if(on) t+=' Low-resolution scans are still skipped, however it is set, rather than being enlarged.';
  el.fillhint.textContent=t;}
el.fill.onchange=syncFill;
syncPlacard();
syncFill();
const chosen=new Set(cfg.types||[]);
document.querySelectorAll('.tcheck').forEach(c=>c.checked=chosen.has(c.dataset.type));
syncTypes();
function collect(){return {description:document.querySelector('#description button.on').dataset.v,
  content:el.content.value, source:el.source.value, all_types:el.all_types.checked,
  types:[...document.querySelectorAll('.tcheck')].filter(c=>c.checked).map(c=>c.dataset.type),
  qr:el.qr.checked, placard:el.placard.checked,
  tone:[...document.querySelectorAll('#tonegrid .voicerow')].filter(r=>parseFloat(r.dataset.w)>0).map(r=>r.dataset.tone),
  tone_weights:Object.fromEntries([...document.querySelectorAll('#tonegrid .voicerow')].filter(r=>parseFloat(r.dataset.w)>0).map(r=>[r.dataset.tone,parseFloat(r.dataset.w)])),
  subject:el.subject.value.trim(),
  exclude_terms:$('exclude_terms').value.split(',').map(x=>x.trim()).filter(Boolean),
  seasonal_chance:parseFloat(el.seasonal.dataset.w||'0'), holidays_chance:parseFloat(el.holidays.dataset.w||'0'),
  weather_chance:parseFloat(el.weather.dataset.w||'0'), on_this_day_chance:parseFloat(el.on_this_day.dataset.w||'0'),
  googly_chance:parseFloat(el.googly.dataset.w||'0'),
  googly_strictness:parseInt(el.googly_strict.value)/100,
  latitude:el.latitude.value.trim()===''?null:parseFloat(el.latitude.value),
  longitude:el.longitude.value.trim()===''?null:parseFloat(el.longitude.value),
  hemisphere:el.hemisphere.value, watch_on_fail:el.watch_on_fail.checked,
  ntfy_topic:el.ntfy_topic.value.trim(), password:el.password.value,
  unsplash_key:$('unsplash_key').value.trim(),
  every:Math.max(1,parseInt(el.every.value)||1), every_unit:el.every_unit.value, time:el.time.value, mat:el.mat.value,
  fill:el.fill.value!=='off', fill_mat:el.fill.value==='smart',
  fill_tolerance:el.fill.value==='off'?(cfg.fill_tolerance!=null?cfg.fill_tolerance:0.2):el.fill.value==='smart'?0.2:parseFloat(el.fill.value),
  mac:el.mac.value.trim(), replace:true, ...calCollect()};}
// ---------- family calendar ----------
const PALETTE=['#6FA8E8','#F0A04B','#5CC08A','#B994E3','#E57F86','#7FD1C7'];
const calSettings=Object.assign({}, cfg.calendar_settings||{});
function calPeopleText(){return (cfg.calendar_people||[]).map(p=>p.name+((p.aliases||[]).length?' ('+p.aliases.join(', ')+')':'')).join(', ');}
function calPeople(){const old=Object.fromEntries((cfg.calendar_people||[]).map(p=>[p.name,p.colour]));
  return $('cal_people').value.split(/,(?![^()]*\\))/).map(x=>x.trim()).filter(Boolean).map((x,i)=>{
    const m=x.match(/^([^()]+?)\\s*(?:\\(([^)]*)\\))?$/)||[null,x,''];
    const name=m[1].trim(), aliases=(m[2]||'').split(',').map(a=>a.trim()).filter(Boolean);
    return {key:name,name,aliases,colour:old[name]||PALETTE[i%PALETTE.length]};});}
function calSchedule(){return [...($('cal_t_morning').value?[{at:$('cal_t_morning').value,layout:'morning'}]:[]),
  {at:$('cal_t_day').value||'08:30',layout:'day'},{at:$('cal_t_art').value||'21:00',layout:'art'}];}
function calCollect(){
  document.querySelectorAll('.calrow').forEach(r=>{const n=r.dataset.cal;
    calSettings[n]={show:r.querySelector('.calshow').value, person:r.querySelector('.calwho').value||undefined};});
  return {calendar_enabled:$('calendar_enabled').checked, calendar_people:calPeople(),
    calendar_settings:calSettings,
    calendar_keep_off:$('cal_keep_off').value.split(',').map(x=>x.trim()).filter(Boolean),
    calendar_birthday_hide:bdayHidden(),
    calendar_schedule:calSchedule(), calendar_weekend_morning:$('calendar_weekend_morning').checked,
    calendar_weather:$('calendar_weather').checked, calendar_labels:$('cal_claude').checked?'claude':'off'};}
function calRows(names){const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const people=calPeople();
  $('callist').innerHTML=names.length?names.map(n=>{const s=calSettings[n]||{};
    const show=s.show||'all', who=s.person||'';
    return '<div class="calrow" data-cal="'+esc(n)+'"><span class="vname">'+esc(n)+'</span><span style="display:flex;gap:6px">'
      +'<select class="calshow" aria-label="How to show '+esc(n)+'">'
      +[['all','Every event'],['line','One line a day'],['off','Off']].map(([v,t])=>'<option value="'+v+'"'+(v===show?' selected':'')+'>'+t+'</option>').join('')
      +'</select><select class="calwho" aria-label="Whose calendar is '+esc(n)+'"><option value="">Anyone</option>'
      +people.map(p=>'<option value="'+esc(p.key)+'"'+(p.key===who?' selected':'')+'>'+esc(p.name)+'</option>').join('')
      +'</select></span></div>';}).join(''):'No calendars found. On a Mac, run <code>python3 frame_push.py --calendar-check</code> once in Terminal to allow calendar access.';}
// Birthdays: Contacts puts everyone with a birth date on the Birthdays calendar. Each person
// gets a tick; the unticked names are saved as calendar_birthday_hide.
const bdayKey=n=>String(n).replace(/’/g,"'").toLowerCase().split(' ').filter(Boolean).join(' ');
let bdayPeople=[], bdayLoaded=false, bdayScan='';
function bdayBoxes(){return [...document.querySelectorAll('#calbdays input')];}
function bdayHidden(){            // the unticked people, and anyone hidden before who isn't listed now
  if(!bdayLoaded) return cfg.calendar_birthday_hide||[];
  const listed=new Set(bdayPeople.map(p=>bdayKey(p.name)));
  return bdayBoxes().filter(i=>!i.checked).map(i=>i.dataset.name)
    .concat((cfg.calendar_birthday_hide||[]).filter(n=>!listed.has(bdayKey(n))));}
function bdayCount(){const b=bdayBoxes();
  $('calbdaynote').innerHTML=b.filter(i=>i.checked).length+' of '+b.length+' on the wall. '+bdayScan;}
function bdayRows(j){const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const day=(d,y)=>{const x=new Date(d+'T12:00'); return isNaN(x)?'':x.toLocaleDateString(undefined,y?{day:'numeric',month:'short',year:'numeric'}:{day:'numeric',month:'short'});};
  bdayPeople=j.birthdays||[]; bdayLoaded=!!j.ok;
  $('calbdaywrap').style.display=bdayPeople.length?'block':'none';
  const hide=new Set((cfg.calendar_birthday_hide||[]).map(bdayKey));
  $('calbdays').innerHTML=bdayPeople.map(p=>'<label class="chk"><input type="checkbox" data-name="'+esc(p.name)+'"'
    +(p.calls?' data-called="1"':'')+(hide.has(bdayKey(p.name))?'':' checked')+'><span>'+esc(p.name)
    +' <span class="sub">'+day(p.date)+(p.calls?' · '+p.calls+(p.calls==1?' call':' calls')+', last '+day(p.last,1):'')
    +'</span></span></label>').join('');
  $('calbdaycalled').disabled=!j.calls_scanned;
  bdayScan=j.calls_scanned?'Phone calls looked up '+day(String(j.calls_scanned).slice(0,10),1)+'.'
    :'To tick only the people you have phoned lately, run <code>python3 frame_push.py --birthday-scan</code> on this Mac first.';
  bdayCount();}
$('calbdays').onchange=bdayCount;
const bdaySet=f=>{bdayBoxes().forEach(i=>{i.checked=f(i);}); bdayCount();};
$('calbdaycalled').onclick=()=>bdaySet(i=>!!i.dataset.called);
$('calbdayall').onclick=()=>bdaySet(()=>true); $('calbdaynone').onclick=()=>bdaySet(()=>false);
let calNames=[];
async function loadCalendars(){try{const j=await (await fetch('/calendars')).json();
  calNames=j.calendars||[]; calRows(calNames); bdayRows(j);
  if(!j.ok&&j.message) $('callist').innerHTML+='<br>'+j.message.replace(/</g,'&lt;');}
  catch(e){$('callist').textContent='Couldn\\'t read the calendars: '+e;}}
function syncCal(){$('calopts').style.display=$('calendar_enabled').checked?'block':'none';
  if($('calendar_enabled').checked&&!calNames.length) loadCalendars();}
$('calendar_enabled').checked=!!cfg.calendar_enabled; $('calendar_enabled').onchange=syncCal;
$('cal_people').value=calPeopleText();
$('cal_people').onchange=()=>{calCollect(); calRows(calNames);};
$('cal_keep_off').value=(cfg.calendar_keep_off||[]).join(', ');
(()=>{const sch=Object.fromEntries((cfg.calendar_schedule||[]).map(x=>[x.layout,x.at]));
  $('cal_t_morning').value=sch.morning||''; $('cal_t_day').value=sch.day||'08:30'; $('cal_t_art').value=sch.art||'21:00';})();
$('calendar_weekend_morning').checked=!!cfg.calendar_weekend_morning;
$('calendar_weather').checked=cfg.calendar_weather!==false;
$('cal_claude').checked=(cfg.calendar_labels||'claude')==='claude';
syncCal();
$('calprev').onclick=async()=>{const b=$('calprev'),o=b.innerHTML; b.disabled=true;
  b.innerHTML='<span class="spin"></span>Drawing…'; el.status.textContent='Drawing the calendar (can take ~20s the first time)…';
  try{const j=await readJson(await fetch('/calendar-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(calCollect())}));
    el.status.textContent=j.message||'';
    (j.images||[]).forEach((src,i)=>{const im=$('calpv'+(i+1)); im.src=src; im.style.display='block';});}
  catch(e){el.status.textContent='Error: '+e;} b.disabled=false; b.innerHTML=o;};
async function readJson(r){try{return await r.json();}
  catch(e){return {ok:false,message:'The panel returned an error ('+r.status+') — check its log.'};}}
async function post(url,btn,label,working){el.status.textContent=label+'…';
  const old=btn.innerHTML; btn.disabled=true; btn.innerHTML='<span class="spin"></span>'+(working||'Working')+'…';
  try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(collect())});
    const j=await readJson(r); el.status.textContent=j.message||(j.ok?'Done.':'Something went wrong.');
    if(j.image){el.pv.src=j.image;el.pv.style.display='block';}
  }catch(e){el.status.textContent='Error: '+e;} btn.disabled=false;btn.innerHTML=old;}
el.save.onclick=()=>post('/save',el.save,'Saving','Saving');
el.prev.onclick=()=>post('/preview',el.prev,'Rendering a preview (can take ~20s)','Rendering');
el.now.onclick=async()=>{await post('/change-now',el.now,'Changing the art on your TV (can take a minute)','Changing');loadState();};
el.nowtop.onclick=async()=>{await post('/change-now',el.nowtop,'Changing the art on your TV (can take a minute)','Changing');loadState();};
async function nav(url,btn){el.status.textContent='Switching…';btn.disabled=true;const o=btn.innerHTML;
  btn.innerHTML='<span class="spin"></span>…';
  const j=await readJson(await fetch(url,{method:'POST'}));el.status.textContent=j.message;btn.disabled=false;btn.innerHTML=o;loadState();}
el.back.onclick=()=>nav('/back',el.back);
el.fwd.onclick=()=>nav('/forward',el.fwd);
async function loadState(){try{const j=await (await fetch('/state')).json(); const s=j.status||{};
  el.filewarn.style.display = (j.files_ok===false) ? 'block' : 'none';
  const waiting = j.watching || s.waiting;
  el.laststatus.textContent = waiting ? ('⏳ Waiting for the TV to be free (awake, not being watched) — will change the art automatically. '+(s.message||''))
    : (s.ok===false?'⚠ Last run failed: ':'Now showing · ')+(s.message||'');
  el.laststatus.style.color = waiting ? 'var(--accent)' : (s.ok===false ? '#e0704a' : 'var(--sub)');
  el.stopwatch.style.display = waiting ? 'inline-block' : 'none';
  el.nowtitle.textContent=s.title?(s.title+(s.artist?(' — '+s.artist):'')):'';
  el.nowmeta.textContent=[s.source,s.when&&s.when.replace('T',' ')].filter(Boolean).join(' · ');
  const esc=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const rows=[['Date',s.date],['Medium',s.medium],['Dimensions',s.dimensions],['Culture',s.culture],['Credit',s.credit]]
    .filter(([k,v])=>v);
  el.nowdetails.innerHTML=rows.map(([k,v])=>`<div><span style="opacity:.55">${k}:</span> ${esc(v)}</div>`).join('');
  el.nowcaption.textContent=s.caption||''; el.nowcaption.style.display=s.caption?'block':'none';
  if(s.url){el.nowlink.href=s.url;el.nowlink.style.display='inline-block';}else{el.nowlink.style.display='none';}
  const style=s.caption_style||'';
  el.nowstyle.textContent=style?('Made-up voice: '+style):'';
  el.dropvoice.textContent=style?('Drop “'+style+'” voice'):'Drop this voice';
  el.dropvoice.style.display=style?'inline-block':'none';
  if(j.has_image){el.cur.src='/current.jpg?t='+Date.now();el.cur.style.display='block';}
  el.pin.textContent=j.pinned?'Let it change again':'Stop this from changing'; el.pin.classList.toggle('on',j.pinned);
  el.historylist.innerHTML=(j.history&&j.history.length)? j.history.map(h=>{
    const title=esc(h.title||'?');
    const t=(h.url?`<a href="${esc(h.url)}" target="_blank" style="color:var(--ink)">${title}</a>`:title);
    return `<div style="padding:5px 0;border-bottom:1px solid var(--line)">${t} <span style="opacity:.6">— ${esc(h.source||'')} · ${esc((h.when||'').replace('T',' '))}</span></div>`;
  }).join('') : 'Nothing yet.';
}catch(e){}}
el.pin.onclick=async()=>{const j=await readJson(await fetch('/pin',{method:'POST'}));el.status.textContent=j.message;loadState();};
el.ban.onclick=async()=>{el.status.textContent='Finding a replacement…';const j=await readJson(await fetch('/ban',{method:'POST'}));el.status.textContent=j.message;loadState();};
el.fav.onclick=async()=>{const j=await readJson(await fetch('/favourite',{method:'POST'}));el.status.textContent=j.message;};
el.stopwatch.onclick=async()=>{const j=await readJson(await fetch('/stop-watch',{method:'POST'}));el.status.textContent=j.message;loadState();};
el.dropvoice.onclick=async()=>{const j=await readJson(await fetch('/drop-voice',{method:'POST'}));el.status.textContent=j.message;
  if(j.ok&&j.dropped){const row=voiceRow(j.dropped);if(row)setVoice(row,0);}
  loadState();};
// Wiping is destructive and irreversible, so the first tap only COUNTS: the button then
// names the number and arms for a few seconds, and nothing is deleted without a second tap.
(function(){const LABEL='Wipe all uploaded images from the TV'; let armed=0, timer=null;
  function disarm(){armed=0; clearTimeout(timer); el.wipe.textContent=LABEL;}
  el.wipe.onclick=async()=>{
    const confirm = armed && Date.now() < armed;
    el.wipe.disabled=true; const old=el.wipe.textContent;
    el.wipe.innerHTML='<span class="spin"></span>'+(confirm?'Wiping':'Checking')+'…';
    let j;
    try{ j = await readJson(await fetch('/wipe',{method:'POST',
        headers:{'Content-Type':'application/json'}, body:JSON.stringify({confirm})})); }
    catch(e){ j={ok:false,message:'Error: '+e}; }
    el.wipe.disabled=false; el.status.textContent=j.message||'';
    if(confirm || !j.ok || !j.armed){ disarm(); if(confirm) loadState(); return; }
    armed = Date.now()+8000;                      // a stale confirmation shouldn't stay live
    el.wipe.textContent='Delete '+j.count+' image(s)? Tap again to confirm';
    timer = setTimeout(disarm, 8000);
  };})();
loadState();
</script></body></html>"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="0.0.0.0")
    a = ap.parse_args()
    threading.Thread(target=_files_watchdog, daemon=True).start()   # alert if the folder gets evicted
    print(f"The Frame Machine control panel on http://{platform.node()}.local:{a.port}  (Ctrl-C to stop)")
    app.run(host=a.host, port=a.port)
