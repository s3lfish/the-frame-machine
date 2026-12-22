#!/usr/bin/env python3
"""Tests for the family calendar: the rules, the labels, the views, the pictures, and the
way frame_push carries the calendar on the pieces it uploads. No network, no TV, no Mac.

    python3 -m unittest -v test_family_calendar

Every event here is made up.
"""

import argparse, datetime as dt, json, os, tempfile, unittest, warnings

_HOME = tempfile.mkdtemp(prefix="frame-cal-home-")
os.environ["HOME"] = _HOME

import family_calendar as fc                                       # noqa: E402
import frame_push as fp                                            # noqa: E402
from PIL import Image                                              # noqa: E402

warnings.filterwarnings("ignore", category=ResourceWarning)

TUE = dt.date(2026, 12, 8)                     # a Tuesday


def ev(title, cal, start, end=None, all_day=False):
    return fc.normalise({"title": title, "calendar": cal, "start": start, "end": end or start, "all_day": all_day})


def config(**kw):
    cfg = dict(fc.CAL_DEFAULTS)
    cfg.update({
        "calendar_enabled": True,
        "calendar_people": [{"name": "Sam"}, {"name": "Alex", "aliases": ["Al"]},
                            {"name": "Riley"}, {"name": "Mia"}],
        "calendar_settings": {"Alex work": {"show": "line", "person": "Alex"},
                              "Spare holidays": {"show": "off"}, "Mia": {"person": "Mia"}},
        "calendar_labels": "off",
    })
    cfg.update(kw)
    return cfg


class Reading(unittest.TestCase):

    def test_all_day_ranges_include_their_last_day(self):
        e = ev("Grandma staying", "Home", "2026-12-10", "2026-12-16", all_day=True)
        self.assertEqual((e["first"], e["last"]), (dt.date(2026, 12, 10), dt.date(2026, 12, 16)))

    def test_a_timed_event_ending_at_midnight_stays_on_its_day(self):
        e = ev("Late film", "Home", "2026-12-08T21:00", "2026-12-09T00:00")
        self.assertEqual((e["first"], e["last"]), (TUE, TUE))

    def test_unreadable_events_are_dropped_not_fatal(self):
        self.assertIsNone(fc.normalise({"title": "", "start": "2026-12-08"}))
        self.assertIsNone(fc.normalise({"title": "x", "start": "not a date"}))

    def test_a_json_file_source_is_windowed(self):
        path = os.path.join(_HOME, "events.json")
        json.dump([{"title": "In", "calendar": "Home", "start": "2026-12-09T10:00", "end": "2026-12-09T11:00"},
                   {"title": "Out", "calendar": "Home", "start": "2027-03-01T10:00", "end": "2027-03-01T11:00"}],
                  open(path, "w"))
        got = fc.read_file(path, TUE, TUE + dt.timedelta(days=35))
        self.assertEqual([e["title"] for e in got], ["In"])


class Rules(unittest.TestCase):

    def items(self, events, **kw):
        return fc.build_items([e for e in events if e], config(**kw))

    def test_keep_off_words_hide_events_whatever_the_case(self):
        out = self.items([ev("SURPRISE party at six", "Home", "2026-12-09", all_day=True),
                          ev("Secret Santa", "Home", "2026-12-10", all_day=True),
                          ev("Picnic", "Home", "2026-12-11", all_day=True)])
        self.assertEqual([i["title"] for i in out], ["Picnic"])

    def test_a_calendar_switched_off_shows_nothing(self):
        out = self.items([ev("Christmas Day", "Spare holidays", "2026-12-25", all_day=True)])
        self.assertEqual(out, [])

    def test_a_one_line_calendar_becomes_one_line_a_day(self):
        out = self.items([ev("Squad meeting", "Alex work", "2026-12-08T08:00", "2026-12-08T09:00"),
                          ev("Gym session", "Alex work", "2026-12-08T09:30", "2026-12-08T11:00"),
                          ev("Review", "Alex work", "2026-12-08T13:00", "2026-12-08T14:30")])
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["kind"], out[0]["label"], out[0]["time"], out[0]["who"]),
                         ("line", "Alex at work", "08:00 to 14:30", "Alex"))

    def test_evening_events_on_a_one_line_calendar_show_as_themselves(self):
        out = self.items([ev("Squad meeting", "Alex work", "2026-12-09T08:00", "2026-12-09T09:00"),
                          ev("Drinks with friends", "Alex work", "2026-12-09T17:00", "2026-12-09T18:00")])
        self.assertEqual(sorted(i["kind"] for i in out), ["line", "timed"])

    def test_a_day_off_replaces_the_work_line(self):
        out = self.items([ev("Day Off", "Alex work", "2026-12-10T09:00", "2026-12-10T17:00"),
                          ev("Session", "Alex work", "2026-12-10T10:00", "2026-12-10T10:30")])
        self.assertEqual([i["title"] for i in out], ["Day Off"])

    def test_the_same_holiday_on_several_calendars_shows_once(self):
        out = self.items([ev("Christmas Day", "SA holidays", "2026-12-25", all_day=True),
                          ev("Christmas Day", "Public holidays", "2026-12-25", all_day=True),
                          ev("New Year's Eve (NT, SA)", "Public holidays", "2026-12-31", all_day=True),
                          ev("New Year’s Eve", "SA holidays", "2026-12-31", all_day=True)])
        self.assertEqual(len(out), 2)

    def test_stretches_of_days_become_spans(self):
        out = self.items([ev("Grandma staying", "Home", "2026-12-10", "2026-12-16", all_day=True),
                          ev("Alex on leave", "Home", "2026-12-18T09:00", "2027-01-07T17:00"),
                          ev("Dentist", "Home", "2026-12-09T09:00", "2026-12-09T10:00")])
        kinds = {i["title"]: i["kind"] for i in out}
        self.assertEqual(kinds, {"Grandma staying": "span", "Alex on leave": "span", "Dentist": "timed"})

    def test_a_name_in_the_title_picks_the_colour_aliases_and_possessives_too(self):
        out = self.items([ev("Al's haircut", "Home", "2026-12-09T09:00", "2026-12-09T10:00"),
                          ev("Pick up Riley", "Home", "2026-12-09T15:00", "2026-12-09T15:30"),
                          ev("Bins out", "Home", "2026-12-09T19:00", "2026-12-09T19:10"),
                          ev("Piano", "Mia", "2026-12-09T16:00", "2026-12-09T17:00"),
                          ev("Samantha's party", "Home", "2026-12-12T14:00", "2026-12-12T16:00")])
        who = {i["title"]: i["who"] for i in out}
        self.assertEqual(who, {"Al's haircut": "Alex", "Pick up Riley": "Riley", "Bins out": fc.HOME_KEY,
                               "Piano": "Mia", "Samantha's party": fc.HOME_KEY})

    def test_two_events_on_one_calendar_both_show_even_with_similar_titles(self):
        out = self.items([ev("Swim (Riley)", "Home", "2026-12-09T16:00", "2026-12-09T17:00"),
                          ev("Swim (Mia)", "Home", "2026-12-09T16:00", "2026-12-09T17:00"),
                          ev("会议", "Home", "2026-12-09T10:00", "2026-12-09T11:00"),
                          ev("面谈", "Home", "2026-12-09T10:00", "2026-12-09T11:00")])
        self.assertEqual(len(out), 4)

    def test_the_very_same_event_twice_on_one_calendar_shows_once(self):
        out = self.items([ev("Todd's 41st Birthday", "Birthdays", "2026-12-18", all_day=True),
                          ev("Todd's 41st Birthday", "Birthdays", "2026-12-18", all_day=True)])
        self.assertEqual(len(out), 1)

    def test_tidy_keeps_a_short_title_whole_and_never_returns_nothing(self):
        self.assertEqual(fc.tidy("Riley - swimming lesson"), "Riley - swimming lesson")
        self.assertEqual(fc.tidy("Pre-Season Camp - Hills - Details TBC"), "Pre-Season Camp")
        self.assertTrue(fc.tidy("///"))


class Labels(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="frame-cal-labels-")
        open(os.path.join(self.dir, "anthropic_key.txt"), "w").write("test-key")
        self.calls = []

    def post(self, reply):
        def _post(url, headers=None, json=None, timeout=None):
            self.calls.append(json)
            ids = [__import__("json").loads(l)["id"] for l in
                   json["messages"][0]["content"].split("Events:\n")[1].splitlines()]
            body = [{"id": i, "label": reply, "short": reply[:10], "weight": 3} for i in ids]

            class R:
                def json(self_inner):
                    return {"content": [{"type": "thinking", "thinking": "[not this]"},
                                        {"type": "text", "text": "Here you go:\n" + __import__("json").dumps(body)}]}
            return R()
        return _post

    def test_claude_labels_are_used_and_cached_so_a_title_is_sent_once(self):
        cfg = config(calendar_labels="claude")
        items = fc.build_items([ev("Pre-Season Camp - Hills - Details TBC", "Home", "2026-12-15", "2026-12-17", True)], cfg)
        fc.label_items(items, cfg, self.dir, post=self.post("Camp away"))
        self.assertEqual((items[0]["label"], items[0]["weight"]), ("Camp away", 3))
        again = fc.build_items([ev("Pre-Season Camp - Hills - Details TBC", "Home", "2026-12-15", "2026-12-17", True)], cfg)
        fc.label_items(again, cfg, self.dir, post=self.post("SHOULD NOT BE ASKED"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(again[0]["label"], "Camp away")

    def test_only_titles_and_calendar_names_leave_the_house(self):
        cfg = config(calendar_labels="claude")
        items = fc.build_items([ev("Haircut", "Home", "2026-12-09T09:00", "2026-12-09T10:00")], cfg)
        fc.label_items(items, cfg, self.dir, post=self.post("Haircut"))
        sent = self.calls[0]["messages"][0]["content"]
        self.assertIn('"title": "Haircut"', sent)
        self.assertNotIn("09:00", sent)
        self.assertEqual(self.calls[0]["model"], fc.LABEL_MODEL)

    def test_no_key_or_labels_off_falls_back_to_tidy_titles(self):
        cfg = config(calendar_labels="claude")
        items = fc.build_items([ev("piano at the hall - room 4", "Home", "2026-12-09T11:00", "2026-12-09T12:00")], cfg)
        fc.label_items(items, cfg, tempfile.mkdtemp(), post=self.post("unused"))
        self.assertEqual(items[0]["label"], "Piano at the hall")
        self.assertEqual(self.calls, [])

    def test_many_events_go_in_small_batches(self):
        cfg = config(calendar_labels="claude")
        evs = [ev(f"Event {n}", "Home", "2026-12-09T09:00", "2026-12-09T10:00") for n in range(fc.LABEL_BATCH + 5)]
        items = fc.build_items(evs, cfg)
        fc.label_items(items, cfg, self.dir, post=self.post("Labelled"))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(i["label"] == "Labelled" for i in items))

    def test_a_broken_reply_falls_back_instead_of_failing(self):
        cfg = config(calendar_labels="claude")
        items = fc.build_items([ev("Haircut", "Home", "2026-12-09T09:00", "2026-12-09T10:00")], cfg)

        def bad(*a, **k):
            class R:
                def json(self):
                    return {"content": [{"type": "text", "text": "no json here"}]}
            return R()
        fc.label_items(items, cfg, self.dir, post=bad)
        self.assertEqual(items[0]["label"], "Haircut")

    def test_a_reply_in_two_lists_or_a_line_each_is_still_read(self):
        one, two = {"id": "a", "label": "Swim [pool]"}, {"id": "b", "label": "Gym"}
        for text in (json.dumps([one]) + "\n\n" + json.dumps([two]),            # two lists
                     json.dumps(one) + "\n" + json.dumps(two),                  # one object a line
                     "Here:\n" + json.dumps([one, two]) + "\nDone."):
            self.assertEqual(fc._reply_objects(text), [one, two])
        with self.assertRaises(ValueError):
            fc._reply_objects("[nothing useful]")

    def test_without_the_model_birthdays_and_holidays_are_big_days(self):
        items = fc.build_items([ev("Sam's Birthday", "Birthdays", "2026-12-12", all_day=True),
                                ev("Boxing Day", "SA holidays", "2026-12-26", all_day=True),
                                ev("Cleaner", "Home", "2026-12-09", all_day=True)], config())
        fc.label_items(items, config(), tempfile.mkdtemp())
        self.assertEqual({i["title"]: i["weight"] for i in items},
                         {"Sam's Birthday": 3, "Boxing Day": 3, "Cleaner": 2})

    def test_labels_off_ignores_labels_claude_wrote_earlier(self):
        cfg = config(calendar_labels="claude")
        items = fc.build_items([ev("School closed", "Home", "2026-12-09", all_day=True)], cfg)
        fc.label_items(items, cfg, self.dir, post=self.post("Claude label"))
        off = config(calendar_labels="off")
        again = fc.build_items([ev("School closed", "Home", "2026-12-09", all_day=True)], off)
        fc.label_items(again, off, self.dir)
        self.assertEqual(again[0]["label"], "School closed")


class Views(unittest.TestCase):

    def labelled(self, events, **kw):
        cfg = config(**kw)
        return fc.label_items(fc.build_items(events, cfg), cfg, tempfile.mkdtemp()), cfg

    def test_the_schedule_picks_the_layout_and_weekends_skip_the_morning(self):
        cfg = config()
        at = lambda d, h, m: fc.layout_at(cfg, dt.datetime.combine(d, dt.time(h, m)))
        self.assertEqual(at(TUE, 5, 0), "art")
        self.assertEqual(at(TUE, 6, 30), "morning")
        self.assertEqual(at(TUE, 12, 0), "day")
        self.assertEqual(at(TUE, 21, 0), "art")
        self.assertEqual(at(dt.date(2026, 12, 12), 7, 0), "day")           # Saturday
        self.assertEqual(fc.layout_at(config(calendar_weekend_morning=True),
                                      dt.datetime(2026, 12, 12, 7, 0)), "morning")

    def test_a_stretch_covering_the_whole_week_is_a_note_not_a_bar(self):
        items, _ = self.labelled([ev("School holidays", "School", "2026-12-06", "2027-01-26", True),
                                  ev("Grandma staying", "Home", "2026-12-10", "2026-12-16", True)])
        v = fc.week_view(items, TUE)
        self.assertEqual([s["title"] for s in v["spans"]], ["Grandma staying"])
        self.assertEqual([s["title"] for s in v["notes"]], ["School holidays"])

    def test_the_week_shows_every_event_but_not_work_lines(self):
        items, _ = self.labelled([ev("Squad", "Alex work", "2026-12-08T08:00", "2026-12-08T09:00"),
                                  ev("Cleaner", "Home", "2026-12-08", all_day=True)] +
                                 [ev(f"Thing {n}", "Home", f"2026-12-08T1{n}:00", f"2026-12-08T1{n}:30")
                                  for n in range(fc.WEEK_ROWS + 3)])
        today = fc.week_view(items, TUE)["days"][0]["items"]
        self.assertEqual(len(today), fc.WEEK_ROWS + 4)
        self.assertEqual(today[0]["title"], "Cleaner")                       # all day first, then by time
        self.assertNotIn("line", [i["kind"] for i in today])

    def test_the_month_starts_monday_lists_everything_and_crosses_off_past_days(self):
        evs = [ev(f"Stay {n}", "Home", (TUE + dt.timedelta(days=n * 3)).isoformat(),
                  (TUE + dt.timedelta(days=n * 3 + 6)).isoformat(), True) for n in range(8)]
        evs += [ev("Yesterday", "Home", "2026-12-07T09:00", "2026-12-07T10:00"),
                ev("Swim", "Mia", "2026-12-10T16:00", "2026-12-10T17:00"),
                ev("Squad", "Alex work", "2026-12-10T08:00", "2026-12-10T09:00")]
        items, _ = self.labelled(evs)
        v = fc.month_view(items, TUE, weeks=5)
        self.assertEqual(v["start"], dt.date(2026, 12, 7))
        first = v["rows"][0]["days"]
        self.assertTrue(first[0]["past"])                                     # Monday is crossed off
        self.assertEqual([i["title"] for i in first[0]["items"]], ["Yesterday"])  # but keeps its events
        self.assertEqual([i["title"] for i in first[3]["items"]], ["Swim"])
        self.assertEqual([i["title"] for i in first[3]["lines"]], ["Alex at work"])   # beside the date
        placed = [s["title"] for r in v["rows"] for _, s in r["bars"]]
        self.assertEqual(sorted(set(placed)), sorted(f"Stay {n}" for n in range(8)))
        for r in v["rows"]:                                                  # no overlaps in a lane
            for lane in {ln for ln, _ in r["bars"]}:
                spans = sorted((s for ln, s in r["bars"] if ln == lane), key=lambda s: s["first"])
                for a, b in zip(spans, spans[1:]):
                    self.assertLess(a["last"], b["first"])

    def test_the_morning_has_a_column_per_person_and_tomorrow_in_time_order(self):
        items, cfg = self.labelled([ev("Piano", "Mia", "2026-12-08T16:00", "2026-12-08T17:00"),
                                    ev("Late one", "Home", "2026-12-09T18:00", "2026-12-09T19:00"),
                                    ev("Early one", "Home", "2026-12-09T07:00", "2026-12-09T08:00")])
        v = fc.morning_view(items, cfg, TUE)
        self.assertEqual([c["name"] for c in v["columns"]], ["Sam", "Alex", "Riley", "Mia"])
        self.assertEqual([i["label"] for i in v["columns"][3]["items"]], ["Piano"])
        self.assertEqual([i["label"] for i in v["tomorrow"]], ["Early one", "Late one"])

    def test_shared_timed_events_reach_the_morning_and_a_sixth_person_isnt_lost(self):
        people = [{"name": n} for n in ("Sam", "Alex", "Riley", "Mia", "Jo", "Kit")]
        items, cfg = self.labelled([ev("Dentist", "Home", "2026-12-08T09:00", "2026-12-08T10:00"),
                                    ev("Kit's lesson", "Home", "2026-12-08T15:00", "2026-12-08T16:00")],
                                   calendar_people=people)
        v = fc.morning_view(items, cfg, TUE)
        self.assertEqual(len(v["columns"]), fc.MORNING_COLUMNS)
        self.assertEqual([i["label"] for i in v["home"]], ["Dentist", "Kit's lesson"])


class Fixes20261208(unittest.TestCase):
    def test_week_fits_short_spans_beside_each_other(self):
        today = dt.date(2026, 12, 8)
        items = fc.build_items([
            ev("Mia with Sam", "Mia", "2026-12-01", "2026-12-08", True),
            ev("Mia with Grandma", "Mia", "2026-12-09", "2026-12-15", True),
            ev("Aunt Jo here", "Home", "2026-12-10", "2026-12-16", True)], config())
        for i in items:
            i["label"], i["weight"] = i["title"], 3
        v = fc.week_view(items, today)
        self.assertEqual(sorted(s["title"] for s in v["spans"]),
                         ["Aunt Jo here", "Mia with Grandma", "Mia with Sam"])
        lanes = {s["title"]: ln for ln, s in v["bars"]}
        self.assertEqual(lanes["Mia with Sam"], lanes["Mia with Grandma"])

    def test_one_event_on_two_peoples_calendars_is_the_households(self):
        cfg = config(calendar_settings={"Alex work": {"person": "Alex"}})
        items = fc.build_items([ev("School Holidays", "Alex work", "2026-12-06", "2027-01-26", True),
                                ev("School Holidays", "School", "2026-12-06", "2027-01-26", True)], cfg)
        self.assertEqual([(i["title"], i["who"]) for i in items], [("School Holidays", fc.HOME_KEY)])

    def test_renaming_someone_in_the_household_asks_again(self):
        it = {"cal": "Alex work", "title": "Alex drinks"}
        self.assertNotEqual(fc._cache_key(it, "Sam, Al"), fc._cache_key(it, "Sam, Alex"))

    def test_changing_the_prompt_asks_again(self):
        it = {"cal": "Mia", "title": "Mia with Sam"}
        before = fc._cache_key(it)
        fc.LABEL_VERSION += 1
        try:
            self.assertNotEqual(before, fc._cache_key(it))
        finally:
            fc.LABEL_VERSION -= 1


class Pictures(unittest.TestCase):

    def test_every_layout_draws_a_full_4k_picture(self):
        cfg = config()
        events = [ev("Grandma staying", "Home", "2026-12-10", "2026-12-16", True),
                  ev("A very long event title that will never fit in a narrow column at all", "Home",
                     "2026-12-09T10:00", "2026-12-09T11:00"),
                  ev("Sam's Birthday", "Birthdays", "2026-12-20", all_day=True)]
        art = Image.new("RGB", (1920, 1080), (120, 160, 200))
        for when, idx in ((dt.datetime(2026, 12, 8, 7), 0), (dt.datetime(2026, 12, 8, 12), 0),
                          (dt.datetime(2026, 12, 8, 12), 1), (dt.datetime(2026, 12, 8, 22), 0)):
            plan = fc.prepare(cfg, tempfile.mkdtemp(), now=when, events=events)
            img = fc.overlay(art, plan, cfg, index=idx, place="Somewhere", weather="20° and sunny")
            self.assertEqual(img.size, (3840, 2160))
            self.assertEqual(img.mode, "RGB")

    def test_a_ridiculously_busy_calendar_still_draws_and_says_how_many_more(self):
        cfg = config()
        events = []
        for day in range(35):
            d = dt.date(2026, 12, 8) + dt.timedelta(days=day)
            events += [ev(f"Thing {n}", "Mia", f"{d}T{8 + n % 12:02d}:00", f"{d}T{8 + n % 12:02d}:30")
                       for n in range(25)]
            events.append(ev(f"Stay {day}", "Home", str(d), str(d + dt.timedelta(days=2)), True))
        art = Image.new("RGB", (1920, 1080), (120, 160, 200))
        for when, idx in ((dt.datetime(2026, 12, 8, 7), 0), (dt.datetime(2026, 12, 8, 12), 0),
                          (dt.datetime(2026, 12, 8, 12), 1)):
            plan = fc.prepare(cfg, tempfile.mkdtemp(), now=when, events=events)
            self.assertEqual(fc.overlay(art, plan, cfg, index=idx).size, (3840, 2160))
        self.assertEqual([i["label"] for i in fc._fit_count([{"label": str(n)} for n in range(5)], 3)],
                         ["0", "1", "+3 more"])

    def test_the_bundled_fonts_load(self):
        for (kind, weight) in fc.FONT_FILES:
            f = fc.font(kind, 20, weight)
            self.assertNotEqual(type(f).__name__, "ImageFont", f"{kind} {weight} fell back to the bitmap font")

    def test_an_unreadable_colour_does_not_stop_the_drawing(self):
        cfg = config(calendar_people=[{"name": "Sam", "colour": "navy"}])
        plan = fc.prepare(cfg, tempfile.mkdtemp(), now=dt.datetime(2026, 12, 8, 12),
                          events=[ev("Sam away", "Home", "2026-12-09", "2026-12-11", True)])
        self.assertEqual(fc.overlay(Image.new("RGB", (100, 60)), plan, cfg).size, (3840, 2160))


class CarriedOnUploads(unittest.TestCase):
    """frame_push keeps clean copies and redraws the calendar on every kept piece."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="frame-cal-push-")
        self.saved = {k: getattr(fp, k) for k in ("CFG", "CAL_STATE", "CAL_CLEAN", "TMP", "STATE", "CAL_LOG",
                                                  "CAL_TICK", "CAL_EVERY_SEC", "_port_open")}
        fp.CFG = self.tmp
        fp.CAL_STATE = os.path.join(self.tmp, "calendar_state.json")
        fp.STATE = os.path.join(self.tmp, "uploaded.json")
        fp.CAL_LOG = os.path.join(self.tmp, "calendar_log.tsv")
        fp.CAL_TICK = os.path.join(self.tmp, "calendar_tick.json")
        fp._seen_ip = None
        fp.CAL_CLEAN = os.path.join(self.tmp, "calendar_clean")
        fp.TMP = os.path.join(self.tmp, "tmp")
        src = os.path.join(self.tmp, "events.json")
        json.dump([{"title": "Grandma staying", "calendar": "Home", "start": dt.date.today().isoformat(),
                    "end": (dt.date.today() + dt.timedelta(days=3)).isoformat(), "all_day": True}], open(src, "w"))
        self.cfg = config(calendar_source=src)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(fp, k, v)

    def piece(self, n):
        p = os.path.join(self.tmp, f"piece{n}.jpg")
        Image.new("RGB", (3840, 2160), (n * 40, 90, 140)).save(p)
        return p

    def test_calendar_off_uploads_the_art_untouched(self):
        paths = [self.piece(1)]
        out, state = fp.calendar_uploads(paths, [{}], dict(self.cfg, calendar_enabled=False), keep=3)
        self.assertEqual((out, state), (paths, None))

    def test_older_pieces_are_redrawn_and_resent_up_to_keep(self):
        out, state = fp.calendar_uploads([self.piece(1), self.piece(2)], [{"title": "Greenland"}, {}], self.cfg, keep=3)
        fp.calendar_commit(state)
        self.assertEqual(len(out), 2)
        self.assertEqual(state["clean"][0]["place"], "Greenland")
        out2, state2 = fp.calendar_uploads([self.piece(3)], [{}], self.cfg, keep=3)
        fp.calendar_commit(state2)
        self.assertEqual(len(out2), 3)                    # the new piece plus the two before it
        self.assertEqual(sorted(os.listdir(fp.CAL_CLEAN)), sorted(os.path.basename(c["file"]) for c in state2["clean"]))
        for p in out2:
            self.assertEqual(Image.open(p).size, (3840, 2160))

    def test_with_nothing_to_redraw_the_job_shows_the_next_piece_and_logs_it(self):
        out, state = fp.calendar_uploads([self.piece(1), self.piece(2)], [{}, {}], self.cfg, keep=2)
        fp.calendar_commit(state)
        json.dump(["MY_1", "MY_2"], open(fp.STATE, "w"))

        class Art:
            shown, slideshow = [], []
            def get_artmode(self): return "on"
            def select_image(self, cid, show=True): Art.shown.append(cid)
            def get_slideshow_status(self):
                return {"value": "off" if Art.slideshow else "3", "category_id": "MY-C0002"}
            def set_slideshow_status(self, duration=0, type=True, category=2): Art.slideshow.append(duration)

        saved = fp.load_config, fp.locate_frame, fp.open_art, fp.calendar_plan
        plan = fp.calendar_plan(self.cfg)
        fp.load_config = lambda: self.cfg
        fp.locate_frame = lambda args: "10.0.0.2"
        fp.open_art = lambda args, ip: Art()
        fp.calendar_plan = lambda cfg: plan
        port = {"open": True}
        fp._port_open = lambda *a, **k: port["open"]
        args = type("A", (), {"force": False})()
        try:
            st = fp._cal_state(); st["sig"] = f"{plan['sig']}:0"; fp._cal_save(st)   # nothing new
            fp.CAL_EVERY_SEC = 0                                             # every knock is due
            for _ in range(3):
                fp.calendar_refresh(args)
            fp.CAL_EVERY_SEC = 15 * 60                                       # now only on schedule...
            fp.calendar_refresh(args)                                        # not due: nothing
            port["open"] = False
            fp.calendar_refresh(args)                                        # TV falls asleep
            fp.calendar_refresh(args)
            port["open"] = True
            fp.calendar_refresh(args)                                        # ...or when it wakes
        finally:
            fp.load_config, fp.locate_frame, fp.open_art, fp.calendar_plan = saved
        self.assertEqual(Art.shown, ["MY_2", "MY_1", "MY_2", "MY_1"])        # takes turns
        self.assertEqual(Art.slideshow, [0])                                 # TV slideshow off, once
        lines = open(fp.CAL_LOG).read().splitlines()
        self.assertEqual([l.split("\t")[1] for l in lines], ["rotate"] * 3 + ["asleep", "awake", "rotate"])

    def test_an_unreachable_tv_is_logged_not_fatal(self):
        out, state = fp.calendar_uploads([self.piece(1)], [{}], self.cfg, keep=1)
        fp.calendar_commit(state)
        saved = fp.load_config, fp.locate_frame
        fp.load_config = lambda: self.cfg
        fp.locate_frame = lambda args: None
        try:
            fp.calendar_refresh(type("A", (), {"force": False})())
        finally:
            fp.load_config, fp.locate_frame = saved
        self.assertIn("\tunreachable\t", open(fp.CAL_LOG).read())

    def test_a_drawing_failure_uploads_the_art_plain_and_leaves_no_files(self):
        saved = fp.calendar_render
        fp.calendar_render = lambda *a, **k: (_ for _ in ()).throw(ValueError("boom"))
        try:
            paths = [self.piece(1)]
            out, state = fp.calendar_uploads(paths, [{}], self.cfg, keep=2)
        finally:
            fp.calendar_render = saved
        self.assertEqual((out, state), (paths, None))
        self.assertEqual(os.listdir(fp.CAL_CLEAN), [])

    def test_a_partial_upload_leaves_the_earlier_state_and_no_orphans(self):
        out, state = fp.calendar_uploads([self.piece(1)], [{}], self.cfg, keep=2)
        fp.calendar_commit(state)
        before = sorted(os.listdir(fp.CAL_CLEAN))
        out2, state2 = fp.calendar_uploads([self.piece(2)], [{}], self.cfg, keep=2)
        fp.calendar_discard(state2)
        self.assertEqual(sorted(os.listdir(fp.CAL_CLEAN)), before)

    def test_an_art_change_cut_short_keeps_the_set_already_on_the_tv(self):
        """2026-12-09: the TV blanked mid-upload, 2 of 6 went up, and the plain-art branch
        kept a short list and switched the TV's own slideshow on ("piece 2 of 2")."""
        out, state = fp.calendar_uploads([self.piece(1), self.piece(2), self.piece(3)], [{}] * 3,
                                         self.cfg, keep=3)
        fp.calendar_commit(state)
        json.dump(["MY_1", "MY_2", "MY_3"], open(fp.STATE, "w"))
        before_state, before_clean = fp._cal_state(), sorted(os.listdir(fp.CAL_CLEAN))

        class Art:
            sent, deleted, slideshow, shown = [], [], [], []
            def upload(self, data, **kw):
                if len(Art.sent) >= 2:
                    raise OSError(60, "Operation timed out")
                Art.sent.append(f"MY_{10 + len(Art.sent)}")
                return Art.sent[-1]
            def delete_list(self, ids): Art.deleted.extend(ids)
            def select_image(self, cid, show=True): Art.shown.append(cid)
            def set_slideshow_status(self, **kw): Art.slideshow.append(kw)
            def get_slideshow_status(self): return {"value": "off"}

        new = [self.piece(4), self.piece(5), self.piece(6)]
        def gather(args, mat, count):
            fp.LAST_PIECES[:] = [{"id": f"x:{n}"} for n in range(count)]
            return new[:count]
        names = ("load_config", "locate_frame", "open_art", "_gather", "purge_banned", "tv_in_use",
                 "calendar_plan", "record_shown")
        saved = {k: getattr(fp, k) for k in names}
        plan = fp.calendar_plan(self.cfg)
        fp.load_config = lambda: self.cfg
        fp.locate_frame = lambda args: "10.0.0.2"
        fp.open_art = lambda args, ip: Art()
        fp._gather, fp.purge_banned, fp.tv_in_use = gather, lambda art: [], lambda art: False
        fp.calendar_plan = lambda cfg: plan
        fp.record_shown = lambda ids: None
        args = argparse.Namespace(mat="black", preview=None, files=None, force=False, no_wake=True,
                                  fetch=3, keep=3, upload_retries=1, no_select=False, replace=True,
                                  slideshow=3, no_record=False, mac="00:00:00:00:00:00")
        try:
            with self.assertRaises(RuntimeError) as e:
                fp.run(args)
        finally:
            for k, v in saved.items():
                setattr(fp, k, v)
        self.assertIn("2 of 3", str(e.exception))
        self.assertEqual(Art.deleted, ["MY_10", "MY_11"])                 # the part set is taken back
        self.assertEqual((Art.slideshow, Art.shown), ([], []))           # TV slideshow left off
        self.assertEqual(json.load(open(fp.STATE)), ["MY_1", "MY_2", "MY_3"])
        self.assertEqual(fp._cal_state(), before_state)
        self.assertEqual(sorted(os.listdir(fp.CAL_CLEAN)), before_clean)
        self.assertIn("\tart change failed\t", open(fp.CAL_LOG).read())

    def test_stay_on_hours(self):
        at = lambda h, m=0: dt.datetime(2026, 12, 9, h, m)
        self.assertTrue(fp._in_window("06:00", "20:30", at(14)))
        self.assertFalse(fp._in_window("06:00", "20:30", at(20, 30)))
        self.assertTrue(fp._in_window("21:00", "06:00", at(2)))            # past midnight
        self.assertFalse(fp._in_window(None, None, at(14)))                # not set: never
        self.assertFalse(fp._in_window("06:00", "teatime", at(14)))        # unreadable: never

    def test_stay_on_hours_can_follow_the_sun(self):
        utc = dt.timezone.utc
        spot = {"latitude": 0.0, "longitude": 0.0}                         # equator, Greenwich meridian
        day = dt.date(2026, 3, 20)                                         # equinox: about 06:04 and 18:10 UTC
        near = lambda when, h, m: abs((when - dt.datetime(2026, 3, 20, h, m, tzinfo=utc)).total_seconds()) < 600
        self.assertTrue(near(fp._sun_time(day, 0.0, 0.0), 18, 10))
        self.assertTrue(near(fp._sun_time(day, 0.0, 0.0, rising=True), 6, 4))
        self.assertIsNone(fp._sun_time(dt.date(2026, 6, 21), 80.0, 0.0))   # midnight sun: no sunset
        noon = dt.datetime(2026, 3, 20, 12)
        sunset = fp._sun_time(day, 0.0, 0.0).astimezone()
        later = fp._clock_time("sunset+60", noon, spot)
        self.assertEqual(later, (sunset + dt.timedelta(minutes=60)).time())
        self.assertEqual(fp._clock_time("Sunrise - 30", noon, spot),
                         (fp._sun_time(day, 0.0, 0.0, rising=True).astimezone() - dt.timedelta(minutes=30)).time())
        before = dt.datetime.combine(day, later) - dt.timedelta(minutes=5)
        after = dt.datetime.combine(day, later) + dt.timedelta(minutes=5)
        if before.date() == after.date() == day:                           # (skip where that straddles midnight)
            early = (dt.datetime.combine(day, later) - dt.timedelta(hours=6)).strftime("%H:%M")
            if early < later.strftime("%H:%M"):
                self.assertTrue(fp._in_window(early, "sunset+60", before, spot))
                self.assertFalse(fp._in_window(early, "sunset+60", after, spot))

    def _stay_on(self, port):
        """Patch the knock, the wake packet and the sleeps; returns the list of wakes sent."""
        sent = []
        saved = fp._port_open, fp.wake, fp.send_magic_packet, fp.time.sleep, fp.STAY_ON
        after, off = fp.art_mode_after_wake, fp.STAY_ON_OFF
        fp.art_mode_after_wake = lambda ip: ""
        fp.STAY_ON_OFF = os.path.join(self.tmp, "stay_on_off.json")
        self.addCleanup(lambda: (setattr(fp, "art_mode_after_wake", after), setattr(fp, "STAY_ON_OFF", off)))
        fp.STAY_ON = os.path.join(self.tmp, "stay_on.json")
        fp._port_open = lambda *a, **k: port()
        fp.wake = lambda mac: sent.append(mac)
        fp.send_magic_packet = lambda *a, **k: None
        fp.time.sleep = lambda s: None
        def undo():
            fp._port_open, fp.wake, fp.send_magic_packet, fp.time.sleep, fp.STAY_ON = saved
        self.addCleanup(undo)
        return sent

    def test_a_tv_that_goes_off_after_a_picture_change_is_woken_once(self):
        answers = iter([False, False, False, True])                        # off, still off, settled, back
        sent = self._stay_on(lambda: next(answers, True))
        slept = []
        fp.time.sleep = slept.append
        day = dict(self.cfg, stay_on_from="00:00", stay_on_until="23:59")
        self.assertTrue(fp.stay_on_arm(day))
        self.assertTrue(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00"))
        self.assertEqual(sent, ["00:00:00:00:00:00"])
        self.assertIn(fp.STAY_ON_SETTLE, slept)                            # it let the TV finish going off
        self.assertLess(slept.index(fp.STAY_ON_SETTLE), len(slept) - 1)    # ...before the wake, not after
        self.assertIn("\trewake\t", open(fp.CAL_LOG).read())
        self.assertIsNone(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00"))   # disarmed: no loop

    def test_a_wake_that_leaves_the_art_channel_silent_is_the_last(self):
        answers = iter([False, False, False, True])
        sent = self._stay_on(lambda: next(answers, True))
        fp.art_mode_after_wake = lambda ip: "; the art channel isn't answering"
        day = dict(self.cfg, stay_on_from="00:00", stay_on_until="23:59")
        self.assertTrue(fp.stay_on_arm(day))
        self.assertTrue(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00"))
        self.assertIn("\trewake disabled\t", open(fp.CAL_LOG).read())
        self.assertFalse(fp.stay_on_arm(day))                               # no more wakes...
        os.remove(fp.STAY_ON_OFF)
        self.assertTrue(fp.stay_on_arm(day))                                # ...until the file is deleted

    def test_outside_the_hours_or_left_on_nothing_is_sent(self):
        sent = self._stay_on(lambda: False)
        self.assertFalse(fp.stay_on_arm(dict(self.cfg)))                    # no hours set
        self.assertIsNone(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00"))
        self.assertEqual(sent, [])
        fp._port_open = lambda *a, **k: True                                # armed, but it stays on
        fp.stay_on_arm(dict(self.cfg, stay_on_from="00:00", stay_on_until="23:59"))
        self.assertIsNone(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00", linger=0))
        self.assertEqual(sent, [])
        answers = iter([False, False, True])                                # off, but back by itself
        fp._port_open = lambda *a, **k: next(answers, True)                 # while we let it settle
        fp.stay_on_arm(dict(self.cfg, stay_on_from="00:00", stay_on_until="23:59"))
        self.assertIsNone(fp.stay_on_watch("10.0.0.2", "00:00:00:00:00:00"))
        self.assertEqual(sent, [])

    def test_a_refresh_waits_its_turn_while_an_art_change_holds_the_lock(self):
        held = fp._cal_lock(wait=True)
        try:
            self.assertIsNone(fp._cal_lock(wait=False))
        finally:
            held.close()
        again = fp._cal_lock(wait=False)
        self.assertIsNotNone(again)
        again.close()


class Birthdays(unittest.TestCase):
    """Contacts puts everyone with a birth date on the Birthdays calendar; the panel's ticks
    decide whose stay on the wall. Every name and number here is made up."""

    def bday(self, title, day="2026-12-10", cal="Birthdays", flag=True):
        return fc.normalise({"title": title, "calendar": cal, "start": day, "all_day": True, "birthday": flag})

    def titles(self, events, **kw):
        return [i["title"] for i in fc.build_items(events, config(**kw))]

    def test_whose_birthday(self):
        for title, name in (("Dana Quill’s 40th Birthday", "Dana Quill"), ("Dana Quill's Birthday", "Dana Quill"),
                            ("Chris’ Birthday", "Chris"), ("Bo Ash’s 9th birthday", "Bo Ash"),
                            ("Anniversaire de Dana 40", "Anniversaire de Dana")):
            self.assertEqual(fc.birthday_name(title), name)

    def test_only_flagged_events_carry_the_flag(self):
        self.assertTrue(self.bday("Dana Quill’s Birthday")["bday"])
        self.assertNotIn("bday", ev("Picnic", "Home", "2026-12-11", all_day=True))

    def test_an_unticked_persons_birthday_stays_off_the_wall(self):
        events = [self.bday("Dana Quill’s 40th Birthday"), self.bday("Bo Ash’s Birthday")]
        self.assertEqual(self.titles(events), ["Dana Quill’s 40th Birthday", "Bo Ash’s Birthday"])
        self.assertEqual(self.titles(events, calendar_birthday_hide=["dana  quill"]), ["Bo Ash’s Birthday"])

    def test_next_years_age_is_still_the_same_person(self):
        self.assertEqual(self.titles([self.bday("Dana Quill’s 41st Birthday", "2027-12-10")],
                                     calendar_birthday_hide=["Dana Quill"]), [])

    def test_a_party_typed_into_the_family_calendar_always_shows(self):
        events = [self.bday("Dana Quill’s Birthday"),
                  ev("Dana Quill's birthday", "Home", "2026-12-12", all_day=True),
                  ev("Dana's birthday dinner", "Home", "2026-12-12T18:00", "2026-12-12T20:00")]
        self.assertEqual(self.titles(events, calendar_birthday_hide=["Dana Quill", "Dana"]),
                         ["Dana Quill's birthday", "Dana's birthday dinner"])

    def test_a_calendar_called_birthdays_counts_without_the_flag(self):
        events = [self.bday("Dana Quill’s Birthday", flag=False), self.bday("Bo Ash’s Birthday", cal="Friends", flag=False)]
        self.assertEqual(self.titles(events, calendar_birthday_hide=["Dana Quill", "Bo Ash"]), ["Bo Ash’s Birthday"])

    def test_people_are_listed_once_by_name_with_their_next_birthday(self):
        folk = fc.birthday_people([{"title": "Dana Quill’s 40th Birthday", "date": "2027-03-02"},
                                   {"title": "Bo Ash’s Birthday", "date": "2027-01-05"},
                                   {"title": "Dana Quill’s 40th Birthday", "date": "2027-03-02"},
                                   {"title": "", "date": "2027-01-01"}])
        self.assertEqual(folk, [{"name": "Bo Ash", "date": "2027-01-05"}, {"name": "Dana Quill", "date": "2027-03-02"}])

    def test_a_file_of_events_lists_the_coming_years_birthdays(self):
        soon = dt.date.today() + dt.timedelta(days=200)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.json")
            with open(path, "w") as f:
                json.dump([{"title": "Dana Quill’s Birthday", "calendar": "Birthdays", "start": str(soon), "all_day": True},
                           {"title": "Swim", "calendar": "Riley", "start": f"{dt.date.today()}T16:00"}], f)
            seen = fc.overview({"calendar_source": path})
        self.assertEqual(seen, {"calendars": ["Riley"], "birthdays": [{"name": "Dana Quill", "date": str(soon)}]})

    def phone_books(self, d, now):
        """A made-up call history and address book in the shape macOS keeps them."""
        import sqlite3
        ago = lambda days: (now - dt.timedelta(days=days)).timestamp() - fc.APPLE_EPOCH
        calls, book = os.path.join(d, "calls.db"), os.path.join(d, "book.db")
        con = sqlite3.connect(calls)
        con.execute("create table ZCALLRECORD (ZADDRESS, ZDATE, ZDURATION)")
        con.executemany("insert into ZCALLRECORD values (?,?,?)", [
            ("+61 400 111 222", ago(10), 95.0), (b"0400111222", ago(300), 12.0),      # Dana, two ways
            ("0400 333 444", ago(5), 0.0),                                           # Bo never picked up
            ("0400555666", ago(900), 60.0),                                          # Cy, too long ago
            ("eve@example.com", ago(40), 30.0), ("", ago(1), 50.0)])                 # FaceTime; no number
        con.commit(); con.close()
        con = sqlite3.connect(book)
        con.execute("create table ZABCDRECORD (Z_PK, ZFIRSTNAME, ZLASTNAME)")
        con.execute("create table ZABCDPHONENUMBER (ZOWNER, ZFULLNUMBER)")
        con.execute("create table ZABCDEMAILADDRESS (ZOWNER, ZADDRESS)")
        con.executemany("insert into ZABCDRECORD values (?,?,?)",
                        [(1, "Dana", "Quill"), (2, "Bo", "Ash"), (3, "Cy", None), (4, "Eve", "Marsh"), (5, "Nix", "Blank")])
        con.executemany("insert into ZABCDPHONENUMBER values (?,?)",
                        [(1, "0400 111 222"), (2, "+61400333444"), (3, "0400 555 666"), (5, "")])
        con.execute("insert into ZABCDEMAILADDRESS values (4, 'Eve@Example.com')")
        con.commit(); con.close()
        return calls, book

    def test_recent_calls_are_matched_to_contacts(self):
        now = dt.datetime(2026, 12, 22, 12)
        with tempfile.TemporaryDirectory() as d:
            calls, book = self.phone_books(d, now)
            got = fc.recent_calls(730, now=now, call_db=calls, contact_dbs=[book])
        self.assertEqual(sorted(got), ["dana quill", "eve marsh"])
        self.assertEqual(got["dana quill"], {"name": "Dana Quill", "calls": 2, "last": "2026-12-12"})
        self.assertEqual(got["eve marsh"]["calls"], 1)

    def test_a_card_answers_to_its_name_with_or_without_title_and_middle_name(self):
        import sqlite3
        now = dt.datetime(2026, 12, 22, 12)
        with tempfile.TemporaryDirectory() as d:
            calls, _ = self.phone_books(d, now)
            book = os.path.join(d, "titles.db")
            con = sqlite3.connect(book)
            con.execute("create table ZABCDRECORD (Z_PK, ZTITLE, ZFIRSTNAME, ZMIDDLENAME, ZLASTNAME, ZSUFFIX)")
            con.execute("create table ZABCDPHONENUMBER (ZOWNER, ZFULLNUMBER)")
            con.execute("create table ZABCDEMAILADDRESS (ZOWNER, ZADDRESS)")
            con.execute("insert into ZABCDRECORD values (1, 'Dr', 'Dana', 'May', 'Quill', null)")
            con.execute("insert into ZABCDPHONENUMBER values (1, '0400 111 222')")
            con.commit(); con.close()
            got = fc.recent_calls(730, now=now, call_db=calls, contact_dbs=[book])
        self.assertEqual(sorted(got), ["dana may quill", "dana quill", "dr dana may quill", "dr dana quill"])
        self.assertEqual({(p["name"], p["calls"]) for p in got.values()}, {("Dana Quill", 2)})

    def test_no_access_to_the_call_history_says_what_to_do(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(PermissionError) as e:
                fc.recent_calls(call_db=os.path.join(d, "missing", "calls.db"), contact_dbs=[])
        self.assertIn("Full Disk Access", str(e.exception))

    def test_the_scan_is_saved_for_the_panel_and_changes_no_setting(self):
        import contextlib, io
        folk = [{"name": "Bo Ash", "date": "2027-01-05"}, {"name": "Dana Quill", "date": "2027-03-02"}]
        called = {"dana quill": {"name": "Dana Quill", "calls": 2, "last": "2026-12-12"},
                  "zed other": {"name": "Zed Other", "calls": 9, "last": "2026-12-01"}}
        real = fc.overview, fc.recent_calls, fp.CFG
        with tempfile.TemporaryDirectory() as d:
            fc.overview, fc.recent_calls, fp.CFG = (lambda cfg, cfg_dir=None: {"calendars": [], "birthdays": folk}), \
                (lambda days=730: called), d
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    fp.birthday_scan()
                    fp.calendar_list()
                saved = fc.saved_calls(d)
                files = sorted(os.listdir(d))
            finally:
                fc.overview, fc.recent_calls, fp.CFG = real
        self.assertEqual(files, [fc.CALLS_NAME])                       # and no config.json
        self.assertEqual(list(saved["people"]), ["dana quill"])       # only birthday people are kept
        self.assertIn("Dana Quill: 2 call(s), last 2026-12-12", out.getvalue())
        listed = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(listed["birthdays"], [{"name": "Bo Ash", "date": "2027-01-05"},
                                               {"name": "Dana Quill", "date": "2027-03-02", "calls": 2, "last": "2026-12-12"}])
        self.assertEqual(listed["calls_days"], 730)


class ReaderApp(unittest.TestCase):
    """The macOS reader applet's export, read back the way the background job reads it."""

    def test_export_round_trip(self):
        today = dt.date.today()
        fake = [fc.normalise({"title": "Swim", "calendar": "Riley", "start": f"{today}T16:00", "end": f"{today}T17:00"}),
                fc.normalise({"title": "Away", "calendar": "Mia", "all_day": True,
                              "start": str(today), "end": str(today + dt.timedelta(days=2))}),
                fc.normalise({"title": "Dana Quill’s 40th Birthday", "calendar": "Geburtstage", "all_day": True,
                              "start": str(today), "birthday": True})]
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(fc.helper_path(d))
            real_read, real_names, real_run = fc.read_eventkit, fc.calendar_names_eventkit, fc.run_helper
            def fake_read(first, last, timeout=20, calendars=None, birthdays=None):
                calendars.extend(["Mia", "Riley", "Work"])
                birthdays.extend([{"title": "Dana Quill’s 40th Birthday", "date": str(today)},
                                  {"title": "Bo Ash’s Birthday", "date": str(today + dt.timedelta(days=200))}])
                return fake
            fc.read_eventkit = fake_read
            fc.export(d)
            fc.run_helper = lambda cfg_dir, timeout=180: json.load(open(os.path.join(cfg_dir, fc.EXPORT_NAME)))
            real_platform, fc.sys.platform = fc.sys.platform, "darwin"
            try:
                got = fc.read_events({"calendar_source": "eventkit"}, today, today + dt.timedelta(days=5), d)
                names = fc.calendar_names({"calendar_source": "eventkit"}, d)
                folk = fc.overview({"calendar_source": "eventkit"}, d)["birthdays"]
            finally:
                fc.read_eventkit, fc.calendar_names_eventkit, fc.run_helper = real_read, real_names, real_run
                fc.sys.platform = real_platform
        self.assertEqual([p["name"] for p in folk], ["Bo Ash", "Dana Quill"])
        self.assertEqual([e["cal"] for e in got if e.get("bday")], ["Geburtstage"])   # the flag survives
        got = [e for e in got if not e.get("bday")]
        self.assertEqual(names, ["Mia", "Riley", "Work"])
        self.assertEqual(sorted(e["title"] for e in got), ["Away", "Swim"])
        away = [e for e in got if e["title"] == "Away"][0]
        self.assertEqual((away["first"], away["last"]), (today, today + dt.timedelta(days=2)))

    def test_export_error_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            real = fc.read_eventkit
            fc.read_eventkit = lambda *a, **k: (_ for _ in ()).throw(PermissionError("no"))
            try:
                fc.export(d)
            finally:
                fc.read_eventkit = real
            self.assertIn("no", json.load(open(os.path.join(d, fc.EXPORT_NAME)))["error"])

    def test_helper_is_kept_so_macos_keeps_its_grant(self):
        import shlex, sys as _sys
        with tempfile.TemporaryDirectory() as d:
            script = os.path.abspath(fc.__file__)
            res = os.path.join(fc.helper_path(d), "Contents", "Resources")
            os.makedirs(res)
            stamp = os.path.join(res, "frame-command.txt")
            real_run, calls = fc.subprocess.run, []
            fc.subprocess.run = lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(AssertionError("rebuilt"))
            try:
                for text in (" ".join(shlex.quote(x) for x in (_sys.executable, script, "--export", d)),  # first format
                             f"{_sys.executable}\n{script}\n"):
                    open(stamp, "w").write(text)
                    self.assertEqual(fc.install_helper(d, "/some/other/python3", script), fc.helper_path(d))
            finally:
                fc.subprocess.run = real_run
            self.assertEqual(calls, [])

    def test_applescript_string(self):
        self.assertEqual(fc._as_str('a"b\\c'), '"a\\"b\\\\c"')


if __name__ == "__main__":
    unittest.main()
