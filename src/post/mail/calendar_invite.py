# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Detect and parse calendar invites from MIME and message bodies.

Detection only — never writes calendars or opens handlers.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .quote_history import unquoted_html, unquoted_plain
from .subject_prefixes import subject_looks_like_forward

_CALENDAR_MIME_TYPES = frozenset(
    {
        "text/calendar",
        "application/ics",
        "text/x-vcalendar",
    }
)

# Windows (Outlook / Exchange) time zone names → IANA zones, after the CLDR
# ``windowsZones`` primary mapping. Keys are matched case-insensitively.
_WINDOWS_TZID_ALIASES: dict[str, str] = {
    "Dateline Standard Time": "Etc/GMT+12",
    "UTC-11": "Etc/GMT+11",
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage",
    "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mexico Standard Time 2": "America/Chihuahua",
    "Mountain Standard Time": "America/Denver",
    "Yukon Standard Time": "America/Whitehorse",
    "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago",
    "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Mexico Standard Time": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana",
    "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk",
    "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax",
    "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba",
    "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago",
    "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "Greenland Standard Time": "America/Nuuk",
    "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas",
    "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia",
    "UTC-02": "Etc/GMT+2",
    "Mid-Atlantic Standard Time": "Atlantic/South_Georgia",
    "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde",
    "UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut",
    "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau",
    "West Bank Standard Time": "Asia/Hebron",
    "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kyiv",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba",
    "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum",
    "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek",
    "Jordan Standard Time": "Asia/Amman",
    "Arabic Standard Time": "Asia/Baghdad",
    "Syria Standard Time": "Asia/Damascus",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk",
    "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi",
    "Volgograd Standard Time": "Europe/Volgograd",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan",
    "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara",
    "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov",
    "Georgian Standard Time": "Asia/Tbilisi",
    "Caucasus Standard Time": "Asia/Yerevan",
    "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi",
    "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "India Standard Time": "Asia/Kolkata",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu",
    "Central Asia Standard Time": "Asia/Almaty",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Yangon",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul",
    "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk",
    "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth",
    "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar",
    "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita",
    "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang",
    "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart",
    "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe",
    "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk",
    "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk",
    "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal",
    "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "Fiji Standard Time": "Pacific/Fiji",
    "Kamchatka Standard Time": "Asia/Kamchatka",
    "Chatham Islands Standard Time": "Pacific/Chatham",
    "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu",
    "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
}
_WINDOWS_TZID_LOOKUP: dict[str, str] = {
    name.lower(): zone for name, zone in _WINDOWS_TZID_ALIASES.items()
}

_TZID_VENDOR_PREFIXES = (
    "freeassociation.sourceforge.net/",
    "/freeassociation.sourceforge.net/",
)

_MEETING_URL_RE = re.compile(
    r"https?://[^\s<>\"']+",
    re.IGNORECASE,
)

# Optional wrapping <> as in Teams "System reference<https://…>".
_STRIP_URL_RE = re.compile(
    r"<?https?://[^\s<>\"']+>?",
    re.IGNORECASE,
)

# GNOME Calendar (gcal_util_extract_teams_section) makes a Join button from the
# first "https://teams.microsoft.com" URL between two of these delimiter lines
# in the event notes.
_TEAMS_NOTES_DELIMITER = "_" * 80
_GCAL_TEAMS_JOIN_PREFIX = "https://teams.microsoft.com"

# "<token>" with no whitespace or nested brackets, e.g. "<https://…>", "<a@b.c>".
_ANGLE_WRAPPED_RE = re.compile(r"<([^\s<>]+)>")

# GNOME Calendar's gcal_utils_extract_teams_section looks for this line, then
# treats the first https://teams.microsoft.com URL in the block as a Join link.
_TEAMS_DELIMITER_LINE_RE = re.compile(
    r"^[ \t]*_{40,}[ \t]*\r?$",
    re.MULTILINE,
)
_EMPTY_JOIN_LINE_RE = re.compile(
    r"^[ \t]*Join:[ \t]*\r?$",
    re.MULTILINE | re.IGNORECASE,
)
_SYSTEM_REFERENCE_RE = re.compile(
    r"[ \t]*\|?[ \t]*System reference[ \t]*",
    re.IGNORECASE,
)

_TEAMS_JOIN_HOSTS = (
    "teams.microsoft.com",
    "teams.live.com",
)

_MEETING_HOST_MARKERS = (
    "teams.microsoft.com",
    "teams.live.com",
    "zoom.us",
    "zoom.com",
    "meet.google.com",
    "webex.com",
    "gotomeeting.com",
    "meet.jit.si",
)

_TEAMS_PROP_KEYS = (
    "X-MICROSOFT-SKYPETEAMSMEETINGURL",
    "X-MICROSOFT-SKYPETEAMSMEETINGURL2",
)

# Recurrence properties; unlike the other fields these may repeat.
_RECURRENCE_PROPS = frozenset({"RRULE", "RDATE", "EXDATE"})

# iTIP methods that are not "add this event" (RSVP / cancel / counter-propose).
# Replies and counter-proposals are not meetings to add. A cancellation is
# kept: it can remove the meeting from a calendar (#586).
_NON_ADDABLE_ICS_METHODS = frozenset({"REPLY", "COUNTER"})

# Parameter values may be double-quoted and then may contain ":" and ";"
# (``TZID="(UTC+01:00) Amsterdam"``), so the parameter part is not just ``[^:]*``.
_ICS_PROP_RE = re.compile(
    r'^([A-Z0-9\-]+)((?:;(?:[^:";]|"[^"]*")*)*):(.*)$',
    re.IGNORECASE,
)


def is_calendar_mime(mime_type: str | None) -> bool:
    """True when *mime_type* is a calendar invite payload."""
    if not mime_type:
        return False
    base = str(mime_type).split(";", 1)[0].strip().lower()
    return base in _CALENDAR_MIME_TYPES


_CALENDAR_FILENAME_SUFFIXES = (".ics", ".vcs")


def looks_like_calendar_attachment(
    mime_type: str | None,
    filename: str | None = None,
) -> bool:
    """True when MIME or filename suggests a calendar attachment.

    Many senders attach a real ``.ics`` / ``.vcs`` under a generic type such as
    ``application/octet-stream``. Filename alone is only a *candidate* signal;
    callers must still parse and apply METHOD filters before treating the part
    as an addable invite.
    """
    if is_calendar_mime(mime_type):
        return True
    name = (filename or "").strip().lower()
    return any(name.endswith(suffix) for suffix in _CALENDAR_FILENAME_SUFFIXES)


def default_calendar_filename(mime_type: str | None) -> str:
    """Filename to use when a calendar part has none."""
    base = (mime_type or "").split(";", 1)[0].strip().lower()
    if base == "text/x-vcalendar":
        return "invite.vcs"
    return "invite.ics"


def unfold_ics(text: str) -> str:
    """Unfold RFC 5545 line continuations."""
    return re.sub(r"\r?\n[ \t]", "", text.replace("\r\n", "\n"))


def _unescape_ics_text(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _split_params(params: str) -> list[str]:
    """Split ``;A=1;B="x;y"`` into ``["A=1", 'B="x;y"']`` (quotes respected)."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    for char in params:
        if char == '"':
            quoted = not quoted
        if char == ";" and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def _extract_tzid(params: str) -> str | None:
    for part in _split_params(params):
        if part.upper().startswith("TZID="):
            return part.split("=", 1)[1].strip().strip('"') or None
    return None


def _iana_zone(name: str) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError):
        return None


def _zoneinfo_for_tzid(tzid: str) -> ZoneInfo | None:
    """Zone for a TZID: IANA name first, then the Windows (Outlook) name table.

    Also understands vendor-prefixed IANA names such as
    ``/mozilla.org/20050126_1/Europe/Berlin``.
    """
    key = tzid.strip().strip('"').strip()
    for prefix in _TZID_VENDOR_PREFIXES:
        if key.lower().startswith(prefix.lower()):
            key = key[len(prefix) :]
            break
    zone = _iana_zone(key)
    if zone is not None:
        return zone
    alias = _WINDOWS_TZID_LOOKUP.get(key.lower())
    if alias:
        zone = _iana_zone(alias)
        if zone is not None:
            return zone
    parts = key.strip("/").split("/")
    for index in range(1, len(parts) - 1):
        zone = _iana_zone("/".join(parts[index:]))
        if zone is not None:
            return zone
    return None


# --- VTIMEZONE (the invite's own zone definition) ---------------------------

_WEEKDAY_CODES = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _parse_utc_offset(text: str) -> timedelta | None:
    match = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", text.strip())
    if not match:
        return None
    delta = timedelta(
        hours=int(match.group(2)),
        minutes=int(match.group(3)),
        seconds=int(match.group(4) or 0),
    )
    return -delta if match.group(1) == "-" else delta


def _parse_naive_ics_datetime(text: str) -> datetime | None:
    raw = text.strip().rstrip("Zz")
    try:
        return datetime.strptime(raw, "%Y%m%dT%H%M%S")
    except ValueError:
        return None


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date | None:
    """The *nth* (1-based, negative from the end) *weekday* of a month."""
    try:
        if nth > 0:
            first = date(year, month, 1)
            day = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))
        else:
            nxt = date(year + (month == 12), month % 12 + 1, 1)
            last = nxt - timedelta(days=1)
            day = last - timedelta(days=(last.weekday() - weekday) % 7 + 7 * (-nth - 1))
    except ValueError:
        return None
    return day if day.month == month else None


class _Observance:
    """One STANDARD or DAYLIGHT component of a VTIMEZONE."""

    def __init__(
        self,
        offset_from: timedelta,
        offset_to: timedelta,
        dtstart: datetime,
        rrule: dict[str, str] | None,
        rdates: list[datetime],
    ) -> None:
        self.offset_from = offset_from
        self.offset_to = offset_to
        self.dtstart = dtstart
        self.rrule = rrule
        self.rdates = rdates
        self.until: datetime | None = None
        if rrule and rrule.get("UNTIL"):
            self.until = _parse_naive_ics_datetime(rrule["UNTIL"])
            if self.until is None:
                try:
                    self.until = datetime.strptime(rrule["UNTIL"][:8], "%Y%m%d")
                except ValueError:
                    self.until = None

    def years(self, window: range) -> set[int]:
        years = set(window)
        if self.until is not None:
            years.add(self.until.year)
        return years

    def _yearly(self, year: int) -> list[datetime]:
        assert self.rrule is not None
        rule = self.rrule
        try:
            interval = max(1, int(rule.get("INTERVAL", "1")))
        except ValueError:
            interval = 1
        if year < self.dtstart.year or (year - self.dtstart.year) % interval:
            return []
        try:
            month = int(rule["BYMONTH"].split(",")[0]) if rule.get("BYMONTH") else self.dtstart.month
        except ValueError:
            return []
        days: list[date] = []
        if rule.get("BYDAY"):
            for item in rule["BYDAY"].split(","):
                match = re.fullmatch(r"([+-]?\d+)?([A-Z]{2})", item.strip().upper())
                if not match or match.group(2) not in _WEEKDAY_CODES:
                    continue
                weekday = _WEEKDAY_CODES[match.group(2)]
                if match.group(1):
                    found = _nth_weekday(year, month, weekday, int(match.group(1)))
                    if found:
                        days.append(found)
                else:
                    for nth in range(1, 6):
                        found = _nth_weekday(year, month, weekday, nth)
                        if found:
                            days.append(found)
        else:
            try:
                if rule.get("BYMONTHDAY"):
                    mday = int(rule["BYMONTHDAY"].split(",")[0])
                    if mday < 0:
                        nxt = date(year + (month == 12), month % 12 + 1, 1)
                        days.append(nxt + timedelta(days=mday))
                    else:
                        days.append(date(year, month, mday))
                else:
                    days.append(date(year, month, self.dtstart.day))
            except ValueError:
                return []
        out = []
        for day in days:
            moment = datetime.combine(day, self.dtstart.time())
            if moment >= self.dtstart and (self.until is None or moment <= self.until):
                out.append(moment)
        return out

    def transitions(self, window: range) -> list[datetime]:
        """Naive wall-clock transition times (in ``offset_from``) for *window*."""
        out = [self.dtstart, *self.rdates]
        if self.rrule and self.rrule.get("FREQ", "").upper() == "YEARLY":
            for year in sorted(self.years(window)):
                out.extend(m for m in self._yearly(year) if m != self.dtstart)
        return out


class _VTimezone(tzinfo):
    """A ``tzinfo`` built from an invite's VTIMEZONE (STANDARD / DAYLIGHT)."""

    def __init__(
        self, tzid: str, observances: list[_Observance], location: str | None
    ) -> None:
        self.tzid = tzid
        self.observances = observances
        self.location = location
        self._offsets = sorted(
            {o.offset_from for o in observances} | {o.offset_to for o in observances}
        )

    def _active_offset_utc(self, instant: datetime) -> timedelta:
        """UTC offset in force at the naive-UTC *instant*."""
        window = range(instant.year - 1, instant.year + 2)
        best: tuple[datetime, timedelta] | None = None
        for obs in self.observances:
            for wall in obs.transitions(window):
                moment = wall - obs.offset_from
                if moment <= instant and (best is None or moment > best[0]):
                    best = (moment, obs.offset_to)
        if best is not None:
            return best[1]
        earliest = min(self.observances, key=lambda o: o.dtstart)
        return earliest.offset_from

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        if dt is None:
            return None
        wall = dt.replace(tzinfo=None)
        valid = [o for o in self._offsets if self._active_offset_utc(wall - o) == o]
        if valid:
            return min(valid) if dt.fold else max(valid)
        # Wall time skipped by a spring-forward gap: use the offset before it.
        return min(self._offsets)

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return self.tzid

    def fromutc(self, dt: datetime) -> datetime:
        naive = dt.replace(tzinfo=None)
        return (naive + self._active_offset_utc(naive)).replace(tzinfo=self)


def _parse_vtimezones(unfolded: str) -> dict[str, _VTimezone]:
    """Read every VTIMEZONE of an ICS into ``{TZID: _VTimezone}``."""
    zones: dict[str, _VTimezone] = {}
    tzid = ""
    location: str | None = None
    observances: list[_Observance] = []
    in_zone = False
    current: dict[str, Any] | None = None
    for line in unfolded.split("\n"):
        stripped = line.strip("\r")
        upper = stripped.upper()
        if upper == "BEGIN:VTIMEZONE":
            in_zone, tzid, location, observances, current = True, "", None, [], None
            continue
        if not in_zone:
            continue
        if upper == "END:VTIMEZONE":
            if tzid and observances:
                zones[tzid] = _VTimezone(tzid, observances, location)
            in_zone = False
            continue
        if upper in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            current = {"rdates": []}
            continue
        if upper in ("END:STANDARD", "END:DAYLIGHT"):
            if current:
                dtstart = current.get("dtstart")
                off_from = current.get("from")
                off_to = current.get("to")
                if dtstart is not None and off_from is not None and off_to is not None:
                    observances.append(
                        _Observance(
                            off_from, off_to, dtstart, current.get("rrule"), current["rdates"]
                        )
                    )
            current = None
            continue
        match = _ICS_PROP_RE.match(stripped)
        if not match:
            continue
        name = match.group(1).upper()
        value = match.group(3).strip()
        if current is None:
            if name == "TZID":
                tzid = value.strip('"')
            elif name == "X-LIC-LOCATION":
                location = value
            continue
        if name == "DTSTART":
            current["dtstart"] = _parse_naive_ics_datetime(value)
        elif name == "TZOFFSETFROM":
            current["from"] = _parse_utc_offset(value)
        elif name == "TZOFFSETTO":
            current["to"] = _parse_utc_offset(value)
        elif name == "RRULE":
            rule: dict[str, str] = {}
            for piece in value.split(";"):
                if "=" in piece:
                    key, _, val = piece.partition("=")
                    rule[key.strip().upper()] = val.strip()
            current["rrule"] = rule
        elif name == "RDATE":
            for item in value.split(","):
                moment = _parse_naive_ics_datetime(item)
                if moment is not None:
                    current["rdates"].append(moment)
    return zones


def _lookup_vtimezone(
    tzid: str, vtimezones: dict[str, _VTimezone] | None
) -> _VTimezone | None:
    if not vtimezones:
        return None
    if tzid in vtimezones:
        return vtimezones[tzid]
    wanted = tzid.strip().strip('"').lower()
    for key, zone in vtimezones.items():
        if key.lower() == wanted:
            return zone
    return None


def _resolve_tzinfo(
    tzid: str, vtimezones: dict[str, _VTimezone] | None = None
) -> tzinfo | None:
    """Zone for *tzid*: IANA / Windows name, else the invite's own VTIMEZONE."""
    zone = _zoneinfo_for_tzid(tzid)
    if zone is not None:
        return zone
    vtz = _lookup_vtimezone(tzid, vtimezones)
    if vtz is None:
        return None
    if vtz.location:
        zone = _zoneinfo_for_tzid(vtz.location)
        if zone is not None:
            return zone
    return vtz


def _unresolved_tzid(
    value: str, params: str, vtimezones: dict[str, _VTimezone] | None
) -> str | None:
    """The TZID of a local date-time whose zone cannot be determined, else None."""
    raw = value.strip()
    if "T" not in raw or raw.endswith("Z"):
        return None
    tzid = _extract_tzid(params)
    if tzid and _resolve_tzinfo(tzid, vtimezones) is None:
        return tzid
    return None


def _viewer_tzinfo() -> tzinfo:
    """Timezone used for display and for interpreting floating / local times."""
    name = os.environ.get("TZ")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            pass
    # Not ``datetime.now().astimezone().tzinfo``: that is today's fixed offset,
    # so in winter a summer meeting showed an hour early as "CET" (#586).
    return _system_zone() or datetime.now().astimezone().tzinfo or timezone.utc


def _system_zone() -> tzinfo | None:
    """The system's own zone, with its daylight-saving rules."""
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in target:
            zone = _iana_zone(target.split(marker, 1)[1])
            if zone is not None:
                return zone
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle, key="localtime")
    except (OSError, ValueError):
        return None


def viewer_tzinfo() -> tzinfo:
    """Public alias: viewer local timezone (honours ``TZ`` when set)."""
    return _viewer_tzinfo()


def to_utc_iso(dt: datetime) -> str:
    """Serialize *dt* as UTC ISO seconds; naive values are viewer-local."""
    return _as_utc(dt).isoformat(timespec="seconds")


def _parse_iso_datetime_string(text: str) -> datetime | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return None


def _as_utc(dt: datetime) -> datetime:
    """Convert *dt* to UTC; naive values are treated as viewer-local."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_viewer_tzinfo())
    return dt.astimezone(timezone.utc)


def _to_display_local(dt: datetime) -> datetime:
    """Convert *dt* to the viewer’s local zone; naive stays as local wall time."""
    local_tz = _viewer_tzinfo()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=local_tz)
    return dt.astimezone(local_tz)


def _zone_label(dt: datetime) -> str:
    """Human label for the zone used to display *dt* (already localized)."""
    abbr = (dt.strftime("%Z") or "").strip()
    tz = dt.tzinfo
    key = getattr(tz, "key", None) if tz is not None else None
    if not key:
        env_tz = os.environ.get("TZ")
        if env_tz and ("/" in env_tz or env_tz.upper() == "UTC"):
            key = env_tz
    if not key and dt.tzinfo is not None:
        offset = dt.utcoffset()
        if offset is not None:
            total = int(offset.total_seconds())
            sign = "+" if total >= 0 else "-"
            total = abs(total)
            key = f"UTC{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"
    if abbr and key:
        return f"{abbr} ({key})"
    return abbr or key or ""


def _format_local_clock(dt: datetime) -> str:
    """``YYYY-MM-DD HH:MM`` (or with non-zero seconds)."""
    date_part = dt.strftime("%Y-%m-%d")
    if dt.second:
        return f"{date_part} {dt.strftime('%H:%M:%S')}"
    return f"{date_part} {dt.strftime('%H:%M')}"


def _parse_ics_datetime(
    value: str,
    params: str,
    vtimezones: dict[str, _VTimezone] | None = None,
) -> datetime | date | None:
    """Parse a DTSTART / DTEND value.

    Zoned values become aware UTC datetimes. A local time whose TZID cannot be
    resolved (not IANA, not a known Windows name, no usable VTIMEZONE) stays
    naive; callers flag it with ``_unresolved_tzid``.
    """
    raw = value.strip()
    if not raw:
        return None
    tzid = _extract_tzid(params)
    try:
        if raw.endswith("Z") and "T" in raw:
            return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if "T" in raw:
            dt = datetime.strptime(raw, "%Y%m%dT%H%M%S")
            if tzid:
                zone = _resolve_tzinfo(tzid, vtimezones)
                if zone is not None:
                    # DST-aware: wall time in named zone → absolute UTC.
                    return dt.replace(tzinfo=zone).astimezone(timezone.utc)
                # Unresolved TZID: stays naive and is flagged by the caller.
                return dt.replace(tzinfo=None)
            return dt
        return datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        try:
            return parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None


def _parse_duration(value: str) -> timedelta | None:
    """Parse a subset of ISO-8601 durations used in ICS (e.g. PT1H30M)."""
    match = re.fullmatch(
        r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
        value.strip().upper(),
    )
    if not match:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _datetime_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat") and not isinstance(value, str):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return str(value)


def _normalize_rrule(rule: str, *, all_day: bool, start_tz: tzinfo | None) -> str:
    """Make ``UNTIL`` match DTSTART's type (RFC 5545 §3.3.10).

    All-day series need a DATE; timed series need UTC (``…Z``). Outlook and
    others sometimes send a local or date-only UNTIL, which calendars reject.
    """
    pieces: list[str] = []
    for piece in rule.strip().split(";"):
        key, sep, value = piece.partition("=")
        if sep and key.strip().upper() == "UNTIL":
            value = value.strip()
            if all_day:
                value = value[:8]
            elif not value.upper().endswith("Z"):
                naive = _parse_naive_ics_datetime(value)
                if naive is None and re.fullmatch(r"\d{8}", value):
                    naive = datetime.strptime(value, "%Y%m%d").replace(
                        hour=23, minute=59, second=59
                    )
                if naive is not None:
                    zone = start_tz or _viewer_tzinfo()
                    value = (
                        naive.replace(tzinfo=zone)
                        .astimezone(timezone.utc)
                        .strftime("%Y%m%dT%H%M%SZ")
                    )
            piece = f"UNTIL={value}"
        pieces.append(piece)
    return ";".join(pieces)


def _parse_recurrence(
    recurrence: dict[str, list[tuple[str, str]]],
    vtimezones: dict[str, _VTimezone] | None,
    *,
    all_day: bool,
    start_tz: tzinfo | None,
) -> tuple[str | None, list[str], list[str]]:
    """RRULE text and RDATE / EXDATE lists (ISO strings, UTC for zoned times)."""
    rrule_text: str | None = None
    for _params, value in recurrence.get("RRULE", []):
        if value.strip():
            rrule_text = _normalize_rrule(value, all_day=all_day, start_tz=start_tz)
            break

    def collect(name: str) -> list[str]:
        found: list[str] = []
        for params, value in recurrence.get(name, []):
            for item in value.split(","):
                # RDATE;VALUE=PERIOD:start/end-or-duration: keep the start.
                item = item.split("/", 1)[0].strip()
                parsed = _parse_ics_datetime(item, params, vtimezones)
                if parsed is None:
                    continue
                if all_day:
                    iso = (
                        parsed.date().isoformat()
                        if isinstance(parsed, datetime)
                        else parsed.isoformat()
                    )
                else:
                    iso = parsed.isoformat()
                if iso not in found:
                    found.append(iso)
        return found

    return rrule_text, collect("RDATE"), collect("EXDATE")


def parse_ics_invite(ics_text: str) -> dict[str, Any] | None:
    """Parse the first VEVENT from ICS text into an invite dict."""
    if not ics_text or "BEGIN:VEVENT" not in ics_text.upper():
        # Still allow VCALENDAR without VEVENT markers for METHOD-only probes.
        if not ics_text or "BEGIN:VCALENDAR" not in ics_text.upper():
            return None

    unfolded = unfold_ics(ics_text)
    in_event = False
    props: dict[str, tuple[str, str]] = {}
    recurrence: dict[str, list[tuple[str, str]]] = {}
    depth = 0
    for line in unfolded.split("\n"):
        stripped = line.strip("\r")
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            in_event = True
            props = {}
            recurrence = {}
            depth = 0
            continue
        if upper == "END:VEVENT":
            break
        if not in_event:
            continue
        # Skip nested components (VALARM) so their properties are not the event's.
        if upper.startswith("BEGIN:"):
            depth += 1
            continue
        if upper.startswith("END:"):
            depth = max(0, depth - 1)
            continue
        if depth:
            continue
        match = _ICS_PROP_RE.match(stripped)
        if not match:
            continue
        name = match.group(1).upper()
        params = match.group(2) or ""
        value = match.group(3)
        if name in _RECURRENCE_PROPS:
            recurrence.setdefault(name, []).append((params, value))
            continue
        # First occurrence wins for standard fields; keep Teams URL props.
        if name not in props or name.startswith("X-MICROSOFT-"):
            props[name] = (params, value)

    if not props and "BEGIN:VEVENT" in ics_text.upper():
        return None

    summary = _unescape_ics_text(props.get("SUMMARY", ("", ""))[1]) if "SUMMARY" in props else ""
    location = (
        _unescape_ics_text(props.get("LOCATION", ("", ""))[1]) if "LOCATION" in props else ""
    )
    description = (
        _unescape_ics_text(props.get("DESCRIPTION", ("", ""))[1])
        if "DESCRIPTION" in props
        else ""
    )
    organizer_raw = props.get("ORGANIZER", ("", ""))[1] if "ORGANIZER" in props else ""
    organizer = organizer_raw
    if organizer.upper().startswith("MAILTO:"):
        organizer = organizer[7:]
    organizer = _unescape_ics_text(organizer)

    start = None
    end = None
    event_tzid: str | None = None
    unresolved_tzid: str | None = None
    vtimezones = _parse_vtimezones(unfolded)
    if "DTSTART" in props:
        start = _parse_ics_datetime(props["DTSTART"][1], props["DTSTART"][0], vtimezones)
        raw_tzid = _extract_tzid(props["DTSTART"][0])
        if raw_tzid:
            zone = _resolve_tzinfo(raw_tzid, vtimezones)
            if isinstance(zone, ZoneInfo):
                event_tzid = zone.key
        unresolved_tzid = _unresolved_tzid(
            props["DTSTART"][1], props["DTSTART"][0], vtimezones
        )
    if "DTEND" in props:
        end = _parse_ics_datetime(props["DTEND"][1], props["DTEND"][0], vtimezones)
        unresolved_tzid = unresolved_tzid or _unresolved_tzid(
            props["DTEND"][1], props["DTEND"][0], vtimezones
        )
    elif "DURATION" in props and isinstance(start, datetime):
        duration = _parse_duration(props["DURATION"][1])
        if duration is not None:
            end = start + duration

    start_tz: tzinfo | None = None
    if "DTSTART" in props:
        tzid_text = _extract_tzid(props["DTSTART"][0])
        if tzid_text:
            start_tz = _resolve_tzinfo(tzid_text, vtimezones)
    start_is_date = isinstance(start, date) and not isinstance(start, datetime)
    rrule_text, rdate_list, exdate_list = _parse_recurrence(
        recurrence, vtimezones, all_day=start_is_date, start_tz=start_tz
    )

    meeting_url = ""
    if "URL" in props:
        candidate = _unescape_ics_text(props["URL"][1]).strip()
        if _is_web_url(candidate):
            meeting_url = candidate
    for key in _TEAMS_PROP_KEYS:
        if key in props:
            candidate = _unescape_ics_text(props[key][1]).strip()
            if _is_web_url(candidate):
                meeting_url = candidate
                break
    if not meeting_url:
        meeting_url = find_meeting_url(f"{location}\n{description}") or ""
    if not meeting_url and location.lower().startswith(("https://", "http://")):
        meeting_url = location.strip()
    meeting_url = (
        canonical_meeting_url(
            meeting_url,
            location,
            description,
            fallback=meeting_url or None,
        )
        or ""
    )

    method = ""
    method_match = re.search(r"^METHOD:(.*)$", unfolded, re.MULTILINE | re.IGNORECASE)
    if method_match:
        method = method_match.group(1).strip()

    # Identity and version, so an update or cancellation finds the event it
    # belongs to and an older invite does not overwrite a newer one (#586).
    event_uid = _unescape_ics_text(props["UID"][1]).strip() if "UID" in props else ""
    sequence = 0
    if "SEQUENCE" in props:
        try:
            sequence = max(0, int(props["SEQUENCE"][1].strip()))
        except ValueError:
            sequence = 0
    dtstamp_iso = None
    if "DTSTAMP" in props:
        dtstamp_iso = _datetime_to_iso(
            _parse_ics_datetime(props["DTSTAMP"][1], props["DTSTAMP"][0], vtimezones)
        )
    recurrence_id = None
    if "RECURRENCE-ID" in props:
        recurrence_id = _datetime_to_iso(
            _parse_ics_datetime(
                props["RECURRENCE-ID"][1], props["RECURRENCE-ID"][0], vtimezones
            )
        )

    if not (summary or start or meeting_url or location):
        return None

    all_day = False
    if start is not None and isinstance(start, date) and not isinstance(start, datetime):
        all_day = True
        start_iso = start.isoformat()
        end_iso = (
            end.isoformat()
            if isinstance(end, date) and not isinstance(end, datetime)
            else _datetime_to_iso(end)
        )
    else:
        start_iso = _datetime_to_iso(start)
        end_iso = _datetime_to_iso(end)

    return {
        "title": summary or None,
        "start": start_iso,
        "end": end_iso,
        "all_day": all_day,
        "tzid": event_tzid,
        # TZID that could not be resolved: start / end are then naive and are
        # shown as local time with a note (never silently trusted).
        "tzid_unresolved": unresolved_tzid,
        # Recurrence, kept so Add to Calendar creates the whole series (#600).
        # rrule: RRULE value (UNTIL normalised); rdate / exdate: ISO strings.
        "rrule": rrule_text,
        "rdate": rdate_list,
        "exdate": exdate_list,
        "location": location or None,
        "organizer": organizer or None,
        "description": description or None,
        "meeting_url": meeting_url or None,
        "method": method or None,
        "uid": event_uid or None,
        "sequence": sequence,
        "dtstamp": dtstamp_iso,
        "recurrence_id": recurrence_id,
        "source": "ics",
    }


def is_cancellation(invite: dict[str, Any] | None) -> bool:
    """True when the invite cancels a meeting (METHOD:CANCEL, #586)."""
    return bool(invite) and str(invite.get("method") or "").strip().upper() == "CANCEL"


def _is_web_url(url: str) -> bool:
    return url.lower().startswith(("https://", "http://"))


def _is_meeting_url(url: str) -> bool:
    lower = url.lower()
    if not _is_web_url(url):
        return False
    return any(marker in lower for marker in _MEETING_HOST_MARKERS)


def _normalize_extracted_url(url: str) -> str:
    url = url.strip().strip("<>").rstrip(").,;]>\"'")
    return (
        url.replace("&amp;", "&")
        .replace("&quot;", "")
        .replace("&#39;", "")
    )


def _url_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def _url_path(url: str) -> str:
    try:
        return unquote(urlparse(url).path or "").lower()
    except Exception:
        return ""


def _is_teams_join_host(url: str) -> bool:
    host = _url_host(url)
    if not host:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in _TEAMS_JOIN_HOSTS)


def is_teams_meet_join(url: str) -> bool:
    """True for Teams ``/meet/<id>`` join URLs, not ``/meetingOptions``."""
    if not _is_meeting_url(url) or not _is_teams_join_host(url):
        return False
    return _url_path(url).startswith("/meet/")


# First path segments on conferencing hosts that are help, marketing or account
# pages, not a way to join a meeting (#585).
_NON_JOIN_PATH_PREFIXES = (
    "/support",
    "/help",
    "/download",
    "/pricing",
    "/signup",
    "/signin",
    "/products",
    "/solutions",
    "/resources",
    "/blog",
    "/contact",
    "/webinar",
    "/landing",
    "/new",
)
_NON_JOIN_HOST_PREFIXES = ("support.", "help.", "blog.", "explore.")


def _is_non_join_page(url: str) -> bool:
    """True for a root, help, marketing or account page on a conferencing host."""
    host = _url_host(url)
    if host.startswith(_NON_JOIN_HOST_PREFIXES):
        return True
    path = _url_path(url)
    if path in ("", "/"):
        # A bare host is never a meeting. Rewritten links keep the target in
        # the query string, so only judge URLs whose host is a marker host.
        return any(
            host == marker or host.endswith("." + marker)
            for marker in _MEETING_HOST_MARKERS
        )
    # "/download", "/download/x", "/downloads.html"; not "/newsroom".
    return any(
        re.match(re.escape(prefix) + r"s?(?:[/.?#]|$)", path)
        for prefix in _NON_JOIN_PATH_PREFIXES
    )


def is_join_url(url: str) -> bool:
    """True for a conferencing join URL (not help / dial-in / meeting options)."""
    if not _is_meeting_url(url):
        return False
    if _is_teams_join_host(url):
        path = _url_path(url)
        return path.startswith("/meet/") or "/meetup-join" in path
    return not _is_non_join_page(url)


def iter_meeting_urls(text: str | None, *, join_only: bool = False):
    """Yield meeting URLs found in *text* (only join URLs with *join_only*, #585)."""
    if not text:
        return
    for match in _MEETING_URL_RE.finditer(text):
        url = _normalize_extracted_url(match.group(0))
        if _is_meeting_url(url) and (not join_only or is_join_url(url)):
            yield url


def canonical_meeting_url(
    *texts: str | None,
    fallback: str | None = None,
    join_only: bool = False,
) -> str | None:
    """Prefer a Teams ``/meet/…`` join URL; else *fallback*; else first meeting URL.

    With *join_only*, the last step only considers join URLs (#585).
    """
    for text in texts:
        if not text:
            continue
        for url in iter_meeting_urls(text):
            if is_teams_meet_join(url):
                return url
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    for text in texts:
        found = find_meeting_url(text, join_only=join_only)
        if found:
            return found
    return None


def strip_join_urls(text: str | None) -> str:
    """Remove join URLs and Teams chrome that calendar apps treat as Join links.

    GNOME Calendar harvests a Join button from LOCATION *and* from the first
    ``https://teams.microsoft.com`` URL between the underscore delimiters in
    notes (``gcal_utils_extract_teams_section``). After join URLs are stripped,
    that leftover is often ``meetingOptions`` (and may not even parse as a
    URI). Drop the delimiter lines so only LOCATION supplies Join. Also drop
    empty ``Join:`` lines and dangling ``System reference`` labels.
    """
    if not text:
        return ""

    def repl(match: re.Match[str]) -> str:
        url = _normalize_extracted_url(match.group(0))
        return "" if is_join_url(url) else match.group(0)

    stripped = _STRIP_URL_RE.sub(repl, text)
    stripped = _TEAMS_DELIMITER_LINE_RE.sub("", stripped)
    stripped = _EMPTY_JOIN_LINE_RE.sub("", stripped)
    stripped = _SYSTEM_REFERENCE_RE.sub("", stripped)
    stripped = re.sub(r"[ \t]{2,}", " ", stripped)
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    return stripped.strip()


def markup_safe_notes(text: str | None) -> str:
    """Make event notes safe for GNOME Calendar's markup-rendered notes label.

    GNOME Calendar passes DESCRIPTION to ``gtk_label_set_markup``
    (``set_up_description_label`` in ``gcal-event-popover.c``). If the text is
    not valid Pango markup, GTK leaves the label empty, so one stray ``<…>``
    (Teams: ``Need help?<https://aka.ms/JoinTeamsMeeting>``) or bare ``&``
    blanks all notes, including the room (#534).

    Unwraps ``<token>`` to ``token``, drops any remaining ``<`` / ``>``, and
    writes ``&`` as ``&amp;``. Only for DESCRIPTION: LOCATION and URL must stay
    raw because the calendar launches the Join button from them verbatim.
    """
    if not text:
        return ""
    # "Need help?<url>" -> "Need help? url": keep the label and URL apart.
    unwrapped = _ANGLE_WRAPPED_RE.sub(
        lambda m: (" " if m.start() > 0 and not text[m.start() - 1].isspace() else "")
        + m.group(1),
        text,
    )
    unwrapped = unwrapped.replace("<", "").replace(">", "")
    return unwrapped.replace("&", "&amp;")


def find_meeting_url(text: str | None, *, join_only: bool = False) -> str | None:
    """Return the first Teams/Zoom/Meet/Webex-style URL in *text*.

    With *join_only*, links that are not a way to join (a Teams channel, a help
    page) are skipped, and a later join link is still found (#585).
    """
    if not text:
        return None
    for url in iter_meeting_urls(text, join_only=join_only):
        return url
    return None


class _HrefCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if name.lower() == "href" and value:
                self.hrefs.append(value.strip())


def find_meeting_url_in_html(
    html: str | None, *, join_only: bool = False
) -> str | None:
    """Prefer meeting URLs from anchor hrefs, then raw HTML text."""
    if not html:
        return None
    collector = _HrefCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:
        collector.hrefs = []
    for href in collector.hrefs:
        if _is_meeting_url(href) and (not join_only or is_join_url(href)):
            return href
    return find_meeting_url(html, join_only=join_only)


def invite_join_url(invite: dict[str, Any]) -> str | None:
    """Best join/open URL to show in the invite panel.

    Prefers an explicit meeting URL, then an http(s) LOCATION, then a
    Teams/Zoom-style URL found in location/description.
    """
    meeting_url = invite.get("meeting_url")
    if isinstance(meeting_url, str) and _is_web_url(meeting_url.strip()):
        return meeting_url.strip()

    location = invite.get("location")
    if isinstance(location, str):
        loc = location.strip()
        if loc.lower().startswith(("https://", "http://")):
            return loc
        found = find_meeting_url(loc)
        if found:
            return found

    description = invite.get("description")
    if isinstance(description, str):
        found = find_meeting_url(description)
        if found:
            return found
    return None


def calendar_action_label(invite: dict[str, Any] | None, *, ellipsis: bool = True) -> str:
    """Button / menu label for an invite: add it, or remove a cancelled one."""
    label = "Remove from Calendar" if is_cancellation(invite) else "Add to Calendar"
    return f"{label}…" if ellipsis else label


def _ics_method(ics_text: str | None) -> str:
    """Return the ICS METHOD value, uppercased, or empty when absent."""
    if not ics_text:
        return ""
    match = re.search(
        r"^METHOD:\s*(.*)$",
        unfold_ics(ics_text),
        re.MULTILINE | re.IGNORECASE,
    )
    return match.group(1).strip().upper() if match else ""


def _meeting_url_scan_texts(
    *,
    subject: str | None,
    body_plain: str | None,
    body_html: str | None,
) -> list[str | None]:
    """Body texts to scan for join URLs (quoted history ignored unless forward)."""
    if subject_looks_like_forward(subject):
        return [body_html, body_plain]
    if body_html:
        return [unquoted_html(body_html)]
    return [unquoted_plain(body_plain)]


def _meeting_url_from_bodies(
    *,
    subject: str | None,
    body_plain: str | None,
    body_html: str | None,
    join_only: bool = False,
) -> str | None:
    """Find a meeting URL, ignoring quoted history unless *subject* is a forward."""
    if subject_looks_like_forward(subject):
        return find_meeting_url_in_html(
            body_html, join_only=join_only
        ) or find_meeting_url(body_plain, join_only=join_only)
    if body_html:
        # HTML present: do not fall back to the full plain body (quoted links).
        return find_meeting_url_in_html(
            unquoted_html(body_html), join_only=join_only
        )
    return find_meeting_url(unquoted_plain(body_plain), join_only=join_only)


def merge_invite_details(
    *,
    subject: str | None = None,
    ics_text: str | None = None,
    body_plain: str | None = None,
    body_html: str | None = None,
    attachment_index: int | None = None,
) -> dict[str, Any] | None:
    """Build a ``calendar_invite`` dict from ICS and/or meeting links.

    Never invents start/end times when only a meeting link is present.
    Ignores quoted reply history for meeting links unless the subject is a
    forward. ICS ``REPLY`` / ``COUNTER`` are not invites; a ``CANCEL`` is
    kept (``method`` "CANCEL") so the meeting can be removed (#586).
    """
    if _ics_method(ics_text) in _NON_ADDABLE_ICS_METHODS:
        return None

    invite: dict[str, Any] | None = None
    if ics_text:
        invite = parse_ics_invite(ics_text)

    meeting_url = None
    if invite and invite.get("meeting_url"):
        meeting_url = invite["meeting_url"]
    if not meeting_url:
        # Only a join URL counts: a Teams channel link or a help page in the
        # body is not a meeting (#585).
        meeting_url = _meeting_url_from_bodies(
            subject=subject,
            body_plain=body_plain,
            body_html=body_html,
            join_only=True,
        )

    extra_texts: list[str | None] = []
    if invite is not None:
        description = invite.get("description")
        location = invite.get("location")
        extra_texts.append(description if isinstance(description, str) else None)
        extra_texts.append(location if isinstance(location, str) else None)
    extra_texts.extend(
        _meeting_url_scan_texts(
            subject=subject,
            body_plain=body_plain,
            body_html=body_html,
        )
    )
    meeting_url = canonical_meeting_url(
        meeting_url if isinstance(meeting_url, str) else None,
        *extra_texts,
        fallback=meeting_url if isinstance(meeting_url, str) else None,
        join_only=True,
    )

    if invite is None and meeting_url:
        invite = {
            "title": (subject or "").strip() or None,
            "start": None,
            "end": None,
            "all_day": False,
            "tzid": None,
            "location": None,
            "organizer": None,
            "description": None,
            "meeting_url": meeting_url,
            "method": None,
            "source": "meeting_link",
        }
    elif invite is not None:
        if meeting_url:
            invite["meeting_url"] = meeting_url
        if not invite.get("title") and subject:
            invite["title"] = subject.strip() or None
        invite["source"] = invite.get("source") or "ics"

    if invite is None:
        return None

    if attachment_index is not None:
        invite["attachment_index"] = attachment_index
    return invite


def email_part_counts_as_attachment(
    part: Any, parent_ctype: str | None = None
) -> bool:
    """Match attachment heuristics used by helpers email fallback."""
    from post.mail.helpers import skip_multipart_signed_signature

    ctype = part.get_content_type()
    filename = part.get_filename()
    if skip_multipart_signed_signature(ctype, filename, parent_ctype):
        return False
    if ctype.startswith("multipart/"):
        return False
    if is_calendar_mime(ctype):
        return True
    disposition = part.get_content_disposition()
    if disposition != "attachment" and not filename:
        return False
    if disposition == "inline" and ctype.startswith("text/") and not is_calendar_mime(ctype):
        return False
    # CID / inline images are shown in the body, not the attachment list (#258).
    if ctype.startswith("image/") and disposition != "attachment":
        content_id = part.get("Content-ID")
        if content_id or disposition == "inline":
            return False
    return True


def extract_ics_text_from_email_message(msg: Any) -> tuple[str | None, int | None]:
    """Return (ics_text, attachment_index) from an ``email.message`` object."""
    from post.mail.helpers import _iter_email_attachment_parts

    index = -1
    first_text: str | None = None
    first_index: int | None = None
    for part in _iter_email_attachment_parts(msg):
        index += 1
        ctype = part.get_content_type()
        filename = part.get_filename() if hasattr(part, "get_filename") else None
        if not looks_like_calendar_attachment(ctype, filename):
            continue
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        if first_text is None:
            first_text = text
            first_index = index
        # Prefer METHOD:REQUEST when multiple calendar parts exist.
        if re.search(r"^METHOD:\s*REQUEST\s*$", text, re.MULTILINE | re.IGNORECASE):
            return text, index
    return first_text, first_index


def calendar_invite_from_email_message(
    msg: Any,
    *,
    subject: str | None = None,
    body_plain: str | None = None,
    body_html: str | None = None,
) -> dict[str, Any] | None:
    """Build invite details from a Python ``email.message`` (tests / fallback)."""
    ics_text, attachment_index = extract_ics_text_from_email_message(msg)
    if body_plain is None or body_html is None:
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and body_plain is None:
                try:
                    body_plain = part.get_content()
                    if isinstance(body_plain, bytes):
                        body_plain = body_plain.decode(
                            part.get_content_charset() or "utf-8", errors="replace"
                        )
                except Exception:
                    payload = part.get_payload(decode=True) or b""
                    body_plain = payload.decode("utf-8", errors="replace")
            elif ctype == "text/html" and body_html is None:
                try:
                    body_html = part.get_content()
                    if isinstance(body_html, bytes):
                        body_html = body_html.decode(
                            part.get_content_charset() or "utf-8", errors="replace"
                        )
                except Exception:
                    payload = part.get_payload(decode=True) or b""
                    body_html = payload.decode("utf-8", errors="replace")
    if subject is None:
        subject = msg.get("Subject")
    return merge_invite_details(
        subject=subject,
        ics_text=ics_text,
        body_plain=body_plain,
        body_html=body_html,
        attachment_index=attachment_index,
    )


def format_invite_when(invite: dict[str, Any]) -> str | None:
    """Human-readable when line for the reader panel.

    Converts aware timestamps to the viewer’s local zone (DST-aware). Naive
    times are treated as already local. Appends a zone label such as
    ``CEST (Europe/Zurich)``. A TZID that cannot be resolved adds a note that
    the time is shown as local time. Same-day ranges render as
    ``YYYY-MM-DD HH:MM – HH:MM …``. All-day events omit the zone label.
    """
    start = invite.get("start")
    end = invite.get("end")
    if not start:
        return None

    if invite.get("all_day"):
        start_d = str(start).strip()[:10]
        end_d = str(end).strip()[:10] if end else None
        if end_d and end_d != start_d:
            return f"{start_d} – {end_d} (all day)"
        return f"{start_d} (all day)"

    start_dt = _parse_iso_datetime_string(str(start))
    if start_dt is None:
        return str(start).strip()

    start_local = _to_display_local(start_dt)
    zone = _zone_label(start_local)
    start_disp = _format_local_clock(start_local)
    # The invite named a time zone we could not resolve: the time below is the
    # sender's wall clock shown as local time, so say so instead of hiding it.
    unresolved = str(invite.get("tzid_unresolved") or "").strip()
    note = f" (time zone “{unresolved}” unknown, shown as local time)" if unresolved else ""

    end_dt = _parse_iso_datetime_string(str(end)) if end else None
    if end_dt is None:
        return (f"{start_disp} {zone}".rstrip() if zone else start_disp) + note

    end_local = _to_display_local(end_dt)
    end_disp = _format_local_clock(end_local)
    start_date, _, start_time = start_disp.partition(" ")
    end_date, _, end_time = end_disp.partition(" ")
    if start_date and end_date and start_date == end_date and start_time and end_time:
        when = f"{start_date} {start_time} – {end_time}"
    else:
        when = f"{start_disp} – {end_disp}"
    return (f"{when} {zone}".rstrip() if zone else when) + note


def format_invite_copy_text(invite: dict[str, Any]) -> str:
    """Plain-text invite summary for clipboard paste.

    Intentionally omits ICS DESCRIPTION — Teams/Outlook often embed the full
    message body there, which must not be copied with the invite details.
    """
    lines: list[str] = []
    title = invite.get("title")
    if title:
        lines.append(str(title))
    when = format_invite_when(invite)
    if when:
        lines.append(f"When: {when}")
    elif invite.get("start"):
        lines.append(f"When: {invite.get('start')}")
    location = invite.get("location")
    join = invite_join_url(invite)
    if location and (not join or str(location).rstrip("/") != join.rstrip("/")):
        lines.append(f"Where: {location}")
    organizer = invite.get("organizer")
    if organizer:
        lines.append(f"Organizer: {organizer}")
    if join:
        lines.append(f"Link: {join}")
    return "\n".join(lines).strip() + "\n"


def invite_link_label(url: str) -> str:
    """Short visible label for a meeting URL (full URL stays in tooltip/href)."""
    from urllib.parse import urlparse

    try:
        host = (urlparse(url).netloc or "").strip()
    except Exception:
        host = ""
    if host:
        return f"Link: {host}"
    return "Link: Open meeting"


def build_vevent_ics(invite: dict[str, Any]) -> str:
    """Build a VEVENT string suitable for ``ECal.Client.create_object``.

    Includes UID and DTSTAMP. Returns a single VEVENT component (not a
    surrounding VCALENDAR), which is what EDS expects. Timed events are
    written as UTC (``…Z``); a recurring timed event with an IANA zone keeps
    that ``TZID`` instead, together with its RRULE / RDATE / EXDATE (#600).
    """
    import uuid

    def esc(value: str) -> str:
        return (
            value.replace("\\", "\\\\")
            .replace(";", "\\;")
            .replace(",", "\\,")
            .replace("\n", "\\n")
        )

    title = invite.get("title") or "Meeting"
    start = invite.get("start")
    end = invite.get("end")
    if not start:
        raise ValueError("Invite is missing a start time")

    def to_ics_stamp(iso_value: str, all_day: bool) -> str:
        cleaned = iso_value.strip()
        if all_day or "T" not in cleaned:
            return cleaned[:10].replace("-", "")
        dt = _parse_iso_datetime_string(cleaned)
        if dt is None:
            raise ValueError(f"Invalid invite datetime: {iso_value!r}")
        return _as_utc(dt).strftime("%Y%m%dT%H%M%SZ")

    all_day = bool(invite.get("all_day"))
    dtstart = to_ics_stamp(str(start), all_day)
    uid = str(invite.get("uid") or uuid.uuid4())
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{dtstamp}",
        f"SUMMARY:{esc(str(title))}",
    ]
    rrule = str(invite.get("rrule") or "").strip()
    rdates = [str(v) for v in invite.get("rdate") or [] if v]
    exdates = [str(v) for v in invite.get("exdate") or [] if v]
    recurring = bool(rrule or rdates)
    # A recurring timed event keeps its own zone (IANA name), so the series
    # follows that zone's daylight saving instead of shifting by an hour. The
    # TZID is written without a VTIMEZONE (EDS resolves IANA names itself); an
    # event without an IANA zone is written in UTC, which cannot follow DST.
    series_zone: ZoneInfo | None = None
    if recurring and not all_day:
        series_zone = _iana_zone(str(invite.get("tzid") or ""))

    def local_stamp(iso_value: str) -> str:
        dt = _parse_iso_datetime_string(iso_value.strip())
        if dt is None:
            raise ValueError(f"Invalid invite datetime: {iso_value!r}")
        assert series_zone is not None
        return _as_utc(dt).astimezone(series_zone).strftime("%Y%m%dT%H%M%S")

    if all_day:
        lines.append(f"DTSTART;VALUE=DATE:{dtstart}")
        if end:
            lines.append(f"DTEND;VALUE=DATE:{to_ics_stamp(str(end), True)}")
    elif series_zone is not None:
        tz_param = f";TZID={series_zone.key}"
        lines.append(f"DTSTART{tz_param}:{local_stamp(str(start))}")
        if end:
            lines.append(f"DTEND{tz_param}:{local_stamp(str(end))}")
    else:
        lines.append(f"DTSTART:{dtstart}")
        if end:
            lines.append(f"DTEND:{to_ics_stamp(str(end), False)}")

    if recurring:
        if rrule:
            lines.append(f"RRULE:{rrule}")
        for name, values in (("RDATE", rdates), ("EXDATE", exdates)):
            if not values:
                continue
            if all_day:
                stamps = ",".join(to_ics_stamp(v, True) for v in values)
                lines.append(f"{name};VALUE=DATE:{stamps}")
            elif series_zone is not None:
                stamps = ",".join(local_stamp(v) for v in values)
                lines.append(f"{name};TZID={series_zone.key}:{stamps}")
            else:
                stamps = ",".join(to_ics_stamp(v, False) for v in values)
                lines.append(f"{name}:{stamps}")

    location = invite.get("location")
    meeting_url = invite.get("meeting_url")
    location_text = str(location).strip() if location else ""
    meeting_url_text = str(meeting_url).strip() if meeting_url else ""
    # LOCATION is for places only: the invite's room (or its own non-URL label,
    # e.g. "Microsoft Teams Meeting"). A join link never goes there: Google
    # Calendar strips Teams/Zoom links from LOCATION, which left the field empty
    # (#534). Links live in the description instead.
    place = ""
    if (
        location_text
        and not location_text.lower().startswith(("https://", "http://"))
        and location_text.rstrip("/") != meeting_url_text.rstrip("/")
    ):
        place = location_text
    if meeting_url_text:
        lines.append(f"URL:{esc(meeting_url_text)}")
    if place:
        # GNOME Calendar renders LOCATION as markup too.
        lines.append(f"LOCATION:{esc(markup_safe_notes(place))}")

    description = invite.get("description")
    notes_parts: list[str] = []
    notes_tail = ""
    if meeting_url_text:
        if meeting_url_text.lower().startswith(_GCAL_TEAMS_JOIN_PREFIX):
            # GNOME Calendar builds its Join button from the first Teams URL
            # between two delimiter lines in the notes. It reads the URL from
            # the raw text, so this block is not markup-escaped (and GNOME
            # Calendar does not render it as markup).
            notes_tail = (
                f"{_TEAMS_NOTES_DELIMITER}\n"
                f"Join: {meeting_url_text}\n"
                f"{_TEAMS_NOTES_DELIMITER}"
            )
        else:
            notes_parts.append(f"Link: {meeting_url_text}")
    # The invite body's own join URLs and delimiter lines are stripped (#382)
    # so exactly one join URL ends up in the notes.
    desc_text = strip_join_urls(str(description) if description else "")
    if desc_text:
        notes_parts.append(desc_text)
    # GNOME Calendar renders notes as markup; invalid markup blanks them all
    # (#534).
    notes = markup_safe_notes("\n".join(notes_parts))
    if notes_tail:
        notes = f"{notes}\n{notes_tail}" if notes else notes_tail
    if notes:
        lines.append(f"DESCRIPTION:{esc(notes)}")
    organizer = invite.get("organizer")
    if organizer:
        lines.append(f"ORGANIZER:MAILTO:{esc(str(organizer))}")
    lines.extend(["END:VEVENT", ""])
    return "\r\n".join(lines)
