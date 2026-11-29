# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Queued and sent drafts are handled by the account helper (#570)."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from post.mail import camel_helper
from post.mail.camel_runtime import CamelHelperError
from post.mail.draft_queue import (
    QueuedDraft,
    enqueue_draft,
    list_queued_drafts,
    load_queued_draft,
)
from post.mail.eds import MailService


def _queue(account_uid: str, subject: str, existing_uid: str | None = None) -> str:
    return enqueue_draft(
        QueuedDraft(
            account_uid=account_uid,
            drafts_folder_name="Drafts",
            to=["bob@example.com"],
            cc=None,
            bcc=None,
            subject=subject,
            body="Body",
            existing_uid=existing_uid,
        )
    )


def _subjects() -> list[str]:
    return [draft.subject for _queue_id, draft in list_queued_drafts()]


class _DraftQueueCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch(
            "post.mail.draft_queue.draft_queue_dir", return_value=directory.name
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class WindowProcessTests(_DraftQueueCase):
    """With helpers enabled the window process must not open a mail store."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            "post.mail.eds.camel_helpers_enabled", return_value=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = MailService(registry=mock.Mock())
        self.service._get_store_unlocked = mock.Mock(
            side_effect=AssertionError("window process opened a mail store")
        )
        self.service.account_may_contact_server = mock.Mock(return_value=True)
        self.helper = mock.Mock(return_value=1)
        self.service._camel_helper_call = self.helper

    def _called(self) -> list[tuple[str, str]]:
        return [(c.args[0], c.args[1]) for c in self.helper.call_args_list]

    def test_flush_asks_each_account_helper_once(self) -> None:
        _queue("acct-b", "one")
        _queue("acct-a", "two")
        _queue("acct-b", "three")

        self.assertEqual(self.service.flush_draft_queue(), 2)

        self.assertEqual(
            self._called(),
            [
                ("flush_account_draft_queue", "acct-a"),
                ("flush_account_draft_queue", "acct-b"),
            ],
        )

    def test_flush_skips_an_account_that_may_not_connect(self) -> None:
        _queue("acct-a", "one")
        _queue("acct-b", "two")
        self.service.account_may_contact_server = mock.Mock(
            side_effect=lambda uid: uid == "acct-b"
        )

        self.service.flush_draft_queue()

        self.assertEqual(self._called(), [("flush_account_draft_queue", "acct-b")])

    def test_one_failing_helper_does_not_stop_the_next(self) -> None:
        _queue("acct-a", "one")
        _queue("acct-b", "two")
        self.helper.side_effect = [CamelHelperError("boom"), 1]

        with self.assertLogs("post.mail.eds", level="WARNING"):
            self.assertEqual(self.service.flush_draft_queue(), 1)
        self.assertEqual(self.helper.call_count, 2)

    def test_flush_drops_the_cached_drafts_list(self) -> None:
        _queue("acct-a", "one")
        self.service._folder_indexes[("acct-a", "Drafts")] = mock.Mock()

        self.service.flush_draft_queue()

        self.assertNotIn(("acct-a", "Drafts"), self.service._folder_indexes)

    def test_delete_server_draft_goes_to_the_helper(self) -> None:
        self.service._folder_indexes[("acct-a", "Drafts")] = mock.Mock()

        self.service.delete_draft("acct-a", "Drafts", "42")

        self.helper.assert_called_once_with(
            "delete_draft", "acct-a", ["acct-a", "Drafts", "42"]
        )
        self.assertNotIn(("acct-a", "Drafts"), self.service._folder_indexes)

    def test_delete_queued_draft_stays_local(self) -> None:
        queue_id = _queue("acct-a", "one")

        self.service.delete_draft("acct-a", "Drafts", queue_id)

        self.helper.assert_not_called()
        self.assertEqual(_subjects(), [])

    def test_helper_accepts_both_methods(self) -> None:
        for method in ("flush_account_draft_queue", "delete_draft"):
            self.assertIn(method, camel_helper.ALLOWED_METHODS)


class HelperProcessTests(_DraftQueueCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch(
            "post.mail.eds.build_draft_mime_message", return_value=mock.Mock()
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = MailService(registry=mock.Mock())
        self.service._network_available = True
        self.service.get_account = mock.Mock(
            return_value=mock.Mock(
                from_address="user@example.com",
                from_name="User",
                email="user@example.com",
            )
        )
        self.calls = mock.Mock()
        self.calls.append.return_value = "new-uid"
        self.service._append_draft_unlocked = self.calls.append
        self.service._delete_message_unlocked = self.calls.delete

    def _save(self, existing_uid: str | None) -> tuple[str, str]:
        return self.service._save_draft_unlocked(
            "acct-a",
            to=["bob@example.com"],
            cc=None,
            bcc=None,
            subject="Edited",
            body="Body",
            body_html=None,
            in_reply_to=None,
            references=None,
            existing_uid=existing_uid,
            drafts_folder_name="Drafts",
        )

    def _order(self) -> list[str]:
        return [name for name, _args, _kwargs in self.calls.mock_calls]

    def test_flush_uploads_only_that_account(self) -> None:
        _queue("acct-a", "mine")
        _queue("acct-b", "other")

        self.assertEqual(self.service._flush_draft_queue_unlocked("acct-a"), 1)

        self.assertEqual(_subjects(), ["other"])

    def test_one_failed_upload_does_not_block_the_next(self) -> None:
        _queue("acct-a", "bad")
        _queue("acct-a", "good")
        self.calls.append.side_effect = [RuntimeError("rejected"), "new-uid"]

        with self.assertLogs("post.mail.eds", level="ERROR"):
            self.assertEqual(self.service._flush_draft_queue_unlocked("acct-a"), 1)

        self.assertEqual(_subjects(), ["bad"])

    def test_new_copy_is_uploaded_before_the_old_one_is_deleted(self) -> None:
        self.assertEqual(self._save("old-uid"), ("Drafts", "new-uid"))

        self.assertEqual(self._order(), ["append", "delete"])
        self.calls.delete.assert_called_once_with("acct-a", "Drafts", "old-uid")

    def test_rejected_upload_keeps_the_old_draft(self) -> None:
        self.calls.append.side_effect = RuntimeError("rejected")

        with self.assertRaises(RuntimeError):
            self._save("old-uid")

        self.calls.delete.assert_not_called()

    def test_requeued_upload_still_replaces_the_old_draft(self) -> None:
        self.calls.append.side_effect = RuntimeError("operation timed out")

        _folder, queue_id = self._save("old-uid")

        self.calls.delete.assert_not_called()
        self.assertEqual(load_queued_draft(queue_id).existing_uid, "old-uid")

        self.calls.append.side_effect = None
        self.assertEqual(self.service._flush_draft_queue_unlocked("acct-a"), 1)
        self.calls.delete.assert_called_once_with("acct-a", "Drafts", "old-uid")
        self.assertEqual(_subjects(), [])

    def test_editing_a_queued_draft_offline_keeps_what_it_replaces(self) -> None:
        queued = _queue("acct-a", "first", existing_uid="old-uid")
        self.service._network_available = False

        _folder, queue_id = self._save(queued)

        self.assertEqual(queue_id, queued)
        self.assertEqual(load_queued_draft(queue_id).existing_uid, "old-uid")

    def test_saving_a_queued_draft_online_replaces_the_server_copy(self) -> None:
        queued = _queue("acct-a", "first", existing_uid="old-uid")

        self._save(queued)

        self.assertEqual(_subjects(), [])
        self.calls.delete.assert_called_once_with("acct-a", "Drafts", "old-uid")

    def test_failed_online_save_keeps_the_queued_draft(self) -> None:
        queued = _queue("acct-a", "first")
        self.calls.append.side_effect = RuntimeError("rejected")

        with self.assertRaises(RuntimeError):
            self._save(queued)

        self.assertEqual(_subjects(), ["first"])

    def test_failed_delete_keeps_the_new_draft(self) -> None:
        self.calls.delete.side_effect = ValueError("no such message")

        with self.assertLogs("post.mail.eds", level="WARNING"):
            self.assertEqual(self._save("old-uid"), ("Drafts", "new-uid"))

    def test_upload_without_uid_is_not_repeated(self) -> None:
        _queue("acct-a", "once", existing_uid="old-uid")
        self.calls.append.return_value = None

        self.assertEqual(self.service._flush_draft_queue_unlocked("acct-a"), 1)

        self.assertEqual(_subjects(), [])
        self.calls.delete.assert_called_once_with("acct-a", "Drafts", "old-uid")


if __name__ == "__main__":
    unittest.main()
