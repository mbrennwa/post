# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Outbox items have one owner at a time; sends cannot run on for ever (#604)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Camel", "1.2")

from gi.repository import Gio, GLib

import post
from post.mail.compose import ComposeAttachment
from post.mail.eds import MailService, send_timeout_seconds
from post.mail.outbox_lock import OUTBOX_ITEM_BUSY, OutboxLock
from post.mail.queue_attachments import (
    MissingQueuedAttachment,
    load_attachment_sidecars,
)
from post.mail.send_errors import (
    TIMEOUT_RETRY_LIMIT,
    AttachmentMissing,
    OutboxItemBusy,
    SendRejected,
    SendTimedOut,
    is_permanent_send_error,
)
from post.mail.send_queue import (
    QueuedOutboundMessage,
    enqueue_outbound_message,
    is_outbound_parked,
    list_queued_outbound_messages,
    load_queued_outbound_message,
    load_queued_attachments,
    remove_queued_outbound_message,
)


def _timeout_error() -> GLib.Error:
    return GLib.Error.new_literal(
        Gio.io_error_quark(), "Socket I/O timed out", Gio.IOErrorEnum.TIMED_OUT
    )


class _OutboxCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.outbox = directory.name
        patcher = mock.patch(
            "post.mail.send_queue.outbox_dir", return_value=directory.name
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _enqueue(
        self,
        subject: str = "Hello",
        account_uid: str = "acct-1",
        attachments: list[ComposeAttachment] | None = None,
    ) -> str:
        return enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid=account_uid,
                to=["bob@example.test"],
                cc=None,
                bcc=None,
                subject=subject,
                body="Body",
            ),
            attachment_payloads=attachments,
        )


class OutboxLockTests(_OutboxCase):
    def test_second_holder_is_refused_until_release(self) -> None:
        first = OutboxLock.try_acquire("item")
        self.assertIsNotNone(first)
        # Even in the same process: the composer and a flush share a process.
        self.assertIsNone(OutboxLock.try_acquire("item"))

        first.release()

        second = OutboxLock.try_acquire("item")
        self.assertIsNotNone(second)
        second.release()

    def test_other_item_is_not_affected(self) -> None:
        with OutboxLock.try_acquire("one"):
            other = OutboxLock.try_acquire("two")
            self.assertIsNotNone(other)
            other.release()

    def test_another_process_sees_the_lock(self) -> None:
        code = (
            "import sys\n"
            "import post.mail.send_queue as q\n"
            "q.outbox_dir = lambda: sys.argv[1]\n"
            "from post.mail.outbox_lock import OutboxLock\n"
            "lock = OutboxLock.try_acquire('item')\n"
            "print('free' if lock else 'busy')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(post.__file__).resolve().parent.parent)

        def child() -> str:
            return subprocess.run(
                [sys.executable, "-c", code, self.outbox],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        lock = OutboxLock.try_acquire("item")
        self.assertEqual(child(), "busy")
        lock.release()
        self.assertEqual(child(), "free")

    def test_lock_file_goes_with_the_item(self) -> None:
        gone = OutboxLock.try_acquire("gone")
        gone.release()
        self.assertFalse(os.path.exists(os.path.join(self.outbox, "gone.lock")))

        queue_id = self._enqueue()
        kept = OutboxLock.try_acquire(queue_id)
        kept.release()
        self.assertTrue(
            os.path.exists(os.path.join(self.outbox, f"{queue_id}.lock"))
        )

    def test_lock_file_is_not_taken_for_a_listing(self) -> None:
        queue_id = self._enqueue()
        OutboxLock.try_acquire(queue_id).release()

        self.assertEqual([i for i, _m in list_queued_outbound_messages()], [queue_id])


class StrictAttachmentTests(_OutboxCase):
    def _attached(self) -> tuple[str, QueuedOutboundMessage]:
        queue_id = self._enqueue(
            attachments=[ComposeAttachment("a.txt", "text/plain", b"data")]
        )
        return queue_id, load_queued_outbound_message(queue_id)

    def test_missing_file_is_reported_when_sending(self) -> None:
        queue_id, queued = self._attached()
        os.unlink(os.path.join(self.outbox, queue_id, "0"))

        with self.assertRaises(MissingQueuedAttachment) as ctx:
            load_queued_attachments(queue_id, queued, strict=True)

        self.assertEqual(ctx.exception.filename, "a.txt")

    def test_missing_file_is_still_skipped_when_opening(self) -> None:
        queue_id, queued = self._attached()
        os.unlink(os.path.join(self.outbox, queue_id, "0"))

        self.assertEqual(load_queued_attachments(queue_id, queued), [])

    def test_present_file_loads_strictly(self) -> None:
        queue_id, queued = self._attached()

        loaded = load_attachment_sidecars(
            self.outbox, queue_id, queued.attachments, strict=True
        )

        self.assertEqual([a.data for a in loaded], [b"data"])


class _FlushCase(_OutboxCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            "post.mail.eds.camel_helpers_enabled", return_value=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)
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
        self.sent = mock.Mock()
        self.service._send_message_unlocked = self.sent


class FlushLockTests(_FlushCase):
    def test_item_held_by_a_composer_is_not_sent(self) -> None:
        queue_id = self._enqueue()
        lock = OutboxLock.try_acquire(queue_id)

        result = self.service._flush_send_queue_unlocked(force=True)

        self.assertEqual(result.sent, 0)
        self.sent.assert_not_called()
        lock.release()
        self.service._flush_send_queue_unlocked(force=True)
        self.sent.assert_called_once()

    def test_item_deleted_after_the_list_was_read_is_not_sent(self) -> None:
        queue_id = self._enqueue()
        stale = list_queued_outbound_messages()
        remove_queued_outbound_message(queue_id)

        with mock.patch(
            "post.mail.eds.list_queued_outbound_messages", return_value=stale
        ):
            result = self.service._flush_send_queue_unlocked(force=True)

        self.assertEqual(result.sent, 0)
        self.sent.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(self.outbox, f"{queue_id}.lock")))

    def test_item_held_since_the_list_was_read_is_not_sent(self) -> None:
        from post.mail.send_queue import park_outbound_message

        queue_id = self._enqueue()
        stale = list_queued_outbound_messages()
        park_outbound_message(queue_id, "Held")

        with mock.patch(
            "post.mail.eds.list_queued_outbound_messages", return_value=stale
        ):
            self.service._flush_send_queue_unlocked()

        self.sent.assert_not_called()

    def test_edited_text_is_what_gets_sent(self) -> None:
        queue_id = self._enqueue("old")
        stale = list_queued_outbound_messages()
        enqueue_outbound_message(
            QueuedOutboundMessage(
                account_uid="acct-1",
                to=["bob@example.test"],
                cc=None,
                bcc=None,
                subject="new",
                body="Body",
            ),
            queue_id=queue_id,
        )

        with mock.patch(
            "post.mail.eds.list_queued_outbound_messages", return_value=stale
        ):
            self.service._flush_send_queue_unlocked(force=True)

        self.assertEqual(self.sent.call_args.kwargs["subject"], "new")

    def test_deliver_refuses_a_busy_item(self) -> None:
        queue_id = self._enqueue()
        lock = OutboxLock.try_acquire(queue_id)

        with self.assertRaises(OutboxItemBusy) as ctx:
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(ctx.exception.user_message, OUTBOX_ITEM_BUSY)
        self.sent.assert_not_called()
        lock.release()

    def test_deliver_trusts_a_caller_that_holds_the_lock(self) -> None:
        queue_id = self._enqueue()
        lock = OutboxLock.try_acquire(queue_id)

        self.service._deliver_outbound_queue_item_impl(queue_id, lock_held=True)

        self.sent.assert_called_once()
        self.assertTrue(lock.held)
        lock.release()


class MissingAttachmentTests(_FlushCase):
    def test_message_without_its_attachment_is_held_not_sent(self) -> None:
        queue_id = self._enqueue(
            attachments=[ComposeAttachment("a.txt", "text/plain", b"data")]
        )
        os.unlink(os.path.join(self.outbox, queue_id, "0"))

        result = self.service._flush_send_queue_unlocked()

        self.sent.assert_not_called()
        self.assertEqual(result.parked_count, 1)
        self.assertIn("a.txt", result.error_message or "")
        queued = load_queued_outbound_message(queue_id)
        self.assertTrue(is_outbound_parked(queued))

    def test_deliver_raises_a_permanent_error(self) -> None:
        queue_id = self._enqueue(
            attachments=[ComposeAttachment("a.txt", "text/plain", b"data")]
        )
        os.unlink(os.path.join(self.outbox, queue_id, "0"))

        with self.assertRaises(AttachmentMissing) as ctx:
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertTrue(is_permanent_send_error(ctx.exception))
        self.sent.assert_not_called()

    def test_message_with_its_attachment_is_sent(self) -> None:
        self._enqueue(
            attachments=[ComposeAttachment("a.txt", "text/plain", b"data")]
        )

        self.service._flush_send_queue_unlocked()

        sent = self.sent.call_args.kwargs["attachments"]
        self.assertEqual([a.data for a in sent], [b"data"])


class TimeoutTests(_FlushCase):
    def setUp(self) -> None:
        super().setUp()
        # Use the real send path, with the transport timing out.
        del self.service._send_message_unlocked
        self.transport.send_to_sync.side_effect = _timeout_error()

    def test_timeout_limit_in_a_row_holds_the_message(self) -> None:
        queue_id = self._enqueue()

        for attempt in range(1, TIMEOUT_RETRY_LIMIT):
            with self.assertRaises(SendTimedOut):
                self.service._deliver_outbound_queue_item_impl(queue_id)
            queued = load_queued_outbound_message(queue_id)
            self.assertEqual(queued.timeout_count, attempt)
            self.assertTrue(queued.retry_pending)

        with self.assertRaises(SendRejected) as ctx:
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertTrue(is_permanent_send_error(ctx.exception))
        queued = load_queued_outbound_message(queue_id)
        self.assertFalse(queued.retry_pending)

    def test_flush_parks_after_the_limit(self) -> None:
        queue_id = self._enqueue()

        for _ in range(TIMEOUT_RETRY_LIMIT):
            result = self.service._flush_send_queue_unlocked()

        self.assertEqual(result.parked_count, 1)
        self.assertTrue(is_outbound_parked(load_queued_outbound_message(queue_id)))
        calls = self.transport.send_to_sync.call_count
        self.service._flush_send_queue_unlocked()
        self.assertEqual(self.transport.send_to_sync.call_count, calls)

    def test_other_failure_ends_the_run_of_timeouts(self) -> None:
        queue_id = self._enqueue()
        with self.assertRaises(SendTimedOut):
            self.service._deliver_outbound_queue_item_impl(queue_id)
        self.transport.send_to_sync.side_effect = GLib.Error.new_literal(
            Gio.io_error_quark(), "boom", Gio.IOErrorEnum.FAILED
        )
        with self.assertRaises(Exception):
            self.service._deliver_outbound_queue_item_impl(queue_id)

        self.assertEqual(load_queued_outbound_message(queue_id).timeout_count, 0)

    def test_a_timed_out_message_does_not_block_the_next_one(self) -> None:
        first = self._enqueue("big")
        second = self._enqueue("small")
        self.transport.send_to_sync.side_effect = [_timeout_error(), (True, False)]
        self.service._append_to_sent_folder_unlocked = mock.Mock(return_value=True)

        result = self.service._flush_send_queue_unlocked()

        self.assertEqual(self.transport.send_to_sync.call_count, 2)
        self.assertEqual(result.sent, 1)
        remaining = [i for i, _m in list_queued_outbound_messages()]
        self.assertEqual(remaining, [first])
        self.assertNotIn(second, remaining)

    def test_two_timeouts_in_a_row_stop_that_account_for_this_pass(self) -> None:
        for name in ("a", "b", "c"):
            self._enqueue(name)

        self.service._flush_send_queue_unlocked()

        self.assertEqual(self.transport.send_to_sync.call_count, 2)

    def test_other_account_still_goes_on(self) -> None:
        self._enqueue("a", "acct-1")
        self._enqueue("b", "acct-1")
        self._enqueue("c", "acct-1")
        self._enqueue("d", "acct-2")

        self.service._flush_send_queue_unlocked()

        self.assertEqual(self.transport.send_to_sync.call_count, 3)


class SendTimeoutSizeTests(unittest.TestCase):
    def test_small_message_gets_the_base_time(self) -> None:
        self.assertAlmostEqual(send_timeout_seconds(0), 60)
        self.assertLess(send_timeout_seconds(10_000), 61)

    def test_large_attachment_gets_more_time(self) -> None:
        self.assertGreater(send_timeout_seconds(20 * 1024 * 1024), 600)

    def test_time_is_capped(self) -> None:
        self.assertEqual(send_timeout_seconds(10**12), 30 * 60)


if __name__ == "__main__":
    unittest.main()
