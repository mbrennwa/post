# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A search over an incomplete local view must say so (#621)."""

from __future__ import annotations

import unittest
from contextlib import ExitStack
from unittest import mock

from post.mail import folder_status_cache
from post.mail.eds import MailService
from post.mail.search import MessageSearchQuery, SearchTerm
from post.window import MainWindow


def _query() -> MessageSearchQuery:
    return MessageSearchQuery(terms=(SearchTerm(field="text", value="invoice"),))


class LocalViewIncompleteTests(unittest.TestCase):
    def test_known_total_above_summary_is_incomplete(self) -> None:
        self.assertTrue(
            folder_status_cache.local_view_incomplete("Archive", 1200, 30000)
        )
        self.assertTrue(folder_status_cache.local_view_incomplete("INBOX", 90, 100))

    def test_caught_up_is_complete(self) -> None:
        self.assertFalse(
            folder_status_cache.local_view_incomplete("Archive", 30000, 30000)
        )
        self.assertFalse(folder_status_cache.local_view_incomplete("INBOX", 100, 100))
        self.assertFalse(folder_status_cache.local_view_incomplete("INBOX", 120, 100))

    def test_heavy_folder_tolerates_a_small_gap_from_deleted_mail(self) -> None:
        self.assertFalse(
            folder_status_cache.local_view_incomplete("Archive", 29900, 30000)
        )
        self.assertFalse(folder_status_cache.local_view_incomplete("Trash", 20, 40))

    def test_empty_heavy_folder_with_unknown_total_is_incomplete(self) -> None:
        self.assertTrue(folder_status_cache.local_view_incomplete("Archive", 0, -1))
        self.assertTrue(folder_status_cache.local_view_incomplete("Junk Email", 0, -1))

    def test_unknown_total_is_not_a_warning_otherwise(self) -> None:
        self.assertFalse(folder_status_cache.local_view_incomplete("Archive", 800, -1))
        self.assertFalse(folder_status_cache.local_view_incomplete("INBOX", 0, -1))
        self.assertFalse(folder_status_cache.local_view_incomplete("INBOX", -1, 50))

    def test_message_names_the_folders(self) -> None:
        self.assertEqual(
            folder_status_cache.incomplete_view_message(["Archive"]),
            "Results may be incomplete: Archive has not been fully downloaded",
        )
        text = folder_status_cache.incomplete_view_message(["A", "B", "A"])
        self.assertIn("A, B", text)
        self.assertNotIn("A, B, A", text)
        self.assertIn(
            "5 folders",
            folder_status_cache.incomplete_view_message(list("abcde")),
        )


class HelperSearchWarnsTests(unittest.TestCase):
    def _run(self, helper_result, *, folder="Archive", status=None, tree_total=None):
        service = MailService(registry=mock.Mock())
        notes: list[str] = []
        order: list[str] = []
        completed: list[tuple] = []
        if tree_total is not None:
            service._folder_tree_cache["acct-1"] = [
                {"full_name": folder, "total": tree_total}
            ]
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
            )
            stack.enter_context(
                mock.patch.object(service, "cancel_account_heavy_folder_index")
            )
            stack.enter_context(
                mock.patch.object(
                    service, "_camel_helper_call", return_value=helper_result
                )
            )
            stack.enter_context(
                mock.patch(
                    "post.mail.eds.folder_status_cache.load", return_value=status
                )
            )
            service.start_search_folder_messages(
                "acct-1",
                folder,
                _query(),
                on_incomplete_view=lambda text: (notes.append(text), order.append("note")),
                on_complete=lambda result: (completed.append(result), order.append("done")),
            )
        return notes, order, completed

    def test_empty_archive_summary_is_reported_before_completion(self) -> None:
        # The repro: nothing local, a large Archive on the server.
        notes, order, completed = self._run(([], 0, 0, "local", 0))

        self.assertEqual(
            notes,
            ["Results may be incomplete: Archive has not been fully downloaded"],
        )
        self.assertEqual(order, ["note", "done"])
        self.assertEqual(completed, [([], 0, 0, "local")])

    def test_summary_behind_known_server_total_is_reported(self) -> None:
        notes, _order, _done = self._run(
            ([], 0, 0, "local", 1200), status=(-1, 30000)
        )
        self.assertEqual(len(notes), 1)

    def test_partial_hits_are_kept_and_the_gap_is_reported(self) -> None:
        notes, _order, completed = self._run(
            ([{"uid": "7", "subject": "Invoice"}], 0, 1, "local", 1200),
            status=(-1, 30000),
        )
        self.assertEqual(len(notes), 1)
        self.assertEqual(completed[0][0][0]["uid"], "7")

    def test_fully_downloaded_folder_is_silent(self) -> None:
        notes, _order, _done = self._run(
            ([], 0, 0, "local", 30000), status=(-1, 30000)
        )
        self.assertEqual(notes, [])

    def test_ordinary_folder_behind_the_tree_total_is_reported(self) -> None:
        notes, _order, _done = self._run(
            ([], 0, 0, "local", 40), folder="INBOX", tree_total=100
        )
        self.assertEqual(
            notes,
            ["Results may be incomplete: INBOX has not been fully downloaded"],
        )

    def test_empty_ordinary_folder_is_silent(self) -> None:
        notes, _order, _done = self._run(([], 0, 0, "local", 0), folder="INBOX")
        self.assertEqual(notes, [])

    def test_helper_without_coverage_is_silent(self) -> None:
        notes, _order, _done = self._run(([],), status=(-1, 30000))
        self.assertEqual(notes, [])


class SearchCoverageFromSummaryTests(unittest.TestCase):
    def test_with_coverage_reports_the_local_summary_size(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service, "_open_folder_unlocked", return_value=mock.Mock()
            ),
            mock.patch("post.mail.eds.folder_get_uids", return_value=[]),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=0),
        ):
            result = service._search_folder_messages_unlocked(
                "acct-1", "Archive", _query(), sync=True, with_coverage=True
            )
            plain = service._search_folder_messages_unlocked(
                "acct-1", "Archive", _query(), sync=True
            )

        self.assertEqual(result, ([], 0, 0, "local", 0))
        self.assertEqual(plain, ([], 0, 0, "local"))

    def test_unopenable_folder_counts_as_empty_summary(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(service, "_open_folder_unlocked", return_value=None):
            result = service._search_folder_messages_unlocked(
                "acct-1", "Archive", _query(), sync=False, with_coverage=True
            )
        self.assertEqual(result[4], 0)


class WindowIncompleteNoteTests(unittest.TestCase):
    def _window(self, *, generation=3, query=object()):
        window = mock.Mock()
        window._messages_load_generation = generation
        window._search_query = query
        window._search_incomplete_note = None
        return window

    def test_note_is_kept_for_the_current_search(self) -> None:
        window = self._window()
        MainWindow._on_search_incomplete_view(window, 3, "Results may be incomplete")
        self.assertEqual(window._search_incomplete_note, "Results may be incomplete")

    def test_note_from_a_stale_or_cleared_search_is_ignored(self) -> None:
        stale = self._window(generation=9)
        MainWindow._on_search_incomplete_view(stale, 3, "x")
        self.assertIsNone(stale._search_incomplete_note)
        cleared = self._window(query=None)
        MainWindow._on_search_incomplete_view(cleared, 3, "x")
        self.assertIsNone(cleared._search_incomplete_note)

    def test_note_reaches_the_status_line_only_while_searching(self) -> None:
        window = mock.Mock()
        window._network_available = True
        window._message_sync_in_progress = False
        window._search_incomplete_note = "Results may be incomplete: Archive"
        window._search_query = object()
        self.assertEqual(
            MainWindow._message_load_status_detail(window),
            "Results may be incomplete: Archive",
        )
        window._search_query = None
        self.assertEqual(MainWindow._message_load_status_detail(window), "")


if __name__ == "__main__":
    unittest.main()
