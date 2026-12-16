# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#586: an updated invite updates the calendar event instead of duplicating it."""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest import mock

from post.calendar_dialog import (
    NEXT_CONFIRM_REMOVE,
    NEXT_CREATE,
    NEXT_NOT_FOUND,
    NEXT_OLDER,
    NEXT_OLDER_CANCEL,
    NEXT_REVIEW,
    NEXT_UP_TO_DATE,
    change_lines,
    next_step,
    removal_text,
)
from post.mail import calendar_invite
from post.mail.calendar_invite import (
    build_vevent_ics,
    calendar_action_label,
    merge_invite_details,
)
from post.mail.calendar_update import (
    CHANGES,
    OLDER,
    REMOVE,
    UP_TO_DATE,
    FieldChange,
    UpdatePlan,
    VEvent,
    apply_update,
    link_copy,
    occurrence_from_series,
    pick_fallback,
    plan_cancel,
    plan_update,
    read_stamp,
    recurrence_id_value,
    stamp_new_event,
)


def invite(
    body: str,
    *,
    method: str = "REQUEST",
    uid: str = "m1@example.org",
    seq: int = 0,
    stamp: str = "20260720T090000Z",
    title: str = "Sync",
) -> dict:
    ics = (
        f"BEGIN:VCALENDAR\nMETHOD:{method}\nBEGIN:VEVENT\nUID:{uid}\n"
        f"SEQUENCE:{seq}\nDTSTAMP:{stamp}\nSUMMARY:{title}\n{body}"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    result = merge_invite_details(subject=title, ics_text=ics)
    assert result is not None
    return result


FIRST = "DTSTART:20260730T140000Z\nDTEND:20260730T150000Z\nLOCATION:Room A\n"
MOVED = "DTSTART:20260730T150000Z\nDTEND:20260730T160000Z\nLOCATION:Room B\n"


def added(inv: dict) -> VEvent:
    """The event as Post adds it."""
    return stamp_new_event(VEvent.from_text(build_vevent_ics(inv)), inv)


def plain(inv: dict) -> VEvent:
    """An event added before #586: no stored invite stamp."""
    return VEvent.from_text(build_vevent_ics(inv))


class InviteIdentityTests(unittest.TestCase):
    def test_new_event_keeps_the_invites_uid_and_version(self) -> None:
        inv = invite(FIRST, seq=3)
        event = added(inv)
        self.assertEqual(event.uid, "m1@example.org")
        self.assertEqual(event.sequence, 3)
        stamp = read_stamp(event)
        assert stamp is not None
        self.assertEqual(stamp.sequence, 3)
        self.assertEqual(stamp.dtstamp, "2026-07-20T09:00:00+00:00")
        self.assertEqual(set(stamp.fields), {"title", "when", "place"})


class PlanUpdateTests(unittest.TestCase):
    def test_same_invite_is_up_to_date(self) -> None:
        inv = invite(FIRST)
        self.assertEqual(plan_update(added(inv), inv).status, UP_TO_DATE)

    def test_moved_meeting_lists_time_and_place(self) -> None:
        plan = plan_update(added(invite(FIRST)), invite(MOVED, seq=1))
        self.assertEqual(plan.status, CHANGES)
        self.assertEqual([c.key for c in plan.changes], ["when", "place"])
        self.assertFalse(any(c.conflict for c in plan.changes))
        place = plan.changes[1]
        self.assertEqual((place.current, place.new), ("Room A", "Room B"))

    def test_field_the_user_edited_is_a_conflict(self) -> None:
        event = added(invite(FIRST))
        event.set("LOCATION", "", "My room")
        plan = plan_update(event, invite(MOVED, seq=1))
        place = next(c for c in plan.changes if c.key == "place")
        self.assertTrue(place.conflict)
        self.assertEqual(place.current, "My room")
        when = next(c for c in plan.changes if c.key == "when")
        self.assertFalse(when.conflict)

    def test_user_edit_the_invite_does_not_touch_is_not_listed(self) -> None:
        event = added(invite(FIRST))
        event.set("LOCATION", "", "My room")
        changed_time_only = "DTSTART:20260730T150000Z\nDTEND:20260730T160000Z\nLOCATION:Room A\n"
        plan = plan_update(event, invite(changed_time_only, seq=1))
        self.assertEqual([c.key for c in plan.changes], ["when"])

    def test_event_from_before_586_lists_every_change_without_conflicts(self) -> None:
        event = plain(invite(FIRST))
        event.set("LOCATION", "", "My room")
        plan = plan_update(event, invite(MOVED, seq=1))
        self.assertEqual([c.key for c in plan.changes], ["when", "place"])
        self.assertFalse(any(c.conflict for c in plan.changes))

    def test_field_the_update_omits_is_not_changed(self) -> None:
        no_place = "DTSTART:20260730T150000Z\nDTEND:20260730T160000Z\n"
        event = added(invite(FIRST))
        new = invite(no_place, seq=1)
        plan = plan_update(event, new)
        self.assertEqual([c.key for c in plan.changes], ["when"])
        updated = apply_update(event, new, {"when"})
        self.assertEqual(updated.text("LOCATION"), "Room A")

    def test_lower_sequence_is_older(self) -> None:
        event = added(invite(MOVED, seq=2))
        self.assertEqual(plan_update(event, invite(FIRST, seq=1)).status, OLDER)

    def test_same_sequence_older_dtstamp_is_older(self) -> None:
        event = added(invite(MOVED, seq=1, stamp="20260722T090000Z"))
        older = invite(FIRST, seq=1, stamp="20260721T090000Z")
        self.assertEqual(plan_update(event, older).status, OLDER)

    def test_sequence_of_an_unstamped_event_counts_only_for_uid_matches(self) -> None:
        event = plain(invite(MOVED))
        event.set("SEQUENCE", "", "5")
        self.assertEqual(plan_update(event, invite(FIRST, seq=1)).status, OLDER)
        plan = plan_update(event, invite(FIRST, seq=1), trust_event_sequence=False)
        self.assertEqual(plan.status, CHANGES)


class ApplyUpdateTests(unittest.TestCase):
    def test_selected_fields_change_and_alarms_stay(self) -> None:
        event = added(invite(FIRST))
        event.lines[-1:-1] = ["BEGIN:VALARM", "ACTION:DISPLAY", "TRIGGER:-PT15M", "END:VALARM"]
        new = invite(MOVED, seq=1)
        updated = apply_update(event, new, {"when", "place"})
        self.assertEqual(updated.text("LOCATION"), "Room B")
        self.assertEqual(updated.get("DTSTART"), ("", "20260730T150000Z"))
        self.assertIn("BEGIN:VALARM", updated.lines)
        self.assertEqual(updated.lines[-1], "END:VEVENT")
        self.assertEqual(updated.sequence, 1)
        self.assertEqual(plan_update(updated, new).status, UP_TO_DATE)

    def test_kept_user_version_stays_and_is_not_asked_again(self) -> None:
        event = added(invite(FIRST))
        event.set("LOCATION", "", "My room")
        new = invite(MOVED, seq=1)
        updated = apply_update(event, new, {"when"})
        self.assertEqual(updated.text("LOCATION"), "My room")
        # The next invite repeats Room B: the user's choice is respected.
        again = invite(MOVED + "DESCRIPTION:Agenda\n", seq=2)
        plan = plan_update(updated, again)
        self.assertEqual([c.key for c in plan.changes], ["notes"])

    def test_omitted_field_keeps_its_stored_fingerprint(self) -> None:
        event = added(invite(FIRST))
        no_place = invite("DTSTART:20260730T150000Z\nDTEND:20260730T160000Z\n", seq=1)
        updated = apply_update(event, no_place, {"when"})
        stamp = read_stamp(updated)
        assert stamp is not None
        self.assertIn("place", stamp.fields)
        # A later Room C is a normal update: Room A came from an invite.
        plan = plan_update(updated, invite(MOVED.replace("Room B", "Room C"), seq=2))
        place = next(c for c in plan.changes if c.key == "place")
        self.assertFalse(place.conflict)


SERIES = (
    "DTSTART;TZID=Europe/Zurich:20260803T100000\n"
    "DTEND;TZID=Europe/Zurich:20260803T110000\n"
    "RRULE:FREQ=WEEKLY;COUNT=5\nLOCATION:R1\n"
)


class RecurringTests(unittest.TestCase):
    def test_occurrence_id_uses_the_series_zone(self) -> None:
        master = added(invite(SERIES, uid="s1@x", title="Weekly"))
        self.assertEqual(
            recurrence_id_value(master, "2026-08-10T08:00:00+00:00"),
            (";TZID=Europe/Zurich", "20260810T100000"),
        )

    def test_occurrence_id_for_utc_and_all_day_series(self) -> None:
        utc = VEvent.from_text(
            "BEGIN:VEVENT\nUID:a\nDTSTART:20260803T080000Z\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
        )
        self.assertEqual(
            recurrence_id_value(utc, "2026-08-05T08:00:00+00:00"), ("", "20260805T080000Z")
        )
        day = VEvent.from_text(
            "BEGIN:VEVENT\nUID:a\nDTSTART;VALUE=DATE:20260803\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
        )
        self.assertEqual(recurrence_id_value(day, "2026-08-05"), (";VALUE=DATE", "20260805"))

    def test_occurrence_from_series(self) -> None:
        master = added(invite(SERIES, uid="s1@x", title="Weekly"))
        occurrence = occurrence_from_series(master, "2026-08-10T08:00:00+00:00")
        self.assertFalse(occurrence.is_series)
        self.assertFalse(occurrence.has("X-POST-INVITE"))
        self.assertEqual(
            occurrence.get("RECURRENCE-ID"), (";TZID=Europe/Zurich", "20260810T100000")
        )
        self.assertEqual(occurrence.get("DTEND"), ("", "20260810T090000Z"))
        self.assertEqual(occurrence.text("LOCATION"), "R1")

    def test_occurrence_update_changes_only_that_occurrence(self) -> None:
        master = added(invite(SERIES, uid="s1@x", title="Weekly"))
        change = invite(
            "RECURRENCE-ID;TZID=Europe/Zurich:20260810T100000\n"
            "DTSTART;TZID=Europe/Zurich:20260810T140000\n"
            "DTEND;TZID=Europe/Zurich:20260810T150000\nLOCATION:R2\n",
            uid="s1@x",
            seq=1,
            title="Weekly",
        )
        self.assertEqual(change["recurrence_id"], "2026-08-10T08:00:00+00:00")
        occurrence = occurrence_from_series(master, change["recurrence_id"])
        plan = plan_update(occurrence, change, edit_reference=master, check_version=False)
        self.assertEqual([c.key for c in plan.changes], ["when", "place"])
        updated = apply_update(occurrence, change, {"when", "place"}, edit_reference=master)
        self.assertFalse(updated.is_series)
        self.assertEqual(updated.get("DTSTART"), ("", "20260810T120000Z"))
        self.assertEqual(updated.text("LOCATION"), "R2")


class CancelTests(unittest.TestCase):
    def test_cancellation_removes_unless_the_calendar_is_newer(self) -> None:
        event = added(invite(MOVED, seq=2))
        cancel = invite("DTSTART:20260730T150000Z\n", method="CANCEL", seq=3)
        self.assertEqual(plan_cancel(event, cancel).status, REMOVE)
        stale = invite("DTSTART:20260730T150000Z\n", method="CANCEL", seq=1)
        self.assertEqual(plan_cancel(event, stale).status, OLDER)

    def test_button_label(self) -> None:
        self.assertEqual(calendar_action_label(invite(FIRST)), "Add to Calendar…")
        cancel = invite(FIRST, method="CANCEL")
        self.assertEqual(calendar_action_label(cancel), "Remove from Calendar…")
        self.assertEqual(
            calendar_action_label(cancel, ellipsis=False), "Remove from Calendar"
        )


def _event(title: str, start: str, *, uid: str = "x", rrule: bool = False) -> VEvent:
    rule = "RRULE:FREQ=WEEKLY\n" if rrule else ""
    return VEvent.from_text(
        f"BEGIN:VEVENT\nUID:{uid}\nSUMMARY:{title}\nDTSTART:{start}\n{rule}END:VEVENT\n"
    )


class FallbackMatchTests(unittest.TestCase):
    def test_same_title_nearest_start(self) -> None:
        near = _event("Board  meeting", "20260905T080000Z", uid="near")
        far = _event("Board meeting", "20260915T080000Z", uid="far")
        other = _event("Lunch", "20260906T080000Z", uid="other")
        inv = invite(
            "DTSTART:20260906T080000Z\n", uid="b1@x", title="board meeting"
        )
        self.assertEqual(pick_fallback([far, other, near], inv).uid, "near")

    def test_too_far_away_or_wrong_kind_is_no_match(self) -> None:
        inv = invite("DTSTART:20260906T080000Z\n", title="Board meeting")
        far = _event("Board meeting", "20270906T080000Z")
        series = _event("Board meeting", "20260906T080000Z", rrule=True)
        self.assertIsNone(pick_fallback([far, series], inv))

    def test_occurrence_update_matches_the_series(self) -> None:
        inv = invite(
            "RECURRENCE-ID:20260910T080000Z\nDTSTART:20260910T090000Z\n", title="Weekly"
        )
        single = _event("Weekly", "20260910T080000Z", uid="single")
        series = _event("Weekly", "20250101T080000Z", uid="series", rrule=True)
        self.assertEqual(pick_fallback([single, series], inv).uid, "series")


class DialogStepTests(unittest.TestCase):
    def test_next_step(self) -> None:
        req = invite(FIRST)
        cancel = invite(FIRST, method="CANCEL")
        self.assertEqual(next_step(req, None), NEXT_CREATE)
        self.assertEqual(next_step(cancel, None), NEXT_NOT_FOUND)
        self.assertEqual(next_step(req, UpdatePlan(UP_TO_DATE)), NEXT_UP_TO_DATE)
        self.assertEqual(next_step(req, UpdatePlan(OLDER)), NEXT_OLDER)
        self.assertEqual(next_step(cancel, UpdatePlan(OLDER)), NEXT_OLDER_CANCEL)
        self.assertEqual(next_step(cancel, UpdatePlan(REMOVE)), NEXT_CONFIRM_REMOVE)
        self.assertEqual(next_step(req, UpdatePlan(CHANGES)), NEXT_REVIEW)

    def test_change_lines(self) -> None:
        normal = FieldChange("place", "Place", "Room A", "Room B", conflict=False)
        self.assertEqual(change_lines(normal), ("Place", "Room A → Room B"))
        conflict = FieldChange("place", "Place", "My room", "", conflict=True)
        title, detail = change_lines(conflict)
        self.assertIn("invite's version", title)
        self.assertEqual(detail, "Your version: My room\nThe invite now says: (none)")


class _Comp:
    def __init__(self, text: str) -> None:
        self._text = text

    def get_as_string(self) -> str:
        return self._text

    def as_ical_string(self) -> str:
        return self._text


class _NotFound(Exception):
    domain = "e-cal-client-error-quark"
    code = 1


class FakeClient:
    """Just enough of ECal.Client for find_existing_event / apply_prepared."""

    def __init__(self, events: list[VEvent]) -> None:
        self.events = events
        self.created: list[str] = []
        self.modified: list[tuple[str, object]] = []
        self.removed: list[tuple[str, object, object]] = []

    def get_objects_for_uid_sync(self, uid, _cancellable):
        found = [_Comp(e.to_text()) for e in self.events if e.uid == uid]
        if not found:
            raise _NotFound()
        return True, found

    def get_object_list_sync(self, _sexp, _cancellable):
        return True, [_Comp(e.to_text()) for e in self.events]

    def create_object_sync(self, component, _flags, _cancellable):
        self.created.append(component.as_ical_string())
        return True, "new"

    def modify_object_sync(self, component, mod, _flags, _cancellable):
        self.modified.append((component.as_ical_string(), mod))
        return True

    def remove_object_sync(self, uid, rid, mod, _flags, _cancellable):
        self.removed.append((uid, rid, mod))
        return True


class CalendarAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            import gi

            gi.require_version("ECal", "2.0")
            gi.require_version("ICalGLib", "3.0")
            from gi.repository import ECal  # noqa: F401
        except (ImportError, ValueError):
            self.skipTest("ECal bindings unavailable")

    def _prepare(self, client: FakeClient, inv: dict):
        from post.mail import calendar_write

        with mock.patch.object(calendar_write, "_connect_client", return_value=client):
            return calendar_write.prepare_invite("cal", inv)

    def test_uid_match_and_add_as_new_gets_a_fresh_uid(self) -> None:
        from post.mail.calendar_write import apply_prepared

        client = FakeClient([added(invite(FIRST))])
        prepared = self._prepare(client, invite(MOVED, seq=1))
        assert prepared.existing is not None
        self.assertEqual(prepared.existing.match, "uid")
        self.assertEqual(prepared.plan.status, CHANGES)
        apply_prepared(prepared, "create")
        created = VEvent.from_text(client.created[0])
        self.assertNotEqual(created.uid, "m1@example.org")

    def test_similar_match_add_as_new_keeps_the_invites_uid(self) -> None:
        from post.mail.calendar_write import apply_prepared

        legacy = plain(invite(FIRST, uid="random-1"))
        client = FakeClient([legacy])
        prepared = self._prepare(client, invite(MOVED, seq=1))
        assert prepared.existing is not None
        self.assertEqual(prepared.existing.match, "similar")
        self.assertEqual(prepared.existing.event.uid, "random-1")
        apply_prepared(prepared, "create")
        self.assertEqual(VEvent.from_text(client.created[0]).uid, "m1@example.org")

    def test_not_in_calendar(self) -> None:
        client = FakeClient([])
        prepared = self._prepare(client, invite(FIRST))
        self.assertIsNone(prepared.existing)
        self.assertIsNone(prepared.plan)

    def test_update_and_remove_one_occurrence(self) -> None:
        from gi.repository import ECal

        from post.mail.calendar_write import apply_prepared

        master = added(invite(SERIES, uid="s1@x", title="Weekly"))
        client = FakeClient([master])
        change = invite(
            "RECURRENCE-ID;TZID=Europe/Zurich:20260810T100000\n"
            "DTSTART;TZID=Europe/Zurich:20260810T140000\nLOCATION:R2\n",
            uid="s1@x",
            seq=1,
            title="Weekly",
        )
        prepared = self._prepare(client, change)
        assert prepared.existing is not None
        self.assertTrue(prepared.existing.new_occurrence)
        apply_prepared(prepared, "update", {"place"})
        text, mod = client.modified[0]
        self.assertEqual(mod, ECal.ObjModType.THIS)
        self.assertIn("RECURRENCE-ID;TZID=Europe/Zurich:20260810T100000", text)

        cancel = invite(
            "RECURRENCE-ID;TZID=Europe/Zurich:20260817T100000\n"
            "DTSTART;TZID=Europe/Zurich:20260817T100000\n",
            method="CANCEL",
            uid="s1@x",
            seq=1,
            title="Weekly",
        )
        prepared = self._prepare(client, cancel)
        self.assertEqual(prepared.plan.status, REMOVE)
        apply_prepared(prepared, "remove")
        self.assertEqual(
            client.removed[0], ("s1@x", "20260817T100000", ECal.ObjModType.THIS)
        )


    def test_cancellation_removes_the_meeting_and_its_copies(self) -> None:
        """Steps 5-6 of the hand check: a copy must not be left behind."""
        from post.mail.calendar_write import apply_prepared

        client = FakeClient([added(invite(MOVED, seq=1))])
        prepared = self._prepare(client, invite(FIRST, seq=0))
        self.assertEqual(prepared.plan.status, OLDER)
        apply_prepared(prepared, "create")  # the old "Add as New Event"
        copy = VEvent.from_text(client.created[0])
        self.assertEqual(copy.text("X-POST-MEETING-UID"), "m1@example.org")
        client.events.append(copy)
        unrelated = added(invite(FIRST, uid="other@x", title="Other"))
        client.events.append(unrelated)

        cancel = invite("DTSTART:20260730T150000Z\n", method="CANCEL", seq=2)
        prepared = self._prepare(client, cancel)
        self.assertEqual(prepared.plan.status, REMOVE)
        self.assertEqual([c.uid for c in prepared.copies], [copy.uid])
        self.assertIn("Also removes a copy", removal_text(prepared, "Work"))
        apply_prepared(prepared, "remove")
        self.assertEqual(
            [uid for uid, _rid, _mod in client.removed], ["m1@example.org", copy.uid]
        )

    def test_cancellation_with_only_copies_left(self) -> None:
        from post.mail.calendar_write import apply_prepared

        copy = link_copy(plain(invite(FIRST, uid="random-9")), "m1@example.org")
        client = FakeClient([copy])
        cancel = invite("DTSTART:20260730T150000Z\n", method="CANCEL", seq=2, title="Renamed")
        prepared = self._prepare(client, cancel)
        self.assertIsNone(prepared.existing)
        self.assertEqual(next_step(prepared.invite, prepared.plan), NEXT_CONFIRM_REMOVE)
        self.assertIn("has a copy of it", removal_text(prepared, "Work"))
        apply_prepared(prepared, "remove")
        self.assertEqual([uid for uid, _rid, _mod in client.removed], ["random-9"])

    def test_occurrence_cancel_removes_only_copies_of_that_occurrence(self) -> None:
        aug10 = link_copy(plain(invite(FIRST, uid="c10")), "s1@x", "2026-08-10T08:00:00+00:00")
        aug17 = link_copy(plain(invite(FIRST, uid="c17")), "s1@x", "2026-08-17T08:00:00+00:00")
        whole = link_copy(plain(invite(FIRST, uid="call")), "s1@x")
        cancel = invite(
            "RECURRENCE-ID:20260810T080000Z\nDTSTART:20260810T080000Z\n",
            method="CANCEL",
            uid="s1@x",
            title="Weekly",
        )
        prepared = self._prepare(FakeClient([aug10, aug17, whole]), cancel)
        self.assertEqual([c.uid for c in prepared.copies], ["c10"])


class ViewerZoneTests(unittest.TestCase):
    @unittest.skipUnless(os.path.exists("/etc/localtime"), "no system zone")
    def test_viewer_zone_follows_daylight_saving(self) -> None:
        """A summer time viewed in winter must use summer time's offset."""
        with mock.patch.dict(os.environ, {"TZ": ""}):
            zone = calendar_invite.viewer_tzinfo()
        summer = datetime(2026, 7, 1, 12, tzinfo=timezone.utc).astimezone(zone)
        local = datetime(2026, 7, 1, 12, tzinfo=timezone.utc).astimezone()
        self.assertEqual(summer.utcoffset(), local.utcoffset())


if __name__ == "__main__":
    unittest.main()
