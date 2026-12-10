# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search snapshot, offline hold and multi-folder undo in the window (#609)."""

from __future__ import annotations

import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post.window import MainWindow


def _rows(*uids: str) -> list[dict]:
    return [{"uid": uid, "subject": f"s{uid}", "flags": {"seen": True}} for uid in uids]


class SearchSnapshotTests(unittest.TestCase):
    def _window(self) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._search_entry_updating = False
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "INBOX"
        window._sidebar = mock.Mock(folder_tree_ready=True)
        window._header_search_entry = mock.Mock()
        window._search_query = None
        window._pre_search_snapshot = None
        window._pre_search_folder = None
        window._current_folder_messages = _rows("1", "2", "3", "4")
        window._message_total = 4
        window._message_list_source = "server"
        window._messages_load_generation = 0
        window._messages_load_expects_search = False
        window._message_popover = None
        window._update_search_scope_ui = mock.Mock()
        window._is_multi_folder_scope = mock.Mock(return_value=False)
        window._load_messages = mock.Mock()
        window._clear_reader = mock.Mock()
        window._on_messages_loaded = mock.Mock()
        window._mail = mock.Mock()
        return window

    def _search(self, window: MainWindow, text: str) -> None:
        window._header_search_entry.get_text.return_value = text
        window._apply_search_from_entry()

    def test_second_search_keeps_the_folder_snapshot(self) -> None:
        window = self._window()
        self._search(window, "a")
        # The list now holds the first search's hits, not the folder.
        window._current_folder_messages = _rows("2")
        window._message_total = 1
        window._message_list_source = "search"

        self._search(window, "ab")
        self._search(window, "")

        args = window._on_messages_loaded.call_args.args
        self.assertEqual([m["uid"] for m in args[3]], ["1", "2", "3", "4"])
        self.assertEqual(args[5], 4)
        self.assertEqual(args[6], "server")


class OfflineHoldAfterRefreshTests(unittest.TestCase):
    def _window(self) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._mail = mock.Mock()
        window._mail.offline_body_sync_is_held.return_value = False
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "INBOX"
        window._current_folder_messages = _rows("1", "2")
        window._message_total = 2
        window._message_list_source = "cache"
        window._message_sync_in_progress = True
        window._message_list_populating = False
        window._messages_load_generation = 0
        window._messages_load_expects_search = False
        window._search_query = None
        window._offline_held_for_load_generation = None
        window._offline_held_account_uid = None
        window._offline_download_status = ""
        window._heavy_index_in_progress = None
        window._pending_sync_folder_refresh = None
        window._refresh_status_display = mock.Mock()
        window._sync_watcher_current_folder = mock.Mock()
        window._is_viewing_folder = mock.Mock(return_value=True)
        window._apply_pending_flag_overlay = mock.Mock(
            side_effect=lambda _a, _f, messages, unread: (messages, unread)
        )
        window._sidebar = mock.Mock()
        window._set_status = mock.Mock()
        window._update_message_status = mock.Mock()
        window._message_stack = mock.Mock()
        window._message_empty_label = mock.Mock()
        window._message_list_view = mock.Mock()
        window._apply_messages_to_list = mock.Mock()
        window._apply_prepended_folder_messages = mock.Mock()
        window._try_restore_selected_message = mock.Mock()
        return window

    def _hold(self, window: MainWindow) -> int:
        window._messages_load_generation += 1
        load_id = window._messages_load_generation
        window._hold_offline_sync_for_folder_work(load_id, "acct-a")
        return load_id

    def _assert_released(self, window: MainWindow) -> None:
        self.assertIsNone(window._offline_held_for_load_generation)
        window._mail.hold_offline_body_sync.assert_called_with(
            False, account_uid="acct-a"
        )

    def test_refresh_that_changes_the_list_releases_the_hold(self) -> None:
        window = self._window()
        load_id = self._hold(window)

        window._on_messages_refreshed(
            load_id, "acct-a", "INBOX", _rows("1", "2", "3", "9"), 4, 4, None
        )

        self._assert_released(window)

    def test_refresh_to_an_empty_list_releases_the_hold(self) -> None:
        window = self._window()
        load_id = self._hold(window)

        window._on_messages_refreshed(load_id, "acct-a", "INBOX", [], 0, 0, None)

        self._assert_released(window)

    def test_refresh_error_releases_the_hold(self) -> None:
        window = self._window()
        load_id = self._hold(window)

        window._on_messages_refreshed(
            load_id, "acct-a", "INBOX", None, -1, -1, RuntimeError("boom")
        )

        self._assert_released(window)

    def test_unchanged_refresh_still_releases_the_hold(self) -> None:
        window = self._window()
        load_id = self._hold(window)

        window._on_messages_refreshed(
            load_id, "acct-a", "INBOX", _rows("1", "2"), 0, 2, None
        )
        window._on_messages_sync_finished(load_id, False)

        self._assert_released(window)


class MultiFolderUndoTests(unittest.TestCase):
    def _window(self) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._undo_toast = None
        window._undo_move_action = mock.Mock()
        window._toast_overlay = mock.Mock()
        window._sidebar = mock.Mock()
        window._sidebar.get_move_menu_state.return_value = {
            "archive_folder": "Archive",
            "trash_folder": "Trash",
        }
        window._set_status = mock.Mock()
        window._refresh_status_display = mock.Mock()
        window._queued_sync_status = mock.Mock(return_value="queued")
        window._show_move_undo_toast = mock.Mock()
        window._undo_message_move = mock.Mock()
        return window

    def _finalize(self, window: MainWindow, folder: str, uids: list[str]) -> None:
        window._finalize_move_status_and_undo(
            "acct-a",
            folder,
            "archive",
            uids,
            {
                "moved_uids": uids,
                "queued": True,
                "destination_uids": [],
                "destination_folder": "Archive",
            },
            status_label=f"Moved {len(uids)}",
        )

    def test_undo_reverses_every_folder_group(self) -> None:
        window = self._window()
        self._finalize(window, "INBOX", ["1", "2"])
        self._finalize(window, "Projects", ["7"])

        self.assertTrue(window._trigger_move_undo())

        undone = {
            (call.args[0]["source_folder"], tuple(call.args[0]["source_uids"]))
            for call in window._undo_message_move.call_args_list
        }
        self.assertEqual(undone, {("INBOX", ("1", "2")), ("Projects", ("7",))})
        self.assertIsNone(window._pending_move_undo)
        self.assertFalse(window._trigger_move_undo())

    def test_a_group_without_uids_keeps_the_other_groups_undo(self) -> None:
        window = self._window()
        self._finalize(window, "INBOX", ["1"])
        window._finalize_move_status_and_undo(
            "acct-a", "Projects", "archive", [], {"moved_uids": []},
            status_label="Moved 0",
        )

        self.assertIsNotNone(window._pending_move_undo)
        self.assertEqual(window._pending_move_undo["source_folder"], "INBOX")

    def test_flush_event_upgrades_the_matching_group(self) -> None:
        window = self._window()
        self._finalize(window, "INBOX", ["1"])
        self._finalize(window, "Projects", ["7"])

        window._apply_flush_undo_events(
            [
                {
                    "account_uid": "acct-a",
                    "source_folder": "Projects",
                    "moved_uids": ["7"],
                    "destination_folder": "Archive",
                    "destination_uids": ["d7"],
                    "op_type": "archive",
                }
            ]
        )

        by_folder = {u["source_folder"]: u for u in window._pending_move_undos}
        self.assertEqual(by_folder["Projects"]["dest_uids"], ["d7"])
        self.assertEqual(by_folder["INBOX"]["dest_uids"], [])

    def test_awaiting_flush_rearms_do_not_overwrite_each_other(self) -> None:
        window = self._window()
        for folder, uid in (("INBOX", "1"), ("Projects", "7")):
            window._on_move_undo_awaiting_flush(
                {
                    "account_uid": "acct-a",
                    "source_folder": folder,
                    "dest_folder": "Archive",
                    "dest_uids": [],
                    "op_type": "archive",
                    "moved_messages": [],
                },
                [uid],
                [],
                {},
            )

        self.assertEqual(
            [u["source_folder"] for u in window._pending_move_undos],
            ["INBOX", "Projects"],
        )


if __name__ == "__main__":
    unittest.main()
