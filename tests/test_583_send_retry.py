# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Rejected sends say why, and sends that may succeed later are retried (#583, #584)."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Camel", "1.2")

from gi.repository import Adw, Camel, Gio, GLib

from post.compose_window import OutboundSendRequest, run_outbound_send
from post.mail.camel_runtime import CamelHelperError
from post.mail.eds import FlushSendQueueResult, MailService
from post.mail.network_errors import is_sign_in_required_error
from post.mail.send_delay import OutboundSendDelayScheduler
from post.mail.send_errors import (
    MESSAGE_QUEUED,
    SendDeferred,
    SendError,
    SendQueued,
    SendRejected,
    is_permanent_send_error,
    server_rejection_error,
    user_send_error_message,
)
from post.mail.send_queue import (
    QueuedOutboundMessage,
    enqueue_outbound_message,
    is_outbound_due_for_retry,
    load_queued_outbound_message,
    park_outbound_message,
    set_outbound_postponed_since,
    set_outbound_retry_pending,
)
from post.toast import show_toast
from post.window import MainWindow

_RCPT = "RCPT TO <bob@example.test> failed: "


def _run_idle_add(func, *args):
    func(*args)
    return 0


def _server_error(text: str) -> GLib.Error:
    return GLib.Error.new_literal(
        Camel.error_quark(), text, Camel.Error.ERROR_GENERIC
    )


def _timeout_error() -> GLib.Error:
    return GLib.Error.new_literal(
        Gio.io_error_quark(),
        _RCPT + "Socket I/O timed out",
        Gio.IOErrorEnum.TIMED_OUT,
    )


class ServerRejectionTests(unittest.TestCase):
    def test_temporary_wording_is_postponed(self) -> None:
        for reason in (
            "Greylisted, please try again later",
            "4.7.1 Please come back soon",
            "Message temporarily deferred",
            "Temporary local problem",
            "Too much mail, try later",
            "Graylisting in action",
        ):
            with self.subTest(reason):
                self.assertIsInstance(
                    server_rejection_error(_RCPT + reason), SendDeferred
                )

    def test_temporary_wording_without_status_code(self) -> None:
        """Camel keeps only the wording when the server advertises
        ENHANCEDSTATUSCODES (Gmail); seen with a real Camel transport."""
        for text in (
            _RCPT + "Mailbox full",
            "MAIL FROM command failed: Service not available",
            "MAIL FROM command failed: Too many connections from your host",
            _RCPT + "The email account that you tried to reach is over quota",
            _RCPT + "receiving mail at a rate that prevents additional "
            "messages. Please resend your message at a later point",
            "DATA command failed: Requested action aborted: local error in processing",
            "DATA command failed: Insufficient system storage",
            _RCPT + "Rate limit exceeded",
        ):
            with self.subTest(text):
                self.assertIsInstance(server_rejection_error(text), SendDeferred)

    def test_permanent_wording_without_status_code_is_rejected(self) -> None:
        for text in (
            _RCPT + "<bob@example.test>: Recipient address rejected: User unknown",
            _RCPT + "<bob@example.test>: Relay access denied",
            "DATA command failed: Message rejected as spam",
        ):
            with self.subTest(text):
                self.assertIsInstance(server_rejection_error(text), SendRejected)

    def test_other_refusals_are_rejected_with_the_reason(self) -> None:
        error = server_rejection_error(_RCPT + "No such user here")

        self.assertIsInstance(error, SendRejected)
        self.assertEqual(
            error.user_message,
            "The mail server rejected the message to bob@example.test: "
            "No such user here.",
        )

    def test_permanent_status_code_wins_over_wording(self) -> None:
        error = server_rejection_error(_RCPT + "5.7.1 Fix this and try again later")

        self.assertIsInstance(error, SendRejected)

    def test_address_inside_the_reason_is_not_a_status_code(self) -> None:
        error = server_rejection_error(_RCPT + "Client 4.5.6.7 is blocked")

        self.assertIsInstance(error, SendRejected)

    def test_translated_prefixes_are_recognised(self) -> None:
        for text in (
            "RCPT TO <bob@example.test> gescheitert: Unbekannt",
            "Falló RCPT TO <bob@example.test>: Unbekannt",
            "RCPT TO <bob@example.test> 失败：Unbekannt",
        ):
            with self.subTest(text):
                self.assertIn(
                    "bob@example.test: Unbekannt",
                    server_rejection_error(text).user_message,
                )

    def test_rejection_without_a_recipient(self) -> None:
        for command in ("MAIL FROM command failed: ", "DATA command failed: "):
            with self.subTest(command):
                self.assertEqual(
                    server_rejection_error(command + "Not allowed").user_message,
                    "The mail server rejected the message: Not allowed.",
                )

    def test_known_causes_keep_their_own_message(self) -> None:
        for text in (
            "AUTH command failed: Bad credentials",
            "MAIL FROM command failed: Authentication required",
            "DATA command failed: Message size exceeded",
            "Cannot send message: sender address not valid.",
        ):
            with self.subTest(text):
                self.assertIsNone(server_rejection_error(text))

    def test_server_wording_does_not_change_the_classification(self) -> None:
        error = server_rejection_error(_RCPT + "Relay access denied")

        self.assertIsInstance(error, SendRejected)
        self.assertFalse(is_sign_in_required_error(error))
        self.assertTrue(is_permanent_send_error(error))
        self.assertEqual(user_send_error_message(error), error.user_message)

    def test_long_reason_is_shortened_to_one_line(self) -> None:
        error = server_rejection_error(_RCPT + "no\n" + "x" * 500)

        self.assertNotIn("\n", error.user_message)
        self.assertLess(len(error.user_message), 300)

    def test_toast_text_is_not_markup(self) -> None:
        window = Adw.Window()
        window.set_content(Adw.ToastOverlay())

        toast = show_toast(window, "<bob@example.test> & co")

        self.assertFalse(toast.get_use_markup())


class _OutboxCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self._patch("post.mail.send_queue.outbox_dir", return_value=directory.name)

    def _patch(self, target: str, **kwargs) -> mock.Mock:
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _enqueue(self, subject: str = "Hello") -> str:
        return enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid="acct-1",
                to=["bob@example.test"],
                cc=None,
                bcc=None,
                subject=subject,
                body="Body",
            )
        )


class DeliveryTests(_OutboxCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch("post.mail.eds.camel_helpers_enabled", return_value=False)
        self.service = MailService(registry=mock.Mock())
        self.service.get_account = mock.Mock(
            return_value=mock.Mock(
                from_address="a@example.test",
                from_name="A",
                transport_uid="transport-1",
                identity_uid=None,
            )
        )
        self.transport = mock.Mock()
        self.transport.get_provider.return_value = None
        self.service._get_transport_unlocked = mock.Mock(return_value=self.transport)

    def test_postponed_send_is_marked_for_retry(self) -> None:
        queue_id = self._enqueue()
        self.transport.send_to_sync.side_effect = _server_error(
            _RCPT + "Greylisted"
        )

        with self.assertRaises(SendDeferred):
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertTrue(load_queued_outbound_message(queue_id).retry_pending)

    def test_server_timeout_is_marked_for_retry(self) -> None:
        queue_id = self._enqueue()
        self.transport.send_to_sync.side_effect = _timeout_error()

        with self.assertRaises(SendQueued) as ctx:
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(ctx.exception.user_message, MESSAGE_QUEUED)
        self.assertTrue(load_queued_outbound_message(queue_id).retry_pending)

    def test_rejection_ends_the_retries(self) -> None:
        queue_id = self._enqueue()
        set_outbound_retry_pending(queue_id, True)
        self.transport.send_to_sync.side_effect = _server_error(
            _RCPT + "Connection timeout policy"
        )

        with self.assertRaises(SendRejected):
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertFalse(load_queued_outbound_message(queue_id).retry_pending)

    def test_first_postponement_starts_the_clock(self) -> None:
        queue_id = self._enqueue()
        self.transport.send_to_sync.side_effect = _server_error(_RCPT + "Greylisted")

        with mock.patch("post.mail.eds.time.time", return_value=1000.0):
            with self.assertRaises(SendDeferred):
                self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(load_queued_outbound_message(queue_id).postponed_since, 1000.0)

    def test_postponed_within_a_day_keeps_retrying(self) -> None:
        queue_id = self._enqueue()
        set_outbound_postponed_since(queue_id, 1000.0)
        self.transport.send_to_sync.side_effect = _server_error(_RCPT + "Greylisted")

        with mock.patch("post.mail.eds.time.time", return_value=1000.0 + 86_000):
            with self.assertRaises(SendDeferred):
                self.service._deliver_outbound_queue_item_impl(queue_id)

        item = load_queued_outbound_message(queue_id)
        self.assertEqual(item.postponed_since, 1000.0)
        self.assertTrue(item.retry_pending)

    def test_postponed_for_more_than_a_day_is_held(self) -> None:
        queue_id = self._enqueue()
        set_outbound_postponed_since(queue_id, 1000.0)
        set_outbound_retry_pending(queue_id, True)
        self.transport.send_to_sync.side_effect = _server_error(
            _RCPT + "Mailbox full"
        )

        with mock.patch("post.mail.eds.time.time", return_value=1000.0 + 86_400):
            with self.assertRaises(SendRejected) as ctx:
                self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(
            ctx.exception.user_message,
            "The mail server postponed the message to bob@example.test "
            "for more than a day: Mailbox full.",
        )
        self.assertTrue(is_permanent_send_error(ctx.exception))
        item = load_queued_outbound_message(queue_id)
        self.assertFalse(item.retry_pending)
        self.assertIsNone(item.postponed_since)

    def test_timeout_between_postponements_keeps_the_clock(self) -> None:
        queue_id = self._enqueue()
        set_outbound_postponed_since(queue_id, 1000.0)
        self.transport.send_to_sync.side_effect = _timeout_error()

        with self.assertRaises(SendQueued):
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(load_queued_outbound_message(queue_id).postponed_since, 1000.0)

    def test_rejection_resets_the_clock(self) -> None:
        queue_id = self._enqueue()
        set_outbound_postponed_since(queue_id, 1000.0)
        self.transport.send_to_sync.side_effect = _server_error(_RCPT + "No such user")

        with self.assertRaises(SendRejected):
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertIsNone(load_queued_outbound_message(queue_id).postponed_since)

    def test_held_after_a_day_in_the_outbox_flush(self) -> None:
        queue_id = self._enqueue()
        set_outbound_postponed_since(queue_id, 1000.0)
        self.transport.send_to_sync.side_effect = _server_error(_RCPT + "Greylisted")

        with mock.patch("post.mail.eds.time.time", return_value=1000.0 + 90_000):
            result = self.service._flush_send_queue_unlocked()

        self.assertEqual(result.parked_count, 1)
        self.assertIn("for more than a day: Greylisted", result.error_message)

    def test_postponed_message_does_not_block_the_next_one(self) -> None:
        self._enqueue("first")
        self._enqueue("second")
        self.transport.send_to_sync.side_effect = _server_error(
            _RCPT + "Greylisted"
        )

        result = self.service._flush_send_queue_unlocked()

        self.assertEqual(self.transport.send_to_sync.call_count, 2)
        self.assertEqual(result.parked_count, 0)
        self.assertIsNone(result.error_message)

    def test_retry_pass_attempts_only_items_waiting_for_retry(self) -> None:
        self._enqueue("not waiting")
        waiting = self._enqueue("waiting")
        set_outbound_retry_pending(waiting, True)
        self.transport.send_to_sync.side_effect = _timeout_error()

        self.service._flush_send_queue_unlocked(retry_only=True)

        self.transport.send_to_sync.assert_called_once()


class RetryScheduleTests(_OutboxCase):
    def test_message_waits_while_its_account_is_turned_off(self) -> None:
        queue_id = self._enqueue()
        service = MailService(registry=mock.Mock())
        service.account_is_turned_off = mock.Mock(return_value=True)

        result = service._flush_send_queue_unlocked()

        self.assertEqual((result.sent, result.parked_count), (0, 0))
        message = load_queued_outbound_message(queue_id)
        self.assertIsNone(message.send_error)
        # The timed retry sends it once the account is on again.
        self.assertTrue(is_outbound_due_for_retry(message))

    def test_timed_retry_skips_an_account_that_is_turned_off(self) -> None:
        set_outbound_retry_pending(self._enqueue(), True)
        service = MailService(registry=mock.Mock())
        service.account_may_contact_server = mock.Mock(return_value=True)
        service._camel_helper_call = mock.Mock(return_value={})
        service.account_is_turned_off = mock.Mock(return_value=True)

        service._flush_send_queue_via_helpers(force=False, retry_only=True)
        service._camel_helper_call.assert_not_called()

        service.account_is_turned_off.return_value = False
        service._flush_send_queue_via_helpers(force=False, retry_only=True)
        service._camel_helper_call.assert_called_once()

    def test_startup_reminder_mentions_mail_of_a_turned_off_account(self) -> None:
        self._enqueue()
        toast = self._patch("post.window.show_error_toast")
        window = mock.Mock(_parked_startup_reminded=False)
        window._mail.account_is_turned_off.return_value = True
        window._mail.account_labels.return_value = "me@example.com"
        window._parked_reason = lambda item: MainWindow._parked_reason(window, item)

        MainWindow._on_send_queue_flushed(window, FlushSendQueueResult(sent=0))

        text = toast.call_args.args[1]
        self.assertIn("Outbox for me@example.com. The account is turned off.", text)
        self.assertIn("Post will send your mail when you turn it on", text)

    def test_helper_failure_names_the_account(self) -> None:
        self._enqueue()
        service = MailService(registry=mock.Mock())
        service.account_may_contact_server = mock.Mock(return_value=True)
        service.account_label = mock.Mock(return_value="me@example.com")
        for error_type, expected in (
            ("SentCopyNotFiled", "still in Outbox for me@example.com."),
            ("RuntimeError", "me@example.com: "),
        ):
            with self.subTest(error_type):
                service._camel_helper_call = mock.Mock(
                    side_effect=CamelHelperError("failed", error_type=error_type)
                )
                result = service._flush_send_queue_via_helpers(force=True)
                self.assertIn(expected, result.error_message or "")

    def test_held_items_are_not_retried(self) -> None:
        queue_id = self._enqueue()
        set_outbound_retry_pending(queue_id, True)
        self.assertTrue(
            is_outbound_due_for_retry(load_queued_outbound_message(queue_id))
        )

        park_outbound_message(queue_id, "no")

        self.assertFalse(
            is_outbound_due_for_retry(load_queued_outbound_message(queue_id))
        )

    def test_helper_flush_skips_accounts_with_nothing_to_retry(self) -> None:
        self._enqueue()
        service = MailService(registry=mock.Mock())
        service._camel_helper_call = mock.Mock()

        service._flush_send_queue_via_helpers(force=False, retry_only=True)

        service._camel_helper_call.assert_not_called()

    def test_helper_flush_passes_retry_only(self) -> None:
        set_outbound_retry_pending(self._enqueue(), True)
        service = MailService(registry=mock.Mock())
        service.account_may_contact_server = mock.Mock(return_value=True)
        service._camel_helper_call = mock.Mock(return_value={})

        service._flush_send_queue_via_helpers(force=False, retry_only=True)

        self.assertEqual(
            service._camel_helper_call.call_args.args[3],
            {"force": False, "retry_only": True},
        )

    def _tick(self, *, network: bool, closing: bool = False):
        window = mock.Mock(_is_closing=closing, _network_available=network)
        return window, MainWindow._on_outbox_retry_tick(window)

    def test_timer_retries_while_the_network_is_available(self) -> None:
        set_outbound_retry_pending(self._enqueue(), True)

        window, repeat = self._tick(network=True)

        self.assertTrue(repeat)
        window._flush_send_queue_idle.assert_called_once_with(retry_only=True)

    def test_timer_waits_while_offline_or_idle(self) -> None:
        queue_id = self._enqueue()
        window, _repeat = self._tick(network=True)
        window._flush_send_queue_idle.assert_not_called()

        set_outbound_retry_pending(queue_id, True)
        window, repeat = self._tick(network=False)

        self.assertTrue(repeat)
        window._flush_send_queue_idle.assert_not_called()

    def test_timer_stops_when_closing(self) -> None:
        _window, repeat = self._tick(network=True, closing=True)

        self.assertFalse(repeat)


class NoticeTests(_OutboxCase):
    def setUp(self) -> None:
        super().setUp()
        self._patch("post.mail.send_delay.GLib.idle_add", side_effect=_run_idle_add)
        self._patch("post.compose_window.GLib.idle_add", side_effect=_run_idle_add)
        self.mail = mock.Mock()
        self.mail.account_label.return_value = "me@example.com"
        self.errors: list[str] = []
        self.notices: list[str] = []
        self.scheduler = OutboundSendDelayScheduler(
            self.mail,
            on_send_error=self.errors.append,
            on_send_queued=self.notices.append,
        )

    def test_delayed_send_says_the_message_is_in_outbox(self) -> None:
        self.mail.deliver_outbound_queue_item.side_effect = SendQueued(MESSAGE_QUEUED)

        self.scheduler._deliver_worker(self._enqueue())

        self.assertEqual(self.notices, [f"“Hello” (me@example.com): {MESSAGE_QUEUED}"])
        self.assertEqual(self.errors, [])

    def test_delayed_send_shows_why_it_was_postponed(self) -> None:
        self.mail.deliver_outbound_queue_item.side_effect = SendDeferred("Greylisted")

        self.scheduler._deliver_worker(self._enqueue())

        self.assertEqual(self.errors, ["“Hello” (me@example.com): Greylisted"])

    def test_compose_shows_why_a_send_was_postponed(self) -> None:
        self._patch("post.compose_window.get_send_delay_seconds", return_value=0)
        toast = self._patch("post.compose_window.show_error_toast")
        self.mail.deliver_outbound_queue_item.side_effect = SendDeferred("Greylisted")
        self.mail.get_account.return_value = mock.Mock(
            from_name="A", display_label="me@example.com"
        )
        self.mail.submit_interactive = lambda _name, func, /, *a, **k: func(*a, **k)
        set_status = mock.Mock()
        parent = mock.Mock()

        run_outbound_send(
            mail=self.mail,
            parent=parent,
            set_status=set_status,
            on_outbox_changed=None,
            on_draft_saved=None,
            request=OutboundSendRequest(
                account_uid="acct-1",
                to=["bob@example.test"],
                cc=None,
                bcc=None,
                subject="Hello",
                body="Body",
            ),
        )

        toast.assert_called_once_with(
            parent, "“Hello” (me@example.com): Greylisted"
        )
        set_status.assert_called_once_with("Greylisted")

    def test_new_errors_cross_the_helper_boundary(self) -> None:
        for error_class in (SendDeferred, SendRejected):
            with self.subTest(error_class.__name__):
                from post.mail.camel_runtime import CamelHelperError

                service = MailService(registry=mock.Mock())
                raised = CamelHelperError(
                    f"{error_class.__name__}: why",
                    error_type=error_class.__name__,
                )
                with self.assertRaises(SendError) as ctx:
                    service._reraise_helper_delivery_error(raised)
                self.assertIs(type(ctx.exception), error_class)


if __name__ == "__main__":
    unittest.main()
