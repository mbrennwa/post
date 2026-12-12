# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Compose window for new messages and replies."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from post.compose_editor import (
    ComposeBodyEditor,
    normalize_compose_link_url,
    stored_body_needs_rich_editor,
)
from post.header_bar import add_end_window_controls, apply_header_corner_inset
from post.icon_utils import apply_window_icon
from post.mail import MailService
from post.mail.mailto import MailtoCompose, resolve_attachments
from post.reader.html import sanitize_outbound_html
from post.mail.compose import (
    ComposeAttachment,
    body_mentions_attachment,
    body_html_for_quoting,
    body_text_for_quoting,
    build_forward_subject,
    build_outbound_html_for_compose,
    compose_html_quote_prefill,
    prepare_editor_html_for_send,
    build_reply_all_recipients,
    build_reply_references,
    normalize_in_reply_to,
    normalize_references_header,
    build_reply_subject,
    compose_body_with_signature,
    extract_user_body_from_auto_signature,
    extract_reply_target_addresses,
    find_auto_signature_offset,
    finalize_body_after_signature_sync,
    format_address_list,
    guess_attachment_mime_type,
    html_image_count,
    load_attachment_from_path,
    normalize_inline_image_mime,
    split_dropped_paths,
    merge_user_body_with_signature,
    normalize_signature_text,
    normalize_email,
    parse_address_list,
    parse_draft_address_list,
    is_plain_wrapper_html,
    is_signature_only_compose_body,
    quote_plain_forward,
    quote_plain_reply,
    reflow_editor_html_quote_for_shell,
    html_body_fragment,
    split_compose_body_at_quote,
    split_editor_html_at_quote,
    replace_new_message_signature,
    validate_compose_mime_fields,
)
from post.attachment_open import open_attachment
from post.mail.helpers import format_attachment_size
from post.mail.correspondents import (
    Correspondent,
    apply_address_completion,
    current_address_token,
    match_correspondents,
)
from post.mail.eds import MailAccount
from post.mail.network_errors import (
    format_attachment_error,
    log_mail_error,
)
from post.mail.send_errors import (
    SendDeferred,
    SendError,
    SendQueued,
    SentCopyNotFiled,
    format_outbound_notice,
    format_outbox_failure_toast,
    format_sent_copy_failure_toast,
    is_permanent_send_error,
    user_send_error_message,
)
from post.mail.draft_queue import (
    add_draft_removal,
    is_queued_draft_id,
    load_queued_draft,
    load_queued_draft_attachments,
    resolve_draft_uid,
)
from post.mail.outbox_lock import OUTBOX_ITEM_BUSY, OutboxLock
from post.mail.send_queue import (
    load_queued_attachments,
    load_queued_outbound_message,
    new_outbound_queue_id,
    park_outbound_message,
    persist_outbound_send,
    remove_queued_outbound_message,
    set_outbound_send_after,
)
from post.preferences import (
    get_account_signature,
    get_account_signatures,
    get_message_appearance,
    get_send_delay_seconds,
)
from post.toast import show_error_toast, show_toast

log = logging.getLogger(__name__)

ComposeMode = Literal["new", "reply", "reply-all", "forward", "draft", "outbox", "send-again"]
SetStatus = Callable[[str], None]

_COMPOSE_DROP_HIGHLIGHT_CLASS = "compose-drop-highlight"
_COMPOSE_DROP_CSS = f"""
.{_COMPOSE_DROP_HIGHLIGHT_CLASS} {{
  background-color: alpha(@accent_bg_color, 0.18);
}}
"""
_compose_drop_style_installed = False


def _paths_from_drop_value(value: object) -> list[str]:
    """Extract local filesystem paths from a DropTarget FileList (or single File)."""
    files: list[Gio.File] = []
    if isinstance(value, Gdk.FileList):
        files = list(value.get_files())
    elif isinstance(value, Gio.File):
        files = [value]
    paths: list[str] = []
    for gfile in files:
        path = gfile.get_path()
        if path:
            paths.append(path)
    return paths


def _install_compose_drop_style() -> None:
    global _compose_drop_style_installed
    if _compose_drop_style_installed:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(_COMPOSE_DROP_CSS)
    Gtk.StyleContext.add_provider_for_display(
        display,
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    _compose_drop_style_installed = True


@dataclass(frozen=True)
class OwnedDraft:
    """The saved draft a compose window replaces on save and removes on send."""

    account_uid: str
    folder: str
    uid: str


@dataclass(frozen=True)
class SavedDraftNotification:
    account_uid: str
    folder_name: str
    uid: str | None
    previous_uid: str | None
    subject: str
    to: str
    from_label: str
    has_attachments: bool
    sort_date: float
    removed: bool = False


OnDraftSaved = Callable[[SavedDraftNotification], None]
OnDraftSaveStarted = Callable[[str, str | None], None]


@dataclass
class OutboundSendRequest:
    account_uid: str
    to: list[str]
    cc: list[str] | None
    bcc: list[str] | None
    subject: str
    body: str
    body_html: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    attachments: list[ComposeAttachment] | None = None
    draft_folder: str | None = None
    draft_uid: str | None = None
    # The account holding the draft; From may have been changed since.
    draft_account_uid: str | None = None
    queue_id: str | None = None
    # Names the account in error messages; set by run_outbound_send.
    account_label: str | None = None
    send_immediately: bool = False
    # Held by the composer while it edits an Outbox item. Without it,
    # run_outbound_send takes the item's lock itself (#604).
    outbox_lock: OutboxLock | None = None


def run_outbound_send(
    *,
    mail: MailService,
    parent: Gtk.Window | None,
    set_status: SetStatus,
    on_outbox_changed: Callable[[], None] | None,
    on_draft_saved: OnDraftSaved | None,
    on_delayed_send: Callable[[str, float], None] | None = None,
    request: OutboundSendRequest,
    on_persisted: Callable[[], None] | None = None,
    on_failed: Callable[[str], None] | None = None,
) -> None:
    """Persist to outbox and send on the mail I/O thread; never block the UI thread."""

    mail.submit_interactive(
        "outbound_send",
        _run_outbound_send_worker,
        mail=mail,
        parent=parent,
        set_status=set_status,
        on_outbox_changed=on_outbox_changed,
        on_draft_saved=on_draft_saved,
        on_delayed_send=on_delayed_send,
        request=request,
        on_persisted=on_persisted,
        on_failed=on_failed,
    )


def _run_outbound_send_worker(
    *,
    mail: MailService,
    parent: Gtk.Window | None,
    set_status: SetStatus,
    on_outbox_changed: Callable[[], None] | None,
    on_draft_saved: OnDraftSaved | None,
    on_delayed_send: Callable[[str, float], None] | None,
    request: OutboundSendRequest,
    on_persisted: Callable[[], None] | None = None,
    on_failed: Callable[[str], None] | None = None,
) -> None:
    def not_saved(message: str) -> None:
        if on_failed is not None:
            GLib.idle_add(on_failed, message)
        elif parent is not None:
            GLib.idle_add(_show_send_error_toast, parent, message)

    queue_id = request.queue_id or new_outbound_queue_id()
    draft_left = False
    lock = request.outbox_lock
    own_lock = False
    mail.begin_outbound_send()
    try:
        if lock is None:
            # Keeps a flush, a retry or a delete away from the item for as
            # long as this send prepares and delivers it (#604).
            lock = OutboxLock.try_acquire(queue_id)
            own_lock = True
            if lock is None:
                not_saved(OUTBOX_ITEM_BUSY)
                return
        try:
            account = mail.get_account(request.account_uid)
            validate_compose_mime_fields(
                from_name=account.from_name,
                subject=request.subject,
                to=request.to,
                cc=request.cc,
                bcc=request.bcc,
                in_reply_to=request.in_reply_to,
                references=request.references,
                attachments=request.attachments,
            )
            delay_seconds = (
                0 if request.send_immediately else get_send_delay_seconds()
            )
            # Persist without send_after until preflight succeeds so the
            # countdown cannot start during a slow GOA check (#488).
            persist_outbound_send(
                account_uid=request.account_uid,
                to=request.to,
                cc=request.cc,
                bcc=request.bcc,
                subject=request.subject,
                body=request.body,
                body_html=request.body_html,
                in_reply_to=request.in_reply_to,
                references=request.references,
                attachments=request.attachments,
                queue_id=queue_id,
                send_after=None,
            )
        except ValueError as exc:
            log.warning("Outbound compose validation failed: %s", exc)
            not_saved(user_send_error_message(exc))
            return
        except Exception as exc:
            log.error("Could not persist outbound message to outbox: %s", exc)
            not_saved(f"Could not save message for sending: {exc}")
            return
        if on_persisted is not None:
            GLib.idle_add(on_persisted)

        # The message is in Outbox now, so it leaves Drafts (#575).
        draft_left = _record_sent_draft(request)
        if draft_left and on_draft_saved is not None:
            GLib.idle_add(_notify_draft_removed, on_draft_saved, request)

        request_with_id = replace(
            request, queue_id=queue_id, account_label=account.display_label
        )
        if on_outbox_changed is not None:
            GLib.idle_add(_notify_outbox_changed, on_outbox_changed)

        try:
            mail.ensure_account_ready_to_send(request.account_uid)
        except SendError as exc:
            log.warning(
                "Send preflight failed: %s",
                user_send_error_message(exc),
            )
            GLib.idle_add(
                _finish_outbound_send,
                parent,
                set_status,
                on_outbox_changed,
                request_with_id,
                exc,
                None,
            )
            return

        if delay_seconds > 0:
            send_after = time.time() + delay_seconds
            set_outbound_send_after(queue_id, send_after)
            if on_delayed_send is not None:
                GLib.idle_add(_schedule_delayed_send, on_delayed_send, queue_id, send_after)
            GLib.idle_add(
                _finish_outbound_send,
                parent,
                set_status,
                on_outbox_changed,
                request_with_id,
                None,
                "",  # clear hint; live _send_delay_status owns the countdown
            )
            return

        log.debug("Starting SMTP delivery for outbox item %s", queue_id)

        try:
            mail.deliver_outbound_queue_item(queue_id, lock_held=True)
        except SendQueued as exc:
            if on_outbox_changed is not None:
                GLib.idle_add(_notify_outbox_changed, on_outbox_changed)
            if isinstance(exc, SendDeferred) and parent is not None:
                GLib.idle_add(
                    _show_send_error_toast,
                    parent,
                    format_outbound_notice(
                        exc.user_message,
                        subject=request.subject,
                        to=request.to,
                        account=account.display_label,
                    ),
                )
            GLib.idle_add(
                _finish_outbound_send,
                parent,
                set_status,
                on_outbox_changed,
                request_with_id,
                None,
                exc.user_message,
            )
            return
        except Exception as exc:
            log.warning("Send failed: %s", user_send_error_message(exc), exc_info=True)
            GLib.idle_add(
                _finish_outbound_send,
                parent,
                set_status,
                on_outbox_changed,
                request_with_id,
                exc,
                None,
            )
            return

        GLib.idle_add(
            _finish_outbound_send,
            parent,
            set_status,
            on_outbox_changed,
            request_with_id,
            None,
            None,
        )
    finally:
        mail.end_outbound_send()
        if own_lock and lock is not None:
            lock.release()
        if draft_left:
            # After delivery, so a slow server delete does not hold it up.
            mail.process_draft_removals()
            if on_draft_saved is not None:
                GLib.idle_add(_notify_draft_removed, on_draft_saved, request)


def _record_sent_draft(request: OutboundSendRequest) -> bool:
    """Note that the draft of a message now in Outbox has to be removed."""
    if not request.draft_folder or not request.draft_uid:
        return False
    try:
        add_draft_removal(
            request.draft_account_uid or request.account_uid,
            request.draft_folder,
            request.draft_uid,
        )
    except OSError:
        log.warning(
            "Could not record the draft %s in %r for removal",
            request.draft_uid,
            request.draft_folder,
            exc_info=True,
        )
        return False
    return True


def _draft_removed_notification(
    account_uid: str, folder_name: str, uid: str
) -> SavedDraftNotification:
    return SavedDraftNotification(
        account_uid=account_uid,
        folder_name=folder_name,
        uid=uid,
        previous_uid=uid,
        subject="",
        to="",
        from_label="",
        has_attachments=False,
        sort_date=0.0,
        removed=True,
    )


def _notify_draft_removed(
    on_draft_saved: OnDraftSaved, request: OutboundSendRequest
) -> bool:
    account_uid = request.draft_account_uid or request.account_uid
    # The list shows the server ID once a queued draft has been uploaded.
    uid = resolve_draft_uid(account_uid, request.draft_uid) or request.draft_uid
    on_draft_saved(
        _draft_removed_notification(account_uid, request.draft_folder, uid)
    )
    return False


def _show_send_error_toast(parent: Gtk.Window, message: str) -> bool:
    show_error_toast(parent, message)
    return False


def _notify_outbox_changed(on_outbox_changed: Callable[[], None]) -> bool:
    on_outbox_changed()
    return False


def _schedule_delayed_send(
    on_delayed_send: Callable[[str, float], None],
    queue_id: str,
    send_after: float,
) -> bool:
    on_delayed_send(queue_id, send_after)
    return False


def _finish_outbound_send(
    parent: Gtk.Window | None,
    set_status: SetStatus,
    on_outbox_changed: Callable[[], None] | None,
    request: OutboundSendRequest,
    error: Exception | None,
    success_status: str | None,
) -> bool:
    if error is not None:
        if isinstance(error, SentCopyNotFiled):
            message = format_sent_copy_failure_toast(
                subject=request.subject,
                to=request.to,
                account=request.account_label,
            )
        else:
            message = user_send_error_message(error)
        if request.queue_id and not isinstance(error, SentCopyNotFiled):
            if is_permanent_send_error(error):
                try:
                    park_outbound_message(request.queue_id, message)
                except FileNotFoundError:
                    pass
            # Name the item and Outbox for all send failures, including sign-in (#488).
            message = format_outbox_failure_toast(
                message,
                subject=request.subject,
                to=request.to,
                account=request.account_label,
            )
        if parent is not None:
            show_error_toast(parent, message)
        else:
            log.error("Send failed (no parent window for toast): %s", message)
        if on_outbox_changed is not None:
            on_outbox_changed()
        return False

    if on_outbox_changed is not None:
        on_outbox_changed()
    if success_status is not None:
        set_status(success_status)
    else:
        set_status("Message sent")
    return False


_LABEL_WIDTH = 72
_TO_PLACEHOLDER = "Add a recipient in the To field"
_CC_PLACEHOLDER = "Optional"
_BCC_PLACEHOLDER = "Optional"
_SUBJECT_PLACEHOLDER = "Subject is required"
_FORWARD_ATTACHMENTS_LOADING = "Loading attachments…"
_FORWARD_ATTACHMENTS_MISSING_SOURCE = (
    "Could not load attachments for this message."
)
_FORWARD_ATTACHMENTS_INCOMPLETE = (
    "Could not load all attachments from the original message."
)
_COMPLETION_MATCH_LIMIT = 20
_COMPLETION_DEBOUNCE_MS = 500
# Stand-in for "no correspondent load started yet". None cannot serve: it is a
# real stamp meaning "the cache file does not exist".
_CORRESPONDENTS_NOT_LOADED = object()


@dataclass
class _AddressCompletionUi:
    popover: Gtk.Popover
    listbox: Gtk.ListBox


class ComposeWindow(Adw.Window):
    _owned_draft: OwnedDraft | None = None
    _saving_account_uid: str | None = None
    _outbox_lock: OutboxLock | None = None

    def __init__(
        self,
        *,
        parent: Gtk.Window,
        mail: MailService,
        account: MailAccount,
        set_status: SetStatus,
        on_outbox_changed: Callable[[], None] | None = None,
        on_draft_saved: OnDraftSaved | None = None,
        on_draft_save_started: OnDraftSaveStarted | None = None,
        on_delayed_send: Callable[[str, float], None] | None = None,
        mode: ComposeMode = "new",
        reply_to: dict[str, Any] | None = None,
        draft_folder_name: str | None = None,
        draft_message_uid: str | None = None,
        draft_message: dict[str, Any] | None = None,
        source_folder_name: str | None = None,
        source_message_uid: str | None = None,
        outbox_queue_id: str | None = None,
        outbox_lock: OutboxLock | None = None,
        mailto: MailtoCompose | None = None,
    ) -> None:
        super().__init__()
        self._parent_window = parent
        apply_window_icon(self)
        if parent is not None:
            application = parent.get_application()
            if application is not None:
                self.set_application(application)
        self._mail = mail
        self._set_status = set_status
        self._on_outbox_changed = on_outbox_changed
        self._on_draft_saved = on_draft_saved
        self._on_draft_save_started = on_draft_save_started
        self._on_delayed_send = on_delayed_send
        self._mode = mode
        self._reply_to = reply_to
        self._draft_folder_name = draft_folder_name
        self._draft_message_uid = draft_message_uid
        self._draft_message = draft_message
        # Only a reopened draft starts out owned: in send-again the same
        # arguments name the sent message, which must never be replaced.
        if mode == "draft" and draft_folder_name and draft_message_uid:
            self._owned_draft = OwnedDraft(
                account.uid, draft_folder_name, draft_message_uid
            )
        self._source_folder_name = source_folder_name
        self._source_message_uid = source_message_uid
        self._outbox_queue_id = outbox_queue_id
        # Held for as long as this window can send or change the item.
        self._outbox_lock = outbox_lock
        self._mailto = mailto
        self._saving_draft = False
        self._draft_save_generation = 0
        self._draft_save_cancellable: Gio.Cancellable | None = None
        self._draft_save_timeout_id: int | None = None
        self._close_while_saving_dialog: Adw.AlertDialog | None = None
        self._attachments: list[ComposeAttachment] = []
        self._forward_attachments_pending = False
        self._forward_attachments_error: str | None = None
        self._close_when_saved = False
        self._unsaved_dialog: Adw.AlertDialog | None = None
        self._missing_attachment_dialog: Adw.AlertDialog | None = None
        self._user_edited = False
        # Counts edits, so a save does not mark later typing as saved.
        self._edit_serial = 0
        self._saving_edit_serial = 0
        self._sending = False
        self._after_close: Callable[[], None] | None = None
        self._force_close = False
        self._tracking_edits = False
        self._tracked_signature: str | None = None
        self._previous_from_account_uid = account.uid
        self._quoted_html_source: str | None = None
        self._quoted_plain_expected = ""
        self._draft_body_html: str | None = None
        self._draft_body_plain_snapshot = ""
        self._pending_draft_body = ""
        self._pending_draft_body_html: str | None = None
        self._send_accounts = mail.list_sendable_accounts()
        if not self._send_accounts and not (account.from_address or account.email):
            raise ValueError("No mail account configured for sending")
        self._from_accounts = MailService.compose_from_accounts(
            self._send_accounts, account
        )
        self._account = account

        if mode == "reply-all":
            title = "Reply All"
        elif mode == "reply":
            title = "Reply"
        elif mode == "forward":
            title = "Forward"
        elif mode == "draft":
            title = "Draft"
        elif mode == "outbox":
            title = "Edit Queued Message"
        elif mode == "send-again":
            title = "Send Again"
        else:
            title = "New Message"
        self.set_title(title)
        self.set_default_size(720, 560)

        header = Adw.HeaderBar()
        header.set_show_title(False)
        add_end_window_controls(header)
        apply_header_corner_inset(header)

        self._save_draft_btn = Gtk.Button(label="Save Draft")
        self._save_draft_btn.connect("clicked", self._on_save_draft_clicked)

        self._send_btn = Gtk.Button(label="Send")
        self._send_btn.add_css_class("suggested-action")
        self._send_btn.connect("clicked", self._on_send_clicked)

        self._attach_files_btn = Gtk.Button(label="Attach Files")
        self._attach_files_btn.connect("clicked", self._on_attach_clicked)

        send_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        send_actions.add_css_class("linked")
        send_actions.append(self._send_btn)
        send_actions.append(self._save_draft_btn)
        send_actions.append(self._attach_files_btn)
        header.pack_start(send_actions)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Headers stay outside the body scroller so focusing/editing the body
        # cannot drag the whole form (#167 / #149).
        headers = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        headers.set_margin_start(18)
        headers.set_margin_end(18)
        headers.set_margin_top(12)
        headers.set_margin_bottom(12)

        from_labels = [from_account.from_label for from_account in self._from_accounts]
        self._from_dropdown = Gtk.DropDown.new_from_strings(from_labels)
        self._from_dropdown.set_hexpand(True)
        for index, from_account in enumerate(self._from_accounts):
            if from_account.uid == self._account.uid:
                self._from_dropdown.set_selected(index)
                break
        if len(self._from_accounts) == 1:
            self._from_dropdown.set_sensitive(False)
        self._from_dropdown.connect("notify::selected", self._on_from_account_changed)
        headers.append(self._labeled_row("From", self._from_dropdown))

        self._correspondents: list[Correspondent] = []
        self._correspondents_generation = 0
        # Cache-file stamp seen when the last load started (#547).
        self._correspondents_stamp: object = _CORRESPONDENTS_NOT_LOADED
        self._completion_timeout_ids: dict[int, int] = {}
        self._address_completions: dict[int, _AddressCompletionUi] = {}
        self._applying_completion = False

        self._to_entry = Gtk.Entry()
        self._to_entry.set_placeholder_text(_TO_PLACEHOLDER)
        self._to_entry.set_hexpand(True)
        self._to_entry.connect("changed", self._on_form_field_changed)
        self._setup_address_completion(self._to_entry)

        self._cc_toggle_btn = Gtk.Button(label="Cc")
        self._cc_toggle_btn.add_css_class("flat")
        self._cc_toggle_btn.set_can_focus(False)
        self._cc_toggle_btn.connect("clicked", self._on_toggle_cc)

        self._bcc_toggle_btn = Gtk.Button(label="Bcc")
        self._bcc_toggle_btn.add_css_class("flat")
        self._bcc_toggle_btn.set_can_focus(False)
        self._bcc_toggle_btn.connect("clicked", self._on_toggle_bcc)

        self._to_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._to_row.append(self._field_label("To"))
        self._to_row.append(self._to_entry)
        self._to_row.append(self._cc_toggle_btn)
        self._to_row.append(self._bcc_toggle_btn)
        headers.append(self._to_row)

        self._cc_entry = Gtk.Entry()
        self._cc_entry.set_placeholder_text(_CC_PLACEHOLDER)
        self._cc_entry.set_hexpand(True)
        self._cc_entry.set_can_focus(False)
        self._cc_entry.connect("changed", self._on_form_field_changed)
        self._cc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._cc_row.append(self._field_label("Cc"))
        self._cc_row.append(self._cc_entry)
        self._cc_row.set_visible(False)
        headers.append(self._cc_row)
        self._setup_address_completion(self._cc_entry)

        self._bcc_entry = Gtk.Entry()
        self._bcc_entry.set_placeholder_text(_BCC_PLACEHOLDER)
        self._bcc_entry.set_hexpand(True)
        self._bcc_entry.set_can_focus(False)
        self._bcc_entry.connect("changed", self._on_form_field_changed)
        self._bcc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._bcc_row.append(self._field_label("Bcc"))
        self._bcc_row.append(self._bcc_entry)
        self._bcc_row.set_visible(False)
        headers.append(self._bcc_row)
        self._setup_address_completion(self._bcc_entry)

        self._subject_entry = Gtk.Entry()
        self._subject_entry.set_placeholder_text(_SUBJECT_PLACEHOLDER)
        self._subject_entry.set_hexpand(True)
        self._subject_entry.connect("changed", self._on_form_field_changed)
        subject_focus = Gtk.EventControllerFocus()
        subject_focus.connect("leave", self._on_subject_focus_leave)
        self._subject_entry.add_controller(subject_focus)
        headers.append(self._labeled_row("Subject", self._subject_entry))

        self._attachments_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._attachments_box.set_visible(False)
        headers.append(self._attachments_box)
        self._arm_forward_attachment_gate()

        content.append(headers)

        self._body_view = ComposeBodyEditor()
        self._body_view.set_vexpand(True)
        self._body_view.connect_changed(self._on_body_buffer_changed)
        self._body_view.connect_link_request(self._on_link_request)
        self._body_view.connect_html_for_color_scheme(
            self._html_for_color_scheme
        )
        body_focus = Gtk.EventControllerFocus()
        body_focus.connect("enter", self._on_body_focus_in)
        self._body_view.web_view.add_controller(body_focus)
        self._setup_body_undo_shortcut()
        # Keep the name used by focus/scroll helpers and tests (#149 / #167).
        self._body_scrolled = self._body_view
        content.append(self._body_view)

        self._focus_body_at_start_on_enter = False

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header)
        toolbar_view.set_content(content)

        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(toolbar_view)
        self.set_content(self._toast_overlay)

        _install_compose_drop_style()
        self._setup_file_drop_target(self._toast_overlay, on_text=False)
        self._setup_file_drop_target(self._body_view.web_view, on_text=True)

        self._prefill_fields()
        self._tracking_edits = True
        self._load_correspondents()
        self._update_field_hints()
        self._update_send_enabled()
        self._update_save_draft_enabled()
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._teardown_address_completions)
        self.connect("destroy", self._release_outbox_lock)
        GLib.idle_add(self._set_initial_focus)
        GLib.idle_add(self._begin_load_source_attachments)

    def _setup_file_drop_target(self, widget: Gtk.Widget, *, on_text: bool) -> None:
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)

        def enter(
            _target: Gtk.DropTarget, _x: float, _y: float
        ) -> Gdk.DragAction:
            if self._saving_draft:
                return Gdk.DragAction(0)
            self._toast_overlay.add_css_class(_COMPOSE_DROP_HIGHLIGHT_CLASS)
            return Gdk.DragAction.COPY

        def leave(_target: Gtk.DropTarget) -> None:
            self._toast_overlay.remove_css_class(_COMPOSE_DROP_HIGHLIGHT_CLASS)

        def drop(
            _target: Gtk.DropTarget,
            value: object,
            x: float,
            y: float,
        ) -> bool:
            self._toast_overlay.remove_css_class(_COMPOSE_DROP_HIGHLIGHT_CLASS)
            if self._saving_draft:
                return False
            paths = _paths_from_drop_value(value)
            if not paths:
                return False
            if on_text:
                return self._drop_paths_on_text(paths, x, y)
            return self._add_attachments_from_paths(paths) > 0

        drop_target.connect("enter", enter)
        drop_target.connect("leave", leave)
        drop_target.connect("drop", drop)
        widget.add_controller(drop_target)

    def _drop_paths_on_text(self, paths: list[str], x: float, y: float) -> bool:
        """Insert raster images into the body. Other files become attachments."""
        images, files = split_dropped_paths(paths)
        added = self._add_attachments_from_paths(files) if files else 0
        for index, path in enumerate(images):
            filename = os.path.basename(path) or path
            try:
                attachment = load_attachment_from_path(path)
            except IsADirectoryError:
                show_error_toast(self, f"Cannot attach folder: {filename}")
                continue
            except OSError as exc:
                show_error_toast(self, f"Could not read {filename}: {exc}")
                continue
            mime = normalize_inline_image_mime(attachment.mime_type)
            if mime is None:
                self._attachments.append(attachment)
                added += 1
                self._mark_user_edited()
                self._refresh_attachments_ui()
                continue
            drop_x: float | None = x if index == 0 else None
            drop_y: float | None = y if index == 0 else None
            self._body_view.insert_inline_image(
                mime, attachment.data, drop_x, drop_y
            )
            added += 1
        return added > 0

    def _on_attach_clicked(self, *_args) -> None:
        if self._saving_draft:
            return
        dialog = Gtk.FileDialog(title="Attach Files")

        def on_selected(_dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                files = _dialog.open_multiple_finish(result)
            except GLib.Error:
                return
            if not files:
                return
            paths: list[str] = []
            for gfile in files:
                path = gfile.get_path()
                if path:
                    paths.append(path)
            self._add_attachments_from_paths(paths)

        dialog.open_multiple(self, None, on_selected)

    def _add_attachments_from_paths(self, paths: list[str]) -> int:
        """Read local files and append them to the attachment list. Returns count added."""
        if self._saving_draft:
            return 0
        added = 0
        for path in paths:
            filename = os.path.basename(path) or path
            try:
                attachment = load_attachment_from_path(path)
            except IsADirectoryError:
                show_error_toast(self, f"Cannot attach folder: {filename}")
                continue
            except OSError as exc:
                show_error_toast(self, f"Could not read {filename}: {exc}")
                continue
            self._attachments.append(attachment)
            added += 1
        if added:
            self._mark_user_edited()
            self._refresh_attachments_ui()
        return added

    def _add_mailto_attachments(self, values: tuple[str, ...]) -> bool:
        """Attach the files named by the mailto: URI that opened this window (#595).

        "Send by Email" in GNOME Files and ``xdg-email --attach`` pass files
        this way. A web page can do the same, so every file attached this way
        is named in a notice, and unsafe paths are refused.
        """
        resolved = resolve_attachments(values)
        added = self._add_attachments_from_paths(list(resolved.paths))
        for name, reason in resolved.rejected:
            show_error_toast(self, f"Did not attach {name}: {reason}")
        if added:
            names = ", ".join(os.path.basename(p) for p in resolved.paths)
            noun = "file" if added == 1 else "files"
            # Stays until dismissed: the link may come from a web page.
            show_toast(
                self,
                f"Attached {added} {noun} from the link that opened this "
                f"message: {names}",
                timeout=0,
            )
        log.info(
            "mailto attachments: %d attached, %d refused",
            added,
            len(resolved.rejected),
        )
        return False

    def _forward_attachments_block_actions(self) -> bool:
        return (
            self._forward_attachments_pending
            or self._forward_attachments_error is not None
        )

    def _forward_attachments_can_retry(self) -> bool:
        _meta, folder_name, message_uid = self._source_attachments()
        return (
            self._forward_attachments_error is not None
            and not self._forward_attachments_pending
            and bool(folder_name)
            and bool(message_uid)
        )

    def _source_attachments(self) -> tuple[list, str | None, str | None]:
        """Attachments still to be fetched, and the message that holds them."""
        if self._mode == "forward" and self._reply_to is not None:
            message = self._reply_to
            folder, uid = self._source_folder_name, self._source_message_uid
        elif (
            self._mode in ("draft", "send-again")
            and self._draft_message is not None
            # A queued draft's attachments are read from disk on opening.
            and not (
                self._mode == "draft"
                and is_queued_draft_id(self._draft_message_uid)
            )
        ):
            message = self._draft_message
            folder, uid = self._draft_folder_name, self._draft_message_uid
        else:
            return [], None, None
        return message.get("attachments") or [], folder, uid

    def _arm_forward_attachment_gate(self) -> None:
        """Block Send and Save until forwarded or draft attachments are here."""
        attachments_meta, folder_name, message_uid = self._source_attachments()
        if not attachments_meta:
            return
        if not folder_name or not message_uid:
            self._forward_attachments_error = _FORWARD_ATTACHMENTS_MISSING_SOURCE
        else:
            self._forward_attachments_pending = True
        self._refresh_attachments_ui()

    def _forward_attachment_status_row(self) -> Gtk.Widget | None:
        if self._forward_attachments_pending:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            label = Gtk.Label(label=_FORWARD_ATTACHMENTS_LOADING)
            label.add_css_class("dim-label")
            label.set_xalign(0)
            label.set_hexpand(True)
            row.append(label)
            return row
        error = self._forward_attachments_error
        if not error:
            return None
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        label = Gtk.Label(label=error)
        label.set_xalign(0)
        label.set_hexpand(True)
        label.set_wrap(True)
        row.append(label)
        if self._forward_attachments_can_retry():
            retry = Gtk.Button(label="Retry")
            retry.connect("clicked", self._on_retry_forward_attachments_clicked)
            row.append(retry)
        return row

    def _refresh_attachments_ui(self) -> None:
        while child := self._attachments_box.get_first_child():
            self._attachments_box.remove(child)
        status_row = self._forward_attachment_status_row()
        if status_row is None and not self._attachments:
            self._attachments_box.set_visible(False)
            return
        self._attachments_box.set_visible(True)
        if status_row is not None:
            self._attachments_box.append(status_row)
        for index, attachment in enumerate(self._attachments):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

            open_btn = Gtk.Button()
            open_btn.add_css_class("flat")
            open_btn.set_tooltip_text("Open Attachment")
            open_btn.set_hexpand(True)
            open_btn.set_halign(Gtk.Align.FILL)
            open_btn.connect("clicked", self._on_open_attachment_clicked, index)

            open_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            icon = Gtk.Image.new_from_icon_name("mail-attachment-symbolic")
            icon.add_css_class("dim-label")
            open_content.append(icon)
            label = Gtk.Label(
                label=f"{attachment.filename} ({format_attachment_size(len(attachment.data))})"
            )
            label.set_xalign(0)
            label.set_hexpand(True)
            label.set_ellipsize(3)  # Pango.EllipsizeMode.END
            open_content.append(label)
            open_btn.set_child(open_content)
            row.append(open_btn)

            remove_btn = Gtk.Button(icon_name="window-close-symbolic")
            remove_btn.set_tooltip_text("Remove Attachment")
            remove_btn.add_css_class("flat")
            remove_btn.connect("clicked", self._on_remove_attachment, index)
            row.append(remove_btn)
            self._attachments_box.append(row)

    def _on_open_attachment_clicked(self, _button: Gtk.Button, index: int) -> None:
        if self._saving_draft:
            return
        if index < 0 or index >= len(self._attachments):
            return
        attachment = self._attachments[index]
        open_attachment(
            self,
            filename=attachment.filename,
            data=attachment.data,
            mime_type=attachment.mime_type,
            on_status=self._set_status,
        )

    def _on_remove_attachment(self, _button: Gtk.Button, index: int) -> None:
        if self._saving_draft:
            return
        if index < 0 or index >= len(self._attachments):
            return
        del self._attachments[index]
        self._mark_user_edited()
        self._refresh_attachments_ui()

    def _begin_load_source_attachments(self) -> bool:
        if self._mode == "forward":
            return self._begin_load_forward_attachments()
        return self._begin_load_draft_attachments()

    def _begin_load_draft_attachments(self) -> bool:
        attachments_meta, folder_name, message_uid = self._source_attachments()
        if not attachments_meta or not folder_name or not message_uid:
            return False

        account_uid = self._account.uid
        expected = len(attachments_meta)

        def worker() -> None:
            loaded: list[ComposeAttachment] = []
            error_message: str | None = None
            try:
                for meta in attachments_meta:
                    filename, data = self._mail.read_attachment_data(
                        account_uid,
                        folder_name,
                        message_uid,
                        int(meta["index"]),
                    )
                    mime_type = str(
                        meta.get("mime_type")
                        or guess_attachment_mime_type(filename, data)
                    )
                    loaded.append(
                        ComposeAttachment(
                            filename=filename,
                            mime_type=mime_type,
                            data=data,
                        )
                    )
            except Exception as exc:
                log_mail_error(log, "Could not load draft attachments", exc)
                error_message = format_attachment_error(exc)
            GLib.idle_add(
                self._on_forward_attachments_loaded,
                loaded,
                error_message,
                expected,
            )

        self._mail.submit_interactive("load_draft_attachments", worker)
        return False

    def _begin_load_forward_attachments(self) -> bool:
        if self._mode != "forward" or self._reply_to is None:
            return False
        attachments_meta = self._reply_to.get("attachments") or []
        if not attachments_meta:
            return False
        folder_name = self._source_folder_name
        message_uid = self._source_message_uid
        if not folder_name or not message_uid:
            return False

        account_uid = self._account.uid
        expected = len(attachments_meta)

        def worker() -> None:
            loaded: list[ComposeAttachment] = []
            error_message: str | None = None
            try:
                loaded = self._mail.read_compose_attachments(
                    account_uid,
                    folder_name,
                    message_uid,
                )
            except Exception as exc:
                log_mail_error(log, "Could not load forward attachments", exc)
                error_message = format_attachment_error(exc)
            GLib.idle_add(
                self._on_forward_attachments_loaded,
                loaded,
                error_message,
                expected,
            )

        self._mail.submit_interactive("load_forward_attachments", worker)
        return False

    def _on_retry_forward_attachments_clicked(self, _button: Gtk.Button) -> None:
        if self._saving_draft or not self._forward_attachments_can_retry():
            return
        self._forward_attachments_error = None
        self._forward_attachments_pending = True
        self._refresh_attachments_ui()
        self._update_send_enabled()
        self._update_save_draft_enabled()
        self._begin_load_source_attachments()

    def _on_forward_attachments_loaded(
        self,
        loaded: list[ComposeAttachment],
        error_message: str | None,
        expected: int,
    ) -> bool:
        if self._mode not in ("forward", "draft", "send-again"):
            return False
        if error_message or len(loaded) < expected:
            if not error_message:
                error_message = _FORWARD_ATTACHMENTS_INCOMPLETE
            self._forward_attachments_pending = False
            self._forward_attachments_error = error_message
            self._refresh_attachments_ui()
            self._update_send_enabled()
            self._update_save_draft_enabled()
            show_error_toast(self, error_message)
            return False
        self._attachments = list(loaded) + list(self._attachments)
        self._forward_attachments_pending = False
        self._forward_attachments_error = None
        self._refresh_attachments_ui()
        self._update_send_enabled()
        self._update_save_draft_enabled()
        return False

    def _set_initial_focus(self) -> bool:
        if self._mode == "new":
            self._to_entry.grab_focus()
            return False
        if self._mode in (
            "draft",
            "send-again",
            "reply",
            "reply-all",
            "forward",
            "outbox",
        ):
            # Place the caret first: grab_focus with insert at EOF scrolls the
            # body ScrolledWindow to the bottom (#149).
            self._focus_body_at_start()
        return False

    def _focus_body_at_start(self) -> None:
        self._place_body_cursor_at_start()
        self._body_view.grab_focus()
        self._scroll_body_to_top()
        # Focus may schedule a scroll-to-cursor after this handler returns.
        GLib.idle_add(self._scroll_body_to_top_idle)

    def _scroll_body_to_top(self) -> None:
        self._body_view.scroll_to_top()

    def _scroll_body_to_top_idle(self) -> bool:
        self._scroll_body_to_top()
        return False

    def _setup_address_completion(self, entry: Gtk.Entry) -> None:
        # Gtk.EntryCompletion only pops up from a live changed handler. A
        # delayed complete() after debounce never shows the list in GTK4.
        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        listbox.set_activate_on_single_click(True)
        listbox.set_can_focus(False)
        listbox.connect("row-activated", self._on_completion_row_activated, entry)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_max_content_height(240)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_child(listbox)

        popover = Gtk.Popover()
        popover.set_autohide(False)
        popover.set_has_arrow(False)
        popover.set_can_focus(False)
        popover.set_position(Gtk.PositionType.BOTTOM)
        popover.set_child(scrolled)
        popover.set_parent(entry)

        self._address_completions[id(entry)] = _AddressCompletionUi(
            popover=popover,
            listbox=listbox,
        )
        entry.connect("changed", self._on_address_entry_changed)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_address_key_pressed, entry)
        entry.add_controller(keys)

        focus = Gtk.EventControllerFocus()
        focus.connect("leave", self._on_address_focus_leave, entry)
        entry.add_controller(focus)

    def _teardown_address_completions(self, *_args) -> None:
        self._cancel_completion_timeouts()
        for ui in self._address_completions.values():
            ui.popover.popdown()
            ui.popover.unparent()
        self._address_completions.clear()

    def _on_address_entry_changed(self, entry: Gtk.Entry) -> None:
        if self._applying_completion:
            return
        self._hide_completion(entry)
        if not current_address_token(entry.get_text()):
            self._cancel_completion_timeout(entry)
            return
        self._schedule_completion(entry)

    def _on_address_focus_leave(
        self, _controller: Gtk.EventControllerFocus, entry: Gtk.Entry
    ) -> None:
        GLib.timeout_add(80, self._hide_completion_if_unfocused, entry)

    def _address_entry_is_focused(self, entry: Gtk.Entry) -> bool:
        focus = self.get_focus()
        while focus is not None:
            if focus == entry:
                return True
            focus = focus.get_parent()
        return False

    def _on_address_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
        entry: Gtk.Entry,
    ) -> bool:
        ui = self._address_completions.get(id(entry))
        if ui is None or not ui.popover.get_visible():
            if keyval == Gdk.KEY_Escape:
                self._hide_completion(entry)
            return False
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            self._move_completion_selection(entry, 1)
            return True
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            self._move_completion_selection(entry, -1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return self._accept_address_completion(entry)
        if keyval == Gdk.KEY_Escape:
            self._hide_completion(entry)
            return True
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            self._accept_address_completion(entry)
            return False
        return False

    def _accept_address_completion(self, entry: Gtk.Entry) -> bool:
        ui = self._address_completions.get(id(entry))
        if ui is None or not ui.popover.get_visible():
            return False
        row = ui.listbox.get_selected_row()
        if row is None:
            return False
        self._on_completion_row_activated(ui.listbox, row, entry)
        return True

    def _move_completion_selection(self, entry: Gtk.Entry, delta: int) -> None:
        ui = self._address_completions.get(id(entry))
        if ui is None:
            return
        rows: list[Gtk.ListBoxRow] = []
        index = 0
        while True:
            row = ui.listbox.get_row_at_index(index)
            if row is None:
                break
            rows.append(row)
            index += 1
        if not rows:
            return
        selected = ui.listbox.get_selected_row()
        current = rows.index(selected) if selected in rows else 0
        next_index = max(0, min(len(rows) - 1, current + delta))
        ui.listbox.select_row(rows[next_index])

    def _on_completion_row_activated(
        self,
        _listbox: Gtk.ListBox,
        row: Gtk.ListBoxRow,
        entry: Gtk.Entry,
    ) -> None:
        label = row.get_child()
        if not isinstance(label, Gtk.Label):
            return
        display = label.get_text()
        self._applying_completion = True
        try:
            entry.set_text(apply_address_completion(entry.get_text(), display))
            entry.set_position(-1)
        finally:
            self._applying_completion = False
        self._hide_completion(entry)

    def _schedule_completion(self, entry: Gtk.Entry) -> None:
        self._cancel_completion_timeout(entry)
        key = id(entry)

        def fire() -> bool:
            self._completion_timeout_ids.pop(key, None)
            self._run_completion(entry)
            return False

        self._completion_timeout_ids[key] = GLib.timeout_add(
            _COMPLETION_DEBOUNCE_MS, fire
        )

    def _cancel_completion_timeout(self, entry: Gtk.Entry) -> None:
        pending = self._completion_timeout_ids.pop(id(entry), None)
        if pending is not None:
            GLib.source_remove(pending)

    def _cancel_completion_timeouts(self) -> None:
        for timeout_id in self._completion_timeout_ids.values():
            GLib.source_remove(timeout_id)
        self._completion_timeout_ids.clear()

    def _hide_completion(self, entry: Gtk.Entry) -> None:
        ui = self._address_completions.get(id(entry))
        if ui is None:
            return
        ui.popover.popdown()
        while True:
            row = ui.listbox.get_row_at_index(0)
            if row is None:
                break
            ui.listbox.remove(row)

    def _hide_completion_if_unfocused(self, entry: Gtk.Entry) -> bool:
        if id(entry) not in self._address_completions:
            return False
        if entry.get_mapped() and self._address_entry_is_focused(entry):
            return False
        self._hide_completion(entry)
        return False

    def _run_completion(self, entry: Gtk.Entry) -> None:
        if not entry.get_mapped() or not self._address_entry_is_focused(entry):
            return
        uid = self._selected_account().uid
        peeked = self._mail.get_correspondents_cached(uid)
        if peeked:
            self._correspondents = peeked
        self._reload_correspondents_if_cache_changed(uid)
        self._sync_completion_model(entry)

    def _reload_correspondents_if_cache_changed(self, account_uid: str) -> None:
        """Reload in the background when the helper has updated the cache (#547).

        The helper keeps writing the correspondent cache after the composer
        opened: it may only appear now (first run, new account) or have gained
        entries. A ``stat`` tells whether anything changed since the last load,
        so an unchanged or still-missing file never triggers a reload (and a
        reload that finds nothing cannot retrigger itself).
        """
        if (
            self._mail.correspondents_stamp(account_uid)
            != self._correspondents_stamp
        ):
            self._load_correspondents()

    def _sync_completion_model(self, entry: Gtk.Entry) -> None:
        ui = self._address_completions.get(id(entry))
        if ui is None:
            return
        token = current_address_token(entry.get_text())
        if not token:
            self._hide_completion(entry)
            return
        matches = match_correspondents(
            self._correspondents, token, limit=_COMPLETION_MATCH_LIMIT
        )
        self._hide_completion(entry)
        if not matches:
            return
        for item in matches:
            row = Gtk.ListBoxRow()
            row.set_can_focus(False)
            label = Gtk.Label(label=item.display, xalign=0)
            label.set_ellipsize(3)  # Pango.EllipsizeMode.END
            label.set_margin_start(8)
            label.set_margin_end(8)
            label.set_margin_top(4)
            label.set_margin_bottom(4)
            row.set_child(label)
            ui.listbox.append(row)
        ui.listbox.select_row(ui.listbox.get_row_at_index(0))
        width = entry.get_width()
        if width > 0:
            ui.popover.set_size_request(width, -1)
        ui.popover.popup()

    def _refresh_address_completions(self) -> None:
        for entry in (self._to_entry, self._cc_entry, self._bcc_entry):
            if current_address_token(entry.get_text()) and self._address_entry_is_focused(
                entry
            ):
                self._run_completion(entry)

    def _on_from_account_changed(self, *_args) -> None:
        if self._mode == "new":
            previous_signature = get_account_signature(self._previous_from_account_uid)
            self._sync_signature_for_account(previous_signature=previous_signature)
            self._previous_from_account_uid = self._selected_account().uid
        else:
            self._mark_user_edited()
        owned = self._owned_draft
        if owned is not None and owned.account_uid != self._selected_account().uid:
            self._mark_user_edited()  # saving moves the draft
        self._load_correspondents()
        self._update_send_enabled()

    def _set_body_plain_text(self, text: str) -> None:
        self._tracking_edits = False
        self._body_view.set_plain(text)
        self._tracking_edits = True

    def _set_body_html_fragment(self, fragment: str) -> None:
        self._tracking_edits = False
        self._body_view.set_html_fragment(fragment)
        self._tracking_edits = True

    def _html_for_color_scheme(self, editor_html: str, dark: bool) -> str:
        return reflow_editor_html_quote_for_shell(
            editor_html,
            mode=self._mode,
            quoted_html_source=self._quoted_html_source,
            dark=dark,
            message_appearance=get_message_appearance(),
        )

    def _set_body_from_stored(self, plain: str, stored_html: str | None) -> None:
        if stored_body_needs_rich_editor(stored_html, plain):
            self._set_body_html_fragment(html_body_fragment(stored_html or ""))
            return
        self._set_body_plain_text(plain)

    def _known_signatures(self) -> list[str]:
        return list(get_account_signatures().values())

    def _sync_signature_for_account(
        self, *, previous_signature: str | None = None
    ) -> None:
        if self._mode != "new":
            return
        current = self._body_view.get_plain()
        new_signature = get_account_signature(self._selected_account().uid)

        result = replace_new_message_signature(
            current,
            new_signature=new_signature,
            tracked_signature=self._tracked_signature,
            previous_signature=previous_signature,
            known_signatures=self._known_signatures(),
        )
        if result is None:
            user = extract_user_body_from_auto_signature(
                current,
                tracked_signature=self._tracked_signature,
                previous_signature=previous_signature,
                known_signatures=self._known_signatures(),
            )
            if user is not None:
                normalized = normalize_signature_text(new_signature)
                result = (
                    finalize_body_after_signature_sync(
                        merge_user_body_with_signature(user, normalized),
                        new_signature,
                    ),
                    normalized or None,
                )
            elif not normalize_signature_text(new_signature) and is_signature_only_compose_body(
                current,
                signatures=[
                    previous_signature,
                    self._tracked_signature,
                    *self._known_signatures(),
                ],
            ):
                result = ("", None)

        self._tracking_edits = False
        try:
            if result is None:
                self._tracked_signature = None
                return
            new_body, new_tracked = result
            self._set_body_plain_text(new_body)
            self._tracked_signature = new_tracked
            if not new_body.strip():
                self._place_body_cursor_at_start()
        finally:
            self._tracking_edits = True

    def _on_body_buffer_changed(self, *_args) -> None:
        if not self._tracking_edits:
            return
        if self._mode == "new" and self._tracked_signature is not None:
            text = self._body_view.get_plain()
            if (
                find_auto_signature_offset(
                    text,
                    tracked_signature=self._tracked_signature,
                    known_signatures=self._known_signatures(),
                )
                is None
            ):
                self._tracked_signature = None
        self._mark_user_edited()

    def _load_correspondents(self) -> None:
        account = self._selected_account()
        generation = self._correspondents_generation + 1
        self._correspondents_generation = generation
        # Taken before the load starts: a write landing during the load then
        # shows up as a changed stamp and triggers another reload.
        self._correspondents_stamp = self._mail.correspondents_stamp(account.uid)

        def worker() -> None:
            try:
                correspondents = self._mail.get_correspondents(account.uid)
            except Exception:
                log.warning(
                    "Could not load correspondents for %s",
                    account.uid,
                    exc_info=True,
                )
                GLib.idle_add(self._on_correspondents_load_failed, generation)
                return
            GLib.idle_add(
                self._on_correspondents_loaded, generation, correspondents
            )

        self._mail.submit_interactive("load_correspondents", worker)

    def _on_correspondents_load_failed(self, generation: int) -> bool:
        # Forget the stamp so the next completion attempt retries the load.
        if generation == self._correspondents_generation:
            self._correspondents_stamp = _CORRESPONDENTS_NOT_LOADED
        return False

    def _on_correspondents_loaded(
        self, generation: int, correspondents: list[Correspondent]
    ) -> bool:
        if generation != self._correspondents_generation:
            return False
        self._correspondents = correspondents
        self._refresh_address_completions()
        return False

    @staticmethod
    def _field_label(text: str) -> Gtk.Label:
        label = Gtk.Label(label=text)
        label.set_width_chars(8)
        label.set_xalign(0)
        return label

    @classmethod
    def _labeled_row(cls, label: str, widget: Gtk.Widget) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(cls._field_label(label))
        if isinstance(widget, Gtk.Entry):
            widget.set_hexpand(True)
        elif isinstance(widget, Gtk.DropDown):
            widget.set_hexpand(True)
        elif isinstance(widget, Gtk.Label):
            widget.set_hexpand(True)
            widget.set_halign(Gtk.Align.START)
            widget.set_valign(Gtk.Align.CENTER)
        row.append(widget)
        return row

    def _selected_account(self) -> MailAccount:
        index = self._from_dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION:
            return self._account
        return self._from_accounts[index]

    def _own_addresses(self) -> set[str]:
        account = self._selected_account()
        own: set[str] = set()
        for raw in (account.from_address, account.email):
            if raw:
                own.add(normalize_email(raw))
        return own

    def _mark_user_edited(self, *_args) -> None:
        if self._tracking_edits:
            self._user_edited = True
            self._edit_serial += 1
            self._update_save_draft_enabled()

    def _on_form_field_changed(self, *_args) -> None:
        self._mark_user_edited()
        self._update_field_hints()
        self._update_send_enabled()

    @staticmethod
    def _required_address_hint(text: str) -> str | None:
        stripped = text.strip()
        if not stripped:
            return _TO_PLACEHOLDER
        try:
            if not parse_address_list(text):
                return _TO_PLACEHOLDER
        except ValueError as exc:
            return str(exc)
        return None

    @staticmethod
    def _optional_address_hint(text: str) -> str | None:
        stripped = text.strip()
        if not stripped:
            return None
        try:
            parse_address_list(text)
        except ValueError as exc:
            return str(exc)
        return None

    @staticmethod
    def _subject_hint_text(text: str) -> str | None:
        if not text.strip():
            return "Subject is required"
        return None

    def _apply_entry_hint(
        self,
        entry: Gtk.Entry,
        message: str | None,
        *,
        default_placeholder: str,
    ) -> None:
        if message is None:
            entry.set_placeholder_text(default_placeholder)
            entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, None)
            entry.set_tooltip_text(None)
            return
        if not entry.get_text().strip():
            entry.set_placeholder_text(message)
            entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, None)
            entry.set_tooltip_text(None)
            return
        entry.set_placeholder_text(default_placeholder)
        entry.set_icon_from_icon_name(
            Gtk.EntryIconPosition.SECONDARY,
            "dialog-warning-symbolic",
        )
        entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY, message)
        entry.set_tooltip_text(message)

    def _update_field_hints(self) -> None:
        self._apply_entry_hint(
            self._to_entry,
            self._required_address_hint(self._to_entry.get_text()),
            default_placeholder=_TO_PLACEHOLDER,
        )
        if self._cc_row.get_visible():
            self._apply_entry_hint(
                self._cc_entry,
                self._optional_address_hint(self._cc_entry.get_text()),
                default_placeholder=_CC_PLACEHOLDER,
            )
        else:
            self._apply_entry_hint(
                self._cc_entry, None, default_placeholder=_CC_PLACEHOLDER
            )
        if self._bcc_row.get_visible():
            self._apply_entry_hint(
                self._bcc_entry,
                self._optional_address_hint(self._bcc_entry.get_text()),
                default_placeholder=_BCC_PLACEHOLDER,
            )
        else:
            self._apply_entry_hint(
                self._bcc_entry, None, default_placeholder=_BCC_PLACEHOLDER
            )
        self._apply_entry_hint(
            self._subject_entry,
            self._subject_hint_text(self._subject_entry.get_text()),
            default_placeholder=_SUBJECT_PLACEHOLDER,
        )
        self._update_recipient_toggles()

    def _update_recipient_toggles(self) -> None:
        """A filled Cc or Bcc stays visible, so nobody is mailed unseen."""
        for name, row, entry, button in (
            ("Cc", self._cc_row, self._cc_entry, self._cc_toggle_btn),
            ("Bcc", self._bcc_row, self._bcc_entry, self._bcc_toggle_btn),
        ):
            filled = row.get_visible() and bool(entry.get_text().strip())
            button.set_sensitive(not filled)
            button.set_tooltip_text(
                f"Clear the {name} field to hide it" if filled else None
            )

    def _validate_send_fields(self) -> bool:
        if not self._selected_account().can_send:
            return False
        if self._required_address_hint(self._to_entry.get_text()) is not None:
            return False
        if self._optional_address_hint(self._cc_entry.get_text()) is not None:
            return False
        if self._optional_address_hint(self._bcc_entry.get_text()) is not None:
            return False
        return self._subject_hint_text(self._subject_entry.get_text()) is None

    def _update_send_enabled(self) -> None:
        if self._saving_draft:
            return
        if self._forward_attachments_block_actions():
            self._send_btn.set_sensitive(False)
            return
        self._send_btn.set_sensitive(self._validate_send_fields())

    def _update_save_draft_enabled(self) -> None:
        if self._saving_draft:
            return
        if self._forward_attachments_block_actions():
            self._save_draft_btn.set_sensitive(False)
            return
        self._save_draft_btn.set_sensitive(self._user_edited)

    def _prefill_fields(self) -> None:
        self._tracking_edits = False
        try:
            self._prefill_fields_impl()
        finally:
            self._tracking_edits = True
        self._update_field_hints()
        self._update_send_enabled()
        self._update_save_draft_enabled()

    def _prefill_fields_impl(self) -> None:
        # (In-Reply-To, References) of a reopened message, kept as stored.
        self._stored_thread_headers: tuple[str | None, str | None] = (None, None)
        account = self._selected_account()
        signature = get_account_signature(account.uid)
        if self._mode in ("reply", "reply-all") and self._reply_to is not None:
            try:
                if self._mode == "reply-all":
                    to_addrs, cc_addrs = build_reply_all_recipients(
                        self._reply_to,
                        own_addresses=self._own_addresses(),
                    )
                    self._to_entry.set_text(format_address_list(to_addrs))
                    if cc_addrs:
                        self._show_cc_field(format_address_list(cc_addrs))
                else:
                    self._to_entry.set_text(
                        format_address_list(
                            extract_reply_target_addresses(self._reply_to)
                        )
                    )
            except ValueError as exc:
                self._show_error(str(exc))
            self._subject_entry.set_text(
                build_reply_subject(self._reply_to.get("subject") or "")
            )
            quoted = quote_plain_reply(
                self._reply_to,
                body_text_for_quoting(self._reply_to),
            )
            self._quoted_html_source = body_html_for_quoting(self._reply_to)
            self._quoted_plain_expected = quoted
            if self._quoted_html_source:
                self._remember_message_inline_images(self._reply_to)
                fragment = compose_html_quote_prefill(
                    mode=self._mode,
                    reply_to=self._reply_to,
                    quoted_html_source=self._quoted_html_source,
                    signature=signature,
                    dark=Adw.StyleManager.get_default().get_dark(),
                    message_appearance=get_message_appearance(),
                )
                self._set_body_html_fragment(fragment)
            else:
                body = compose_body_with_signature(
                    mode=self._mode,
                    quoted_body=quoted,
                    signature=signature,
                )
                self._set_body_plain_text(body)
            self._place_body_cursor_at_start()
        elif self._mode == "forward" and self._reply_to is not None:
            self._subject_entry.set_text(
                build_forward_subject(self._reply_to.get("subject") or "")
            )
            quoted = quote_plain_forward(
                self._reply_to,
                body_text_for_quoting(self._reply_to),
            )
            self._quoted_html_source = body_html_for_quoting(self._reply_to)
            self._quoted_plain_expected = quoted
            if self._quoted_html_source:
                self._remember_message_inline_images(self._reply_to)
                fragment = compose_html_quote_prefill(
                    mode=self._mode,
                    reply_to=self._reply_to,
                    quoted_html_source=self._quoted_html_source,
                    signature=signature,
                    dark=Adw.StyleManager.get_default().get_dark(),
                    message_appearance=get_message_appearance(),
                )
                self._set_body_html_fragment(fragment)
            else:
                body = compose_body_with_signature(
                    mode=self._mode,
                    quoted_body=quoted,
                    signature=signature,
                )
                self._set_body_plain_text(body)
            self._place_body_cursor_at_start()
        elif self._mode == "draft" and self._draft_message is not None:
            msg = self._draft_message
            self._stored_thread_headers = (
                msg.get("in_reply_to"),
                msg.get("references"),
            )
            if msg.get("to"):
                self._to_entry.set_text(str(msg["to"]))
            if msg.get("cc"):
                self._show_cc_field(str(msg["cc"]))
            if msg.get("bcc"):
                self._bcc_entry.set_text(str(msg["bcc"]))
                self._bcc_row.set_visible(True)
                self._bcc_entry.set_can_focus(True)
                self._bcc_toggle_btn.set_label("Hide Bcc")
            self._subject_entry.set_text(str(msg.get("subject") or ""))
            plain_body = str(msg.get("body_plain") or "")
            stored_html = (msg.get("body_html") or "").strip() or None
            self._remember_message_inline_images(msg)
            self._set_body_from_stored(plain_body, stored_html)
            self._place_body_cursor_at_start()
            self._draft_body_html = stored_html
            self._draft_body_plain_snapshot = plain_body
            self._quoted_html_source = None
            self._quoted_plain_expected = ""
            if is_queued_draft_id(self._draft_message_uid):
                assert self._draft_message_uid is not None
                queued = load_queued_draft(self._draft_message_uid)
                self._attachments = load_queued_draft_attachments(
                    self._draft_message_uid, queued
                )
                self._refresh_attachments_ui()
        elif self._mode == "send-again" and self._draft_message is not None:
            msg = self._draft_message
            self._stored_thread_headers = (
                msg.get("in_reply_to"),
                msg.get("references"),
            )
            if msg.get("to"):
                self._to_entry.set_text(str(msg["to"]))
            if msg.get("cc"):
                self._show_cc_field(str(msg["cc"]))
            if msg.get("bcc"):
                self._bcc_entry.set_text(str(msg["bcc"]))
                self._bcc_row.set_visible(True)
                self._bcc_entry.set_can_focus(True)
                self._bcc_toggle_btn.set_label("Hide Bcc")
            self._subject_entry.set_text(str(msg.get("subject") or ""))
            plain_body = str(msg.get("body_plain") or "")
            stored_html = (msg.get("body_html") or "").strip() or None
            self._remember_message_inline_images(msg)
            self._set_body_from_stored(plain_body, stored_html)
            self._place_body_cursor_at_start()
            self._draft_body_html = stored_html
            self._draft_body_plain_snapshot = plain_body
            self._quoted_html_source = None
            self._quoted_plain_expected = ""
        elif self._mode == "outbox" and self._outbox_queue_id is not None:
            queued = load_queued_outbound_message(self._outbox_queue_id)
            self._stored_thread_headers = (queued.in_reply_to, queued.references)
            if queued.to:
                self._to_entry.set_text(format_address_list(queued.to))
            if queued.cc:
                self._show_cc_field(format_address_list(queued.cc))
            if queued.bcc:
                self._bcc_entry.set_text(format_address_list(queued.bcc))
                self._bcc_row.set_visible(True)
                self._bcc_entry.set_can_focus(True)
                self._bcc_toggle_btn.set_label("Hide Bcc")
            self._subject_entry.set_text(queued.subject)
            self._set_body_from_stored(queued.body, (queued.body_html or "").strip() or None)
            self._place_body_cursor_at_start()
            self._draft_body_html = (queued.body_html or "").strip() or None
            self._draft_body_plain_snapshot = queued.body
            self._quoted_html_source = None
            self._quoted_plain_expected = ""
            self._attachments = load_queued_attachments(
                self._outbox_queue_id, queued
            )
            self._refresh_attachments_ui()
        else:
            mailto = self._mailto
            if mailto is not None:
                if mailto.to:
                    self._to_entry.set_text(format_address_list(list(mailto.to)))
                if mailto.cc:
                    self._show_cc_field(format_address_list(list(mailto.cc)))
                if mailto.bcc:
                    self._bcc_entry.set_text(format_address_list(list(mailto.bcc)))
                    self._bcc_row.set_visible(True)
                    self._bcc_entry.set_can_focus(True)
                    self._bcc_toggle_btn.set_label("Hide Bcc")
                if mailto.subject:
                    self._subject_entry.set_text(mailto.subject)
                if mailto.attach:
                    # After the window is shown, so its notices are visible.
                    GLib.idle_add(self._add_mailto_attachments, mailto.attach)
            body = compose_body_with_signature(
                mode="new",
                quoted_body="",
                signature=signature,
            )
            if mailto is not None and mailto.body:
                # Signature block (if any) is "\n\n…"; keep mailto body above it.
                body = mailto.body + body
            self._set_body_plain_text(body)
            self._tracked_signature = normalize_signature_text(signature) or None
            self._place_body_cursor_at_start()

    def _place_body_cursor_at_start(self) -> None:
        self._body_view.place_cursor_at_start()

    def _on_subject_focus_leave(self, *_args) -> None:
        if self._mode == "new":
            self._focus_body_at_start_on_enter = True

    def _setup_body_undo_shortcut(self) -> None:
        # Capture on the composer window, before WebKit. WebKitGTK never
        # delivers Ctrl+Z to the contenteditable page (#473).
        controller = Gtk.EventControllerKey()
        controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        controller.connect("key-pressed", self._on_body_undo_key_pressed)
        self.add_controller(controller)

    def _body_has_focus(self) -> bool:
        widget = self.get_focus()
        while widget is not None:
            if widget is self._body_view or widget is self._body_view.web_view:
                return True
            widget = widget.get_parent()
        return False

    def _on_body_undo_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if keyval not in (Gdk.KEY_z, Gdk.KEY_Z, Gdk.KEY_y, Gdk.KEY_Y):
            return False
        if not state & Gdk.ModifierType.CONTROL_MASK:
            return False
        if state & (
            Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SUPER_MASK
            | Gdk.ModifierType.META_MASK
        ):
            return False
        focus = self.get_focus()
        if isinstance(focus, Gtk.Editable):
            return False
        if not self._body_has_focus():
            return False
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval in (Gdk.KEY_y, Gdk.KEY_Y):
            if shift:
                return False
            self._body_view.redo()
            return True
        if shift:
            self._body_view.redo()
        else:
            self._body_view.undo()
        return True

    def _on_body_focus_in(self, *_args) -> None:
        if not self._focus_body_at_start_on_enter:
            return
        self._focus_body_at_start_on_enter = False
        if self._mode == "new":
            self._place_body_cursor_at_start()

    def _show_cc_field(self, text: str) -> None:
        self._cc_entry.set_text(text)
        self._cc_row.set_visible(True)
        self._cc_entry.set_can_focus(True)
        self._cc_toggle_btn.set_label("Hide Cc")

    def _on_toggle_cc(self, button: Gtk.Button) -> None:
        reveal = not self._cc_row.get_visible()
        if not reveal and self._cc_entry.get_text().strip():
            return
        self._cc_row.set_visible(reveal)
        self._cc_entry.set_can_focus(reveal)
        button.set_label("Hide Cc" if reveal else "Cc")
        self._update_field_hints()
        if reveal:
            self._cc_entry.grab_focus()

    def _on_toggle_bcc(self, button: Gtk.Button) -> None:
        reveal = not self._bcc_row.get_visible()
        if not reveal and self._bcc_entry.get_text().strip():
            return
        self._bcc_row.set_visible(reveal)
        self._bcc_entry.set_can_focus(reveal)
        button.set_label("Hide Bcc" if reveal else "Bcc")
        self._update_field_hints()
        if reveal:
            self._bcc_entry.grab_focus()

    def has_unsaved_changes(self) -> bool:
        return not self._sending and (self._user_edited or self._saving_draft)

    def close_for_quit(self, on_closed: Callable[[], None]) -> None:
        """Ask about unsaved changes; call *on_closed* only if the window closes."""
        self._after_close = on_closed
        self.present()
        if self._saving_draft:
            self._close_when_saved = True
            show_toast(self, "Saving draft…")
            return
        # Not self.close(): that would only dismiss a dialog that is open.
        if not self._on_close_request():
            self._dismiss()

    def force_close(self) -> None:
        """Close immediately, e.g. when the application is quitting."""
        self._cancel_draft_save()
        self._force_close = True
        self.destroy()

    def _dismiss(self) -> None:
        """Close the compose window without re-entering close-request."""
        self._cancel_draft_save()
        self.destroy()
        on_closed, self._after_close = self._after_close, None
        if on_closed is not None:
            GLib.idle_add(on_closed)

    def _cancel_draft_save(self) -> None:
        cancellable = self._draft_save_cancellable
        if cancellable is not None and not cancellable.is_cancelled():
            cancellable.cancel()
        self._clear_draft_save_timeout()
        self._cancel_completion_timeouts()
        self._draft_save_generation += 1
        self._saving_draft = False
        self._close_when_saved = False

    def _clear_draft_save_timeout(self) -> None:
        timeout_id = self._draft_save_timeout_id
        if timeout_id is not None:
            GLib.source_remove(timeout_id)
            self._draft_save_timeout_id = None

    def _set_compose_actions_sensitive(self, sensitive: bool) -> None:
        if not sensitive:
            self._save_draft_btn.set_sensitive(False)
            self._send_btn.set_sensitive(False)
            self._attach_files_btn.set_sensitive(False)
            self._attachments_box.set_sensitive(False)
            return
        self._attach_files_btn.set_sensitive(True)
        self._attachments_box.set_sensitive(True)
        self._update_send_enabled()
        self._update_save_draft_enabled()

    def _on_close_request(self, *_args) -> bool:
        """Window manager / header close: block while busy or when prompting."""
        if self._force_close:
            return False
        if self._saving_draft:
            self._prompt_close_while_saving()
            return True
        if not self._user_edited:
            return False
        self._prompt_save_before_close()
        return True

    def _prompt_close_while_saving(self) -> None:
        if self._close_while_saving_dialog is not None:
            return
        dialog = Adw.AlertDialog(
            heading="Saving Draft…",
            body="Draft save is still in progress.",
            close_response="wait",
        )
        dialog.add_response("wait", "Keep Waiting")
        dialog.add_response("close", "Close Anyway")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("wait")
        self._close_while_saving_dialog = dialog
        dialog.connect("response", self._on_close_while_saving_response)
        dialog.present(self)

    def _on_close_while_saving_response(
        self, dialog: Adw.AlertDialog, response: str
    ) -> None:
        self._close_while_saving_dialog = None
        if response == "close":
            self._dismiss()

    def _prompt_save_before_close(self) -> None:
        if self._unsaved_dialog is not None:
            return
        dialog = Adw.AlertDialog(
            heading="Save draft?",
            body="Save your changes to Drafts before closing?",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("discard", "Discard")
        dialog.add_response("save", "Save Draft")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("save")
        self._unsaved_dialog = dialog
        dialog.connect("response", self._on_unsaved_close_response)
        dialog.present(self)

    def _on_unsaved_close_response(self, dialog: Adw.AlertDialog, response: str) -> None:
        self._unsaved_dialog = None
        if response == "discard":
            self._dismiss()
        elif response == "save":
            self._begin_save_draft(close_when_done=True)
        else:
            self._after_close = None

    def _on_save_draft_clicked(self, *_args) -> None:
        self._begin_save_draft(close_when_done=False)

    def _remember_message_inline_images(self, message: dict[str, Any] | None) -> None:
        if not message:
            return
        images = message.get("inline_images") or {}
        if isinstance(images, dict) and images:
            self._body_view.remember_inline_images(images)

    def _resolve_outbound_body_html(self, body_plain: str) -> str | None:
        editor_html = self._body_view.get_html()
        # A pasted picture promotes the editor to HTML. If that notice has not
        # landed yet, the image bytes or an img tag still mean the body is rich.
        plain_mode = self._body_view.is_plain_mode() and not (
            self._body_view.inline_images() or html_image_count(editor_html)
        )
        if plain_mode:
            if self._mode in ("reply", "reply-all", "forward"):
                return build_outbound_html_for_compose(
                    body_plain=body_plain,
                    mode=self._mode,
                    reply_to=self._reply_to,
                    quoted_html_source=self._quoted_html_source,
                    quoted_plain_expected=self._quoted_plain_expected,
                )
            return None

        prepared = prepare_editor_html_for_send(editor_html)
        if self._mode in ("reply", "reply-all", "forward"):
            user_html: str | None = None
            quoted_html_source = self._quoted_html_source
            _user_plain, quoted_plain = split_compose_body_at_quote(
                body_plain, self._mode
            )
            if (
                quoted_plain.strip()
                and quoted_plain == self._quoted_plain_expected
                and quoted_html_source
            ):
                user_html, quote_in_editor = split_editor_html_at_quote(
                    editor_html, quoted_plain
                )
                if quote_in_editor is not None:
                    user_html = prepare_editor_html_for_send(user_html)
                    return build_outbound_html_for_compose(
                        body_plain=body_plain,
                        mode=self._mode,
                        reply_to=self._reply_to,
                        quoted_html_source=quoted_html_source,
                        quoted_plain_expected=self._quoted_plain_expected,
                        user_html=user_html,
                    )
            return prepared or None
        if self._mode in ("draft", "send-again", "outbox"):
            if (
                body_plain == self._draft_body_plain_snapshot
                and self._draft_body_html
                and not is_plain_wrapper_html(self._draft_body_html, body_plain)
                # A link target or bold leaves the plain text unchanged.
                and not self._body_view.is_modified()
            ):
                return self._draft_body_html
            return prepared or None
        return prepared or None

    def _on_link_request(self, selected_text: str, existing_href: str) -> None:
        entry = Gtk.Entry()
        entry.set_placeholder_text("https://")
        entry.set_hexpand(True)
        entry.set_activates_default(True)
        prefill = existing_href.strip() or (
            selected_text.strip()
            if selected_text.strip().lower().startswith(("http://", "https://", "mailto:"))
            else ""
        )
        if prefill:
            entry.set_text(prefill)
            entry.select_region(0, -1)

        existing = existing_href.strip()
        dialog = Adw.AlertDialog(
            heading="Edit Link" if existing else "Insert Link",
            body="URL for the selected text.",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        if existing:
            dialog.add_response("remove", "Remove")
            dialog.set_response_appearance(
                "remove", Adw.ResponseAppearance.DESTRUCTIVE
            )
        dialog.add_response("insert", "Insert")
        dialog.set_response_appearance("insert", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("insert")
        dialog.set_extra_child(entry)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response == "remove":
                self._body_view.remove_link()
                return
            if response != "insert":
                return
            url = normalize_compose_link_url(entry.get_text())
            if url is None:
                return
            self._body_view.apply_link(url)

        dialog.connect("response", on_response)
        dialog.present(self)

        def _focus_entry() -> bool:
            entry.grab_focus()
            return False

        GLib.idle_add(_focus_entry)

    def _collect_draft_fields(
        self,
        *,
        for_draft: bool = True,
    ) -> tuple[
        list[str],
        list[str],
        list[str],
        str,
        str,
        str | None,
        str | None,
        str | None,
    ]:
        parse_addresses = (
            parse_draft_address_list if for_draft else parse_address_list
        )
        to_addrs = parse_addresses(self._to_entry.get_text())
        cc_addrs = parse_addresses(self._cc_entry.get_text())
        bcc_addrs = parse_addresses(self._bcc_entry.get_text())
        subject = self._subject_entry.get_text().strip()
        body = self._body_view.get_plain()
        if (
            self._body_view.is_plain_mode()
            and not self._user_edited
            and self._mode in ("draft", "send-again", "outbox")
        ):
            body = self._draft_body_plain_snapshot
        body_html = self._body_view.expand_inline_images(
            sanitize_outbound_html(self._resolve_outbound_body_html(body))
        )

        in_reply_to = None
        references = None
        if self._mode in ("reply", "reply-all") and self._reply_to is not None:
            in_reply_to = normalize_in_reply_to(self._reply_to.get("message_id"))
            references = build_reply_references(
                in_reply_to,
                self._reply_to.get("references"),
            )
        elif self._mode in ("draft", "send-again", "outbox"):
            in_reply_to, references = map(
                normalize_references_header, self._stored_thread_headers
            )

        return (
            to_addrs,
            cc_addrs,
            bcc_addrs,
            subject,
            body,
            body_html,
            in_reply_to,
            references,
        )

    def _begin_save_draft(self, *, close_when_done: bool) -> None:
        if self._saving_draft:
            return
        if self._forward_attachments_block_actions():
            if close_when_done:
                self._after_close = None
                self._show_error("Draft not saved: attachments are not loaded")
            return

        try:
            (
                to_addrs,
                cc_addrs,
                bcc_addrs,
                subject,
                body,
                body_html,
                in_reply_to,
                references,
            ) = self._collect_draft_fields()
        except ValueError as exc:
            self._show_error(str(exc))
            self._close_when_saved = False
            self._after_close = None
            return

        account = self._selected_account()

        self._close_when_saved = close_when_done
        self._draft_save_generation += 1
        generation = self._draft_save_generation
        cancellable = Gio.Cancellable()
        self._draft_save_cancellable = cancellable
        self._saving_draft = True
        self._saving_edit_serial = self._edit_serial
        self._set_compose_actions_sensitive(False)
        self._set_status("Saving draft…")
        self._pending_draft_body = body
        self._pending_draft_body_html = body_html
        self._clear_draft_save_timeout()
        self._draft_save_timeout_id = GLib.timeout_add_seconds(
            30, self._on_draft_save_watchdog, generation
        )

        account_uid = account.uid
        # An ID is only ever used with the account it came from.
        owned = self._owned_draft
        same_account = owned is not None and owned.account_uid == account_uid
        existing_uid = owned.uid if same_account else None
        drafts_folder_name = owned.folder if same_account else None
        replaces = asdict(owned) if owned is not None and not same_account else None
        self._saving_account_uid = account_uid
        attachments = list(self._attachments)

        if self._on_draft_save_started is not None:
            self._on_draft_save_started(account_uid, drafts_folder_name)

        self._mail.submit_interactive(
            "save_draft",
            self._run_save_draft_on_mail_thread,
            generation=generation,
            cancellable=cancellable,
            account_uid=account_uid,
            to_addrs=to_addrs,
            cc_addrs=cc_addrs,
            bcc_addrs=bcc_addrs,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
            existing_uid=existing_uid,
            drafts_folder_name=drafts_folder_name,
            attachments=attachments,
            replaces=replaces,
            outbox_queue_id=self._outbox_queue_id,
        )

    def _on_draft_save_watchdog(self, generation: int) -> bool:
        self._draft_save_timeout_id = None
        if generation != self._draft_save_generation or not self._saving_draft:
            return False
        cancellable = self._draft_save_cancellable
        if cancellable is not None and not cancellable.is_cancelled():
            cancellable.cancel()
        self._set_status("Draft save timed out — will retry from local queue if saved")
        show_toast(self, "Draft save timed out")
        return False

    def _run_save_draft_on_mail_thread(
        self,
        *,
        generation: int,
        cancellable: Gio.Cancellable,
        account_uid: str,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        body_html: str | None,
        in_reply_to: str | None,
        references: str | None,
        existing_uid: str | None,
        drafts_folder_name: str | None,
        attachments: list[ComposeAttachment],
        replaces: dict[str, str] | None,
        outbox_queue_id: str | None,
    ) -> None:
        error: Exception | None = None
        result: tuple[str, str] | None = None
        try:
            result = self._mail.save_draft(
                account_uid,
                to=to_addrs or None,
                cc=cc_addrs or None,
                bcc=bcc_addrs or None,
                subject=subject,
                body=body,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                existing_uid=existing_uid,
                drafts_folder_name=drafts_folder_name,
                attachments=attachments or None,
                cancellable=cancellable,
                replaces=replaces,
            )
        except Exception as exc:
            log.warning("Save draft failed: %s", exc)
            error = exc
        else:
            if outbox_queue_id is not None:
                # This window holds the item's lock, so no flush can send it
                # before it is removed.
                remove_queued_outbound_message(outbox_queue_id)
                GLib.idle_add(self._on_outbox_item_saved_as_draft)
        GLib.idle_add(
            self._on_save_draft_finished, generation, error, result
        )

    def _release_outbox_lock(self, *_args) -> None:
        lock, self._outbox_lock = self._outbox_lock, None
        if lock is not None:
            lock.release()

    def _on_outbox_item_saved_as_draft(self) -> bool:
        self._outbox_queue_id = None
        self._release_outbox_lock()
        if self._on_outbox_changed is not None:
            self._on_outbox_changed()
        return False

    def _on_save_draft_finished(
        self,
        generation: int,
        error: Exception | None,
        result: tuple[str, str] | None,
    ) -> bool:
        if generation != self._draft_save_generation:
            return False
        self._clear_draft_save_timeout()
        self._draft_save_cancellable = None
        self._saving_draft = False
        self._set_compose_actions_sensitive(True)
        close_when_done = self._close_when_saved
        self._close_when_saved = False
        if error is not None:
            self._after_close = None
            self._set_status("Could not save draft")
            self._show_error(str(error))
            return False

        assert result is not None
        previous = self._owned_draft
        account_uid = self._saving_account_uid or self._selected_account().uid
        folder_name, message_uid = result
        # No ID means the server did not name the new copy; own nothing then.
        self._owned_draft = (
            OwnedDraft(account_uid, folder_name, message_uid) if message_uid else None
        )
        moved = previous is not None and previous.account_uid != account_uid
        previous_uid = None if previous is None or moved else previous.uid
        self._user_edited = self._edit_serial != self._saving_edit_serial
        self._draft_body_plain_snapshot = self._pending_draft_body
        self._draft_body_html = self._pending_draft_body_html
        self._update_save_draft_enabled()
        queued = is_queued_draft_id(message_uid)
        if queued:
            queued_status = "Draft saved — will sync to Drafts when online"
            self._set_status(queued_status)
            show_toast(self, queued_status)
        else:
            self._set_status("Draft saved")
            show_toast(self, "Draft saved")
        if self._on_draft_saved is not None:
            account = next(
                (a for a in self._from_accounts if a.uid == account_uid),
                self._selected_account(),
            )
            if moved and not queued:
                self._on_draft_saved(
                    _draft_removed_notification(
                        previous.account_uid, previous.folder, previous.uid
                    )
                )
            if not message_uid and previous_uid:
                self._on_draft_saved(
                    _draft_removed_notification(account_uid, folder_name, previous_uid)
                )
            self._on_draft_saved(
                SavedDraftNotification(
                    account_uid=account.uid,
                    folder_name=folder_name,
                    uid=message_uid or None,
                    previous_uid=previous_uid,
                    subject=self._subject_entry.get_text().strip() or "(no subject)",
                    to=self._to_entry.get_text().strip(),
                    from_label=account.from_label,
                    has_attachments=bool(self._attachments),
                    sort_date=time.time(),
                )
            )
        if close_when_done:
            if self._user_edited:
                # Typed while saving: save that too before closing.
                self._begin_save_draft(close_when_done=True)
            else:
                self._dismiss()
        return False

    def _on_send_clicked(self, *_args) -> None:
        if self._forward_attachments_block_actions():
            return
        try:
            (
                to_addrs,
                cc_addrs,
                bcc_addrs,
                subject,
                body,
                body_html,
                in_reply_to,
                references,
            ) = self._collect_draft_fields(for_draft=False)
        except ValueError as exc:
            self._show_error(str(exc))
            return

        if not to_addrs:
            self._show_error(_TO_PLACEHOLDER)
            return

        if not subject:
            self._show_error("Subject is required")
            return

        account = self._selected_account()
        if not account.can_send:
            self._show_error("This account has no mail transport configured")
            return

        try:
            validate_compose_mime_fields(
                from_name=account.from_name,
                subject=subject,
                to=to_addrs,
                cc=cc_addrs,
                bcc=bcc_addrs,
                in_reply_to=in_reply_to,
                references=references,
                attachments=list(self._attachments) or None,
            )
        except ValueError as exc:
            self._show_error(str(exc))
            return

        if not self._attachments and body_mentions_attachment(body, mode=self._mode):
            self._prompt_send_without_attachments(
                account=account,
                to_addrs=to_addrs,
                cc_addrs=cc_addrs,
                bcc_addrs=bcc_addrs,
                subject=subject,
                body=body,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
            )
            return

        self._proceed_with_send(
            account=account,
            to_addrs=to_addrs,
            cc_addrs=cc_addrs,
            bcc_addrs=bcc_addrs,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
        )

    def _prompt_send_without_attachments(
        self,
        *,
        account: MailAccount,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        body_html: str | None,
        in_reply_to: str | None,
        references: str | None,
    ) -> None:
        if self._missing_attachment_dialog is not None:
            return
        dialog = Adw.AlertDialog(
            heading="Send Without Attachments?",
            body="Your message mentions an attachment, but no files are attached.",
            close_response="cancel",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("send", "Send Anyway")
        dialog.set_default_response("cancel")
        self._missing_attachment_dialog = dialog
        pending = (
            account,
            to_addrs,
            cc_addrs,
            bcc_addrs,
            subject,
            body,
            body_html,
            in_reply_to,
            references,
        )
        dialog.connect(
            "response",
            self._on_send_without_attachments_response,
            pending,
        )
        dialog.present(self)

    def _on_send_without_attachments_response(
        self,
        dialog: Adw.AlertDialog,
        response: str,
        pending: tuple[
            MailAccount,
            list[str],
            list[str],
            list[str],
            str,
            str,
            str | None,
            str | None,
            str | None,
        ],
    ) -> None:
        self._missing_attachment_dialog = None
        if response != "send":
            return
        (
            account,
            to_addrs,
            cc_addrs,
            bcc_addrs,
            subject,
            body,
            body_html,
            in_reply_to,
            references,
        ) = pending
        self._proceed_with_send(
            account=account,
            to_addrs=to_addrs,
            cc_addrs=cc_addrs,
            bcc_addrs=bcc_addrs,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
        )

    def _proceed_with_send(
        self,
        *,
        account: MailAccount,
        to_addrs: list[str],
        cc_addrs: list[str],
        bcc_addrs: list[str],
        subject: str,
        body: str,
        body_html: str | None,
        in_reply_to: str | None,
        references: str | None,
    ) -> None:
        parent = self._parent_window
        owned = self._owned_draft
        request = OutboundSendRequest(
            account_uid=account.uid,
            to=to_addrs,
            cc=cc_addrs or None,
            bcc=bcc_addrs or None,
            subject=subject,
            body=body,
            body_html=body_html,
            in_reply_to=in_reply_to,
            references=references,
            attachments=list(self._attachments) or None,
            draft_folder=owned.folder if owned else None,
            draft_uid=owned.uid if owned else None,
            draft_account_uid=owned.account_uid if owned else None,
            queue_id=self._outbox_queue_id,
            outbox_lock=self._outbox_lock,
        )

        self._set_status("Sending message…")
        # Hidden, not closed, until the message is safely in Outbox. Counted
        # as a send in progress so that quitting waits for it.
        self._sending = True
        self._mail.begin_outbound_send()
        self.set_visible(False)
        run_outbound_send(
            mail=self._mail,
            parent=parent,
            set_status=self._set_status,
            on_outbox_changed=self._on_outbox_changed,
            on_draft_saved=self._on_draft_saved,
            on_delayed_send=self._on_delayed_send,
            request=request,
            on_persisted=self._on_send_persisted,
            on_failed=self._on_send_not_saved,
        )

    def _on_send_persisted(self) -> None:
        self._dismiss()
        self._mail.end_outbound_send()

    def _on_send_not_saved(self, message: str) -> None:
        self._sending = False
        self._user_edited = True
        self._update_save_draft_enabled()
        self.present()
        self._show_error(message)
        # Last, so a waiting quit finds this window and asks about it.
        self._mail.end_outbound_send()

    def _show_error(self, message: str) -> None:
        show_error_toast(self, message)
