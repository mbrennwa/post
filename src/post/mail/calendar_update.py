# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Update or cancel a calendar event from a newer invite (#586).

Text-only logic, so it can be tested without Evolution Data Server; the
calendar access itself lives in :mod:`post.mail.calendar_write`.

When Post adds or updates an event it stores the invite's version and a short
fingerprint of each field (title, time, place, link, description) in a hidden
``X-POST-INVITE`` property. On the next update this tells apart a field the
user edited in the calendar (a conflict) from one that still holds the last
invite's value (a normal update).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from post.mail.calendar_invite import (
    _ICS_PROP_RE,
    _extract_tzid,
    _iana_zone,
    _parse_duration,
    _parse_ics_datetime,
    _parse_iso_datetime_string,
    _unescape_ics_text,
    build_vevent_ics,
    format_invite_when,
    unfold_ics,
)

STAMP_PROP = "X-POST-INVITE"
# A copy made with "Add as New Event" has its own UID; these name the meeting
# (and occurrence) it belongs to, so a cancellation removes it too.
MEETING_UID_PROP = "X-POST-MEETING-UID"
MEETING_RID_PROP = "X-POST-MEETING-RID"

FIELD_ORDER = ("title", "when", "place", "link", "notes")
FIELD_LABELS = {
    "title": "Title",
    "when": "Time",
    "place": "Place",
    "link": "Meeting link",
    "notes": "Description",
}
# Event properties each field owns; an update replaces all of them together.
_FIELD_PROPS = {
    "title": ("SUMMARY",),
    "when": ("DTSTART", "DTEND", "DURATION", "RRULE", "RDATE"),
    "place": ("LOCATION",),
    "link": ("URL",),
    "notes": ("DESCRIPTION",),
}

# Plan outcomes.
CHANGES = "changes"
UP_TO_DATE = "up_to_date"
OLDER = "older"
REMOVE = "remove"


class VEvent:
    """One VEVENT as unfolded lines. Nested components (VALARM) stay verbatim."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)

    @classmethod
    def all_from_text(cls, text: str) -> list[VEvent]:
        """Every top-level VEVENT in *text* (a VEVENT or a VCALENDAR)."""
        events: list[VEvent] = []
        current: list[str] | None = None
        depth = 0
        for raw in unfold_ics(text or "").split("\n"):
            line = raw.rstrip("\r")
            if not line.strip():
                continue
            upper = line.upper()
            if current is None:
                if upper == "BEGIN:VEVENT":
                    current = [line]
                    depth = 0
                continue
            current.append(line)
            if upper.startswith("BEGIN:"):
                depth += 1
            elif upper.startswith("END:"):
                if depth == 0 and upper == "END:VEVENT":
                    events.append(cls(current))
                    current = None
                else:
                    depth = max(0, depth - 1)
        return events

    @classmethod
    def from_text(cls, text: str) -> VEvent:
        events = cls.all_from_text(text)
        if not events:
            raise ValueError("No VEVENT in calendar data")
        return events[0]

    def copy(self) -> VEvent:
        return VEvent(self.lines)

    def to_text(self) -> str:
        return "\r\n".join(self.lines) + "\r\n"

    def _props(self) -> list[tuple[int, str, str, str]]:
        """(line index, NAME, params, value) of the event's own properties."""
        out: list[tuple[int, str, str, str]] = []
        depth = 0
        for index in range(1, len(self.lines) - 1):
            line = self.lines[index]
            upper = line.upper()
            if upper.startswith("BEGIN:"):
                depth += 1
                continue
            if upper.startswith("END:"):
                depth = max(0, depth - 1)
                continue
            if depth:
                continue
            match = _ICS_PROP_RE.match(line)
            if match:
                out.append((index, match.group(1).upper(), match.group(2), match.group(3)))
        return out

    def get(self, name: str) -> tuple[str, str] | None:
        """(params, raw value) of the first *name* property."""
        name = name.upper()
        for _index, prop, params, value in self._props():
            if prop == name:
                return params, value
        return None

    def get_all(self, name: str) -> list[tuple[str, str]]:
        name = name.upper()
        return [(p, v) for _i, prop, p, v in self._props() if prop == name]

    def text(self, name: str) -> str:
        found = self.get(name)
        return _unescape_ics_text(found[1]).strip() if found else ""

    def has(self, name: str) -> bool:
        return self.get(name) is not None

    def remove(self, *names: str) -> None:
        wanted = {n.upper() for n in names}
        drop = {index for index, prop, _p, _v in self._props() if prop in wanted}
        self.lines = [line for i, line in enumerate(self.lines) if i not in drop]

    def _insert_at(self) -> int:
        """Before the first nested component, else before END:VEVENT."""
        for index in range(1, len(self.lines) - 1):
            if self.lines[index].upper().startswith("BEGIN:"):
                return index
        return len(self.lines) - 1

    def add_line(self, line: str) -> None:
        self.lines.insert(self._insert_at(), line)

    def set(self, name: str, params: str, value: str) -> None:
        """Replace every *name* property with a single one."""
        line = f"{name.upper()}{params}:{value}"
        props = [index for index, prop, _p, _v in self._props() if prop == name.upper()]
        if props:
            self.lines[props[0]] = line
            drop = set(props[1:])
            self.lines = [ln for i, ln in enumerate(self.lines) if i not in drop]
        else:
            self.add_line(line)

    # --- identity -----------------------------------------------------------

    @property
    def uid(self) -> str:
        return self.text("UID")

    @property
    def recurrence_id(self) -> str | None:
        found = self.get("RECURRENCE-ID")
        if not found:
            return None
        return _instant_key(_parse_ics_datetime(found[1], found[0]))

    @property
    def is_series(self) -> bool:
        return self.has("RRULE") or self.has("RDATE")

    @property
    def sequence(self) -> int:
        try:
            return max(0, int(self.text("SEQUENCE") or 0))
        except ValueError:
            return 0

    def start(self) -> datetime | date | None:
        found = self.get("DTSTART")
        return _parse_ics_datetime(found[1], found[0]) if found else None

    def end(self) -> datetime | date | None:
        found = self.get("DTEND")
        if found:
            return _parse_ics_datetime(found[1], found[0])
        start = self.start()
        duration = self.get("DURATION")
        if start is not None and duration:
            delta = _parse_duration(duration[1])
            if delta is not None:
                return start + delta
        return None


# --- field values -------------------------------------------------------------


def _instant_key(value: datetime | date | None) -> str:
    """Comparable text for a time: UTC for zoned times, else as given."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    return value.isoformat()


def _normalize_rrule(rule: str) -> str:
    parts = [p.strip().upper() for p in rule.split(";") if p.strip()]
    return ";".join(sorted(parts))


def _normalize_text(value: str) -> str:
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def field_value(event: VEvent, key: str) -> str:
    """Comparable value of one field of *event*."""
    if key == "title":
        return _normalize_text(event.text("SUMMARY"))
    if key == "when":
        rrule = event.get("RRULE")
        rdates = sorted(_normalize_text(v) for _p, v in event.get_all("RDATE"))
        return "|".join(
            [
                _instant_key(event.start()),
                _instant_key(event.end()),
                _normalize_rrule(rrule[1]) if rrule else "",
                ",".join(rdates),
            ]
        )
    if key == "place":
        return _normalize_text(event.text("LOCATION"))
    if key == "link":
        return _normalize_text(event.text("URL"))
    if key == "notes":
        return _normalize_text(event.text("DESCRIPTION"))
    raise KeyError(key)


def _fingerprint(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]


def _time_display(value: datetime | date | None) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    if isinstance(value, datetime):
        return value.isoformat(), False
    return value.isoformat(), True


def describe_when(event: VEvent) -> str:
    start, all_day = _time_display(event.start())
    end, _ = _time_display(event.end())
    text = format_invite_when({"start": start, "end": end, "all_day": all_day}) or ""
    if event.is_series:
        text = f"{text} (repeats)" if text else "Repeats"
    return text


def field_display(event: VEvent, key: str) -> str:
    """What the dialog shows for one field."""
    if key == "when":
        return describe_when(event)
    return {
        "title": event.text("SUMMARY"),
        "place": event.text("LOCATION"),
        "link": event.text("URL"),
        "notes": event.text("DESCRIPTION"),
    }[key]


def describe_event(event: VEvent) -> str:
    """One line naming an event: title and time."""
    title = event.text("SUMMARY") or "Untitled"
    when = describe_when(event)
    return f"{title}, {when}" if when else title


# --- stored invite stamp --------------------------------------------------------


@dataclass
class InviteStamp:
    sequence: int | None = None
    dtstamp: str | None = None
    fields: dict[str, str] = field(default_factory=dict)

    def to_value(self) -> str:
        parts = ["v=1"]
        if self.sequence is not None:
            parts.append(f"seq={self.sequence}")
        if self.dtstamp:
            parts.append(f"stamp={self.dtstamp}")
        for key in FIELD_ORDER:
            if key in self.fields:
                parts.append(f"{key}={self.fields[key]}")
        return " ".join(parts)


def read_stamp(event: VEvent) -> InviteStamp | None:
    found = event.get(STAMP_PROP)
    if not found:
        return None
    stamp = InviteStamp()
    for part in _unescape_ics_text(found[1]).split():
        key, sep, value = part.partition("=")
        if not sep:
            continue
        if key == "seq":
            try:
                stamp.sequence = int(value)
            except ValueError:
                pass
        elif key == "stamp":
            stamp.dtstamp = value or None
        elif key in FIELD_LABELS:
            stamp.fields[key] = value
    return stamp


def _write_stamp(event: VEvent, stamp: InviteStamp) -> None:
    event.set(STAMP_PROP, "", stamp.to_value())


# --- the invite as event properties ----------------------------------------------


def invite_event(invite: dict[str, Any]) -> VEvent:
    """The VEVENT Post writes for *invite*."""
    return VEvent.from_text(build_vevent_ics(invite))


def invite_fields(invite: dict[str, Any], built: VEvent) -> set[str]:
    """Fields the invite actually carries. The rest keep the event's value."""
    present = {"when"}
    if str(invite.get("title") or "").strip():
        present.add("title")
    if built.has("LOCATION"):
        present.add("place")
    if built.has("URL"):
        present.add("link")
    if built.has("DESCRIPTION"):
        present.add("notes")
    return present


def _invite_sequence(invite: dict[str, Any]) -> int:
    try:
        return max(0, int(invite.get("sequence") or 0))
    except (TypeError, ValueError):
        return 0


def stamp_new_event(event: VEvent, invite: dict[str, Any]) -> VEvent:
    """Add the invite's version and field fingerprints to a new event."""
    out = event.copy()
    sequence = _invite_sequence(invite)
    if sequence:
        out.set("SEQUENCE", "", str(sequence))
    stamp = InviteStamp(sequence=sequence, dtstamp=invite.get("dtstamp") or None)
    for key in invite_fields(invite, event):
        stamp.fields[key] = _fingerprint(field_value(event, key))
    _write_stamp(out, stamp)
    return out


# --- copies of a meeting ------------------------------------------------------------


def _escape_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def link_copy(event: VEvent, meeting_uid: str, recurrence_id: str | None = None) -> VEvent:
    """Mark *event* as a copy of the meeting *meeting_uid* (#586)."""
    out = event.copy()
    out.set(MEETING_UID_PROP, "", _escape_text(meeting_uid))
    if recurrence_id:
        out.set(MEETING_RID_PROP, "", _escape_text(recurrence_id))
    return out


def is_copy_of(event: VEvent, meeting_uid: str, recurrence_id: str | None = None) -> bool:
    """True for a copy of the meeting; for an occurrence, of that occurrence.

    Cancelling the whole meeting (no *recurrence_id*) covers every copy.
    """
    if not meeting_uid or event.text(MEETING_UID_PROP) != meeting_uid:
        return False
    if not recurrence_id:
        return True
    return same_instant(event.text(MEETING_RID_PROP) or None, recurrence_id)


# --- planning ---------------------------------------------------------------------


@dataclass(frozen=True)
class FieldChange:
    key: str
    label: str
    current: str
    new: str
    # The user changed this field since the last invite: keep theirs by default.
    conflict: bool


@dataclass
class UpdatePlan:
    status: str
    changes: list[FieldChange] = field(default_factory=list)


def _is_older(
    invite: dict[str, Any], stamp: InviteStamp | None, event: VEvent, trust_event_sequence: bool
) -> bool:
    new_seq = _invite_sequence(invite)
    old_seq: int | None = None
    if stamp is not None and stamp.sequence is not None:
        old_seq = stamp.sequence
    elif trust_event_sequence and event.has("SEQUENCE"):
        old_seq = event.sequence
    if old_seq is None:
        return False
    if new_seq != old_seq:
        return new_seq < old_seq
    new_stamp = _parse_iso_datetime_string(str(invite.get("dtstamp") or ""))
    old_stamp = _parse_iso_datetime_string(str(stamp.dtstamp or "")) if stamp else None
    if new_stamp is None or old_stamp is None:
        return False
    try:
        return new_stamp < old_stamp
    except TypeError:
        return False


def plan_update(
    existing: VEvent,
    invite: dict[str, Any],
    *,
    edit_reference: VEvent | None = None,
    check_version: bool = True,
    trust_event_sequence: bool = True,
) -> UpdatePlan:
    """What applying *invite* to *existing* would change.

    *edit_reference* is the event that carries the stored stamp and decides
    whether the user edited a field: the series for an occurrence that is not
    yet a separate event, else *existing* itself.
    """
    reference = edit_reference or existing
    stamp = read_stamp(reference)
    if check_version and _is_older(invite, stamp, existing, trust_event_sequence):
        return UpdatePlan(OLDER)

    built = invite_event(invite)
    changes: list[FieldChange] = []
    for key in FIELD_ORDER:
        if key not in invite_fields(invite, built):
            continue
        new_value = field_value(built, key)
        if new_value == field_value(existing, key):
            continue
        stored = stamp.fields.get(key) if stamp else None
        new_print = _fingerprint(new_value)
        if stored is not None and stored == new_print:
            # The invite did not change this field; the calendar's value is
            # the user's own edit, so it stays.
            continue
        conflict = stored is not None and stored != _fingerprint(field_value(reference, key))
        changes.append(
            FieldChange(
                key=key,
                label=FIELD_LABELS[key],
                current=field_display(existing, key),
                new=field_display(built, key),
                conflict=conflict,
            )
        )
    return UpdatePlan(CHANGES if changes else UP_TO_DATE, changes)


def plan_cancel(
    existing: VEvent,
    invite: dict[str, Any],
    *,
    edit_reference: VEvent | None = None,
    trust_event_sequence: bool = True,
) -> UpdatePlan:
    """Remove, unless the calendar holds a newer version than the cancellation."""
    stamp = read_stamp(edit_reference or existing)
    if _is_older(invite, stamp, existing, trust_event_sequence):
        return UpdatePlan(OLDER)
    return UpdatePlan(REMOVE)


def apply_update(
    existing: VEvent,
    invite: dict[str, Any],
    selected: set[str] | frozenset[str],
    *,
    edit_reference: VEvent | None = None,
) -> VEvent:
    """*existing* with the *selected* fields taken from *invite*."""
    built = invite_event(invite)
    present = invite_fields(invite, built)
    out = existing.copy()
    for key in FIELD_ORDER:
        if key not in selected or key not in present:
            continue
        props = _FIELD_PROPS[key]
        if key == "when" and existing.recurrence_id is not None:
            # A single occurrence keeps no rule of its own.
            props = ("DTSTART", "DTEND", "DURATION")
        out.remove(*props)
        for name in props:
            for params, value in built.get_all(name):
                out.add_line(f"{name}{params}:{value}")
        if key == "when" and existing.recurrence_id is None:
            known = {v for _p, v in out.get_all("EXDATE")}
            for params, value in built.get_all("EXDATE"):
                if value not in known:
                    out.add_line(f"EXDATE{params}:{value}")

    out.set("SEQUENCE", "", str(max(existing.sequence, _invite_sequence(invite))))
    old_stamp = read_stamp(edit_reference or existing)
    stamp = InviteStamp(
        sequence=_invite_sequence(invite),
        dtstamp=invite.get("dtstamp") or (old_stamp.dtstamp if old_stamp else None),
    )
    for key in FIELD_ORDER:
        if key in present:
            # Always the invite's value, also when the user kept theirs: the
            # next update compares against the latest invite.
            stamp.fields[key] = _fingerprint(field_value(built, key))
        elif old_stamp is not None and key in old_stamp.fields and key != "when":
            stamp.fields[key] = old_stamp.fields[key]
    _write_stamp(out, stamp)
    return out


# --- recurring meetings -------------------------------------------------------------


def _rid_datetime(recurrence_id: str) -> datetime | date | None:
    text = recurrence_id.strip()
    if "T" not in text:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return _parse_iso_datetime_string(text)


def recurrence_id_value(master: VEvent, recurrence_id: str) -> tuple[str, str]:
    """(params, value) of a RECURRENCE-ID in the form of the series' DTSTART.

    The calendar compares occurrence IDs as written, so a series in
    ``TZID=Europe/Zurich`` needs the occurrence as Zurich wall time.
    """
    rid = _rid_datetime(recurrence_id)
    if rid is None:
        raise ValueError(f"Invalid occurrence time: {recurrence_id!r}")
    found = master.get("DTSTART")
    params = found[0] if found else ""
    if not isinstance(rid, datetime) or (found and "VALUE=DATE" in params.upper()):
        day = rid.date() if isinstance(rid, datetime) else rid
        return ";VALUE=DATE", day.strftime("%Y%m%d")
    if rid.tzinfo is None:
        return "", rid.strftime("%Y%m%dT%H%M%S")
    tzid = _extract_tzid(params) if found else None
    zone = _iana_zone(tzid or "") if tzid else None
    if tzid and zone is not None:
        return f";TZID={tzid}", rid.astimezone(zone).strftime("%Y%m%dT%H%M%S")
    if found and not found[1].strip().upper().endswith("Z") and not tzid:
        # A floating series: occurrences are local wall times.
        return "", rid.astimezone().strftime("%Y%m%dT%H%M%S")
    return "", rid.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def same_instant(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    da, db = _rid_datetime(a), _rid_datetime(b)
    if da is None or db is None:
        return a == b
    if isinstance(da, datetime) != isinstance(db, datetime):
        return False
    try:
        return da == db
    except TypeError:
        return False


def occurrence_from_series(master: VEvent, recurrence_id: str) -> VEvent:
    """One occurrence of *master* as its own event, not yet changed."""
    params, value = recurrence_id_value(master, recurrence_id)
    out = master.copy()
    out.remove("RRULE", "RDATE", "EXDATE", "EXRULE", "RECURRENCE-ID", STAMP_PROP)
    start = master.start()
    end = master.end()
    out.remove("DTSTART", "DTEND", "DURATION")
    out.add_line(f"DTSTART{params}:{value}")
    if start is not None and end is not None:
        occurrence = _parse_ics_datetime(value, params)
        try:
            occurrence_end = occurrence + (end - start)  # type: ignore[operator]
        except TypeError:
            occurrence_end = None
        if isinstance(occurrence_end, datetime):
            if occurrence_end.tzinfo is not None:
                stamp = occurrence_end.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                out.add_line(f"DTEND:{stamp}")
            else:
                out.add_line(f"DTEND{params}:{occurrence_end.strftime('%Y%m%dT%H%M%S')}")
        elif isinstance(occurrence_end, date):
            out.add_line(f"DTEND;VALUE=DATE:{occurrence_end.strftime('%Y%m%d')}")
    out.add_line(f"RECURRENCE-ID{params}:{value}")
    return out


# --- matching without the invite's UID ----------------------------------------------


def _title_key(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def _distance(event: VEvent, target: datetime | date | None) -> float:
    def as_datetime(value: datetime | date | None) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            value = datetime(value.year, value.month, value.day)
        if value.tzinfo is None:
            value = value.astimezone()  # local wall time
        return value

    start, wanted = as_datetime(event.start()), as_datetime(target)
    if start is None or wanted is None:
        return float("inf")
    return abs((start - wanted).total_seconds())


FALLBACK_WINDOW = timedelta(days=60)


def pick_fallback(candidates: list[VEvent], invite: dict[str, Any]) -> VEvent | None:
    """The event in the calendar that looks like the same meeting.

    Same title, nearest start; for an occurrence update only a series counts.
    Used for events Post added with random UIDs before #586 and for calendars
    that store a meeting under their own UID. The user confirms the match.
    """
    title = _title_key(str(invite.get("title") or ""))
    if not title:
        return None
    want_series = bool(invite.get("recurrence_id") or invite.get("rrule"))
    target_text = str(invite.get("recurrence_id") or invite.get("start") or "")
    target = _rid_datetime(target_text) if target_text else None
    best: VEvent | None = None
    best_distance = float("inf")
    for event in candidates:
        if event.recurrence_id is not None:
            continue
        if _title_key(event.text("SUMMARY")) != title:
            continue
        if want_series != event.is_series:
            continue
        distance = 0.0 if event.is_series else _distance(event, target)
        if not event.is_series and distance > FALLBACK_WINDOW.total_seconds():
            continue
        if best is None or distance < best_distance:
            best, best_distance = event, distance
    return best
