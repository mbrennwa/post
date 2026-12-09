# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A message that moves to Outbox leaves Drafts (#575)."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post.compose_window import (
    ComposeWindow,
    OutboundSendRequest,
    _draft_removed_notification,
    run_outbound_send,
)
from post.mail import camel_helper
from post.mail.camel_runtime import CamelHelperError
from post.mail.draft_queue import (
    QueuedDraft,
    add_draft_removal,
    enqueue_draft,
    list_draft_removals,
    list_queued_draft_messages,
    list_queued_drafts,
    record_uploaded_draft,
)
from post.mail.eds import MailService
from post.mail.message_id import annotate_message_id, message_list_key
from post.mail.send_errors import SendError
from post.mail.send_queue import (
    list_queued_outbound_messages,
    persist_outbound_send,
)
from post.window import MainWindow


def _run_idle_add(func, *args):
    func(*args)
    return 0


def _queue_draft() -> str:
    return enqueue_draft(
        QueuedDraft(
            account_uid="acct-a",
            drafts_folder_name="Drafts",
            to=["b@example.com"],
            cc=None,
            bcc=None,
            subject="s",
            body="b",
        )
    )


class _QueueCase(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            "post.mail.draft_queue.draft_queue_dir",
            "post.mail.send_queue.outbox_dir",
        ):
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            self._patch(target, return_value=directory.name)
        self._patch("post.mail.eds.camel_helpers_enabled", return_value=True)
        self.service = MailService(registry=mock.Mock())
        self.service.account_may_contact_server = mock.Mock(return_value=True)
        self.helper = mock.Mock(return_value=None)
        self.service._camel_helper_call = self.helper

    def _patch(self, target: str, **kwargs) -> mock.Mock:
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()


class SendTests(_QueueCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch("post.compose_window.GLib.idle_add", side_effect=_run_idle_add)
        self.delay = self._patch(
            "post.compose_window.get_send_delay_seconds", return_value=0
        )
        self.service.get_account = mock.Mock(return_value=mock.Mock(from_name="A"))
        self.service.ensure_account_ready_to_send = mock.Mock()
        self.service.deliver_outbound_queue_item = mock.Mock()
        self.service.submit_interactive = lambda _name, func, /, *a, **k: func(*a, **k)
        self.on_draft_saved = mock.Mock()

    def _send(self, uid: str | None = "42", subject: str = "s") -> None:
        run_outbound_send(
            mail=self.service,
            parent=None,
            set_status=mock.Mock(),
            on_outbox_changed=None,
            on_draft_saved=self.on_draft_saved,
            request=OutboundSendRequest(
                account_uid="acct-b",
                to=["b@example.com"],
                cc=None,
                bcc=None,
                subject=subject,
                body="b",
                draft_folder="Drafts" if uid else None,
                draft_uid=uid,
                draft_account_uid="acct-a" if uid else None,
            ),
        )

    def _assert_draft_removed(self) -> None:
        self.helper.assert_called_once_with(
            "delete_draft", "acct-a", ["acct-a", "Drafts", "42"]
        )
        self.assertEqual(list_draft_removals(), [])
        notification = self.on_draft_saved.call_args.args[0]
        self.assertEqual(
            (notification.account_uid, notification.uid, notification.removed),
            ("acct-a", "42", True),
        )

    def test_delivered_message_leaves_drafts(self) -> None:
        self._send()

        self._assert_draft_removed()

    def test_failed_send_leaves_drafts(self) -> None:
        self.service.deliver_outbound_queue_item.side_effect = SendError("no")

        with self.assertLogs("post.compose_window", level="WARNING"):
            self._send()

        self._assert_draft_removed()
        self.assertEqual(len(list_queued_outbound_messages()), 1)

    def test_failed_preflight_leaves_drafts(self) -> None:
        self.service.ensure_account_ready_to_send.side_effect = SendError("sign in")

        with self.assertLogs("post.compose_window", level="WARNING"):
            self._send()

        self._assert_draft_removed()

    def test_delayed_send_leaves_drafts_before_delivery(self) -> None:
        self.delay.return_value = 30

        self._send()

        self._assert_draft_removed()
        self.service.deliver_outbound_queue_item.assert_not_called()

    def test_draft_is_hidden_as_soon_as_the_message_is_in_outbox(self) -> None:
        def check(_queue_id, lock_held=False) -> None:
            self.assertEqual(
                self.service._pending_uids_for_folder("acct-a", "Drafts"), {"42"}
            )
            self.assertTrue(self.on_draft_saved.called)

        self.service.deliver_outbound_queue_item.side_effect = check

        self._send()

        self.service.deliver_outbound_queue_item.assert_called_once()

    def test_failed_removal_is_kept_for_a_retry(self) -> None:
        self.helper.side_effect = CamelHelperError("offline")

        with self.assertLogs("post.mail.eds", level="WARNING"):
            self._send()

        self.assertEqual(len(list_draft_removals()), 1)

        self.helper.side_effect = None
        self.service.process_draft_removals()

        self.assertEqual(list_draft_removals(), [])

    def test_offline_removal_waits_and_the_draft_stays_hidden(self) -> None:
        self.service.account_may_contact_server.return_value = False

        self._send()

        self.helper.assert_not_called()
        self.assertEqual(
            self.service._filter_pending_local_removals(
                "acct-a", "Drafts", [{"uid": "42"}, {"uid": "43"}]
            ),
            [{"uid": "43"}],
        )

    def test_queued_draft_is_discarded_while_offline(self) -> None:
        self.service.account_may_contact_server.return_value = False
        queue_id = _queue_draft()

        self._send(queue_id)

        self.assertEqual(list_queued_drafts(), [])
        self.assertEqual(list_draft_removals(), [])

    def test_message_not_written_to_outbox_keeps_its_draft(self) -> None:
        with self.assertLogs("post.compose_window", level="WARNING"):
            self._send(subject="a\r\nb")

        self.helper.assert_not_called()
        self.assertEqual(list_draft_removals(), [])

    def test_message_without_a_draft_removes_nothing(self) -> None:
        self._send(None)

        self.helper.assert_not_called()
        self.on_draft_saved.assert_not_called()


class HiddenDraftTests(_QueueCase):
    def test_hiding_is_limited_to_the_account_and_folder(self) -> None:
        add_draft_removal("acct-a", "Drafts", "42")

        for account_uid, folder in (("acct-b", "Drafts"), ("acct-a", "INBOX")):
            self.assertEqual(
                self.service._pending_uids_for_folder(account_uid, folder), set()
            )

    def test_uploaded_queue_id_hides_the_server_copy(self) -> None:
        queue_id = _queue_draft()
        add_draft_removal("acct-a", "Drafts", queue_id)
        record_uploaded_draft(queue_id, "acct-a", "Drafts", "9")

        self.assertIn(
            "9", self.service._pending_uids_for_folder("acct-a", "Drafts")
        )

    def test_queued_draft_to_be_removed_is_not_listed(self) -> None:
        queue_id = _queue_draft()
        add_draft_removal("acct-a", "Drafts", queue_id)

        messages, _unread, total = list_queued_draft_messages(
            "acct-a", "Drafts", from_label="A"
        )

        self.assertEqual((messages, total), ([], 0))


class HelperContractTests(unittest.TestCase):
    """The window calls these by name, so a mocked helper cannot catch a gap."""

    def test_every_allowed_method_exists_in_the_helper(self) -> None:
        handled_by_the_helper = {
            "ping",
            "sleep_for_test",
            "sleep_until_heavy_cancel_for_test",
            "sleep_until_folder_refresh_cancel_for_test",
        }
        missing = [
            name
            for name in camel_helper.ALLOWED_METHODS - handled_by_the_helper
            if not callable(getattr(MailService, name, None))
        ]
        self.assertEqual(missing, [])

    def test_helper_deletes_the_draft_it_is_asked_to(self) -> None:
        service = MailService(registry=mock.Mock())
        service._delete_message_unlocked = mock.Mock()

        with mock.patch(
            "post.mail.eds.camel_helpers_enabled", return_value=False
        ):
            camel_helper._dispatch(
                service, "delete_draft", ["acct-a", "Drafts", "42"], {}
            )

        service._delete_message_unlocked.assert_called_once_with(
            "acct-a", "Drafts", "42"
        )


class DraftListTests(unittest.TestCase):
    def test_removal_matches_a_row_loaded_from_the_folder(self) -> None:
        row = annotate_message_id(
            {"uid": "42"}, account_uid="acct-a", folder_name="Drafts"
        )
        window = MainWindow.__new__(MainWindow)
        window._suppress_local_draft_sync_reload = mock.Mock()
        window._sidebar = mock.Mock()
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "Drafts"
        window._current_folder_messages = [row]
        window._current_message_uid = message_list_key(row)
        window._message_list_view = mock.Mock()
        window._clear_reader = mock.Mock()

        window._on_draft_saved(_draft_removed_notification("acct-a", "Drafts", "42"))

        keys = window._message_list_view.remove_uids.call_args.args[0]
        self.assertIn(message_list_key(row), keys)
        self.assertEqual(window._current_folder_messages, [])
        window._clear_reader.assert_called_once_with()


class SaveFromOutboxTests(_QueueCase):
    def setUp(self) -> None:
        super().setUp()
        self.idle_add = self._patch("post.compose_window.GLib.idle_add")
        self.window = ComposeWindow.__new__(ComposeWindow)
        self.window._mail = mock.Mock()
        self.window._mail.save_draft.return_value = ("Drafts", "7")
        self.queue_id = persist_outbound_send(
            account_uid="acct-a",
            to=["b@example.com"],
            cc=None,
            bcc=None,
            subject="s",
            body="b",
        )

    def _save(self) -> None:
        self.window._run_save_draft_on_mail_thread(
            generation=1,
            cancellable=mock.Mock(),
            account_uid="acct-a",
            to_addrs=[],
            cc_addrs=[],
            bcc_addrs=[],
            subject="s",
            body="b",
            body_html=None,
            in_reply_to=None,
            references=None,
            existing_uid=None,
            drafts_folder_name=None,
            attachments=[],
            replaces=None,
            outbox_queue_id=self.queue_id,
        )

    def test_saving_moves_the_message_out_of_outbox(self) -> None:
        self._save()

        self.assertEqual(list_queued_outbound_messages(), [])
        self.assertEqual(
            self.idle_add.call_args_list[0].args,
            (self.window._on_outbox_item_saved_as_draft,),
        )

    def test_failed_save_keeps_the_message_in_outbox(self) -> None:
        self.window._mail.save_draft.side_effect = RuntimeError("no")

        with self.assertLogs("post.compose_window", level="WARNING"):
            self._save()

        self.assertEqual(len(list_queued_outbound_messages()), 1)

    def test_next_send_from_the_window_uses_a_new_outbox_item(self) -> None:
        window = ComposeWindow.__new__(ComposeWindow)
        window._outbox_queue_id = "old"
        window._on_outbox_changed = mock.Mock()

        window._on_outbox_item_saved_as_draft()

        self.assertIsNone(window._outbox_queue_id)
        window._on_outbox_changed.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
