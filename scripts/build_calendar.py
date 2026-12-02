#!/usr/bin/env python3
"""Generate practices.ics from data.json for the Poppy Swim calendar.

Source of truth is data.json. After editing the practices or meets
sections, run this script so GitHub Pages serves a matching feed:

    python3 scripts/build_calendar.py

The hosted subscribe URL is

    webcal://grosskc.github.io/poppy-swim/practices.ics

and the HTTPS copy is

    https://grosskc.github.io/poppy-swim/practices.ics

Do not hand-edit practices.ics. The feed includes the weekly Blue Group
practice series plus upcoming meets and meets from the last 60 days
(info-only meets with no dates are omitted). Open entry deadlines for
meets Poppy is not entered in yet are included as separate events.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from icalendar import Calendar, Event, Timezone, TimezoneDaylight, TimezoneStandard, vRecur
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "scripts/build_calendar.py needs the icalendar package. Install it with: pip install icalendar"
    ) from exc

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data.json"
OUT_PATH = ROOT / "practices.ics"
CAL_URL = "https://grosskc.github.io/poppy-swim/practices.ics"
DASHBOARD_URL = "https://grosskc.github.io/poppy-swim/"
UID_HOST = "poppy-swim.grosskc.github.io"
MEET_UID_HOST = "poppy-swim"
MEET_LOOKBACK_DAYS = 60
MEET_DURATION = timedelta(hours=4)
ENTERED_STATUSES = {"entered", "swam", "declared", "in"}
SKIP_DEADLINE_STATUSES = {"not_eligible", "info_only", *ENTERED_STATUSES}

WEEKDAYS = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}
WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def load_data(path: Path) -> dict:
    return json.loads(path.read_text())


def parse_time(value: str):
    text = str(value).strip().upper().replace(" ", "")
    meridian = None
    if text.endswith("AM") or text.endswith("PM"):
        meridian = text[-2:]
        text = text[:-2]
    parts = text.split(":")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) > 1 else 0
    if meridian == "PM" and hour != 12:
        hour += 12
    if meridian == "AM" and hour == 12:
        hour = 0
    return hour, minute


def parse_iso_date(value: str) -> date:
    y, m, d = str(value).split("-")
    return date(int(y), int(m), int(d))


def weekday_index(value) -> int:
    if isinstance(value, int):
        return value
    key = str(value).strip().lower()
    if key not in WEEKDAYS:
        raise ValueError(f"Unknown weekday: {value!r}")
    return WEEKDAYS[key]


def first_on_or_after(start: date, weekday: int) -> date:
    delta = (weekday - start.weekday()) % 7
    return start + timedelta(days=delta)


def location_for(practices: dict, key: str | None) -> dict:
    locations = practices.get("locations") or {}
    if key and key in locations:
        return locations[key]
    return {"name": key or "", "shortName": key or "", "address": None}


def location_line(loc: dict) -> str:
    name = loc.get("name") or loc.get("shortName") or ""
    address = loc.get("address")
    if name and address:
        return f"{name}, {address}"
    return address or name


def short_name(loc: dict, fallback: str | None = None) -> str:
    return loc.get("shortName") or loc.get("name") or fallback or ""


def event_title(group: str, loc: dict, fallback: str | None = None) -> str:
    place = short_name(loc, fallback)
    label = f"Swim practice ({group})"
    return f"{label} · {place}" if place else label


def america_new_york_timezone() -> Timezone:
    tz = Timezone()
    tz.add("tzid", "America/New_York")
    tz.add("x-lic-location", "America/New_York")

    daylight = TimezoneDaylight()
    daylight.add("tzname", "EDT")
    daylight.add("tzoffsetfrom", timedelta(hours=-5))
    daylight.add("tzoffsetto", timedelta(hours=-4))
    daylight.add("dtstart", datetime(1970, 3, 8, 2, 0, 0))
    daylight.add("rrule", vRecur({"FREQ": ["YEARLY"], "BYMONTH": [3], "BYDAY": ["2SU"]}))
    tz.add_component(daylight)

    standard = TimezoneStandard()
    standard.add("tzname", "EST")
    standard.add("tzoffsetfrom", timedelta(hours=-4))
    standard.add("tzoffsetto", timedelta(hours=-5))
    standard.add("dtstart", datetime(1970, 11, 1, 2, 0, 0))
    standard.add("rrule", vRecur({"FREQ": ["YEARLY"], "BYMONTH": [11], "BYDAY": ["1SU"]}))
    tz.add_component(standard)
    return tz


def local_dt(day: date, hhmm: str) -> datetime:
    hour, minute = parse_time(hhmm)
    return datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=ET)


def add_local(component, name: str, instant: datetime) -> None:
    """Add a wall-clock datetime with TZID=America/New_York (not UTC)."""
    component.add(name, instant)
    component[name].params["TZID"] = "America/New_York"
    # icalendar may also emit a UTC form when tzinfo is present; force the
    # local naive value so iOS keeps 5:20 pm across DST changes.
    component[name].dt = instant.replace(tzinfo=None)
    component[name].params["TZID"] = "America/New_York"


def slot_key(weekday: int, start: str) -> tuple[int, tuple[int, int]]:
    return weekday, parse_time(start)


def changes_for_slot(changes: list, weekday: int, start: str) -> list[dict]:
    want = parse_time(start)
    matched = []
    for change in changes:
        if not change.get("date"):
            continue
        day = parse_iso_date(change["date"])
        if change.get("weekday") is not None:
            if weekday_index(change["weekday"]) != weekday:
                continue
        elif day.weekday() != weekday:
            continue
        if change.get("start") and parse_time(change["start"]) != want:
            continue
        matched.append(change)
    return matched



def replacement_times(change: dict, slot: dict) -> tuple[str, str]:
    """New wall-clock times for a one-off change.

    `start` / `end` on a change identify the weekly slot being replaced
    (and are used for EXDATE). The one-off uses `newStart` / `newEnd` when
    present, otherwise it keeps the slot's usual times.
    """
    start = change.get("newStart") or change.get("new_start") or slot["start"]
    end = change.get("newEnd") or change.get("new_end") or slot["end"]
    return start, end


def uid_for(group: str, weekday: int, suffix: str | None = None) -> str:
    slug = (group or "blue").strip().lower().replace(" ", "-")
    base = f"practice-{slug}-{WEEKDAY_NAMES[weekday]}"
    if suffix:
        base = f"{base}-{suffix}"
    return f"{base}@{UID_HOST}"


def make_weekly_event(
    practices: dict,
    slot: dict,
    series_start: date,
    generated_at: datetime,
) -> Event | None:
    group = practices.get("group") or "Blue"
    weekday = weekday_index(slot["weekday"])
    first = first_on_or_after(series_start, weekday)
    loc = location_for(practices, slot.get("location"))
    event = Event()
    event.add("uid", uid_for(group, weekday))
    event.add("dtstamp", generated_at)
    add_local(event, "dtstart", local_dt(first, slot["start"]))
    add_local(event, "dtend", local_dt(first, slot["end"]))
    event.add("rrule", vRecur({"FREQ": ["WEEKLY"]}))
    event.add("summary", event_title(group, loc, slot.get("location")))
    line = location_line(loc)
    if line:
        event.add("location", line)
    description_bits = [
        f"{group} Group practice" + (f", ages {practices['ages']}" if practices.get("ages") else "") + ".",
        "Dayton Raiders.",
    ]
    if loc.get("name") and loc.get("address"):
        description_bits.append(location_line(loc) + ".")
    event.add("description", " ".join(description_bits))
    event.add("url", CAL_URL)
    event.add("transp", "OPAQUE")
    event.add("status", "CONFIRMED")
    event.add("class", "PUBLIC")
    event.add("sequence", 0)
    event.add("categories", "Practice")

    in_range_cancels = []
    for change in changes_for_slot(practices.get("changes") or [], weekday, slot["start"]):
        if (change.get("type") or "cancellation").lower() not in {"cancellation", "canceled", "cancelled"}:
            continue
        day = parse_iso_date(change["date"])
        if day >= first:
            in_range_cancels.append(local_dt(day, slot["start"]))
    for instant in in_range_cancels:
        add_local(event, "exdate", instant)
    return event


def make_one_off_event(
    practices: dict,
    slot: dict,
    change: dict,
    generated_at: datetime,
) -> Event:
    group = practices.get("group") or "Blue"
    weekday = weekday_index(slot["weekday"])
    day = parse_iso_date(change["date"])
    loc_key = change.get("newLocation") or change.get("location") or slot.get("location")
    loc = location_for(practices, loc_key)
    start, end = replacement_times(change, slot)
    event = Event()
    event.add("uid", uid_for(group, weekday, day.strftime("%Y%m%d")))
    event.add("dtstamp", generated_at)
    add_local(event, "dtstart", local_dt(day, start))
    add_local(event, "dtend", local_dt(day, end))
    event.add("summary", event_title(group, loc, loc_key))
    line = location_line(loc)
    if line:
        event.add("location", line)
    note = change.get("note")
    desc = f"{group} Group practice (schedule change)."
    if note:
        desc += " " + note.rstrip(".") + "."
    event.add("description", desc)
    event.add("url", CAL_URL)
    event.add("transp", "OPAQUE")
    event.add("status", "CONFIRMED")
    event.add("class", "PUBLIC")
    event.add("sequence", 0)
    event.add("categories", "Practice")
    return event


def meet_uid(meet_id: str, suffix: str | None = None) -> str:
    base = f"meet-{meet_id}"
    if suffix:
        base = f"{base}-{suffix}"
    return f"{base}@{MEET_UID_HOST}"


def first_clock(value: str | None) -> str | None:
    """Return the first wall-clock time in a string such as '8:15 AM' or '11:15–12:10 PM'."""
    if not value:
        return None
    text = str(value).strip()
    match = re.search(r"(\d{1,2}(?::\d{2})?)\s*(AM|PM)?", text, re.I)
    if not match:
        return None
    clock = match.group(1)
    meridian = match.group(2)
    if not meridian:
        later = re.search(r"\b(AM|PM)\b", text[match.end() :], re.I)
        if later:
            meridian = later.group(1)
    if meridian:
        return f"{clock} {meridian.upper()}"
    return clock


def parse_deadline_value(value) -> datetime | date | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "T" in text:
        instant = datetime.fromisoformat(text)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=ET)
        return instant.astimezone(ET)
    try:
        return parse_iso_date(text)
    except ValueError:
        return None


def meet_dates(meet: dict) -> tuple[date, date] | None:
    start_raw = meet.get("startDate")
    end_raw = meet.get("endDate") or start_raw
    start_raw = start_raw or end_raw
    if not start_raw or not end_raw:
        return None
    try:
        start = parse_iso_date(start_raw)
        end = parse_iso_date(end_raw)
    except ValueError:
        return None
    if end < start:
        end = start
    return start, end


def meet_in_window(meet: dict, today: date, lookback: int = MEET_LOOKBACK_DAYS) -> bool:
    if (meet.get("poppy") or {}).get("status") == "info_only" and not meet_dates(meet):
        return False
    span = meet_dates(meet)
    if not span:
        return False
    _start, end = span
    return end >= today - timedelta(days=lookback)


def venue_location(meet: dict) -> str:
    venue = meet.get("venue") or {}
    if not isinstance(venue, dict):
        return ""
    return location_line({"name": venue.get("name") or "", "address": venue.get("address")})


def session_start_clock(session: dict) -> str | None:
    return first_clock(session.get("deckOpens")) or first_clock(session.get("warmup")) or first_clock(session.get("start"))


def timed_session_start(meet: dict) -> datetime | None:
    """If every session with a clock time falls on one date, return the earliest start."""
    starts: list[datetime] = []
    dates: set[date] = set()
    for session in meet.get("sessions") or []:
        clock = session_start_clock(session)
        if not clock:
            continue
        raw_day = session.get("date") or meet.get("startDate")
        if not raw_day:
            continue
        try:
            day = parse_iso_date(raw_day)
        except ValueError:
            continue
        dates.add(day)
        starts.append(local_dt(day, clock))
    if not starts or len(dates) != 1:
        return None
    return min(starts)


def event_number_lookup(meet: dict) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for offered in meet.get("offeredEvents") or []:
        name = (offered.get("name") or "").strip().lower()
        number = offered.get("number")
        if name and number not in (None, ""):
            mapping[name] = str(number)
    for row in meet.get("entries") or []:
        name = (row.get("name") or "").strip().lower()
        number = row.get("eventNumber")
        if name and number not in (None, "") and name not in mapping:
            mapping[name] = str(number)
    return mapping


def format_event_item(item: str, numbers: dict[str, str]) -> str:
    text = str(item).strip()
    if not text:
        return text
    # Keep an already-present event number such as "(111)" or "Ev 111".
    # Do not treat the distance in "100 Breast" as an event number.
    if re.search(r"\((?:ev(?:ent)?\.?\s*)?\d{1,4}\)|\bev(?:ent)?\.?\s*\d{1,4}\b", text, re.I):
        return text
    number = numbers.get(text.lower())
    if number:
        return f"{text} ({number})"
    return text


def declared_event_lines(meet: dict) -> list[str]:
    poppy = meet.get("poppy") or {}
    numbers = event_number_lookup(meet)
    lines = []
    events = poppy.get("events") or []
    for group in events:
        items = [format_event_item(item, numbers) for item in (group.get("items") or []) if item]
        if not items:
            continue
        session = (group.get("session") or "").strip()
        if session:
            lines.append(f"{session}: {', '.join(items)}")
        else:
            lines.append(", ".join(items))
    relay_note = (poppy.get("relayNote") or "").strip()
    if relay_note:
        lines.append(relay_note)
    elif poppy.get("relaysChecked") is False and events:
        lines.append("Relays still need coach approval.")
    return lines


def ehls_lines(meet: dict) -> list[str]:
    rows = meet.get("entries") or []
    if not rows:
        return []
    lines = ["Heat / lane:"]
    current_key = None
    for row in rows:
        key = (row.get("dayLabel") or row.get("date") or "", row.get("session") or "")
        if key != current_key:
            current_key = key
            head = " · ".join(part for part in key if part)
            if head:
                lines.append(head)
        number = row.get("eventNumber")
        name = row.get("name") or "Event"
        ev = f"{name} ({number})" if number not in (None, "") else name
        bits = [ev]
        if row.get("heat") not in (None, ""):
            bits.append(f"Heat {row['heat']}")
        if row.get("lane") not in (None, ""):
            bits.append(f"Lane {row['lane']}")
        if row.get("status"):
            bits.append(str(row["status"]))
        lines.append(", ".join(bits))
    return lines


def session_time_lines(meet: dict) -> list[str]:
    lines = []
    for session in meet.get("sessions") or []:
        bits = []
        if session.get("label"):
            bits.append(session["label"])
        if session.get("date"):
            bits.append(session["date"])
        if session.get("deckOpens"):
            bits.append(f"Deck opens {session['deckOpens']}")
        if session.get("warmup"):
            bits.append(f"Warm-up {session['warmup']}")
        if session.get("start"):
            bits.append(f"Start {session['start']}")
        if session.get("notes"):
            bits.append(session["notes"])
        if bits:
            lines.append(" · ".join(str(bit) for bit in bits))
    return lines


def meet_description(meet: dict, *, estimated_end: bool = False) -> str:
    poppy = meet.get("poppy") or {}
    entry = meet.get("entry") or {}
    paragraphs: list[str] = []

    status = (poppy.get("statusLabel") or poppy.get("status") or "").strip()
    if status:
        paragraphs.append(status)

    declared = declared_event_lines(meet)
    if declared:
        paragraphs.append("Events: " + " ".join(declared) if len(declared) == 1 and ":" not in declared[0] else "Events:\n" + "\n".join(declared))

    ehls = ehls_lines(meet)
    if ehls:
        paragraphs.append("\n".join(ehls))

    times = session_time_lines(meet)
    if times:
        paragraphs.append("Session times:\n" + "\n".join(times))
    if estimated_end:
        paragraphs.append("The end time is estimated.")

    deadline_bits = []
    if entry.get("deadlineLabel"):
        deadline_bits.append(entry["deadlineLabel"])
    elif entry.get("deadline"):
        deadline_bits.append(str(entry["deadline"]))
    if entry.get("hostDeadlineLabel"):
        deadline_bits.append(entry["hostDeadlineLabel"])
    if deadline_bits:
        paragraphs.append("Entry deadline: " + "; ".join(deadline_bits) + ".")
    if entry.get("fee"):
        paragraphs.append("Fee: " + str(entry["fee"]).rstrip(".") + ".")
    if entry.get("maxEventsLabel"):
        paragraphs.append(entry["maxEventsLabel"].rstrip(".") + ".")

    flags = meet.get("flags") or []
    if flags:
        paragraphs.append("Note: " + "; ".join(str(flag) for flag in flags) + ".")
    if meet.get("notes"):
        paragraphs.append(str(meet["notes"]).rstrip(".") + ".")

    link_lines = []
    for link in meet.get("links") or []:
        label = (link.get("label") or "Link").strip()
        url = (link.get("url") or "").strip()
        if url:
            link_lines.append(f"{label}: {url}")
    link_lines.append(f"Family dashboard: {DASHBOARD_URL}")
    paragraphs.append("\n".join(link_lines))
    return "\n\n".join(part for part in paragraphs if part)


def add_all_day(event: Event, start: date, end: date) -> None:
    event.add("dtstart", start)
    event.add("dtend", end + timedelta(days=1))


def event_fingerprint(event: Event) -> str:
    def norm(field: str) -> str:
        value = event.get(field)
        if value is None:
            return ""
        raw = value.dt if hasattr(value, "dt") else value
        return str(raw)

    return "\n".join(
        [
            norm("summary"),
            norm("location"),
            norm("dtstart"),
            norm("dtend"),
            norm("description"),
            norm("url"),
        ]
    )


def load_prior_meet_state(path: Path) -> dict[str, tuple[int, datetime | None, str]]:
    if not path.exists():
        return {}
    try:
        cal = Calendar.from_ical(path.read_bytes())
    except Exception:
        return {}
    state: dict[str, tuple[int, datetime | None, str]] = {}
    for component in cal.walk("VEVENT"):
        uid = str(component.get("uid") or "")
        if not uid.startswith("meet-"):
            continue
        sequence = int(component.get("sequence") or 0)
        stamp = component.decoded("dtstamp") if component.get("dtstamp") else None
        state[uid] = (sequence, stamp, event_fingerprint(component))
    return state


def apply_meet_sequence(event: Event, prior: dict, generated_at: datetime) -> None:
    uid = str(event.get("uid"))
    fingerprint = event_fingerprint(event)
    if uid in prior:
        sequence, stamp, old = prior[uid]
        if old == fingerprint:
            event["sequence"] = sequence
            if stamp is not None:
                event["dtstamp"] = stamp
            return
        event["sequence"] = sequence + 1
        event["dtstamp"] = generated_at
        return
    event["sequence"] = 0


def meet_url(meet: dict) -> str:
    for link in meet.get("links") or []:
        url = (link.get("url") or "").strip()
        label = (link.get("label") or "").lower()
        if url and "captyn meet" in label:
            return url
    for link in meet.get("links") or []:
        url = (link.get("url") or "").strip()
        if url:
            return url
    return DASHBOARD_URL


def make_meet_event(meet: dict, generated_at: datetime) -> Event | None:
    span = meet_dates(meet)
    if not span:
        return None
    start, end = span
    event = Event()
    event.add("uid", meet_uid(str(meet.get("id") or meet.get("name") or "unknown")))
    event.add("dtstamp", generated_at)
    timed_start = timed_session_start(meet)
    estimated_end = False
    if timed_start is not None and start == end:
        add_local(event, "dtstart", timed_start)
        add_local(event, "dtend", timed_start + MEET_DURATION)
        estimated_end = True
    else:
        add_all_day(event, start, end)
    event.add("summary", f"Poppy meet: {meet.get('name') or 'Meet'}")
    location = venue_location(meet)
    if location:
        event.add("location", location)
    event.add("description", meet_description(meet, estimated_end=estimated_end))
    event.add("url", meet_url(meet))
    event.add("transp", "OPAQUE")
    event.add("status", "CONFIRMED")
    event.add("class", "PUBLIC")
    event.add("sequence", 0)
    event.add("categories", "Meet")
    return event


def should_emit_deadline(meet: dict, today: date, now: datetime) -> bool:
    entry = meet.get("entry") or {}
    if not entry.get("open"):
        return False
    status = ((meet.get("poppy") or {}).get("status") or "").strip().lower()
    if status in SKIP_DEADLINE_STATUSES:
        return False
    deadline = parse_deadline_value(entry.get("deadline"))
    if deadline is None:
        return False
    if isinstance(deadline, datetime):
        return deadline >= now
    return deadline >= today


def make_deadline_event(meet: dict, generated_at: datetime) -> Event | None:
    entry = meet.get("entry") or {}
    deadline = parse_deadline_value(entry.get("deadline"))
    if deadline is None:
        return None
    event = Event()
    event.add("uid", meet_uid(str(meet.get("id") or meet.get("name") or "unknown"), "deadline"))
    event.add("dtstamp", generated_at)
    if isinstance(deadline, datetime):
        instant = deadline.astimezone(ET).replace(second=0, microsecond=0)
        # Prefer a clean 30-minute block ending on the hour when the
        # deadline is 11:59 PM (or any :59).
        if instant.minute >= 45:
            start = instant.replace(minute=30)
            end = (instant + timedelta(days=1)).replace(hour=0, minute=0)
        else:
            end = instant
            start = end - timedelta(minutes=30)
            if start.date() != end.date():
                start = end.replace(hour=0, minute=0)
        add_local(event, "dtstart", start)
        add_local(event, "dtend", end)
        event.add("transp", "TRANSPARENT")
    else:
        add_all_day(event, deadline, deadline)
        event.add("transp", "TRANSPARENT")
    name = meet.get("name") or "Meet"
    event.add("summary", f"Poppy meet entry deadline: {name}")
    location = venue_location(meet)
    if location:
        event.add("location", location)
    bits = [
        (meet.get("poppy") or {}).get("statusLabel") or "Poppy is not entered yet.",
        (entry.get("deadlineLabel") or f"Deadline {deadline}.").rstrip(".") + ".",
    ]
    if entry.get("fee"):
        bits.append("Fee: " + str(entry["fee"]).rstrip(".") + ".")
    captyn = meet_url(meet)
    if captyn and captyn != DASHBOARD_URL:
        bits.append(f"Captyn meet page: {captyn}")
    else:
        bits.append("Captyn: https://daytonraiders.captyn.com")
    bits.append(f"Family dashboard: {DASHBOARD_URL}")
    event.add("description", "\n\n".join(bits))
    event.add("url", captyn if captyn else DASHBOARD_URL)
    event.add("status", "CONFIRMED")
    event.add("class", "PUBLIC")
    event.add("sequence", 0)
    event.add("categories", "Meet deadline")
    return event


def add_meet_events(cal: Calendar, data: dict, generated_at: datetime, prior: dict) -> None:
    today = generated_at.astimezone(ET).date()
    now = generated_at.astimezone(ET)
    for meet in data.get("meets") or []:
        if not meet_in_window(meet, today):
            continue
        event = make_meet_event(meet, generated_at)
        if event is not None:
            apply_meet_sequence(event, prior, generated_at)
            cal.add_component(event)
        if should_emit_deadline(meet, today, now):
            deadline_event = make_deadline_event(meet, generated_at)
            if deadline_event is not None:
                apply_meet_sequence(deadline_event, prior, generated_at)
                cal.add_component(deadline_event)


def matching_slot(weekly: list, change: dict) -> dict | None:
    day = parse_iso_date(change["date"])
    weekday = weekday_index(change["weekday"]) if change.get("weekday") is not None else day.weekday()
    for slot in weekly:
        if weekday_index(slot["weekday"]) != weekday:
            continue
        if change.get("start") and parse_time(change["start"]) != parse_time(slot["start"]):
            continue
        return slot
    return None


def build_calendar(data: dict, generated_at: datetime | None = None, prior_path: Path | None = None) -> Calendar:
    practices = data.get("practices")
    if not practices or not practices.get("weekly"):
        raise SystemExit("data.json is missing practices.weekly")

    generated_at = (generated_at or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    series_start = parse_iso_date(practices.get("seriesStart") or "2026-11-16")
    cal_name = practices.get("calendarName") or "Poppy Swim Practice"
    group = practices.get("group") or "Blue"

    cal = Calendar()
    cal.add("prodid", "-//Poppy Swim//Practice Calendar//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("name", cal_name)
    cal.add("x-wr-calname", cal_name)
    cal.add(
        "x-wr-caldesc",
        f"Poppy Gawelek-Gross, Dayton Raiders {group} Group practice schedule and meet events.",
    )
    cal.add("x-wr-timezone", "America/New_York")
    cal.add("url", CAL_URL)
    cal.add("refresh-interval", timedelta(hours=12), parameters={"VALUE": "DURATION"})
    cal.add("x-published-ttl", "PT12H")
    cal.add_component(america_new_york_timezone())

    weekly = practices["weekly"]
    for slot in weekly:
        event = make_weekly_event(practices, slot, series_start, generated_at)
        if event is not None:
            cal.add_component(event)

    # One-off replacements (time or location changes) sit alongside the
    # weekly series. The original occurrence is excluded above when the
    # change is a cancellation; for a "change", also exclude the regular slot.
    for change in practices.get("changes") or []:
        kind = (change.get("type") or "").lower()
        if kind not in {"change", "replacement", "one-off", "oneoff"}:
            continue
        slot = matching_slot(weekly, change)
        if not slot:
            continue
        day = parse_iso_date(change["date"])
        first = first_on_or_after(series_start, weekday_index(slot["weekday"]))
        if day < first:
            continue
        # Attach an EXDATE to the weekly event we already added.
        uid = uid_for(practices.get("group") or "Blue", weekday_index(slot["weekday"]))
        for component in cal.walk("VEVENT"):
            if str(component.get("uid")) == uid:
                add_local(component, "exdate", local_dt(day, slot["start"]))
                break
        cal.add_component(make_one_off_event(practices, slot, change, generated_at))

    # Meet events are appended after the practice series so existing practice
    # UIDs and RRULEs stay unchanged.
    add_meet_events(cal, data, generated_at, load_prior_meet_state(prior_path or OUT_PATH))

    return cal


def ics_bytes(cal: Calendar) -> bytes:
    payload = cal.to_ical()
    # to_ical already uses CRLF; make sure the file ends with a CRLF line.
    if not payload.endswith(b"\r\n"):
        payload += b"\r\n"
    return payload


def expand_events(cal: Calendar, start: date, end: date) -> list[dict]:
    """Expand weekly practices (with EXDATE) between start and end inclusive."""
    occurrences = []
    window_start = datetime(start.year, start.month, start.day, 0, 0, 0, tzinfo=ET)
    window_end = datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=ET)
    for component in cal.walk("VEVENT"):
        dtstart = component.decoded("dtstart")
        dtend = component.decoded("dtend")
        if isinstance(dtstart, datetime) and dtstart.tzinfo is None:
            dtstart = dtstart.replace(tzinfo=ET)
        if isinstance(dtend, datetime) and dtend.tzinfo is None:
            dtend = dtend.replace(tzinfo=ET)
        duration = dtend - dtstart
        summary = str(component.get("summary"))
        location = str(component.get("location") or "")
        exdates = set()
        exdate_field = component.get("exdate")
        if exdate_field:
            raw = exdate_field if isinstance(exdate_field, list) else [exdate_field]
            for item in raw:
                dts = item.dts if hasattr(item, "dts") else [item]
                for stamp in dts:
                    value = stamp.dt if hasattr(stamp, "dt") else stamp
                    if isinstance(value, datetime) and value.tzinfo is None:
                        value = value.replace(tzinfo=ET)
                    exdates.add(value)

        rrule = component.get("rrule")
        starts = []
        if rrule:
            day = dtstart
            # All practice rules are FREQ=WEEKLY with no end.
            while day.date() <= end:
                starts.append(day)
                day = day + timedelta(days=7)
        else:
            starts.append(dtstart)

        for instant in starts:
            if instant in exdates:
                continue
            if instant < window_start or instant > window_end:
                continue
            occurrences.append(
                {
                    "start": instant,
                    "end": instant + duration,
                    "summary": summary,
                    "location": location,
                }
            )
    occurrences.sort(key=lambda row: row["start"])
    return occurrences


def expected_from_data(data: dict, start: date, end: date) -> list[dict]:
    practices = data["practices"]
    series_start = parse_iso_date(practices.get("seriesStart") or "2026-11-16")
    expected = []
    day = start
    while day <= end:
        for slot in practices["weekly"]:
            if day.weekday() != weekday_index(slot["weekday"]):
                continue
            first = first_on_or_after(series_start, day.weekday())
            if day < first:
                continue
            skip = False
            replacement = None
            for change in changes_for_slot(practices.get("changes") or [], day.weekday(), slot["start"]):
                if parse_iso_date(change["date"]) != day:
                    continue
                kind = (change.get("type") or "cancellation").lower()
                if kind in {"cancellation", "canceled", "cancelled"}:
                    skip = True
                elif kind in {"change", "replacement", "one-off", "oneoff"}:
                    replacement = change
            if skip:
                continue
            if replacement:
                loc = location_for(
                    practices,
                    replacement.get("newLocation") or replacement.get("location") or slot.get("location"),
                )
                st, en = replacement_times(replacement, slot)
            else:
                loc = location_for(practices, slot.get("location"))
                st, en = slot["start"], slot["end"]
            expected.append(
                {
                    "start": local_dt(day, st),
                    "end": local_dt(day, en),
                    "summary": event_title(practices.get("group") or "Blue", loc, slot.get("location")),
                    "location": location_line(loc),
                }
            )
        day += timedelta(days=1)
    return expected


def fmt_when(instant: datetime) -> str:
    local = instant.astimezone(ET)
    return local.strftime("%a %b %-d %-I:%M %p").replace(" 0", " ")


def validate(cal: Calendar, data: dict, weeks: int = 2) -> int:
    text = cal.to_ical().decode("utf-8")
    problems = []
    required = [
        "BEGIN:VCALENDAR",
        "BEGIN:VTIMEZONE",
        "TZID:America/New_York",
        "X-WR-CALNAME:Poppy Swim Practice",
        "X-PUBLISHED-TTL:PT12H",
        "RRULE:FREQ=WEEKLY",
    ]
    for token in required:
        if token not in text:
            problems.append(f"missing {token}")
    if "REFRESH-INTERVAL" not in text or "PT12H" not in text:
        problems.append("missing REFRESH-INTERVAL PT12H")
    if "BEGIN:VALARM" in text:
        problems.append("unexpected VALARM (subscribers set their own alerts)")

    # Confirm TZID is used on timed DTSTART values rather than UTC Z timestamps.
    # All-day meet events use VALUE=DATE and correctly omit TZID.
    for component in cal.walk("VEVENT"):
        dtstart = component.get("dtstart")
        raw = dtstart.dt if dtstart is not None and hasattr(dtstart, "dt") else None
        if isinstance(raw, datetime):
            tzid = dtstart.params.get("TZID") if dtstart is not None else None
            if tzid != "America/New_York":
                problems.append(f"DTSTART missing TZID America/New_York: {dtstart}")
        elif not isinstance(raw, date):
            problems.append(f"DTSTART is not a date or datetime: {dtstart}")
        if "VALARM" in component:
            problems.append("VEVENT contains VALARM")

    today = datetime.now(ET).date()
    # Prefer a stable window around the published series start when it is
    # still current, so the check is deterministic in this snapshot.
    series_start = parse_iso_date(data["practices"].get("seriesStart") or "2026-11-16")
    window_start = max(today, series_start) if today > date(2020, 1, 1) else series_start
    # For this feed the published start is Nov 16, 2026; use that when
    # validating "the next 2 weeks" as of publish time.
    if today <= date(2026, 11, 16):
        window_start = series_start
    window_end = window_start + timedelta(days=weeks * 7 - 1)

    # Compare only the practice series. Meet events are validated separately
    # so a meet falling in the 2-week window does not fail the weekly check.
    practice_cal = Calendar()
    for component in cal.walk("VEVENT"):
        categories = component.get("categories")
        cats = []
        if categories is not None:
            cats = [str(c).lower() for c in (categories.cats if hasattr(categories, "cats") else [categories])]
        if any(cat == "practice" for cat in cats) or str(component.get("summary") or "").startswith("Swim practice"):
            practice_cal.add_component(component)
    got = expand_events(practice_cal, window_start, window_end)
    expected = expected_from_data(data, window_start, window_end)
    print(f"Expanded events {window_start.isoformat()} through {window_end.isoformat()}:")
    if not got:
        problems.append("expansion produced no events")
    for row in got:
        loc = short_name({"name": row["location"]}, "")
        # Prefer the short place from the summary after the dot.
        print(f"  {fmt_when(row['start'])}–{row['end'].astimezone(ET).strftime('%-I:%M %p').lstrip()}  {row['summary']}")

    def sig(row):
        return (
            row["start"].astimezone(ET).replace(tzinfo=None),
            row["end"].astimezone(ET).replace(tzinfo=None),
            row["summary"],
        )

    got_sig = [sig(r) for r in got]
    exp_sig = [sig(r) for r in expected]
    if got_sig != exp_sig:
        problems.append("expansion did not match the weekly schedule")
        print("Expected:")
        for row in expected:
            print(f"  {fmt_when(row['start'])}–{row['end'].astimezone(ET).strftime('%-I:%M %p').lstrip()}  {row['summary']}")

    # Friday Nov 13 cancellation should only appear if that date is in range.
    friday_cancel = date(2026, 11, 13)
    has_nov13 = any(row["start"].astimezone(ET).date() == friday_cancel for row in got)
    if window_start <= friday_cancel <= window_end:
        if has_nov13:
            problems.append("Nov 13 cancellation was not applied as EXDATE")
    else:
        if has_nov13:
            problems.append("Nov 13 appeared even though it is outside the series start")
        # Practice EXDATE only — meet events from that weekend may still appear.
        practice_ics = practice_cal.to_ical().decode("utf-8")
        if "EXDATE" in practice_ics and "20261113" in practice_ics:
            problems.append("Nov 13 EXDATE was written even though it is before series start")

    meet_events = [
        component
        for component in cal.walk("VEVENT")
        if str(component.get("uid") or "").startswith("meet-")
    ]
    if not meet_events:
        problems.append("no meet events were added to the calendar")
    else:
        print("Meet events:")
        for component in meet_events:
            start = component.decoded("dtstart")
            end = component.decoded("dtend")
            summary = component.get("summary")
            if isinstance(start, datetime):
                start_s = fmt_when(start if start.tzinfo else start.replace(tzinfo=ET))
                end_local = end if isinstance(end, datetime) else end
                if isinstance(end_local, datetime):
                    if end_local.tzinfo is None:
                        end_local = end_local.replace(tzinfo=ET)
                    end_s = end_local.astimezone(ET).strftime("%-I:%M %p").lstrip()
                else:
                    end_s = str(end_local)
                print(f"  {start_s}–{end_s}  {summary}")
            else:
                end_s = (end - timedelta(days=1)).isoformat() if isinstance(end, date) else str(end)
                print(f"  {start.isoformat()}–{end_s} (all day)  {summary}")
        uids = [str(c.get("uid")) for c in meet_events]
        if len(uids) != len(set(uids)):
            problems.append("duplicate meet UIDs")

    if problems:
        print("Validation failed:", file=sys.stderr)
        for problem in problems:
            print("  -", problem, file=sys.stderr)
        return 1
    print("Validation passed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate practices.ics from data.json")
    parser.add_argument("--data", type=Path, default=DATA_PATH, help="Path to data.json")
    parser.add_argument("--out", type=Path, default=OUT_PATH, help="Path to write practices.ics")
    parser.add_argument("--check-only", action="store_true", help="Validate without writing")
    args = parser.parse_args()

    data = load_data(args.data)
    cal = build_calendar(data, prior_path=args.out)
    payload = ics_bytes(cal)
    # Round-trip through icalendar to confirm the bytes parse.
    parsed = Calendar.from_ical(payload)
    status = validate(parsed, data)
    if args.check_only:
        return status
    args.out.write_bytes(payload)
    print(f"Wrote {args.out} ({len(payload)} bytes, {len(list(parsed.walk('VEVENT')))} events)")
    return status


if __name__ == "__main__":
    sys.exit(main())
