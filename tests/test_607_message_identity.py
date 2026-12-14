# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#607 items 3 and 4: match messages by account, folder and uid, and re-key ID changes."""

from __future__ import annotations

import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post.mail.message_id import annotate_message_id, format_message_id
from post.reader_window import ReaderWindow
from post.window import MainWindow


def _reader(account_uid: str, folder_name: str, uid: str) -> ReaderWindow:
    window = ReaderWindow.__new__(ReaderWindow)
    window._account = mock.Mock(uid=account_uid)
    window._folder_name = folder_name
    window._message_uid = uid
    window._current_message = {"flags": {}}
    window._reader_pane = mock.Mock()
    window._refresh_flag_toggle_buttons = mock.Mock()
    window.close = mock.Mock()
    return window


def _row(account_uid: str, folder_name: str, uid: str) -> dict:
    return annotate_message_id(
        {"uid": uid, "subject": f"{folder_name}/{uid}", "flags": {}},
        account_uid=account_uid,
        folder_name=folder_name,
    )


class ReaderWindowMatchTests(unittest.TestCase):
    def test_same_uid_in_another_folder_or_account_is_not_this_message(self) -> None:
        reader = _reader("acct-a", "INBOX", "42")
        reader.notify_message_moved("acct-a", "Archive", "42")
        reader.notify_message_moved("acct-b", "INBOX", "42")
        reader.close.assert_not_called()
        reader.notify_flags_updated("acct-a", "Archive", "42", {"seen": True})
        reader._reader_pane.update_message_flags.assert_not_called()

        reader.notify_flags_updated("acct-a", "INBOX", "42", {"seen": True})
        reader._reader_pane.update_message_flags.assert_called_once_with({"seen": True})
        reader.notify_message_moved("acct-a", "INBOX", "42")
        reader.close.assert_called_once()


class MainWindowMatchTests(unittest.TestCase):
    def _window(self) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "INBOX"
        window._current_folder_messages = [_row("acct-a", "INBOX", "42")]
        window._message_list_view = mock.Mock()
        window._update_message_flags_in_folder_cache = mock.Mock()
        window._current_message_uid = None
        window._current_message = None
        window._reader_windows = []
        return window

    def test_reader_flags_for_another_folder_do_not_touch_the_list(self) -> None:
        window = self._window()
        window._on_reader_window_flags_updated("acct-a", "Archive", "42", {"seen": True})
        window._message_list_view.update_message_flags.assert_not_called()

    def test_reader_flags_update_the_matching_row(self) -> None:
        window = self._window()
        window._on_reader_window_flags_updated("acct-a", "INBOX", "42", {"seen": True})
        window._message_list_view.update_message_flags.assert_called_once_with(
            format_message_id("acct-a", "INBOX", "42"), {"seen": True}
        )

    def test_reader_flags_reach_other_reader_windows_of_that_message_only(self) -> None:
        window = self._window()
        same = _reader("acct-a", "INBOX", "42")
        other = _reader("acct-a", "Archive", "42")
        window._reader_windows = [same, other]
        window._on_reader_window_flags_updated("acct-a", "INBOX", "42", {"flagged": True})
        same._reader_pane.update_message_flags.assert_called_once()
        other._reader_pane.update_message_flags.assert_not_called()

    def test_move_closes_only_the_moved_message_reader(self) -> None:
        window = self._window()
        moved = _reader("acct-a", "INBOX", "42")
        other = _reader("acct-a", "Archive", "42")
        window._reader_windows = [moved, other]
        window._notify_reader_windows_message_moved(
            [format_message_id("acct-a", "INBOX", "42")]
        )
        moved.close.assert_called_once()
        other.close.assert_not_called()


class IdChangeReKeysRowTests(unittest.TestCase):
    def test_folder_row_is_re_keyed_and_keeps_its_place(self) -> None:
        window = MainWindow.__new__(MainWindow)
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "Archive"
        rows = [_row("acct-a", "Archive", u) for u in ("A1", "OLD", "A3")]
        window._current_folder_messages = list(rows)
        view = mock.Mock()
        view.get_message.return_value = None
        window._message_list_view = view
        old_key = format_message_id("acct-a", "Archive", "OLD")
        new_key = format_message_id("acct-a", "Archive", "NEW")
        window._current_message_uid = old_key
        window._pending_restore_message_uid = None
        window._context_message_uids = [old_key]

        with mock.patch("post.window.set_active_message_uid"):
            window._remap_folder_message_uids({"OLD": "NEW"})

        upserted = view.upsert_message.call_args
        self.assertEqual(upserted.args[0]["_message_id"], new_key)
        self.assertEqual(upserted.kwargs["replace_uid"], old_key)
        self.assertEqual(window._current_message_uid, new_key)
        self.assertEqual(window._context_message_uids, [new_key])
        self.assertEqual(
            [m["uid"] for m in window._current_folder_messages], ["A1", "NEW", "A3"]
        )
        self.assertEqual(window._current_folder_messages[1]["_message_id"], new_key)


if __name__ == "__main__":
    unittest.main()
