"""
Unit tests for calendar_export.py: schedule expansion, ICS output and the
Google Calendar replace diff. Run from the project root:

    python3 -m unittest discover -s src/python -p 'test_*.py'
"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import calendar_export as ce  # noqa: E402

SCHEDULE = [
    # 2026-12-07 is a Monday.
    {"id": "rec", "kind": "recurring", "activityType": "Run", "zone": 2, "durationMin": 45,
     "daysOfWeek": [1, 3], "startDate": "2026-12-01", "endDate": None, "skipDates": ["2026-12-09"],
     "startTime": "06:30"},
    {"id": "one", "kind": "single", "activityType": "Ride", "zone": 3, "durationMin": 90,
     "date": "2026-12-08", "notes": "group ride, hills"},
    {"id": "race", "kind": "race", "activityType": "Run", "zone": 4, "durationMin": 200,
     "raceDate": "2026-12-13", "notes": "Marathon", "startTime": "7:05"},
    {"id": "row", "kind": "single", "activityType": "Row", "zone": 2, "durationMin": 30, "date": "2026-12-10",
     "startTime": "25:00"},
    {"kind": "single", "date": "2026-12-08"},  # no id: ignored
    {"id": "bad", "kind": "single", "date": "not-a-date"},
]


class ExpandTest(unittest.TestCase):
    def test_expansion(self):
        occs = ce.expand_schedule(SCHEDULE, "2026-12-07", "2026-12-13")
        self.assertEqual([o["key"] for o in occs],
                         ["rec@2026-12-07", "one@2026-12-08", "row@2026-12-10", "race@2026-12-13"])
        self.assertEqual(occs[0]["startTime"], "06:30")
        self.assertIsNone(occs[1]["startTime"])          # not specified
        self.assertEqual(occs[2]["activityType"], "Other")  # unknown type
        self.assertIsNone(occs[2]["startTime"])          # malformed time
        self.assertEqual(occs[3]["startTime"], "07:05")  # H:MM normalized
        self.assertTrue(occs[3]["isRace"])

    def test_sort_within_day(self):
        sched = [
            {"id": "b", "kind": "single", "activityType": "Run", "zone": 2, "durationMin": 30, "date": "2026-12-08", "startTime": "18:00"},
            {"id": "a", "kind": "single", "activityType": "Swim", "zone": 2, "durationMin": 30, "date": "2026-12-08", "startTime": "06:00"},
        ]
        self.assertEqual([o["entryId"] for o in ce.expand_schedule(sched, "2026-12-08", "2026-12-08")], ["a", "b"])


class EventTest(unittest.TestCase):
    def test_timed_and_all_day(self):
        evs = {e["key"]: e for e in ce.build_events(SCHEDULE, "2026-12-07", "2026-12-13")}
        self.assertFalse(evs["rec@2026-12-07"]["allDay"])
        self.assertTrue(evs["one@2026-12-08"]["allDay"])
        self.assertIn("Start time not specified", evs["one@2026-12-08"]["description"])
        self.assertEqual(evs["race@2026-12-13"]["summary"], "🏆 Marathon")
        self.assertEqual(evs["one@2026-12-08"]["summary"], "Ride Z3 · 1h30 · group ride, hills")

    def test_ics(self):
        evs = ce.build_events(SCHEDULE, "2026-12-07", "2026-12-13")
        text = ce.to_ics(evs, now=dt.datetime(2026, 12, 7, 12, tzinfo=dt.timezone.utc))
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertIn("DTSTART:20261207T063000\r\nDTEND:20261207T071500", text)
        self.assertIn("DTSTART;VALUE=DATE:20261208\r\nDTEND;VALUE=DATE:20261209", text)
        self.assertIn("SUMMARY:Ride Z3 · 1h30 · group ride\\, hills", text)
        self.assertIn("UID:rec@2026-12-07.energy-balance", text)
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)


class GoogleTest(unittest.TestCase):
    def test_body(self):
        evs = {e["key"]: e for e in ce.build_events(SCHEDULE, "2026-12-07", "2026-12-13")}
        timed = ce.google_event_body(evs["rec@2026-12-07"], "America/New_York")
        self.assertEqual(timed["start"], {"dateTime": "2026-12-07T06:30:00", "timeZone": "America/New_York"})
        self.assertEqual(timed["end"]["dateTime"], "2026-12-07T07:15:00")
        allday = ce.google_event_body(evs["one@2026-12-08"], "America/New_York")
        self.assertEqual(allday["start"], {"date": "2026-12-08"})
        self.assertEqual(allday["end"], {"date": "2026-12-09"})
        self.assertEqual(allday["transparency"], "transparent")

    def test_plan(self):
        evs = ce.build_events(SCHEDULE, "2026-12-07", "2026-12-13")
        desired = [ce.google_event_body(e, "UTC") for e in evs]
        same = desired[0]
        changed = dict(desired[1], extendedProperties={"private": dict(desired[1]["extendedProperties"]["private"], ebHash="old")})
        existing = [
            {"id": "g1", **same},
            {"id": "g2", **changed},
            {"id": "g3", "extendedProperties": {"private": {"ebApp": "energy-balance", "ebKey": "gone@2026-12-09", "ebDate": "2026-12-09"}}},
            {"id": "g4", **same},  # duplicate of g1
            {"id": "g5", "summary": "Dentist"},  # not ours
            {"id": "g6", "extendedProperties": {"private": {"ebApp": "energy-balance", "ebKey": "old@2026-11-01", "ebDate": "2026-11-01"}}},  # out of range
        ]
        plan = ce.plan_google_sync(desired, existing, "2026-12-07", "2026-12-13")
        self.assertEqual(plan["unchanged"], 1)
        self.assertEqual([u[0] for u in plan["update"]], ["g2"])
        self.assertEqual(sorted(plan["delete"]), ["g3", "g4"])
        self.assertEqual(len(plan["insert"]), len(desired) - 2)


if __name__ == "__main__":
    unittest.main()
