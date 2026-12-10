# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Saving a reopened draft replaces its row instead of listing it twice (#581)."""

from __future__ import annotations

import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk

from post.compose_window import SavedDraftNotification
from post.mail.message_id import annotate_message_id, message_list_key
from post.message_list_view import VirtualMessageList
from post.window import MainWindow


def _notification(uid: str, previous_uid: str | None) -> SavedDraftNotification:
    return SavedDraftNotification(
        account_uid="acct-a",
        folder_name="Drafts",
        uid=uid,
        previous_uid=previous_uid,
        subject="Re-saved",
        to="b@example.com",
        from_label="me@example.com",
        has_attachments=False,
        sort_date=2.0,
    )


class DraftResaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not Gtk.is_initialized():
            Gtk.init()

    def _window(self, rows: list[dict]) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._suppress_local_draft_sync_reload = mock.Mock()
        window._sidebar = mock.Mock()
        window._current_account = mock.Mock(uid="acct-a")
        window._current_folder = "Drafts"
        window._current_folder_messages = list(rows)
        window._current_message_uid = None
        window._message_list_view = VirtualMessageList()
        window._message_list_view.set_messages(rows, folder_name="Drafts")
        return window

    def _row_count(self, window: MainWindow) -> int:
        return window._message_list_view._store.get_n_items()

    def test_resaving_a_loaded_draft_replaces_its_row(self) -> None:
        row = annotate_message_id(
            {"uid": "42", "subject": "Old", "flags": {"seen": True}},
            account_uid="acct-a",
            folder_name="Drafts",
        )
        window = self._window([row])
        window._current_message_uid = message_list_key(row)

        window._on_draft_saved(_notification("43", "42"))

        self.assertEqual(self._row_count(window), 1)
        view = window._message_list_view
        self.assertIsNone(view.get_message(message_list_key(row)))
        replaced = view.get_message("43")
        assert replaced is not None
        self.assertEqual(replaced["subject"], "Re-saved")
        self.assertTrue(replaced["flags"]["seen"])
        self.assertEqual(window._current_message_uid, "43")

    def test_saving_again_replaces_the_row_the_first_save_made(self) -> None:
        row = annotate_message_id(
            {"uid": "42", "subject": "Old", "flags": {}},
            account_uid="acct-a",
            folder_name="Drafts",
        )
        window = self._window([row])

        window._on_draft_saved(_notification("43", "42"))
        window._on_draft_saved(_notification("44", "43"))

        self.assertEqual(self._row_count(window), 1)
        self.assertIsNotNone(window._message_list_view.get_message("44"))

    def test_saving_a_new_draft_adds_one_row(self) -> None:
        window = self._window([])

        window._on_draft_saved(_notification("7", None))

        self.assertEqual(self._row_count(window), 1)


if __name__ == "__main__":
    unittest.main()
