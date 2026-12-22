# Changelog

All notable changes to The Frame Machine are recorded here.
The format loosely follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Changed
- **A stuck check gives up.** The 15-minute calendar check now stops after five minutes if the
  TV accepts a connection and then says nothing. One such check sat for 76 minutes, and nothing
  else could reach the TV in that time. (2026-12-18)
- **Hangs up on the TV properly.** Every art connection is now closed as soon as a job is done
  with it, and only one is open at a time. The 2022 Frame's art service can stop answering
  until the TV is unplugged for 30 seconds; other owners report the same, and a library author
  puts it down to a memory leak in the TV. Changing the art less often should also help, since
  each change uploads the whole set again. (2026-12-17)
- **Fullscreen, modern pictures by default.** The default is now a *modern mix* —
  Wikimedia Commons featured pictures, NASA's image library and Unsplash — shown edge
  to edge: anything within 20% of the screen's shape is trimmed to fit, the rest sits
  on a blurred, dimmed copy of itself (new `blur` backdrop, `--mat blur`). The museum
  label is off by default. **An existing config is moved over once** (label off, smart
  fill on the blurred backdrop, and a museum source switched to the modern mix); pick a
  museum again in the panel to go back. (2026-11-09)
- **Modern sources ignore the season/holiday/weather/on-this-day modes.** Those were built
  for museum collections. With them at *Sometimes*, nearly every modern run searched a bias
  term instead of the curated scenery list: "grey sky" found a grim street photo and
  "1880 Zagreb earthquake" found nothing at NASA. Wikimedia, NASA and Unsplash now search
  their own terms, or your typed subject. Museums still use all four modes. (2026-11-09)
- **Screen-shaped pictures first.** Most Commons and NASA hits are portrait or square, so a
  modern run usually landed on the blurred backdrop. Candidates that fill the screen within
  the fill tolerance are now tried first; the backdrop is used only when none of them
  fits. (2026-11-09)
- **No NASA charts, diagrams or clean-room shots.** NASA hits titled as an illustration,
  graphic, infographic, diagram, chart, cutaway, schematic, artist's concept, map or
  labelled comparison are skipped, and so are ones whose description opens by calling them
  one ("This graphic compares…") or by describing engineers at work. A curated "Jupiter"
  search had picked a labelled Ceres cutaway, a four-panel mission graphic and a
  spacecraft in JPL's clean room. (2026-11-09)
- **White padding is trimmed.** Some NASA press images are a square picture padded with
  white to 16:9, which "filled" the screen with white bars. A flat near-white border is
  now cut off before the fit is judged, so the picture goes on the backdrop by its real
  shape. Black borders are kept. (2026-11-09)
- **NASA searches stay near the top of the results.** A run used a random page out of up
  to 100, and the deep pages of "Jupiter" or "Saturn" are wind-tunnel models, pool tests
  and team meetings. It now picks from the first 5 pages, where the science images
  are. (2026-11-09)

### Added
- **Pick whose birthdays reach the wall.** Contacts gives everyone with a birth date an event
  on the Birthdays calendar, so a long address book fills the wall with people you haven't
  seen in years. The panel's calendar card now lists those people with a tick each; untick
  someone and their birthday stays off (a party you typed into a family calendar always
  shows). On a Mac, `python3 frame_push.py --birthday-scan` looks up which of them you've
  spoken to on the phone in the past two years, from the Mac's own call history, and the
  list's "Only people I've phoned" button ticks just those. Nothing leaves the computer;
  the scan needs Full Disk Access for whatever runs it. (2026-12-22)
- **Restarts a TV whose art service has stopped.** The 2022 Frame can stop accepting new
  pictures while the rest of the TV works, and until now only unplugging it helped. With the
  TV's *IP Remote* setting on (Settings > All Settings > Connection > Network > Expert Settings),
  run `python3 frame_push.py --pair-ip-remote` once and press Allow on the TV, then set
  `"restart_when_stuck": true` in the config. When two calendar checks in a row find the art
  service silent, the TV is restarted and put straight back in Art Mode: only while art is on
  the screen (never while someone is watching), only inside the stay-on hours, and at most
  three times a day. Each one is a `restart` line in the calendar log. (2026-12-21)
- **Stay on in the daytime** (`stay_on_from` / `stay_on_until` in config.json).
  A 2022 Frame with Night Mode on can switch itself off about 90 seconds after a new picture
  is shown, whenever it judges the room dark, which in some rooms is all day. Inside these
  hours the every-minute knock now wakes the TV with Wake-on-LAN (logged as `rewake`);
  outside them nothing changes, so the TV still goes off at night. Off unless both times
  are set. Each is "HH:MM", or follows the sun: `"sunset+60"` is an hour after sunset,
  `"sunrise-30"` half an hour before sunrise (for `latitude` / `longitude`, else the
  machine's rough location). The wake waits a minute for the TV to finish switching off:
  woken sooner, a TV came back with Art Mode frozen and stayed on all evening.
  After a wake it checks the TV came back in Art Mode (switching it over if it came up
  showing TV), and if the art channel is silent it stops waking altogether (`rewake
  disabled` in the log) until `~/.config/frame/stay_on_off.json` is deleted.
  (2026-12-10)
- **Change-now switches the TV to Art Mode.** If the TV is on but showing TV or an input,
  the panel's *Change the art now* button (new `--art-mode` flag) switches it to Art Mode
  before showing the new piece. Automatic runs and back/forward never do, so nobody watching
  a show gets switched away from it; a TV that's off can't be reached either way. (2026-12-09)
- **Family calendar** (`family_calendar.py`, panel card, `--calendar-check/-preview/-refresh/-list`).
  Today in detail in the morning, then the week and a two-week grid (past days crossed off) alternating across the
  pieces the TV's slideshow cycles, then art only. Every event shows; the pictures grow or
  tighten to fit. While it's on, the 15-minute job changes the picture itself (the TV's own slideshow
  shows a "date uploaded" badge on every change) and logs every run to calendar_log.tsv.
  A one-minute knock on the TV's art port brings the wall up to date as soon as the TV
  wakes, and the morning layout can be switched off (leave its time blank). Events come from the Mac's Calendar
  app (EventKit) or a JSON file; plain rules decide what shows (per-calendar off / full /
  one line a day, keep-off words, duplicates merged, names in titles pick colours); Claude
  optionally shortens titles into labels, cached per title. With the calendar on, every
  kept piece is redrawn and re-sent when the wall should change, so the slideshow never
  shows an out-of-date calendar. Fonts (Cormorant Garamond, Inter; OFL) are bundled in
  `fonts/`. (2026-12-08) An art change that only partly uploads (the TV dropped out
  mid-way) now takes back what went up and keeps the set already on the TV, instead of
  leaving a short set and switching the TV's own slideshow on. (2026-12-09)
- **Apple TV aerials** source (`--source aerial`): a still from one of Apple's aerial
  screen-saver films (Greenland, the Golden Gate in fog, the ISS over Korea at night…), the
  same films the Aerial Views app plays on an Android TV. Art Mode only shows stills, so ffmpeg
  grabs one 4K SDR frame at one of Apple's points of interest. It seeks with range requests,
  so a run pulls a few MB, not the whole film. A subject or query matches the film names and
  Apple's captions. The manifest is undocumented and the footage is Apple's, so the source is
  opt-in and never part of a mix. It needs ffmpeg (`brew install ffmpeg` /
  `apt install ffmpeg`; the Docker image includes it) and falls back to NASA without it.
  Apple's server chains to Apple's own root certificate, which is pinned in the code.
- **Leave out pictures of…** A list of words a modern source skips (default: church, temple,
  cathedral, mosque, protest, homeless, portrait). They're negated in the Wikimedia search,
  and every source's titles are checked against them. A word you type as the subject is
  never excluded. Edit it in the panel, `exclude_terms` in config.json, or `--exclude`
  (`--exclude ""` for none). (2026-11-09)
- **Favourites only** source (`--source favourites`): shows only the pieces you've ♥'d,
  each in turn, starting with the one shown longest ago. With none saved yet it uses the
  modern mix. (2026-11-09)
- Sources `wikimedia`, `nasa`, `unsplash`, `modern` (those three) and `everything`
  (museums + modern). Wikimedia and NASA are keyless; Unsplash needs a free access key,
  entered in the panel or the installer and kept in `~/.config/frame/unsplash_key.txt`
  (or `UNSPLASH_ACCESS_KEY`). NASA press photos and black-and-white frames are skipped;
  Wikimedia searches stick to scenery and leave out scanned paintings. (2026-11-09)

### Fixed
- **Short labels no longer fall back when Claude answers in two lists.** A reply split
  into two lists, or sent as one object a line, was thrown away, so those titles stayed
  unlabelled and were asked for again at every check. (2026-12-22)
- **A reshown favourite comes from the source you picked.** A scheduled run has a 20%
  chance of reshowing a favourite, and it picked from all of them. With the aerials
  configured, a Met favourite saved in the museum days kept turning up among them. The
  reshow, and the fallback when no fresh art can be fetched, now only pick favourites from
  the configured source or mix. *Favourites only* still cycles through all of them.
- **No repeats when several pieces go up at once.** History records one piece per run (the
  one displayed), so with *fetch* at 5 the other four were never avoided and came back
  within hours. Every piece put on the TV is now recorded (`shown.json`, the last 1000).
  Modern sources and the aerials try never-shown pictures first, then the longest-ago shown,
  so all 114 aerial films go round before one repeats. Museums skip anything shown.
- **Fetching several pieces at once uploads them.** With *fetch* at 5, preparing the
  pictures took about a minute; the TV dropped the connection opened before that, and every
  upload failed. The uploads now use a fresh connection, and the retry's reconnect works
  (it called a name only imported inside another function, so each retry reused the dead
  socket).
- **A banned piece really leaves the TV.** *Never show again* only blocklisted the piece,
  so its upload stayed among the newest pieces the TV's own slideshow cycles and kept
  coming back. A ban now also deletes that upload from the TV (straight away, or the next
  time the TV answers if it's asleep) and drops the piece from Back/Forward and your
  favourites. Pieces banned before this update are cleaned up the same way. (2026-11-09)
- **Re-running the installer keeps the panel's port.** `install.sh` always wrote port
  8080 into the panel's launchd/systemd service, so a re-run could move a panel that had
  been set to another port onto one something else already uses. It now keeps the port
  the installed service already has; a first install uses 8080, and `PORT=8137 ./install.sh`
  picks one. (2026-11-09)
- **No more blurry blow-ups.** Some museum "original" scans are tiny (one was 750px
  wide) and were being enlarged 4-5x to fill a 4K screen. Any picture that would need
  enlarging more than 1.6x in the current layout is now skipped (`--max-upscale`,
  config `max_upscale`). Cleveland is screened from its image metadata before
  download; the Met after. (2026-09-09)
- **A search that finds nothing no longer ends in a blank.** If the configured search
  comes up empty (e.g. an obscure "on this day" term the museum has no art for), the run
  retries: the same search without the date/weather terms, then the other museum, then
  anything from the whole collection — before the favourites fallback. (2026-09-08)
- **Automatic art changes no longer take over the TV while someone is watching it.**
  The daily job (and its background retry watcher) now checks whether Art Mode is
  active first; if the TV is on showing live TV or apps, the change waits until the
  TV is back in art mode or asleep. Explicit panel actions (Change the art now,
  Back/Forward) still act immediately. (2026-07-24)

### Added
- **Screen fit** setting: fill the screen with only wide, screen-shaped art (shown edge
  to edge, no mat) at a chosen trim tolerance of 10/20/30%, or keep matting any shape.
  Candidates are screened by the museums' dimension data before download and by the
  actual image after. `--fill` / `--fill-tolerance` on the CLI. (2026-09-08)
- Weather-reactive art, "on this day" art, and googly eyes on faces (opencv
  face detection), all with their own controls in the panel. (2026-07-02)
- Browse **back and forward** through recently shown art from the panel — a ring of
  recent renders, browsing never disturbs the history itself. (2026-07-02)
- Auto-watch: when a change can't reach the TV (asleep, off the network), a
  background watcher keeps retrying and pushes once the TV is available; its state
  shows in the panel with a "Stop waiting" button. (2026-07-08)
- Any-interval scheduling — every N hours/days, not just once a day — plus a
  self-check that warns if the install folder becomes unreadable (e.g. evicted to
  online-only by a syncing service). (2026-07-09)
- Captions name the made-up voice that wrote them, with a one-tap "drop this
  voice"; voices can be weighted Off/Rarely/Normal/Often. (2026-07-03)
- Full artwork details in the panel: date, medium, dimensions, credit, and the
  caption used. (2026-07-03)
- A face-detection fussiness slider for googly eyes. (2026-07-23)
- Panel shows a spinner while an action runs. (2026-07-03)

### Changed
- Googly eyes and the season/holidays/weather/on-this-day biases are all
  Never/Rarely/Sometimes/Always chances rather than on/off toggles. (2026-07-03)
- Daily job made more robust; panel layout refreshed (Back/Forward row, full-width
  "Change the art now", README leads with a panel screenshot). (2026-07-08)

## [1.0.0] — 2026-07-02

Initial public release: a Samsung The Frame as a self-refreshing museum wall,
free, with no Art Store subscription.

- Free public-domain art from the Met and the Cleveland Museum (keyless, CC0).
- Museum-style placard: artwork plus a real gallery label (artist, title, date,
  medium, credit), or plain full-bleed art.
- Captions: the museum's real text, or a made-up tale in ~18 voices (pirate, noir,
  Shakespearean, Attenborough, topical…), with an optional QR code to the real page.
- Phone-friendly web control panel: content, source, object types, mat, schedule,
  favourites, history, pin/ban, password — no config files.
- Whole-museum surprise, genre-a-day cycle, single genre, "only show art of cats",
  seasonal (hemisphere-aware) and holiday modes.
- Robust plumbing: MAC-based TV discovery, Wake-on-LAN, caching and backoff,
  phone failure alerts (ntfy), favourites as a graceful fallback.
- One-step installer for macOS and Linux, plus Docker for Raspberry Pi.

[Unreleased]: https://github.com/s3lfish/the-frame-machine/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/s3lfish/the-frame-machine/releases/tag/v1.0.0
