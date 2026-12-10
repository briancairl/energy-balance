"""
calendar_export.py — turns the `training-schedule` store key into calendar
events, for Google Calendar (pushed through its API by server.py) and for
any other calendar app (.ics download or subscription feed).

Stdlib only, no I/O: server.py does the HTTP. Pure functions here so the
expansion, ICS text and Google diff can be unit-tested
(test_calendar_export.py).

Times
-----
A session's optional `startTime` ("HH:MM", the athlete's local wall-clock
time) makes it a timed event lasting `durationMin`. Without one ("not
specified", the default and what every older entry has) it becomes an
all-day event on its date, marked free rather than busy. Races work the same
way, with `durationMin` being the expected finish time.

ICS times are written "floating" (no time zone), which every calendar app
reads as local time. Google events carry the browser's IANA time zone.

Replace semantics
-----------------
Every Google event this app writes is tagged with private extended
properties (ebApp, ebKey = "<entry id>@<date>", ebDate, ebHash). An export
over a date range lists the tagged events in that range and diffs them
against the schedule: new occurrences are inserted, changed ones updated in
place, ones no longer on the schedule deleted. Events the app didn't create
are never touched. ICS events use the same key as their UID, so re-importing
a file into Apple Calendar / Outlook updates events instead of duplicating
them.
"""

import datetime as dt
import hashlib
import json
import re

# Kept from the app's old name on purpose: it is in every exported event's UID
# and Google private property, so changing it would duplicate events already
# exported instead of replacing them.
APP_TAG = "energy-balance"
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

ZONE_LABELS = {1: "Recovery", 2: "Aerobic", 3: "Tempo", 4: "Threshold", 5: "VO2max"}
ACTIVITY_TYPES = ("Run", "Ride", "Swim", "Strength", "Other")
# Google Calendar event colour ids (1-11), roughly matching the app's chips.
GOOGLE_COLORS = {"Run": "6", "Ride": "9", "Swim": "7", "Strength": "3", "Other": "8", "race": "5"}


def clean_time(value):
    """'HH:MM' or None. Accepts 'H:MM' and 'HH:MM:SS' too; anything else
    (missing, blank, malformed) is "not specified"."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    m = re.match(r"^(\d{1,2}):(\d{2})(?::\d{2})?$", v)
    if not m:
        return None
    v = f"{int(m.group(1)):02d}:{m.group(2)}"
    return v if TIME_RE.match(v) else None


def normalize_activity_type(t):
    return t if t in ACTIVITY_TYPES else "Other"


def _date(s):
    return dt.date.fromisoformat(s)


def expand_schedule(schedule, from_date, to_date):
    """Every session and race dated from_date..to_date (inclusive, ISO
    strings or dates), sorted by date then start time (untimed first).
    Mirrors getScheduledSessionsForDate / expandPlannedOccurrences in the
    frontend: singles on their date, recurring entries on their weekdays
    within startDate..endDate minus skipDates, races on raceDate."""
    lo = _date(from_date) if isinstance(from_date, str) else from_date
    hi = _date(to_date) if isinstance(to_date, str) else to_date
    out = []

    def occ(s, date, is_race=False):
        return {
            "key": f"{s.get('id')}@{date.isoformat()}",
            "entryId": s.get("id"),
            "date": date.isoformat(),
            "isRace": is_race,
            "activityType": normalize_activity_type(s.get("activityType")),
            "zone": s.get("zone") if isinstance(s.get("zone"), int) else None,
            "durationMin": int(s.get("durationMin") or 0),
            "startTime": clean_time(s.get("startTime")),
            "notes": (s.get("notes") or "").strip(),
            "fuel": s.get("fuel") if isinstance(s.get("fuel"), dict) else None,
            "keySession": s.get("key") is True,
            "linkId": s.get("linkId") or s.get("id"),
            "followsId": (s.get("followsId") or None) if not is_race else None,
            "after": None,
        }

    for s in schedule or []:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        kind = s.get("kind")
        try:
            if kind == "race":
                d = _date(s["raceDate"])
                if lo <= d <= hi:
                    out.append(occ(s, d, True))
            elif kind == "single":
                d = _date(s["date"])
                if lo <= d <= hi:
                    out.append(occ(s, d))
            else:
                days = s.get("daysOfWeek") or []
                if not days or not s.get("startDate"):
                    continue
                start = max(lo, _date(s["startDate"]))
                end = min(hi, _date(s["endDate"])) if s.get("endDate") else hi
                skips = set(s.get("skipDates") or [])
                d = start
                while d <= end:
                    # JS getDay(): 0 = Sunday; Python weekday(): 0 = Monday.
                    if (d.weekday() + 1) % 7 in days and d.isoformat() not in skips:
                        out.append(occ(s, d))
                    d += dt.timedelta(days=1)
        except (KeyError, ValueError, TypeError):
            continue  # a malformed entry shouldn't sink the whole export
    by_date = {}
    for o in out:
        by_date.setdefault(o["date"], []).append(o)
    for day in by_date.values():
        resolve_bricks(day)
    # untimed: original order; brick followers right after their predecessor
    out.sort(key=lambda o: (o["date"], o["startTime"] or "~", not o["isRace"]))
    return out


def add_minutes(t, minutes):
    h, m = map(int, t.split(":"))
    total = h * 60 + m + int(minutes or 0)
    if total >= 24 * 60:
        return None
    return f"{total // 60:02d}:{total % 60:02d}"


def resolve_bricks(day):
    """Brick sessions (mirrors orderDaySessions in the frontend): a session
    with followsId starts when the session on the same date whose link id
    (linkId, else id) matches ends, chained. If that session isn't on the
    date, the follower keeps its own startTime. Sets startTime and `after`
    (the predecessor occurrence) in place."""
    by_link = {}
    for o in day:
        if not o["isRace"]:
            by_link.setdefault(o["linkId"], o)
    memo = {}

    def start(o, seen):
        if id(o) in memo:
            return memo[id(o)]
        p = by_link.get(o["followsId"]) if o["followsId"] else None
        t = o["startTime"]
        if p is not None and p is not o and id(o) not in seen:
            seen.add(id(o))
            ps = start(p, seen)
            t = add_minutes(ps, p["durationMin"]) if ps else None
            o["after"] = p
        memo[id(o)] = t
        return t

    resolved = [(o, start(o, set())) for o in day]
    for o, t in resolved:
        o["startTime"] = t


def fmt_duration(minutes):
    if minutes <= 0:
        return ""
    h, m = divmod(minutes, 60)
    if not h:
        return f"{m} min"
    return f"{h}h{m:02d}" if m else f"{h}h"


def event_from_occurrence(o):
    """Calendar-neutral event: summary, description, date, startTime,
    durationMin, allDay."""
    dur = fmt_duration(o["durationMin"])
    if o["isRace"]:
        title = o["notes"] or f"{o['activityType']} race"
        summary = f"🏆 {title}"
        lines = [f"Race · {o['activityType']}"]
        if dur:
            lines.append(f"Expected finish: {dur}")
    else:
        zone = f" Z{o['zone']}" if o["zone"] else ""
        summary = f"{o['activityType']}{zone}" + (f" · {dur}" if dur else "")
        if o["notes"]:
            summary += f" · {o['notes']}"
        lines = []
        if o["zone"]:
            lines.append(f"Zone {o['zone']} ({ZONE_LABELS.get(o['zone'], '')})")
        if dur:
            lines.append(f"Duration: {dur}")
        if o["keySession"]:
            lines.append("Key session")
        fuel = o["fuel"] or {}
        bits = []
        if fuel.get("carbGPerH"):
            bits.append(f"{fuel['carbGPerH']} g carbs/h")
        if fuel.get("fluidMlPerH"):
            bits.append(f"{fuel['fluidMlPerH']} ml fluid/h")
        if fuel.get("sodiumMgPerH"):
            bits.append(f"{fuel['sodiumMgPerH']} mg sodium/h")
        if bits:
            lines.append("Fueling: " + ", ".join(bits))
    if o.get("after"):
        a = o["after"]
        lines.insert(0, f"Brick: starts right after {a['activityType']}"
                        + (f" Z{a['zone']}" if a["zone"] else "") + (f" · {fmt_duration(a['durationMin'])}" if a["durationMin"] else ""))
    elif not o["startTime"]:
        lines.append("Start time not specified.")
    lines.append("")
    lines.append("From Fourth Discipline. Changes made here are overwritten on the next export; edit the schedule in the app instead.")
    timed = bool(o["startTime"]) and o["durationMin"] > 0
    return {
        "key": o["key"],
        "date": o["date"],
        "summary": summary,
        "description": "\n".join(lines),
        "startTime": o["startTime"] if timed else None,
        "durationMin": o["durationMin"],
        "allDay": not timed,
        "colorKey": "race" if o["isRace"] else o["activityType"],
    }


def build_events(schedule, from_date, to_date):
    return [event_from_occurrence(o) for o in expand_schedule(schedule, from_date, to_date)]


def _start_end(ev):
    """(start, end) as naive datetimes for timed events, dates for all-day."""
    d = _date(ev["date"])
    if ev["allDay"]:
        return d, d + dt.timedelta(days=1)
    hh, mm = map(int, ev["startTime"].split(":"))
    start = dt.datetime.combine(d, dt.time(hh, mm))
    return start, start + dt.timedelta(minutes=ev["durationMin"])


# ---------- ICS ----------

def _ics_escape(text):
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _ics_fold(line):
    """RFC 5545 §3.1: lines longer than 75 octets are folded with CRLF +
    space, never splitting a UTF-8 character."""
    out = []
    cur = b""
    limit = 75
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > limit:
            out.append(cur)
            cur = b" "
            limit = 75
        cur += b
    out.append(cur)
    return b"\r\n".join(out).decode("utf-8")


def ics_uid(key):
    return re.sub(r"[^A-Za-z0-9@._-]", "-", key) + "." + APP_TAG


def to_ics(events, calendar_name="Training (Fourth Discipline)", now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp = now.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Monotonic per export, so clients that compare SEQUENCE take the update.
    sequence = max(0, int((now - dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)).total_seconds() // 60))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Fourth Discipline//Training schedule//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(calendar_name)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    for ev in events:
        start, end = _start_end(ev)
        lines += ["BEGIN:VEVENT", f"UID:{ics_uid(ev['key'])}", f"DTSTAMP:{stamp}", f"SEQUENCE:{sequence}"]
        if ev["allDay"]:
            lines += [f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
                      f"DTEND;VALUE=DATE:{end.strftime('%Y%m%d')}",
                      "TRANSP:TRANSPARENT"]
        else:
            lines += [f"DTSTART:{start.strftime('%Y%m%dT%H%M%S')}",
                      f"DTEND:{end.strftime('%Y%m%dT%H%M%S')}",
                      "TRANSP:OPAQUE"]
        lines += [f"SUMMARY:{_ics_escape(ev['summary'])}",
                  f"DESCRIPTION:{_ics_escape(ev['description'])}",
                  "CATEGORIES:Training",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(l) for l in lines) + "\r\n"


# ---------- Google Calendar ----------

def google_event_body(ev, time_zone):
    start, end = _start_end(ev)
    if ev["allDay"]:
        when = {"start": {"date": start.isoformat()}, "end": {"date": end.isoformat()}}
        transparency = "transparent"
    else:
        tz = time_zone or "UTC"
        when = {"start": {"dateTime": start.isoformat(timespec="seconds"), "timeZone": tz},
                "end": {"dateTime": end.isoformat(timespec="seconds"), "timeZone": tz}}
        transparency = "opaque"
    body = {
        "summary": ev["summary"],
        "description": ev["description"],
        **when,
        "transparency": transparency,
        "colorId": GOOGLE_COLORS.get(ev.get("colorKey"), "8"),
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    body["extendedProperties"] = {"private": {
        "ebApp": APP_TAG, "ebKey": ev["key"], "ebDate": ev["date"], "ebHash": digest,
    }}
    return body


def google_list_window(from_date, to_date):
    """timeMin/timeMax (RFC 3339, UTC) wide enough to catch every tagged
    event dated from_date..to_date in any time zone; callers then filter on
    the ebDate property, which is exact."""
    lo = dt.datetime.combine(_date(from_date) - dt.timedelta(days=2), dt.time(0, 0))
    hi = dt.datetime.combine(_date(to_date) + dt.timedelta(days=3), dt.time(0, 0))
    return lo.strftime("%Y-%m-%dT%H:%M:%SZ"), hi.strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_google_sync(desired, existing, from_date, to_date):
    """desired: [google_event_body]; existing: events listed from Google
    (any; untagged ones and ones dated outside the range are ignored).
    Returns {"insert": [body], "update": [(eventId, body)], "delete": [eventId],
    "unchanged": n}. Duplicate tagged events for one key (e.g. from an
    interrupted earlier export) are collapsed: one is kept, the rest deleted."""
    by_key = {}
    delete = []
    for e in existing:
        props = ((e.get("extendedProperties") or {}).get("private") or {})
        if props.get("ebApp") != APP_TAG:
            continue
        d = props.get("ebDate") or ""
        if not (from_date <= d <= to_date):
            continue
        k = props.get("ebKey")
        if not k or k in by_key:
            delete.append(e["id"])
            continue
        by_key[k] = e
    insert, update, unchanged = [], [], 0
    seen = set()
    for body in desired:
        k = body["extendedProperties"]["private"]["ebKey"]
        if k in seen:
            continue
        seen.add(k)
        cur = by_key.get(k)
        if cur is None:
            insert.append(body)
        elif ((cur.get("extendedProperties") or {}).get("private") or {}).get("ebHash") == \
                body["extendedProperties"]["private"]["ebHash"]:
            unchanged += 1
        else:
            update.append((cur["id"], body))
    for k, e in by_key.items():
        if k not in seen:
            delete.append(e["id"])
    return {"insert": insert, "update": update, "delete": delete, "unchanged": unchanged}
