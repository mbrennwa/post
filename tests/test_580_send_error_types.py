# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""The window process receives the send error the account helper raised (#580)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post.compose_window import OutboundSendRequest, run_outbound_send
from post.mail.camel_helper import _error_payload
from post.mail.camel_runtime import AccountCamelRuntime, CamelHelperError
from post.mail.eds import MailService
from post.mail.network_errors import TOKEN_EXPIRED_FOLDER_MESSAGE
from post.mail.send_delay import OutboundSendDelayScheduler
from post.mail.send_errors import (
    MESSAGE_QUEUED,
    SENT_COPY_NOT_SAVED,
    SYSTEM_MAIL_EXTERNAL_RECIPIENTS,
    SendError,
    SendQueued,
    SentCopyNotFiled,
)
from post.mail.send_queue import (
    QueuedOutboundMessage,
    enqueue_outbound_message,
    list_queued_outbound_messages,
)


def _run_idle_add(func, *args):
    func(*args)
    return 0


def _call_failing_helper(exc: BaseException) -> None:
    """Run a helper call that raises ``exc``, faking only the pipe."""
    runtime = AccountCamelRuntime("acct-1")
    runtime._proc = mock.Mock()
    runtime._alive = True

    def _reply(_stream, request: dict) -> None:
        pending = runtime._pending[request["id"]]
        pending["msg"] = _error_payload(request["id"], exc)
        pending["event"].set()

    with (
        mock.patch.object(runtime, "ensure_started"),
        mock.patch("post.mail.camel_runtime.write_message", side_effect=_reply),
    ):
        runtime.call("deliver_outbound_queue_item", ["queue-1"], timeout=1.0)


class _HelperCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self._patch("post.mail.send_queue.outbox_dir", return_value=directory.name)
        self._patch("post.mail.eds.camel_helpers_enabled", return_value=True)
        self.service = MailService(registry=mock.Mock())
        self.service._camel_helper_call = mock.Mock()

    def _patch(self, target: str, **kwargs) -> mock.Mock:
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _helper_raises(self, exc: BaseException) -> None:
        self.service._camel_helper_call.side_effect = (
            lambda *_args, **_kwargs: _call_failing_helper(exc)
        )

    def _only_outbox_item(self) -> QueuedOutboundMessage:
        [(_queue_id, message)] = list_queued_outbound_messages()
        return message


class DeliveryErrorTypeTests(_HelperCase):
    def setUp(self) -> None:
        super().setUp()
        self.queue_id = enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid="acct-1",
                to=["user@example.com"],
                cc=None,
                bcc=None,
                subject="Hello",
                body="Body",
            )
        )

    def test_known_types_and_messages_are_restored(self) -> None:
        for raised in (
            SendError("No mail server is running on this computer."),
            SendQueued(MESSAGE_QUEUED),
            SentCopyNotFiled(SENT_COPY_NOT_SAVED),
            ValueError("At least one recipient is required"),
            FileNotFoundError("queue-1"),
        ):
            with self.subTest(type(raised).__name__):
                self._helper_raises(raised)
                with self.assertRaises(Exception) as ctx:
                    self.service.deliver_outbound_queue_item(self.queue_id)
                self.assertIs(type(ctx.exception), type(raised))
                self.assertEqual(str(ctx.exception), str(raised))

    def test_other_errors_stay_helper_errors(self) -> None:
        self._helper_raises(RuntimeError("boom"))

        with self.assertRaises(CamelHelperError) as ctx:
            self.service.deliver_outbound_queue_item(self.queue_id)

        self.assertEqual(ctx.exception.error_type, "RuntimeError")


class ComposeSendTests(_HelperCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch("post.compose_window.GLib.idle_add", side_effect=_run_idle_add)
        self._patch("post.compose_window.get_send_delay_seconds", return_value=0)
        self.toast = self._patch("post.compose_window.show_error_toast")
        self.service.get_account = mock.Mock(return_value=mock.Mock(from_name="A"))
        self.service.ensure_account_ready_to_send = mock.Mock()
        self.service.submit_interactive = lambda _name, func, /, *a, **k: func(*a, **k)
        self.set_status = mock.Mock()

    def _send(self) -> None:
        run_outbound_send(
            mail=self.service,
            parent=mock.Mock(),
            set_status=self.set_status,
            on_outbox_changed=None,
            on_draft_saved=None,
            request=OutboundSendRequest(
                account_uid="acct-1",
                to=["user@example.com"],
                cc=None,
                bcc=None,
                subject="Hello",
                body="Body",
            ),
        )

    def test_offline_send_is_reported_as_queued(self) -> None:
        self._helper_raises(SendQueued(MESSAGE_QUEUED))

        self._send()

        self.set_status.assert_called_once_with(MESSAGE_QUEUED)
        self.toast.assert_not_called()
        self.assertIsNone(self._only_outbox_item().send_error)

    def test_permanent_failure_is_held_with_the_helper_reason(self) -> None:
        self._helper_raises(SendError(SYSTEM_MAIL_EXTERNAL_RECIPIENTS))

        self._send()

        self.assertEqual(
            self._only_outbox_item().send_error, SYSTEM_MAIL_EXTERNAL_RECIPIENTS
        )
        self.assertIn(
            "System mail can only send", self.toast.call_args.args[1]
        )

    def test_sign_in_failure_keeps_its_reason_and_is_not_held(self) -> None:
        self._helper_raises(SendError(TOKEN_EXPIRED_FOLDER_MESSAGE))

        self._send()

        self.assertIsNone(self._only_outbox_item().send_error)
        self.assertIn(TOKEN_EXPIRED_FOLDER_MESSAGE, self.toast.call_args.args[1])


class DelayedSendTests(_HelperCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch("post.mail.send_delay.GLib.idle_add", side_effect=_run_idle_add)
        self.log = self._patch("post.mail.send_delay.log")
        self.errors: list[str] = []
        self.scheduler = OutboundSendDelayScheduler(
            self.service, on_send_error=self.errors.append
        )
        self.queue_id = enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid="acct-1",
                to=["user@example.com"],
                cc=None,
                bcc=None,
                subject="Hello",
                body="Body",
            )
        )

    def test_offline_send_stays_queued_quietly(self) -> None:
        self._helper_raises(SendQueued(MESSAGE_QUEUED))

        self.scheduler._deliver_worker(self.queue_id)

        self.assertEqual(self.errors, [])
        self.log.exception.assert_not_called()
        self.assertIsNone(self._only_outbox_item().send_error)

    def test_permanent_failure_is_held_and_toasted(self) -> None:
        reason = "The message could not be sent. Check your account settings and try again."
        self._helper_raises(SendError(reason))

        self.scheduler._deliver_worker(self.queue_id)

        self.assertEqual(self._only_outbox_item().send_error, reason)
        self.assertEqual(len(self.errors), 1)

    def test_vanished_item_is_ignored(self) -> None:
        self._helper_raises(FileNotFoundError("queue-1"))

        self.scheduler._deliver_worker(self.queue_id)

        self.assertEqual(self.errors, [])
        self.log.exception.assert_not_called()


if __name__ == "__main__":
    unittest.main()
