# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Dialog to pick an EDS calendar and confirm invite details before writing.

When the calendar already has the meeting, a second step shows what the
invite changes (or offers to remove a cancelled meeting) before anything is
written (#586).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from post.mail.calendar_invite import is_cancellation, to_utc_iso, viewer_tzinfo
from post.mail.calendar_update import (
    OLDER,
    REMOVE,
    UP_TO_DATE,
    FieldChange,
    UpdatePlan,
    describe_event,
)
from post.mail.calendar_write import (
    CalendarTarget,
    PreparedInvite,
    apply_prepared,
    ecal_available,
    list_writable_calendars,
    prepare_invite,
)
from post.preferences import get_account_last_calendar, set_account_last_calendar


def default_calendar_index(
    targets: list[CalendarTarget], remembered_uid: str | None
) -> int:
    """Index of *remembered_uid* in *targets*, or 0 when missing/unknown."""
    if remembered_uid:
        for index, target in enumerate(targets):
            if target.uid == remembered_uid:
                return index
    return 0


# What the second step does, from the invite and what the calendar holds.
NEXT_CREATE = "create"  # not in the calendar: add it
NEXT_NOT_FOUND = "not_found"  # a cancellation for a meeting not in the calendar
NEXT_UP_TO_DATE = "up_to_date"
NEXT_OLDER = "older"  # the calendar has a newer version: just say so
NEXT_OLDER_CANCEL = "older_cancel"  # cancellation older than the calendar's version
NEXT_REVIEW = "review"  # show the changes: Update / Add as New Event / Cancel
NEXT_CONFIRM_REMOVE = "confirm_remove"


def next_step(invite: dict[str, Any], plan: UpdatePlan | None) -> str:
    cancel = is_cancellation(invite)
    if plan is None:
        return NEXT_NOT_FOUND if cancel else NEXT_CREATE
    if plan.status == OLDER:
        return NEXT_OLDER_CANCEL if cancel else NEXT_OLDER
    if plan.status == REMOVE:
        return NEXT_CONFIRM_REMOVE
    if plan.status == UP_TO_DATE:
        return NEXT_UP_TO_DATE
    return NEXT_REVIEW


def removal_text(prepared: PreparedInvite, calendar_name: str) -> str:
    """Confirmation text for removing a cancelled meeting and its copies."""
    lines = [f"The organizer cancelled this meeting. Remove it from {calendar_name}?"]
    if prepared.existing is not None:
        lines.append(describe_event(prepared.existing.event))
    count = len(prepared.copies)
    if count:
        noun = "a copy" if count == 1 else f"{count} copies"
        if prepared.existing is not None:
            lines.append(f"Also removes {noun} added with “Add as New Event”.")
        else:
            lines.append(describe_event(prepared.copies[0]))
            lines.append(f"The calendar has {noun} of it, added with “Add as New Event”.")
    return "\n".join(lines)


def _one_line(text: str, limit: int = 160) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def change_lines(change: FieldChange) -> tuple[str, str]:
    """(check box label, detail line) for one change in the review step."""
    current = _one_line(change.current) or "(none)"
    new = _one_line(change.new) or "(none)"
    if change.conflict:
        return (
            f"{change.label}: use the invite's version",
            f"Your version: {current}\nThe invite now says: {new}",
        )
    return f"{change.label}", f"{current} → {new}"


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        return datetime.fromisoformat(text)
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None


class AddToCalendarDialog:
    """Present calendar chooser (+ optional time fields) then write on confirm."""

    def __init__(
        self,
        parent: Gtk.Window,
        invite: dict[str, Any],
        *,
        account_uid: str | None = None,
        on_success: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        run_async: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self._parent = parent
        self._invite = dict(invite)
        self._account_uid = account_uid
        self._on_success = on_success
        self._on_error = on_error
        self._run_async = run_async
        self._targets: list[CalendarTarget] = []
        self._calendar_combo: Gtk.DropDown | None = None
        self._start_entry: Gtk.Entry | None = None
        self._end_entry: Gtk.Entry | None = None
        self._dialog: Adw.AlertDialog | None = None

    def present(self) -> None:
        if not ecal_available():
            if self._on_error:
                self._on_error(
                    "Calendar support is unavailable. Install gir1.2-ecal-2.0 "
                    "(or the equivalent package for your distribution)."
                )
            return

        # EDS SourceRegistry.new_sync must not run on GTK (#443).
        def load() -> None:
            targets: list[CalendarTarget] = []
            error: Exception | None = None
            try:
                targets = list_writable_calendars()
            except Exception as exc:
                error = exc
            GLib.idle_add(self._present_with_targets, targets, error)

        if self._run_async is not None:
            self._run_async(load)
        else:
            threading.Thread(
                target=load, daemon=True, name="post-list-calendars"
            ).start()

    def _present_with_targets(
        self,
        targets: list[CalendarTarget],
        error: Exception | None,
    ) -> bool:
        if error is not None:
            if self._on_error:
                self._on_error(f"Could not list calendars: {error}")
            return False

        self._targets = targets
        if not self._targets:
            if self._on_error:
                self._on_error("No writable calendars found.")
            return False

        cancel = is_cancellation(self._invite)
        needs_time = not self._invite.get("start") and not cancel
        body_lines = [
            self._invite.get("title") or "Meeting",
        ]
        if self._invite.get("meeting_url"):
            body_lines.append(str(self._invite["meeting_url"]))
        if needs_time:
            body_lines.append(
                "This invite has no start time. Enter when it happens, "
                "then choose a calendar."
            )
        elif cancel:
            body_lines.append(
                "The organizer cancelled this meeting. Choose the calendar that has it."
            )
        else:
            body_lines.append("Choose which calendar should receive this event.")

        dialog = Adw.AlertDialog(
            heading="Remove from Calendar" if cancel else "Add to Calendar",
            body="\n".join(body_lines),
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        self._build_dialog_body(dialog, needs_time)
        return False

    def _build_dialog_body(self, dialog: Adw.AlertDialog, needs_time: bool) -> None:
        dialog.add_response(
            "add", "Continue" if is_cancellation(self._invite) else "Add"
        )
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(8)

        labels = [target.label for target in self._targets]
        string_list = Gtk.StringList.new(labels)
        combo = Gtk.DropDown.new(string_list, None)
        remembered = (
            get_account_last_calendar(self._account_uid)
            if self._account_uid
            else None
        )
        combo.set_selected(default_calendar_index(self._targets, remembered))
        self._calendar_combo = combo
        cal_label = Gtk.Label(label="Calendar", xalign=0)
        cal_label.add_css_class("caption-heading")
        content.append(cal_label)
        content.append(combo)

        if needs_time:
            start_label = Gtk.Label(label="Start (YYYY-MM-DD HH:MM)", xalign=0)
            start_label.add_css_class("caption-heading")
            content.append(start_label)
            self._start_entry = Gtk.Entry()
            self._start_entry.set_placeholder_text("2026-08-03 15:00")
            content.append(self._start_entry)
            end_label = Gtk.Label(label="End (optional)", xalign=0)
            end_label.add_css_class("caption-heading")
            content.append(end_label)
            self._end_entry = Gtk.Entry()
            self._end_entry.set_placeholder_text("2026-08-03 16:00")
            content.append(self._end_entry)

        dialog.set_extra_child(content)
        dialog.connect("response", self._on_response)
        self._dialog = dialog
        dialog.present(self._parent)

    def _on_response(self, dialog: Adw.AlertDialog, response: str) -> None:
        if response != "add":
            return
        if self._calendar_combo is None or not self._targets:
            return
        selected = int(self._calendar_combo.get_selected())
        if selected < 0 or selected >= len(self._targets):
            if self._on_error:
                self._on_error("No calendar selected")
            return
        target = self._targets[selected]
        invite = dict(self._invite)

        if self._start_entry is not None:
            start_text = self._start_entry.get_text().strip()
            end_text = (
                self._end_entry.get_text().strip() if self._end_entry is not None else ""
            )
            start_dt = _parse_user_datetime(start_text)
            if start_dt is None:
                if self._on_error:
                    self._on_error("Enter a valid start date/time (YYYY-MM-DD HH:MM)")
                return
            invite["start"] = to_utc_iso(start_dt)
            invite["all_day"] = False
            if end_text:
                end_dt = _parse_user_datetime(end_text)
                if end_dt is None:
                    if self._on_error:
                        self._on_error("Enter a valid end date/time (YYYY-MM-DD HH:MM)")
                    return
                invite["end"] = to_utc_iso(end_dt)
            else:
                invite["end"] = to_utc_iso(start_dt + timedelta(hours=1))

        def worker() -> None:
            prepared: PreparedInvite | None = None
            error: Exception | None = None
            try:
                prepared = prepare_invite(target.uid, invite)
            except Exception as exc:
                error = exc
            GLib.idle_add(self._on_prepared, target, prepared, error)

        self._run(worker)

    def _run(self, worker: Callable[[], None]) -> None:
        if self._run_async is not None:
            self._run_async(worker)
        else:
            threading.Thread(target=worker, daemon=True, name="post-calendar").start()

    def _fail(self, message: str) -> None:
        if self._on_error:
            self._on_error(message)

    def _succeed(self, target: CalendarTarget, message: str) -> None:
        if self._account_uid:
            set_account_last_calendar(self._account_uid, target.uid)
        if self._on_success:
            self._on_success(message)

    def _on_prepared(
        self,
        target: CalendarTarget,
        prepared: PreparedInvite | None,
        error: Exception | None,
    ) -> bool:
        if error is not None or prepared is None:
            self._fail(str(error or "Could not read the calendar"))
            return False
        step = next_step(prepared.invite, prepared.plan)
        name = target.label
        existing = prepared.existing
        if step == NEXT_CREATE:
            self._apply(target, prepared, "create", frozenset(), f"Added to {name}")
        elif step == NEXT_NOT_FOUND:
            self._fail(f"This meeting is not in {name}.")
        elif step == NEXT_UP_TO_DATE:
            self._succeed(target, f"Already up to date in {name}")
        elif step == NEXT_OLDER:
            self._ask(
                target,
                prepared,
                heading="Newer Version in Calendar",
                body=(
                    f"{name} already has a newer version of this meeting, "
                    "so this older invite was not added."
                ),
                responses=[("cancel", "OK")],
            )
        elif step == NEXT_OLDER_CANCEL:
            self._ask(
                target,
                prepared,
                heading="Newer Version in Calendar",
                body=(
                    f"{name} has a newer version of this meeting than this "
                    "cancellation, so it stays in the calendar."
                ),
                responses=[("cancel", "OK")],
            )
        elif step == NEXT_CONFIRM_REMOVE:
            self._ask(
                target,
                prepared,
                heading="Remove from Calendar?",
                body=removal_text(prepared, name),
                responses=[("cancel", "Cancel"), ("remove", "Remove")],
            )
        elif existing is not None and prepared.plan is not None:
            self._review(target, prepared, existing, prepared.plan)
        return False

    def _review(
        self,
        target: CalendarTarget,
        prepared: PreparedInvite,
        existing: Any,
        plan: UpdatePlan,
    ) -> None:
        name = target.label
        if existing.match == "uid":
            body = f"{name} already has this meeting. The invite changes:"
        else:
            body = (
                f"{name} has an event that looks like this meeting:\n"
                f"{describe_event(existing.event)}\n"
                "Update it only if it is the same meeting. The invite changes:"
            )
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.set_margin_top(8)
        checks: dict[str, Gtk.CheckButton] = {}
        for change in plan.changes:
            title, detail = change_lines(change)
            check = Gtk.CheckButton(label=title)
            # A field you edited keeps your version unless you tick it.
            check.set_active(not change.conflict)
            checks[change.key] = check
            content.append(check)
            detail_label = Gtk.Label(label=detail, xalign=0)
            detail_label.set_wrap(True)
            detail_label.set_max_width_chars(60)
            detail_label.set_margin_start(28)
            detail_label.add_css_class("dim-label")
            content.append(detail_label)

        def selected() -> frozenset[str]:
            return frozenset(key for key, check in checks.items() if check.get_active())

        self._ask(
            target,
            prepared,
            heading="Update Event?",
            body=body,
            responses=[
                ("cancel", "Cancel"),
                ("create", "Add as New Event"),
                ("update", "Update"),
            ],
            extra=content,
            selected=selected,
        )

    def _ask(
        self,
        target: CalendarTarget,
        prepared: PreparedInvite,
        *,
        heading: str,
        body: str,
        responses: list[tuple[str, str]],
        extra: Gtk.Widget | None = None,
        selected: Callable[[], frozenset[str]] | None = None,
    ) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body, close_response="cancel")
        for response_id, label in responses:
            dialog.add_response(response_id, label)
        last = responses[-1][0]
        if last == "remove":
            dialog.set_response_appearance(last, Adw.ResponseAppearance.DESTRUCTIVE)
        elif last != "cancel":
            dialog.set_response_appearance(last, Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response(last)
        if extra is not None:
            dialog.set_extra_child(extra)
        messages = {
            "create": f"Added to {target.label}",
            "update": f"Updated in {target.label}",
            "remove": f"Removed from {target.label}",
        }

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response not in messages:
                return
            chosen = selected() if selected is not None else frozenset()
            self._apply(target, prepared, response, chosen, messages[response])

        dialog.connect("response", on_response)
        dialog.present(self._parent)

    def _apply(
        self,
        target: CalendarTarget,
        prepared: PreparedInvite,
        action: str,
        selected: frozenset[str],
        message: str,
    ) -> None:
        def worker() -> None:
            error: Exception | None = None
            try:
                apply_prepared(prepared, action, selected)
            except Exception as exc:
                error = exc

            def done() -> bool:
                if error is not None:
                    self._fail(str(error))
                else:
                    self._succeed(target, message)
                return False

            GLib.idle_add(done)

        self._run(worker)


def _parse_user_datetime(text: str) -> datetime | None:
    """Parse dialog input as viewer-local wall time (naive → local tz)."""
    text = text.strip()
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.replace(tzinfo=viewer_tzinfo())
        except ValueError:
            continue
    parsed = _parse_iso_datetime(text)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=viewer_tzinfo())
    return parsed


def present_add_to_calendar(
    parent: Gtk.Window,
    invite: dict[str, Any],
    *,
    account_uid: str | None = None,
    on_success: Callable[[str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    run_async: Callable[[Callable[[], None]], None] | None = None,
) -> None:
    """Convenience wrapper around :class:`AddToCalendarDialog`."""
    AddToCalendarDialog(
        parent,
        invite,
        account_uid=account_uid,
        on_success=on_success,
        on_error=on_error,
        run_async=run_async,
    ).present()
