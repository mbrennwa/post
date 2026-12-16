# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""List EDS calendars and write invite VEVENTs (user-triggered only)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from post.mail.calendar_invite import (
    _parse_iso_datetime_string,
    build_vevent_ics,
    is_cancellation,
)
from post.mail.calendar_update import (
    FALLBACK_WINDOW,
    REMOVE,
    UpdatePlan,
    VEvent,
    apply_update,
    is_copy_of,
    link_copy,
    occurrence_from_series,
    pick_fallback,
    plan_cancel,
    plan_update,
    recurrence_id_value,
    same_instant,
    stamp_new_event,
)

log = logging.getLogger("post.mail.calendar_write")

_SKIP_BACKEND_NAMES = frozenset(
    {
        "birthdays",
        "contacts-birthdays",
        "weather",
    }
)


@dataclass(frozen=True)
class CalendarTarget:
    uid: str
    display_name: str
    parent_name: str | None = None

    @property
    def label(self) -> str:
        if self.parent_name:
            return f"{self.display_name} ({self.parent_name})"
        return self.display_name


def ecal_available() -> bool:
    """True when ECal GI bindings can be imported."""
    try:
        import gi

        gi.require_version("ECal", "2.0")
        from gi.repository import ECal  # noqa: F401

        return True
    except (ImportError, ValueError, AttributeError):
        return False


def _source_backend_name(source: Any) -> str:
    try:
        ext = source.get_extension("Calendar")
        if ext is not None and hasattr(ext, "get_backend_name"):
            name = ext.get_backend_name()
            if name:
                return str(name).lower()
    except Exception:
        pass
    try:
        if source.has_extension("LocalBackend"):
            return "local"
    except Exception:
        pass
    return ""


def _source_is_selected(source: Any) -> bool:
    """True when the calendar is checked in Evolution (EDS selected).

    If the Calendar extension has no ``get_selected``, keep the source so
    odd or mocked sources are not dropped.
    """
    try:
        ext = source.get_extension("Calendar")
        if ext is not None and hasattr(ext, "get_selected"):
            return bool(ext.get_selected())
    except Exception:
        pass
    return True


def _source_is_effectively_enabled(registry: Any, source: Any) -> bool:
    """True when the source and its ancestors are enabled."""
    try:
        if hasattr(registry, "check_enabled"):
            return bool(registry.check_enabled(source))
    except Exception:
        pass
    try:
        if hasattr(source, "get_enabled"):
            return bool(source.get_enabled())
    except Exception:
        pass
    return True


def _source_is_writable(source: Any) -> bool:
    try:
        if hasattr(source, "get_writable") and not source.get_writable():
            return False
    except Exception:
        pass
    try:
        if hasattr(source, "get_remote_deletable"):
            # Presence of remote APIs is not decisive; prefer explicit writable.
            pass
    except Exception:
        pass
    backend = _source_backend_name(source)
    if backend in _SKIP_BACKEND_NAMES or "birthday" in backend:
        return False
    display = (source.get_display_name() or "").lower()
    if "birthday" in display or "anniversary" in display:
        return False
    if "holiday" in display or "feiertag" in display:
        return False
    return True


def list_writable_calendars(registry: Any | None = None) -> list[CalendarTarget]:
    """Return writable EDS calendars that are checked in Evolution."""
    import gi

    gi.require_version("EDataServer", "1.2")
    from gi.repository import EDataServer as EDS

    if registry is None:
        registry = EDS.SourceRegistry.new_sync(None)

    targets: list[CalendarTarget] = []
    for source in registry.list_sources(EDS.SOURCE_EXTENSION_CALENDAR):
        if not _source_is_effectively_enabled(registry, source):
            continue
        if not _source_is_selected(source):
            continue
        if not _source_is_writable(source):
            continue
        uid = source.get_uid()
        name = source.get_display_name() or uid
        parent_name = None
        try:
            parent_uid = source.get_parent()
            if parent_uid:
                parent = registry.ref_source(parent_uid)
                if parent is not None:
                    parent_name = parent.get_display_name()
        except Exception:
            parent_name = None
        targets.append(
            CalendarTarget(uid=str(uid), display_name=str(name), parent_name=parent_name)
        )

    targets.sort(key=lambda item: item.label.lower())
    return targets


def _connect_client(calendar_uid: str, registry: Any | None = None) -> Any:
    import gi

    gi.require_version("EDataServer", "1.2")
    gi.require_version("ECal", "2.0")
    from gi.repository import ECal, EDataServer as EDS

    if registry is None:
        registry = EDS.SourceRegistry.new_sync(None)
    source = registry.ref_source(calendar_uid)
    if source is None:
        raise ValueError("Calendar not found")
    client = ECal.Client.connect_sync(source, ECal.ClientSourceType.EVENTS, 30, None)
    if client is None:
        raise RuntimeError("Could not connect to calendar")
    return client


def _component(event: VEvent) -> Any:
    import gi

    gi.require_version("ICalGLib", "3.0")
    from gi.repository import ICalGLib

    component = ICalGLib.Component.new_from_string(event.to_text())
    if component is None:
        raise RuntimeError("Could not parse calendar event")
    # ECal expects a VEVENT, not a surrounding VCALENDAR.
    try:
        vevent = component.get_first_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
        if vevent is not None:
            component = vevent
    except Exception:
        pass
    return component


def _flags() -> Any:
    from gi.repository import ECal

    return getattr(getattr(ECal, "OperationFlags", None), "NONE", 0)


def _is_not_found(exc: Exception) -> bool:
    from gi.repository import ECal

    # The bindings expose no quark function; match the error domain by name.
    return getattr(exc, "domain", None) == "e-cal-client-error-quark" and getattr(
        exc, "code", None
    ) == int(ECal.ClientError.OBJECT_NOT_FOUND)


def _events_for_uid(client: Any, uid: str) -> list[VEvent]:
    """The stored event with *uid*: the series and any changed occurrences."""
    if not uid:
        return []
    try:
        ok, components = client.get_objects_for_uid_sync(uid, None)
    except Exception as exc:
        if _is_not_found(exc):
            return []
        raise
    if not ok:
        return []
    events: list[VEvent] = []
    for component in components or []:
        text = component.get_as_string() if hasattr(component, "get_as_string") else None
        if text is None and hasattr(component, "as_ical_string"):
            text = component.as_ical_string()
        if text:
            events.extend(VEvent.all_from_text(text))
    return events


def _sexp_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _events_with_title(client: Any, title: str) -> list[VEvent]:
    ok, components = client.get_object_list_sync(
        f'(contains? "summary" {_sexp_string(title)})', None
    )
    if not ok:
        return []
    events: list[VEvent] = []
    for component in components or []:
        text = component.as_ical_string() if hasattr(component, "as_ical_string") else None
        if text:
            events.extend(VEvent.all_from_text(text))
    return events


@dataclass
class ExistingEvent:
    """The calendar's version of the invite's meeting."""

    # What an update changes: the event, the series, or one occurrence.
    event: VEvent
    # Carries Post's stored invite stamp: the series for an occurrence that
    # is not yet a separate event, else ``event`` itself.
    reference: VEvent
    # "uid": the invite's own UID; "similar": same title and nearby time.
    match: str
    # An occurrence of a series that has no changes of its own yet.
    new_occurrence: bool = False


def find_existing_event(client: Any, invite: dict[str, Any]) -> ExistingEvent | None:
    """Find the meeting of *invite* in the calendar of *client* (#586)."""
    uid = str(invite.get("uid") or "").strip()
    events = _events_for_uid(client, uid)
    match = "uid"
    if not events:
        title = str(invite.get("title") or "").strip()
        candidate = pick_fallback(_events_with_title(client, title), invite) if title else None
        if candidate is None:
            return None
        events = _events_for_uid(client, candidate.uid) or [candidate]
        match = "similar"

    master = next((e for e in events if e.recurrence_id is None), events[0])
    recurrence_id = str(invite.get("recurrence_id") or "").strip()
    if recurrence_id:
        for event in events:
            if same_instant(event.recurrence_id, recurrence_id):
                return ExistingEvent(event, event, match)
        if master.is_series:
            return ExistingEvent(
                occurrence_from_series(master, recurrence_id), master, match, True
            )
    return ExistingEvent(master, master, match)


@dataclass
class PreparedInvite:
    """An invite checked against one calendar, ready for the user's choice."""

    calendar_uid: str
    invite: dict[str, Any]
    client: Any
    existing: ExistingEvent | None
    # None when the meeting is not in the calendar.
    plan: UpdatePlan | None
    # Cancellation only: copies made with "Add as New Event", removed too.
    copies: list[VEvent] = field(default_factory=list)


def prepare_invite(
    calendar_uid: str,
    invite: dict[str, Any],
    *,
    registry: Any | None = None,
) -> PreparedInvite:
    """Look up the invite's meeting and plan what an update would change.

    Blocking (EDS I/O): call off the GTK thread.
    """
    client = _connect_client(calendar_uid, registry)
    existing = find_existing_event(client, invite)
    plan: UpdatePlan | None = None
    if existing is not None:
        trust = existing.match == "uid"
        if is_cancellation(invite):
            plan = plan_cancel(
                existing.event,
                invite,
                edit_reference=existing.reference,
                trust_event_sequence=trust,
            )
        else:
            plan = plan_update(
                existing.event,
                invite,
                edit_reference=existing.reference,
                check_version=not existing.new_occurrence,
                trust_event_sequence=trust,
            )
    copies: list[VEvent] = []
    if is_cancellation(invite) and (plan is None or plan.status == REMOVE):
        copies = find_meeting_copies(client, invite)
        if plan is None and copies:
            plan = UpdatePlan(REMOVE)
    return PreparedInvite(calendar_uid, dict(invite), client, existing, plan, copies)


def _sexp_time(value: datetime) -> str:
    return _sexp_string(value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))


def find_meeting_copies(client: Any, invite: dict[str, Any]) -> list[VEvent]:
    """Events that are copies of the invite's meeting (or occurrence)."""
    uid = str(invite.get("uid") or "").strip()
    if not uid:
        return []
    recurrence_id = str(invite.get("recurrence_id") or "").strip() or None
    sexp = "#t"
    around = _parse_iso_datetime_string(str(recurrence_id or invite.get("start") or ""))
    if around is not None:
        if around.tzinfo is None:
            around = around.astimezone()
        sexp = (
            f"(occur-in-time-range? (make-time {_sexp_time(around - FALLBACK_WINDOW)}) "
            f"(make-time {_sexp_time(around + FALLBACK_WINDOW)}))"
        )
    ok, components = client.get_object_list_sync(sexp, None)
    if not ok:
        return []
    copies: list[VEvent] = []
    for component in components or []:
        text = component.as_ical_string() if hasattr(component, "as_ical_string") else None
        for event in VEvent.all_from_text(text or ""):
            if event.uid != uid and is_copy_of(event, uid, recurrence_id):
                copies.append(event)
    return copies


def _create(client: Any, invite: dict[str, Any], *, fresh_uid: bool) -> None:
    if not invite.get("start"):
        raise ValueError("Choose a start date/time before adding to a calendar")
    invite = dict(invite)
    meeting_uid = str(invite.get("uid") or "").strip()
    recurrence_id = str(invite.get("recurrence_id") or "").strip() or None
    copy = bool(meeting_uid) and (fresh_uid or recurrence_id is not None)
    if copy:
        # A copy next to the existing event, or a lone occurrence, must not
        # take the meeting's UID: the calendar would reject or merge it.
        invite.pop("uid", None)
    event = stamp_new_event(VEvent.from_text(build_vevent_ics(invite)), invite)
    if copy:
        # ...but it remembers the meeting, so a cancellation finds it.
        event = link_copy(event, meeting_uid, recurrence_id)
    if not hasattr(client, "create_object_sync"):
        raise RuntimeError("Calendar client cannot create events")
    try:
        ok, _out_uid = client.create_object_sync(_component(event), _flags(), None)
    except TypeError:
        # Older / alternate GI shapes.
        result = client.create_object_sync(_component(event), _flags(), None)
        ok = result[0] if isinstance(result, tuple) else result
    if not ok:
        raise RuntimeError("Calendar rejected the event")


def apply_prepared(
    prepared: PreparedInvite,
    action: str,
    selected: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Carry out the user's choice: "create", "update" or "remove". Blocking."""
    from gi.repository import ECal

    client = prepared.client
    invite = prepared.invite
    existing = prepared.existing
    if action == "create":
        _create(client, invite, fresh_uid=existing is not None and existing.match == "uid")
        log.info("Added invite %r to calendar %s", invite.get("title"), prepared.calendar_uid)
        return
    if action == "remove":
        _remove(prepared)
        return
    if existing is None:
        raise RuntimeError("The meeting is not in this calendar")
    if action == "update":
        updated = apply_update(
            existing.event, invite, set(selected), edit_reference=existing.reference
        )
        occurrence = existing.event.recurrence_id is not None
        mod = ECal.ObjModType.THIS if occurrence else ECal.ObjModType.ALL
        if not client.modify_object_sync(_component(updated), mod, _flags(), None):
            raise RuntimeError("Calendar rejected the update")
        log.info(
            "Updated %r in calendar %s (%s)",
            invite.get("title"),
            prepared.calendar_uid,
            ", ".join(sorted(selected)) or "version only",
        )
        return
    raise ValueError(f"Unknown calendar action: {action!r}")


def _remove(prepared: PreparedInvite) -> None:
    """Remove the cancelled meeting (or occurrence) and its copies."""
    from gi.repository import ECal

    client = prepared.client
    invite = prepared.invite
    existing = prepared.existing
    if existing is None and not prepared.copies:
        raise RuntimeError("The meeting is not in this calendar")
    if existing is not None:
        recurrence_id = str(invite.get("recurrence_id") or "").strip()
        uid = existing.reference.uid
        if recurrence_id:
            found = existing.event.get("RECURRENCE-ID")
            rid = found[1] if found else recurrence_id_value(existing.reference, recurrence_id)[1]
            ok = client.remove_object_sync(uid, rid, ECal.ObjModType.THIS, _flags(), None)
        else:
            ok = client.remove_object_sync(uid, None, ECal.ObjModType.ALL, _flags(), None)
        if not ok:
            raise RuntimeError("Calendar did not remove the event")
    for copy in prepared.copies:
        if not client.remove_object_sync(copy.uid, None, ECal.ObjModType.ALL, _flags(), None):
            raise RuntimeError("Calendar did not remove a copy of the event")
    log.info(
        "Removed %r from calendar %s (%d copies)",
        invite.get("title"),
        prepared.calendar_uid,
        len(prepared.copies),
    )


def add_invite_to_calendar(
    calendar_uid: str,
    invite: dict[str, Any],
    *,
    registry: Any | None = None,
) -> None:
    """Create a VEVENT on the EDS calendar identified by *calendar_uid*."""
    if not invite.get("start"):
        raise ValueError("Choose a start date/time before adding to a calendar")
    client = _connect_client(calendar_uid, registry)
    _create(client, invite, fresh_uid=False)
    log.info("Added invite %r to calendar %s", invite.get("title"), calendar_uid)
