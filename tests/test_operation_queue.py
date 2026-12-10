# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from post.mail.operation_queue import (
    QueuedOperation,
    count_queued_operations,
    enqueue_operation,
    format_queued_operation_status,
    list_queued_operations,
    offline_queue_status_text,
    operation_action_label,
    operations_dir,
    remove_queued_operation,
)


class OperationQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._dir_patch = mock.patch(
            "post.mail.operation_queue.operations_dir",
            return_value=self._tmpdir.name,
        )
        self._dir_patch.start()

    def tearDown(self) -> None:
        self._dir_patch.stop()
        self._tmpdir.cleanup()

    def test_enqueue_and_list(self) -> None:
        queue_id = enqueue_operation(
            QueuedOperation(
                op_type="move_to_trash",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["1", "2"],
            )
        )
        self.assertTrue(queue_id)
        items = list_queued_operations()
        self.assertEqual(len(items), 1)
        loaded_id, loaded = items[0]
        self.assertEqual(loaded_id, queue_id)
        self.assertEqual(loaded.op_type, "move_to_trash")
        self.assertEqual(loaded.message_uids, ["1", "2"])
        self.assertEqual(count_queued_operations(), 1)

    def test_remove_operation(self) -> None:
        queue_id = enqueue_operation(
            QueuedOperation(
                op_type="set_seen",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["1"],
                seen=True,
            )
        )
        remove_queued_operation(queue_id)
        self.assertEqual(list_queued_operations(), [])
        self.assertEqual(count_queued_operations(), 0)

    def test_offline_queue_status_text(self) -> None:
        self.assertEqual(
            offline_queue_status_text(
                send_queued_count=0,
                operation_queued_count=0,
            ),
            "Offline",
        )
        self.assertEqual(
            offline_queue_status_text(
                send_queued_count=1,
                operation_queued_count=2,
            ),
            "Offline · 1 message queued · 2 actions queued",
        )

    def test_persists_json_payload(self) -> None:
        enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["9"],
            )
        )
        path = os.path.join(self._tmpdir.name, os.listdir(self._tmpdir.name)[0])
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["op_type"], "archive")
        self.assertEqual(payload["message_uids"], ["9"])

    def test_coalesce_merges_same_key_uids(self) -> None:
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        first = coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["1"],
            )
        )
        second = coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["2", "1"],
            )
        )
        self.assertEqual(first, second)
        items = list_queued_operations()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][1].message_uids, ["1", "2"])

    def test_coalesce_skips_in_flight_ids(self) -> None:
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        first = coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["1"],
            )
        )
        second = coalesce_or_enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["2"],
            ),
            skip_ids={first},
        )
        self.assertNotEqual(first, second)
        self.assertEqual(count_queued_operations(), 2)

    @staticmethod
    def _seen_op(seen: bool, uids: list[str], folder: str = "INBOX") -> QueuedOperation:
        return QueuedOperation(
            op_type="set_seen",
            account_uid="acct-1",
            folder_name=folder,
            message_uids=uids,
            seen=seen,
        )

    def test_coalesce_keeps_read_unread_read_in_order(self) -> None:
        """Merging across an opposite op would end with the message unread (#605)."""
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        coalesce_or_enqueue_operation(self._seen_op(True, ["1"]))
        coalesce_or_enqueue_operation(self._seen_op(False, ["1"]))
        coalesce_or_enqueue_operation(self._seen_op(True, ["1"]))

        steps = [(op.seen, op.message_uids) for _id, op in list_queued_operations()]
        self.assertEqual(steps, [(True, ["1"]), (False, ["1"]), (True, ["1"])])

    def test_coalesce_still_merges_when_the_newer_op_is_for_other_messages(
        self,
    ) -> None:
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        first = coalesce_or_enqueue_operation(self._seen_op(True, ["1"]))
        coalesce_or_enqueue_operation(self._seen_op(False, ["2"]))
        merged = coalesce_or_enqueue_operation(self._seen_op(True, ["3"]))

        self.assertEqual(first, merged)
        steps = [(op.seen, op.message_uids) for _id, op in list_queued_operations()]
        self.assertEqual(steps, [(True, ["1", "3"]), (False, ["2"])])

    def test_coalesce_still_merges_when_the_newer_op_is_in_another_folder(
        self,
    ) -> None:
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        first = coalesce_or_enqueue_operation(self._seen_op(True, ["1"]))
        coalesce_or_enqueue_operation(self._seen_op(False, ["1"], folder="Archive"))
        merged = coalesce_or_enqueue_operation(self._seen_op(True, ["2"]))

        self.assertEqual(first, merged)

    def test_coalesce_does_not_pass_an_in_flight_op_on_the_same_message(self) -> None:
        from post.mail.operation_queue import coalesce_or_enqueue_operation

        older = coalesce_or_enqueue_operation(self._seen_op(True, ["1"]))
        in_flight = coalesce_or_enqueue_operation(self._seen_op(False, ["1"]))
        newest = coalesce_or_enqueue_operation(
            self._seen_op(True, ["1"]), skip_ids={in_flight}
        )

        self.assertNotIn(newest, (older, in_flight))
        self.assertEqual(count_queued_operations(), 3)

    def test_remove_uids_from_queued_operations(self) -> None:
        from post.mail.operation_queue import (
            acquire_flush_lease,
            remove_uids_from_queued_operations,
        )

        queue_id = enqueue_operation(
            QueuedOperation(
                op_type="archive",
                account_uid="acct-1",
                folder_name="INBOX",
                message_uids=["1", "2", "3"],
            )
        )
        result = remove_uids_from_queued_operations(
            "acct-1", "INBOX", ["2", "9"]
        )
        self.assertEqual(result["cancelled_uids"], ["2"])
        self.assertEqual(result["in_flight_uids"], [])
        items = list_queued_operations()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][1].message_uids, ["1", "3"])

        acquire_flush_lease(queue_id)
        blocked = remove_uids_from_queued_operations(
            "acct-1", "INBOX", ["1", "3"]
        )
        self.assertEqual(blocked["cancelled_uids"], [])
        self.assertEqual(set(blocked["in_flight_uids"]), {"1", "3"})
        self.assertEqual(
            list_queued_operations()[0][1].message_uids, ["1", "3"]
        )

        from post.mail.operation_queue import release_flush_lease

        release_flush_lease(queue_id)
        emptied = remove_uids_from_queued_operations(
            "acct-1", "INBOX", ["1", "3"]
        )
        self.assertEqual(set(emptied["cancelled_uids"]), {"1", "3"})
        self.assertEqual(list_queued_operations(), [])

    def test_format_queued_operation_status_names_action_and_blocker(self) -> None:
        self.assertEqual(operation_action_label("archive"), "Archive")
        text = format_queued_operation_status(
            account_label="Work",
            op_type="archive",
            folder_name="Inbox",
            message_count=2,
            blocker="syncing with mail server",
        )
        self.assertEqual(
            text,
            "Queued: Archive 2 in Work/Inbox — syncing with mail server",
        )
        self.assertNotIn("when online", text)
