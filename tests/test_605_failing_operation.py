# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""One permanently failing queued action must not block the queue (#605)."""

from __future__ import annotations

import tempfile
import time
import unittest
from unittest import mock

from post.mail.eds import MailService
from post.mail.operation_queue import (
    MAX_OPERATION_ATTEMPTS,
    QueuedOperation,
    enqueue_operation,
    list_queued_operations,
)


def _op(op_type: str, uid: str, queued_at: float, **extra) -> QueuedOperation:
    return QueuedOperation(
        op_type=op_type,  # type: ignore[arg-type]
        account_uid="acct-1",
        folder_name="INBOX",
        message_uids=[uid],
        queued_at=queued_at,
        **extra,
    )


class QueuedOperationAttempts(unittest.TestCase):
    def test_old_file_without_attempts_loads_as_zero(self) -> None:
        op = QueuedOperation.from_dict(
            {
                "op_type": "set_seen",
                "account_uid": "a",
                "folder_name": "INBOX",
                "message_uids": ["1"],
                "seen": True,
            }
        )
        self.assertEqual(op.attempts, 0)

    def test_attempts_round_trip(self) -> None:
        op = QueuedOperation(
            op_type="archive",
            account_uid="a",
            folder_name="INBOX",
            message_uids=["1"],
            attempts=2,
        )
        self.assertEqual(QueuedOperation.from_dict(op.to_dict()).attempts, 2)


class FailingOperationDoesNotBlock(unittest.TestCase):
    def setUp(self) -> None:
        self._ops = tempfile.TemporaryDirectory()
        self._patch = mock.patch(
            "post.mail.operation_queue.operations_dir",
            return_value=self._ops.name,
        )
        self._patch.start()
        self.addCleanup(self._ops.cleanup)
        self.addCleanup(self._patch.stop)
        self.service = MailService(registry=mock.Mock())
        self.service._flushing_queue_ids = set()
        self.service.get_account_connect_health = (  # type: ignore[method-assign]
            lambda _uid: "ok"
        )
        self.executed: list[str] = []
        now = time.time()
        # Oldest: a move into a folder that no longer exists.
        enqueue_operation(
            _op("move_to_folder", "1", now - 10, destination_folder="Gone")
        )
        enqueue_operation(_op("set_seen", "2", now - 5, seen=True))
        enqueue_operation(_op("archive", "3", now))

    def _execute(self, operation: QueuedOperation) -> dict:
        if operation.op_type == "move_to_folder":
            raise RuntimeError("folder does not exist")
        self.executed.append(operation.op_type)
        return {}

    def _flush(self) -> dict:
        with mock.patch.object(
            self.service,
            "_execute_queued_operation_unlocked",
            side_effect=self._execute,
        ):
            return self.service._flush_operation_queue_unlocked("acct-1")

    def _types(self) -> list[str]:
        return [op.op_type for _qid, op in list_queued_operations()]

    def test_later_operations_still_run_and_failure_is_counted(self) -> None:
        result = self._flush()
        self.assertEqual(self.executed, ["set_seen", "archive"])
        self.assertEqual(result["flushed"], 2)
        self.assertEqual(self._types(), ["move_to_folder"])
        self.assertEqual(list_queued_operations()[0][1].attempts, 1)
        failure = result["hard_failures"][0]
        self.assertFalse(failure["dropped"])

    def test_dropped_with_reason_after_repeated_failures(self) -> None:
        result = {}
        for _ in range(MAX_OPERATION_ATTEMPTS):
            result = self._flush()
        self.assertEqual(self._types(), [])
        failure = result["hard_failures"][0]
        self.assertTrue(failure["dropped"])
        self.assertIn("gave up", failure["error"])
        self.assertIn("folder does not exist", failure["error"])

    def test_network_failure_is_not_counted(self) -> None:
        with (
            mock.patch.object(
                self.service,
                "_execute_queued_operation_unlocked",
                side_effect=OSError("offline"),
            ),
            mock.patch(
                "post.mail.eds.is_queueable_network_error", return_value=True
            ),
        ):
            for _ in range(MAX_OPERATION_ATTEMPTS + 2):
                self.service._flush_operation_queue_unlocked("acct-1")
        self.assertEqual(len(self._types()), 3)
        self.assertTrue(
            all(op.attempts == 0 for _qid, op in list_queued_operations())
        )

    def test_many_failures_in_one_pass_end_the_pass(self) -> None:
        with mock.patch.object(
            self.service,
            "_execute_queued_operation_unlocked",
            side_effect=RuntimeError("server down"),
        ) as execute:
            result = self.service._flush_operation_queue_unlocked("acct-1")
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(len(result["hard_failures"]), 2)
        self.assertEqual(len(self._types()), 3)


if __name__ == "__main__":
    unittest.main()
