# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#605 item 3: the window and the helpers edit the action queue safely together."""

from __future__ import annotations

import json
import multiprocessing
import os
import tempfile
import time
import unittest
from unittest import mock

from post.mail import operation_queue as queue
from post.mail import pending_removals
from post.mail.operation_queue import (
    QueuedOperation,
    acquire_flush_lease,
    claim_queued_operation,
    coalesce_or_enqueue_operation,
    list_flush_leased_ids,
    list_queued_operations,
    release_flush_leases_for_account,
    remove_queued_operation,
)


def _seen(uid: str, account: str = "acct-1") -> QueuedOperation:
    return QueuedOperation(
        op_type="set_seen",
        account_uid=account,
        folder_name="INBOX",
        message_uids=[uid],
        seen=True,
    )


class _TempQueue(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = self._dir.name
        for target, name in (
            (queue, "operations_dir"),
            (pending_removals, "pending_removals_dir"),
        ):
            path = os.path.join(self.root, name)
            patcher = mock.patch.object(target, name, return_value=path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._dir.cleanup)


class ClaimTests(_TempQueue):
    def test_claim_returns_uids_merged_after_listing(self) -> None:
        queue_id = coalesce_or_enqueue_operation(_seen("1"))
        listed = dict(list_queued_operations())[queue_id]
        # The window merges more UIDs before the helper claims the operation.
        self.assertEqual(coalesce_or_enqueue_operation(_seen("2")), queue_id)

        claimed = claim_queued_operation(queue_id)

        self.assertEqual(listed.message_uids, ["1"])
        self.assertEqual(claimed.message_uids, ["1", "2"])
        self.assertIn(queue_id, list_flush_leased_ids())

    def test_uids_queued_after_the_claim_go_to_a_new_operation(self) -> None:
        queue_id = coalesce_or_enqueue_operation(_seen("1"))
        claim_queued_operation(queue_id)
        other_id = coalesce_or_enqueue_operation(_seen("2"))
        self.assertNotEqual(other_id, queue_id)
        remove_queued_operation(queue_id)  # the flush finished
        remaining = [op.message_uids for _id, op in list_queued_operations()]
        self.assertEqual(remaining, [["2"]])

    def test_claim_of_a_removed_operation_takes_no_lease(self) -> None:
        queue_id = coalesce_or_enqueue_operation(_seen("1"))
        remove_queued_operation(queue_id)
        self.assertIsNone(claim_queued_operation(queue_id))
        self.assertEqual(list_flush_leased_ids(), set())


class LeaseReleaseTests(_TempQueue):
    def test_dead_helper_releases_only_its_own_leases(self) -> None:
        a_id = coalesce_or_enqueue_operation(_seen("1", "acct-a"))
        b_id = coalesce_or_enqueue_operation(_seen("2", "acct-b"))
        claim_queued_operation(a_id)
        claim_queued_operation(b_id)
        acquire_flush_lease("orphan")  # no operation, no account

        released = release_flush_leases_for_account("acct-a")

        self.assertEqual(sorted(released), sorted([a_id, "orphan"]))
        self.assertEqual(list_flush_leased_ids(), {b_id})

    def test_old_lease_without_account_uses_the_operation(self) -> None:
        b_id = coalesce_or_enqueue_operation(_seen("2", "acct-b"))
        with open(queue.flush_lease_path(b_id), "w", encoding="utf-8") as handle:
            handle.write(f"{time.time()}\n")
        self.assertEqual(release_flush_leases_for_account("acct-a"), [])
        self.assertEqual(release_flush_leases_for_account("acct-b"), [b_id])


# -- stress: separate processes, as the window and a helper ---------------

_UIDS_PER_WRITER = 60


def _writer(root: str, writer: int) -> None:
    with mock.patch.object(
        queue, "operations_dir", return_value=os.path.join(root, "operations_dir")
    ):
        for n in range(_UIDS_PER_WRITER):
            coalesce_or_enqueue_operation(_seen(f"w{writer}-{n}"))


def _flusher(root: str, stop_at: float) -> None:
    executed_path = os.path.join(root, "executed.jsonl")
    with mock.patch.object(
        queue, "operations_dir", return_value=os.path.join(root, "operations_dir")
    ), open(executed_path, "a", encoding="utf-8") as executed:
        while time.monotonic() < stop_at:
            for queue_id, _listed in list_queued_operations():
                operation = claim_queued_operation(queue_id)
                if operation is None:
                    continue
                time.sleep(0.001)  # "run" it on the server
                executed.write(json.dumps(operation.message_uids) + "\n")
                executed.flush()
                remove_queued_operation(queue_id)
                break


class StressTests(_TempQueue):
    def test_no_queued_uid_is_lost(self) -> None:
        context = multiprocessing.get_context("fork")
        stop_at = time.monotonic() + 3.0
        flusher = context.Process(target=_flusher, args=(self.root, stop_at))
        writers = [
            context.Process(target=_writer, args=(self.root, n)) for n in range(3)
        ]
        flusher.start()
        for process in writers:
            process.start()
        for process in writers:
            process.join(20)
        flusher.join(20)
        for process in [flusher, *writers]:
            self.assertEqual(process.exitcode, 0)

        executed: list[str] = []
        path = os.path.join(self.root, "executed.jsonl")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    executed.extend(json.loads(line))
        remaining = [
            uid for _id, op in list_queued_operations() for uid in op.message_uids
        ]
        expected = {f"w{w}-{n}" for w in range(3) for n in range(_UIDS_PER_WRITER)}
        self.assertEqual(set(executed) | set(remaining), expected)
        self.assertEqual(len(executed) + len(remaining), len(expected))


class PendingRemovalsLockTests(_TempQueue):
    def test_parallel_notes_are_all_kept(self) -> None:
        context = multiprocessing.get_context("fork")

        def note(start: int) -> None:
            with mock.patch.object(
                pending_removals,
                "pending_removals_dir",
                return_value=os.path.join(self.root, "pending_removals_dir"),
            ):
                for n in range(start, start + 40):
                    pending_removals.note_pending_uids("acct-1", "INBOX", [str(n)])

        processes = [context.Process(target=note, args=(k * 100,)) for k in range(3)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(20)
        self.assertEqual(
            pending_removals.load_pending_uids("acct-1", "INBOX"),
            {str(k * 100 + n) for k in range(3) for n in range(40)},
        )


if __name__ == "__main__":
    unittest.main()
