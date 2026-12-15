# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Undo of a move that already reached the server (#592)."""

from __future__ import annotations

import tempfile
import unittest
from typing import Any
from unittest import mock

from post.mail import graph_messages
from post.mail.eds import MailService, _FolderMessageIndex
from post.window import MainWindow

_ROW_A = {
    "uid": "src-a",
    "subject": "Hello",
    "from": "Alice <alice@example.org>",
    "sort_date": 1795798809,  # 2026-11-27T17:00:09Z
    "flags": {"seen": False},
}
_ROW_B = {
    "uid": "src-b",
    "subject": "Report",
    "from": "Bob <bob@example.org>",
    "sort_date": 1795798900,
    "flags": {"seen": True},
}


class FakeGraph:
    """Records Graph calls and answers from a canned folder content."""

    def __init__(self, archive: list[dict[str, Any]]) -> None:
        self.archive = archive
        self.calls: list[tuple[str, str, Any]] = []
        self.moved: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, body: Any) -> dict[str, Any]:
        self.calls.append((method, url, body))
        if method == "GET" and url.startswith("/me/mailFolders/inbox?"):
            return {"id": "inbox-id"}
        if method == "GET" and url.startswith("/me/mailFolders/archive?"):
            return {"id": "archive-id"}
        if method == "GET" and "/messages?" in url:
            from urllib.parse import unquote

            text = unquote(url)
            if (
                "receivedDateTime ge 2026-11-27T17:00:09Z "
                "and receivedDateTime lt 2026-11-27T17:00:10Z" in text
            ):
                return {
                    "value": [
                        item
                        for item in self.archive
                        if item["receivedDateTime"] == "2026-11-27T17:00:09Z"
                    ]
                }
            if "internetMessageId eq '<m1@example.org>'" in text:
                return {
                    "value": [
                        item
                        for item in self.archive
                        if item.get("internetMessageId") == "<m1@example.org>"
                    ]
                }
            return {"value": []}
        if method == "POST" and url.endswith("/move"):
            graph_id = url.split("/me/messages/", 1)[1].rsplit("/move", 1)[0]
            self.moved.append((graph_id, body["destinationId"]))
            return {"id": f"new-{graph_id}"}
        raise AssertionError(f"unexpected Graph call {method} {url}")


def _graph_item(graph_id: str, subject: str, sender: str, received: str) -> dict:
    return {
        "id": graph_id,
        "subject": subject,
        "from": {"emailAddress": {"address": sender}},
        "receivedDateTime": received,
    }


class GraphMessagesTests(unittest.TestCase):
    def test_well_known_folder_resolves_directly(self) -> None:
        graph = FakeGraph([])
        self.assertEqual(graph_messages.resolve_folder_id(graph, "Archive"), "archive-id")

    def test_nested_folder_walks_display_names(self) -> None:
        answers = iter(
            [
                {"value": [{"id": "p1", "displayName": "Projects"}]},
                {"value": [{"id": "c1", "displayName": "Noble's gas"}]},
            ]
        )
        urls: list[str] = []

        def send(method: str, url: str, body: Any) -> dict:
            urls.append(url)
            return next(answers)

        folder_id = graph_messages.resolve_folder_id(send, "Projects/Noble's gas")
        self.assertEqual(folder_id, "c1")
        self.assertIn("/me/mailFolders/p1/childFolders", urls[1])
        self.assertIn("Noble%27%27s", urls[1])  # OData quote escaped

    def test_find_matches_time_subject_and_sender(self) -> None:
        graph = FakeGraph(
            [
                _graph_item("other", "Other", "alice@example.org", "2026-11-27T17:00:09Z"),
                _graph_item("g-a", "Hello", "ALICE@example.org", "2026-11-27T17:00:09Z"),
            ]
        )
        found = graph_messages.find_messages(graph, "archive-id", [_ROW_A, _ROW_B])
        self.assertEqual(found, {0: "g-a"})

    def test_duplicates_map_to_distinct_messages(self) -> None:
        graph = FakeGraph(
            [
                _graph_item("g-1", "Hello", "alice@example.org", "2026-11-27T17:00:09Z"),
                _graph_item("g-2", "Hello", "alice@example.org", "2026-11-27T17:00:09Z"),
            ]
        )
        second = dict(_ROW_A, uid="src-a2")
        found = graph_messages.find_messages(graph, "archive-id", [_ROW_A, second])
        self.assertEqual(found, {0: "g-1", 1: "g-2"})

    def test_message_id_is_preferred_when_known(self) -> None:
        item = _graph_item("g-m", "Changed", "x@example.org", "2020-01-01T00:00:00Z")
        item["internetMessageId"] = "<m1@example.org>"
        graph = FakeGraph([item])
        row = dict(_ROW_B, message_id="<m1@example.org>")
        found = graph_messages.find_messages(graph, "archive-id", [row])
        self.assertEqual(found, {0: "g-m"})

    def test_move_returns_new_id(self) -> None:
        graph = FakeGraph([])
        self.assertEqual(
            graph_messages.move_message(graph, "g-a", "inbox-id"), "new-g-a"
        )
        self.assertEqual(graph.moved, [("g-a", "inbox-id")])


class _CacheDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        patches = [
            mock.patch(
                "post.mail.operation_queue.operations_dir",
                return_value=self._tmp.name + "/ops",
            ),
            mock.patch(
                "post.mail.pending_removals.pending_removals_dir",
                return_value=self._tmp.name + "/pending",
            ),
            mock.patch("post.mail.folder_index_cache.save"),
            mock.patch("post.mail.folder_index_cache.load", return_value=None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self._tmp.cleanup)


class LocalFirstCapturesRowsTests(_CacheDirTestCase):
    def test_caller_rows_used_without_any_folder_index(self) -> None:
        """Helpers on: the UI process has no folder index (Gmail, 2026-12-04)."""
        service = MailService(registry=mock.Mock())
        self.assertNotIn(("acct-1", "INBOX"), service._folder_indexes)
        with mock.patch.object(service, "_kick_local_apply_and_flush"):
            result = service._local_first_transfer(
                "acct-1",
                "INBOX",
                ["src-a", "src-b"],
                op_type="archive",
                destination_folder=None,
                message_rows=[dict(_ROW_B), dict(_ROW_A)],
            )
        self.assertEqual(
            [row["uid"] for row in result["moved_messages"]], ["src-a", "src-b"]
        )

    def test_archive_messages_passes_rows_through(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True),
            mock.patch.object(service, "_kick_local_apply_and_flush"),
        ):
            result = service.archive_messages(
                "acct-1", "INBOX", ["src-a"], message_rows=[dict(_ROW_A)]
            )
        self.assertEqual(result["moved_messages"][0]["subject"], "Hello")

    def test_bulk_archive_passes_listing_rows(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True),
            mock.patch.object(
                service,
                "_helper_folder_messages_for_bulk",
                return_value=([dict(_ROW_A), dict(_ROW_B)], 1, 2),
            ),
            mock.patch.object(service, "_kick_local_apply_and_flush"),
        ):
            result = service.archive_all_messages("acct-1", "INBOX")
        self.assertEqual(
            [row["uid"] for row in result["moved_messages"]], ["src-a", "src-b"]
        )

    def test_queued_result_carries_moved_rows(self) -> None:
        service = MailService(registry=mock.Mock())
        service._store_folder_index(
            "acct-1",
            "Inbox",
            _FolderMessageIndex(messages=[dict(_ROW_A), dict(_ROW_B)], unread=1, total=2),
        )
        with mock.patch.object(service, "_kick_local_apply_and_flush"):
            result = service._local_first_transfer(
                "acct-1",
                "Inbox",
                ["src-b", "src-a"],
                op_type="archive",
                destination_folder=None,
            )
        self.assertEqual(
            [row["uid"] for row in result["moved_messages"]], ["src-b", "src-a"]
        )
        self.assertEqual(result["moved_messages"][1]["subject"], "Hello")


class GraphRestoreTests(_CacheDirTestCase):
    def test_restore_moves_back_and_reinserts_rows(self) -> None:
        service = MailService(registry=mock.Mock())
        service._store_folder_index(
            "acct-1",
            "Inbox",
            _FolderMessageIndex(
                messages=[{"uid": "inbox-old", "subject": "Older"}], unread=0, total=1
            ),
        )
        service._store_folder_index(
            "acct-1",
            "Archive",
            _FolderMessageIndex(
                messages=[{"uid": "g-a", "subject": "Hello"}], unread=5, total=100
            ),
        )
        graph = FakeGraph(
            [_graph_item("g-a", "Hello", "alice@example.org", "2026-11-27T17:00:09Z")]
        )
        with (
            mock.patch.object(
                service, "_get_oauth2_access_token_for_account_unlocked",
                return_value="token",
            ),
            mock.patch.object(
                service, "_transfer_backend_unlocked", return_value="microsoft365"
            ),
            mock.patch(
                "post.mail.graph_messages.make_graph_sender", return_value=graph
            ),
            mock.patch.object(service, "_require_folder_unlocked"),
            mock.patch.object(service, "_refresh_destination_folder_bounded_unlocked"),
        ):
            result = service._restore_moved_messages_unlocked(
                "acct-1", "Inbox", "Archive", [dict(_ROW_A), dict(_ROW_B)]
            )
        self.assertEqual(graph.moved, [("g-a", "inbox-id")])
        self.assertEqual(result["restored_count"], 1)
        self.assertEqual(result["missing_count"], 1)
        self.assertEqual(result["destination_folder"], "Inbox")
        self.assertEqual(result["destination_uids"], ["new-g-a"])
        inbox = service._folder_indexes[("acct-1", "Inbox")]
        self.assertEqual(
            [row["uid"] for row in inbox.messages], ["new-g-a", "inbox-old"]
        )
        archive = service._folder_indexes[("acct-1", "Archive")]
        self.assertEqual(archive.messages, [])
        self.assertEqual((archive.unread, archive.total), (4, 99))

    def test_no_token_is_an_error(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service, "_get_oauth2_access_token_for_account_unlocked",
                return_value=None,
            ),
            mock.patch.object(
                service, "_transfer_backend_unlocked", return_value="microsoft365"
            ),
        ):
            with self.assertRaises(RuntimeError):
                service._restore_moved_messages_unlocked(
                    "acct-1", "Inbox", "Archive", [dict(_ROW_A)]
                )


class WindowUndoAfterFlushTests(unittest.TestCase):
    """The undo worker with the mail service mocked; runs synchronously."""

    def _window(self) -> MainWindow:
        win = MainWindow.__new__(MainWindow)
        win._pending_move_undo = None
        win._undo_toast = None
        win._undo_move_action = mock.Mock()
        win._toast_overlay = mock.Mock()
        win._sidebar = mock.Mock()
        win._set_status = mock.Mock()  # type: ignore[method-assign]
        win._current_account = None
        win._current_folder = None
        win._mail = mock.Mock()
        win._mail.submit_interactive.side_effect = lambda _name, fn: fn()
        win._on_move_undo_finished = mock.Mock()  # type: ignore[method-assign]
        win._on_move_undo_awaiting_flush = mock.Mock()  # type: ignore[method-assign]
        return win

    def _undo(self, **overrides: Any) -> dict:
        undo = {
            "account_uid": "acct-1",
            "source_folder": "Inbox",
            "source_uids": ["src-a", "src-b"],
            "dest_folder": "Archive",
            "dest_uids": [],
            "op_type": "archive",
            "awaiting_flush": False,
            "moved_messages": [dict(_ROW_A), dict(_ROW_B)],
        }
        undo.update(overrides)
        return undo

    def _run(self, win: MainWindow, undo: dict) -> None:
        with mock.patch("post.window.GLib.idle_add", side_effect=lambda fn, *a: fn(*a)):
            MainWindow._undo_message_move(win, undo)

    def test_flushed_without_dest_uids_restores_by_rows(self) -> None:
        """The 2026-12-04 case: op flushed, flush event not seen yet."""
        win = self._window()
        win._mail.cancel_queued_transfers.return_value = {
            "cancelled_uids": [],
            "in_flight_uids": [],
        }
        win._mail.restore_moved_messages.return_value = {
            "restored_count": 2,
            "missing_count": 0,
        }
        self._run(win, self._undo())
        args = win._mail.restore_moved_messages.call_args.args
        self.assertEqual(args[:3], ("acct-1", "Inbox", "Archive"))
        self.assertEqual([row["uid"] for row in args[3]], ["src-a", "src-b"])
        _undo, result, error = win._on_move_undo_finished.call_args.args
        self.assertIsNone(error)
        self.assertEqual(result["restored_count"], 2)

    def test_known_dest_uids_use_the_direct_reverse_move(self) -> None:
        win = self._window()
        win._mail.cancel_queued_transfers.return_value = {
            "cancelled_uids": [],
            "in_flight_uids": [],
        }
        win._mail.move_messages_immediate.return_value = {"moved_uids": ["d1", "d2"]}
        self._run(win, self._undo(dest_uids=["d1", "d2"]))
        win._mail.move_messages_immediate.assert_called_once_with(
            "acct-1", "Archive", "Inbox", ["d1", "d2"]
        )
        win._mail.restore_moved_messages.assert_not_called()

    def test_partly_cancelled_still_restores_the_landed_rest(self) -> None:
        win = self._window()
        win._mail.cancel_queued_transfers.return_value = {
            "cancelled_uids": ["src-a"],
            "in_flight_uids": [],
        }
        win._mail.restore_moved_messages.return_value = {
            "restored_count": 1,
            "missing_count": 0,
        }
        self._run(win, self._undo())
        rows = win._mail.restore_moved_messages.call_args.args[3]
        self.assertEqual([row["uid"] for row in rows], ["src-b"])

    def test_in_flight_waits_with_landed_uids_included(self) -> None:
        win = self._window()
        win._mail.cancel_queued_transfers.return_value = {
            "cancelled_uids": [],
            "in_flight_uids": ["src-b"],
        }
        self._run(win, self._undo())
        args = win._on_move_undo_awaiting_flush.call_args.args
        self.assertEqual(args[1], ["src-b", "src-a"])
        win._mail.restore_moved_messages.assert_not_called()

    def test_nothing_found_reports_an_error(self) -> None:
        win = self._window()
        win._mail.cancel_queued_transfers.return_value = {
            "cancelled_uids": [],
            "in_flight_uids": [],
        }
        win._mail.restore_moved_messages.return_value = {
            "restored_count": 0,
            "missing_count": 2,
        }
        self._run(win, self._undo())
        _undo, result, error = win._on_move_undo_finished.call_args.args
        self.assertIsNone(result)
        self.assertIn("2 messages not found in Archive", str(error))

    def test_awaiting_flush_event_without_dest_uids_still_reverses(self) -> None:
        win = self._window()
        MainWindow._arm_move_undo(
            win,
            account_uid="acct-1",
            source_folder="Inbox",
            dest_folder="Archive",
            dest_uids=[],
            source_uids=["src-a"],
            op_type="archive",
            awaiting_flush=True,
            moved_messages=[dict(_ROW_A)],
        )
        win._run_immediate_reverse_undo = mock.Mock()  # type: ignore[method-assign]
        MainWindow._apply_flush_undo_events(
            win,
            [
                {
                    "account_uid": "acct-1",
                    "source_folder": "Inbox",
                    "moved_uids": ["src-a"],
                    "destination_folder": "Archive",
                    "destination_uids": [],
                    "op_type": "archive",
                }
            ],
        )
        win._run_immediate_reverse_undo.assert_called_once()
        undo = win._run_immediate_reverse_undo.call_args.args[0]
        self.assertEqual(undo["moved_messages"][0]["uid"], "src-a")

    def test_rows_for_move_come_from_the_list_view(self) -> None:
        win = MainWindow.__new__(MainWindow)
        win._current_folder_messages = [dict(_ROW_B)]
        win._message_list_view = mock.Mock()
        win._message_list_view.get_message.side_effect = (
            lambda key: dict(_ROW_A, uid="acct-1/INBOX/src-a") if key == "k-a" else None
        )
        rows = MainWindow._message_rows_for_move(
            win, ["k-a", "k-b", "k-missing"], ["src-a", "src-b", "src-x"]
        )
        # Keyed by Camel UID, whatever the list key looked like.
        self.assertEqual([row["uid"] for row in rows], ["src-a", "src-b"])
        self.assertEqual(rows[0]["subject"], "Hello")

    def test_partial_restore_shows_how_many_are_missing(self) -> None:
        win = MainWindow.__new__(MainWindow)
        win._current_account = None
        win._current_folder = None
        win._set_status = mock.Mock()  # type: ignore[method-assign]
        with mock.patch("post.window.show_error_toast") as toast:
            MainWindow._on_move_undo_finished(
                win,
                self._undo(),
                {"restored_count": 1, "missing_count": 1},
                None,
            )
        self.assertIn("1 message not found in Archive", toast.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
