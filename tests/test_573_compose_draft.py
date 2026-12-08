# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A compose window knows which draft it owns, and in which account (#573)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post.compose_window import ComposeWindow, OwnedDraft
from post.mail import draft_queue
from post.mail.draft_queue import (
    QueuedDraft,
    add_draft_removal,
    enqueue_draft,
    is_queued_draft_id,
    list_draft_removals,
    list_queued_drafts,
    load_queued_draft,
    record_uploaded_draft,
    resolve_draft_uid,
)
from post.mail.eds import MailService


def _account(uid: str) -> mock.Mock:
    return mock.Mock(uid=uid, from_label=uid)


def _window(mode: str, owned: OwnedDraft | None = None) -> ComposeWindow:
    """A compose window with the widgets replaced; ``From`` starts at acct-a."""
    window = ComposeWindow.__new__(ComposeWindow)
    window._mode = mode
    window._owned_draft = owned
    window._from_accounts = [_account("acct-a"), _account("acct-b")]
    window.selected = window._from_accounts[0]
    window._selected_account = lambda: window.selected
    window._saving_draft = False
    window._draft_save_generation = 0
    window._user_edited = False
    window._edit_serial = 0
    window._saving_edit_serial = 0
    window._after_close = None
    window.set_visible = mock.Mock()
    window._attachments = []
    window._outbox_queue_id = None
    window._parent_window = None
    window._close_when_saved = False
    window._pending_draft_body = "b"
    window._pending_draft_body_html = None
    window._on_draft_saved = mock.Mock()
    window._on_draft_save_started = None
    window._on_outbox_changed = None
    window._on_delayed_send = None
    window._mail = mock.Mock()
    window._to_entry = mock.Mock(get_text=mock.Mock(return_value="b@example.com"))
    window._subject_entry = mock.Mock(get_text=mock.Mock(return_value="s"))
    window._forward_attachments_block_actions = lambda: False
    window._collect_draft_fields = lambda **_kwargs: (
        ["b@example.com"], [], [], "s", "b", None, None, None
    )
    for name in (
        "_set_compose_actions_sensitive",
        "_set_status",
        "_clear_draft_save_timeout",
        "_update_save_draft_enabled",
        "_show_error",
        "_dismiss",
    ):
        setattr(window, name, mock.Mock())
    return window


class ComposeWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            "post.compose_window.show_toast",
            "post.compose_window.GLib.timeout_add_seconds",
        ):
            patcher = mock.patch(target, return_value=1)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _save(self, window: ComposeWindow, result: tuple[str, str]) -> dict:
        """Save Draft, then finish it with *result*; return the save arguments."""
        window._begin_save_draft(close_when_done=False)
        arguments = window._mail.submit_interactive.call_args.kwargs
        window._on_save_draft_finished(window._draft_save_generation, None, result)
        return arguments

    def _send(self, window: ComposeWindow):
        with mock.patch("post.compose_window.run_outbound_send") as send:
            window._proceed_with_send(
                account=window.selected,
                to_addrs=["b@example.com"],
                cc_addrs=[],
                bcc_addrs=[],
                subject="s",
                body="b",
                body_html=None,
                in_reply_to=None,
                references=None,
            )
        return send.call_args.kwargs["request"]

    def test_every_mode_replaces_and_removes_the_draft_it_saved(self) -> None:
        for mode in ("new", "reply", "reply-all", "forward", "send-again", "outbox"):
            with self.subTest(mode=mode):
                window = _window(mode)

                first = self._save(window, ("Drafts", "1"))
                second = self._save(window, ("Drafts", "2"))
                request = self._send(window)

                self.assertIsNone(first["existing_uid"])
                self.assertEqual(second["existing_uid"], "1")
                self.assertEqual(second["drafts_folder_name"], "Drafts")
                self.assertEqual(
                    (request.draft_account_uid, request.draft_uid), ("acct-a", "2")
                )
                self.assertEqual(window._mode, mode)

    def test_unsaved_window_removes_nothing(self) -> None:
        request = self._send(_window("send-again"))

        self.assertIsNone(request.draft_uid)
        self.assertIsNone(request.draft_folder)

    def test_changed_from_never_gets_the_old_id(self) -> None:
        window = _window("draft", OwnedDraft("acct-a", "Drafts", "42"))
        window.selected = window._from_accounts[1]

        arguments = self._save(window, ("Drafts", "7"))

        self.assertIsNone(arguments["existing_uid"])
        self.assertIsNone(arguments["drafts_folder_name"])
        self.assertEqual(
            arguments["replaces"],
            {"account_uid": "acct-a", "folder": "Drafts", "uid": "42"},
        )
        self.assertEqual(window._owned_draft, OwnedDraft("acct-b", "Drafts", "7"))
        removed, saved = [c.args[0] for c in window._on_draft_saved.call_args_list]
        self.assertEqual((removed.account_uid, removed.removed), ("acct-a", True))
        self.assertEqual((saved.account_uid, saved.previous_uid), ("acct-b", None))

    def test_send_after_changed_from_removes_from_the_draft_account(self) -> None:
        window = _window("draft", OwnedDraft("acct-a", "Drafts", "42"))
        window.selected = window._from_accounts[1]

        request = self._send(window)

        self.assertEqual(request.account_uid, "acct-b")
        self.assertEqual(
            (request.draft_account_uid, request.draft_uid), ("acct-a", "42")
        )

    def test_failed_save_keeps_the_owned_draft(self) -> None:
        owned = OwnedDraft("acct-a", "Drafts", "42")
        window = _window("draft", owned)
        window._begin_save_draft(close_when_done=False)

        window._on_save_draft_finished(
            window._draft_save_generation, RuntimeError("no"), None
        )

        self.assertEqual(window._owned_draft, owned)


class _QueueCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        patcher = mock.patch(
            "post.mail.draft_queue.draft_queue_dir", return_value=directory.name
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class DraftRecordTests(_QueueCase):
    def test_uploaded_queue_id_resolves_only_in_its_account(self) -> None:
        queue_id = draft_queue.new_draft_queue_id()
        record_uploaded_draft(queue_id, "acct-a", "Drafts", "9")

        self.assertEqual(resolve_draft_uid("acct-a", queue_id), "9")
        self.assertIsNone(resolve_draft_uid("acct-b", queue_id))

    def test_unknown_upload_id_resolves_to_nothing(self) -> None:
        queue_id = draft_queue.new_draft_queue_id()
        record_uploaded_draft(queue_id, "acct-a", "Drafts", "")

        self.assertIsNone(resolve_draft_uid("acct-a", queue_id))

    def test_server_ids_are_left_alone(self) -> None:
        for uid in ("42", "AAMk/ab=", "../x"):
            self.assertEqual(resolve_draft_uid("acct-a", uid), uid)

    def test_old_upload_records_are_pruned(self) -> None:
        old = draft_queue.new_draft_queue_id()
        record_uploaded_draft(old, "acct-a", "Drafts", "1")
        path = os.path.join(self.directory, f"{old}.uploaded")
        past = time.time() - 40 * 24 * 3600
        os.utime(path, (past, past))

        record_uploaded_draft(draft_queue.new_draft_queue_id(), "acct-a", "D", "2")

        self.assertFalse(os.path.exists(path))

    def test_records_are_not_listed_as_queued_drafts(self) -> None:
        record_uploaded_draft(draft_queue.new_draft_queue_id(), "a", "Drafts", "1")
        add_draft_removal("a", "Drafts", "2")

        self.assertEqual(list_queued_drafts(), [])


class ServiceTests(_QueueCase):
    """One service standing in for the account helpers (no real store)."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (
            ("post.mail.eds.build_draft_mime_message", mock.Mock()),
            ("post.mail.eds.camel_helpers_enabled", False),
        ):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.server: dict[str, list[str]] = {"acct-a": ["42"], "acct-b": ["42"]}
        self.next_uid = 100
        self.delete_fails = False
        self.service = MailService(registry=mock.Mock())
        self.service._network_available = True
        self.service.account_may_contact_server = lambda _uid: True
        self.service.get_account = mock.Mock(
            return_value=mock.Mock(from_address="a@example.com", from_name="A")
        )
        self.service._append_draft_unlocked = self._append
        self.service._delete_message_unlocked = self._delete

    def _append(self, account_uid, _folder, _message, **_kwargs) -> str:
        self.next_uid += 1
        self.server[account_uid].append(str(self.next_uid))
        return str(self.next_uid)

    def _delete(self, account_uid, _folder, uid) -> None:
        if self.delete_fails:
            raise RuntimeError("offline")
        if uid in self.server[account_uid]:
            self.server[account_uid].remove(uid)

    def _save(self, account_uid, existing_uid=None, replaces=None) -> str:
        _folder, uid = self.service._save_draft_unlocked(
            account_uid,
            to=["b@example.com"],
            cc=None,
            bcc=None,
            subject="s",
            body="b",
            body_html=None,
            in_reply_to=None,
            references=None,
            existing_uid=existing_uid,
            drafts_folder_name="Drafts",
            replaces=replaces,
        )
        return uid

    def _flush(self, account_uid: str) -> None:
        self.service._flush_draft_queue_unlocked(account_uid)
        self.service.process_draft_removals()

    def _remove(self, account_uid: str, uid: str) -> None:
        add_draft_removal(account_uid, "Drafts", uid)
        self.service.process_draft_removals()

    def _offline(self, offline: bool = True) -> None:
        self.service._network_available = not offline

    OLD = {"account_uid": "acct-a", "folder": "Drafts", "uid": "42"}

    def test_move_online_removes_only_the_old_account_copy(self) -> None:
        new = self._save("acct-b", replaces=self.OLD)
        self.service.process_draft_removals()

        self.assertEqual(self.server, {"acct-a": [], "acct-b": ["42", new]})
        self.assertEqual(list_draft_removals(), [])

    def test_move_offline_keeps_the_old_copy_until_the_upload(self) -> None:
        self._offline()
        queue_id = self._save("acct-b", replaces=self.OLD)
        self.service.process_draft_removals()

        self.assertEqual(load_queued_draft(queue_id).replaces, self.OLD)
        self.assertEqual(self.server["acct-a"], ["42"])

        self._offline(False)
        self._flush("acct-b")

        self.assertEqual(self.server, {"acct-a": [], "acct-b": ["42", "101"]})

    def test_saving_the_queued_move_again_keeps_what_it_replaces(self) -> None:
        self._offline()
        queue_id = self._save("acct-b", replaces=self.OLD)

        self._save("acct-b", existing_uid=queue_id)

        self.assertEqual(load_queued_draft(queue_id).replaces, self.OLD)

    def test_failed_removal_is_retried_on_the_next_flush(self) -> None:
        self.delete_fails = True
        self._save("acct-b", replaces=self.OLD)
        with self.assertLogs("post.mail.eds", level="WARNING"):
            self.service.process_draft_removals()
        self.assertEqual(len(list_draft_removals()), 1)

        self.delete_fails = False
        self.service.flush_draft_queue()

        self.assertEqual(self.server["acct-a"], [])
        self.assertEqual(list_draft_removals(), [])

    def test_removal_waits_while_the_account_is_unreachable(self) -> None:
        add_draft_removal("acct-a", "Drafts", "42")
        self.service.account_may_contact_server = lambda _uid: False

        self.service.process_draft_removals()

        self.assertEqual(self.server["acct-a"], ["42"])
        self.assertEqual(len(list_draft_removals()), 1)

    def test_helper_process_leaves_removals_to_the_window(self) -> None:
        add_draft_removal("acct-a", "Drafts", "42")
        self.service._helper_bound_account_uid = "acct-b"

        self.service.process_draft_removals()

        self.assertEqual(self.server["acct-a"], ["42"])

    def test_save_with_an_uploaded_queue_id_replaces_the_upload(self) -> None:
        self._offline()
        queue_id = self._save("acct-a")
        self._offline(False)
        self._flush("acct-a")
        self.assertFalse(is_queued_draft_id(queue_id))

        new = self._save("acct-a", existing_uid=queue_id)

        self.assertEqual(self.server["acct-a"], ["42", new])

    def test_send_with_an_uploaded_queue_id_removes_the_upload(self) -> None:
        self._offline()
        queue_id = self._save("acct-a")
        self._offline(False)
        self._flush("acct-a")

        self._remove("acct-a", queue_id)

        self.assertEqual(self.server["acct-a"], ["42"])

    def test_send_of_a_queued_edit_removes_the_server_copy_too(self) -> None:
        self._offline()
        queue_id = self._save("acct-a", existing_uid="42")
        self._offline(False)

        self._remove("acct-a", queue_id)

        self.assertEqual(self.server["acct-a"], [])
        self.assertEqual(list_queued_drafts(), [])

    def test_draft_removed_during_its_upload_does_not_stay_behind(self) -> None:
        queue_id = enqueue_draft(
            QueuedDraft(
                account_uid="acct-a",
                drafts_folder_name="Drafts",
                to=None,
                cc=None,
                bcc=None,
                subject="s",
                body="b",
            )
        )

        def append_then_sent(*args, **kwargs) -> str:
            uid = self._append(*args, **kwargs)
            draft_queue.remove_queued_draft(queue_id)  # the window sent it
            return uid

        self.service._append_draft_unlocked = append_then_sent

        self.service._flush_draft_queue_unlocked("acct-a")

        self.assertEqual(self.server["acct-a"], ["42"])

    def test_window_passes_replaces_to_the_helper(self) -> None:
        self.service._camel_helper_call = mock.Mock(return_value=("Drafts", "5"))
        self.service.process_draft_removals = mock.Mock()
        with mock.patch(
            "post.mail.eds.camel_helpers_enabled", return_value=True
        ):
            self.service.save_draft(
                "acct-b", subject="s", body="b", replaces=self.OLD
            )

        self.assertEqual(
            self.service._camel_helper_call.call_args.args[3]["replaces"], self.OLD
        )
        self.service.process_draft_removals.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
