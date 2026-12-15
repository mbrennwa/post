# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#609 items 4-7: cancelled and superseded searches, move caches, bulk selection."""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from post.mail.camel_runtime import CamelHelperBusy, CamelHelperError
from post.mail.eds import MailService, SearchCancelled, _FolderMessageIndex
from post.mail.search import MessageSearchQuery, parse_search_query


def _query() -> MessageSearchQuery:
    # Header-only, so each folder is one helper call.
    return parse_search_query("subject:hello")


def _hit(uid: str) -> dict:
    return {"uid": uid, "subject": f"hello {uid}", "date": "2026-12-01T10:00:00"}


class CancelledFolderSearchTests(unittest.TestCase):
    """Item 4: a read that cancels a search must not drop that folder's hits."""

    def test_helper_raises_instead_of_returning_no_matches(self) -> None:
        service = MailService(registry=mock.Mock())

        def cancelled_search(*_args, cancellable, **_kwargs):
            cancellable.cancel()
            return [_hit("1")], 0, "local"

        with mock.patch.object(
            service, "_search_single_folder_index_unlocked", side_effect=cancelled_search
        ):
            with self.assertRaises(SearchCancelled):
                service._search_folder_messages_unlocked(
                    "acct-1", "INBOX", _query(), sync=False
                )

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_cancelled_folder_is_searched_again(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        calls: list[str] = []

        def helper_call(method, account_uid, args, kwargs=None, **_ignored):
            calls.append(args[1])
            if len(calls) == 1:
                raise CamelHelperError("cancelled", error_type="SearchCancelled")
            return [[_hit("7")], 0, 1, "local", 1]

        complete: list = []
        errors: list = []
        with mock.patch.object(service, "_camel_helper_call", side_effect=helper_call), \
                mock.patch.object(service, "cancel_account_heavy_folder_index"), \
                mock.patch.object(service, "_local_view_incomplete", return_value=False):
            service._start_helper_search(
                ["acct-1"],
                _query(),
                folder_name="INBOX",
                on_complete=complete.append,
                on_error=errors.append,
            )
        self.assertEqual(calls, ["INBOX", "INBOX"])
        self.assertEqual(errors, [])
        self.assertEqual([m["uid"] for m in complete[0][0]], ["7"])

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_folder_cancelled_every_time_is_reported_not_empty(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        errors: list = []
        complete: list = []
        with mock.patch.object(
            service,
            "_camel_helper_call",
            side_effect=CamelHelperError("cancelled", error_type="SearchCancelled"),
        ), mock.patch.object(service, "cancel_account_heavy_folder_index"):
            service._start_helper_search(
                ["acct-1"], _query(), folder_name="INBOX",
                on_complete=complete.append, on_error=errors.append,
            )
        self.assertEqual(complete, [])
        self.assertEqual(len(errors), 1)


class SupersededSearchTests(unittest.TestCase):
    """Item 5: an older search stops calling the helpers."""

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_older_search_stops_after_a_newer_one_starts(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        first_call = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def helper_call(method, account_uid, args, kwargs=None, **_ignored):
            calls.append(args[1])
            if len(calls) == 1:
                first_call.set()
                release.wait(5)
            return [[], 0, 0, "local", 0]

        jobs = [("acct-1", name, name) for name in ("A", "B", "C")]
        old_complete: list = []
        with mock.patch.object(service, "_camel_helper_call", side_effect=helper_call), \
                mock.patch.object(service, "cancel_account_heavy_folder_index"), \
                mock.patch.object(service, "_helper_search_folder_jobs", return_value=jobs), \
                mock.patch.object(service, "_local_view_incomplete", return_value=False):
            old = threading.Thread(
                target=service._start_helper_search,
                args=(["acct-1"], _query()),
                kwargs={"on_complete": old_complete.append},
            )
            old.start()
            self.assertTrue(first_call.wait(5))
            # A newer search starts while the old one waits on folder A.
            with service._folder_search_state_lock:
                service._helper_search_generation += 1
            release.set()
            old.join(5)
        self.assertEqual(calls, ["A"])
        self.assertEqual(old_complete, [])


class MoveCacheTests(unittest.TestCase):
    """Item 6: no folder index made of the moved messages alone."""

    def setUp(self) -> None:
        patches = [
            mock.patch("post.mail.folder_index_cache.load", return_value=None),
            mock.patch("post.mail.folder_index_cache.save"),
        ]
        self.saves = patches[1].start()
        patches[0].start()
        for patcher in patches:
            self.addCleanup(patcher.stop)

    def test_move_into_unindexed_folder_creates_no_index(self) -> None:
        service = MailService(registry=mock.Mock())
        counts = service._merge_moved_messages_into_dest_cache_unlocked(
            "acct-1",
            "Archive",
            source_messages=[_hit("1")],
            destination_uids=["d1"],
            moved_count=1,
        )
        self.assertEqual(counts, (-1, -1))
        self.assertNotIn(("acct-1", "Archive"), service._folder_indexes)
        self.saves.assert_not_called()

    def test_move_into_indexed_folder_adds_the_rows(self) -> None:
        service = MailService(registry=mock.Mock())
        service._store_folder_index(
            "acct-1", "Archive", _FolderMessageIndex(messages=[_hit("old")], unread=0, total=1)
        )
        service._merge_moved_messages_into_dest_cache_unlocked(
            "acct-1",
            "Archive",
            source_messages=[_hit("1")],
            destination_uids=["d1"],
            moved_count=1,
        )
        uids = [m["uid"] for m in service._folder_indexes[("acct-1", "Archive")].messages]
        self.assertEqual(sorted(uids), ["d1", "old"])

    def test_undo_into_unindexed_folder_creates_no_index(self) -> None:
        service = MailService(registry=mock.Mock())
        counts = service._merge_restored_messages_into_folder_cache_unlocked(
            "acct-1", "INBOX", [_hit("1")]
        )
        self.assertEqual(counts, (-1, -1))
        self.assertNotIn(("acct-1", "INBOX"), service._folder_indexes)


class BulkSelectionTests(unittest.TestCase):
    """Item 7: bulk Archive never selects from Post's on-disk index."""

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_full_list_waits_for_the_helper(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", return_value=[[_hit("1")], 0, 1, "local"]
        ) as helper_call, mock.patch.object(
            service, "_local_folder_page_while_busy"
        ) as local_page:
            service._helper_folder_messages_for_bulk("acct-1", "INBOX")
        self.assertIsNone(helper_call.call_args.kwargs["wait_timeout"])
        local_page.assert_not_called()

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_local_list_still_falls_back_when_busy(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", side_effect=CamelHelperBusy("busy")
        ), mock.patch.object(
            service,
            "_local_folder_page_while_busy",
            return_value=([_hit("1")], 0, 1, "disk_cache"),
        ), mock.patch.object(service, "preempt_background_op"):
            messages, *_rest = service.get_folder_messages("acct-1", "INBOX", sync=False)
        self.assertEqual([m["uid"] for m in messages], ["1"])


if __name__ == "__main__":
    unittest.main()
