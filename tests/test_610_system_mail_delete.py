# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Delete on System Mail is permanent and says so (#610)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from post.mail.eds import MailService
from post.window import MainWindow


class SpoolDeleteResultTests(unittest.TestCase):
    def _service(self) -> MailService:
        service = MailService(registry=mock.Mock())
        service.get_account = mock.Mock(  # type: ignore[method-assign]
            return_value=SimpleNamespace(backend="spool")
        )
        return service

    def test_spool_delete_does_not_claim_trash(self) -> None:
        service = self._service()
        folder = mock.Mock()
        folder.get_message_count.return_value = 3
        with (
            mock.patch.object(service, "_open_folder_unlocked", return_value=folder),
            mock.patch.object(service, "_remove_messages_from_cache"),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=1),
            mock.patch("post.mail.eds.camel_uid_to_api", side_effect=lambda u: u),
        ):
            result = service._spool_trash_messages_unlocked("acct", "INBOX", ["1"])
        self.assertEqual(result["moved_uids"], ["1"])
        self.assertTrue(result["permanently_deleted"])
        self.assertFalse(result["destination_folder"])
        self.assertNotIn("Trash", str(result))
        folder.expunge_sync.assert_called_once()

    def test_trash_is_permanent_only_for_spool(self) -> None:
        service = self._service()
        self.assertTrue(service.trash_is_permanent("acct"))
        service.get_account.return_value = SimpleNamespace(backend="imapx")
        self.assertFalse(service.trash_is_permanent("acct"))
        service.get_account.side_effect = ValueError("unknown")
        self.assertFalse(service.trash_is_permanent("acct"))


class WindowPermanentDeleteTests(unittest.TestCase):
    def _window(self, *, permanent: bool) -> MainWindow:
        win = MainWindow.__new__(MainWindow)
        win._mail = mock.Mock()
        win._mail.trash_is_permanent.return_value = permanent
        win._sidebar = mock.Mock()
        win._sidebar.get_move_menu_state.return_value = {"can_trash": True}
        win._sidebar.folder_is_drafts.return_value = False
        win._message_popover = mock.Mock()
        win._message_list_view = mock.Mock()
        win._current_message_uid = None
        win._pending_move_undo = None
        win._undo_move_action = mock.Mock()
        win._undo_toast = None
        win._toast_overlay = mock.Mock()
        win._set_status = mock.Mock()  # type: ignore[method-assign]
        win._refresh_status_display = mock.Mock()  # type: ignore[method-assign]
        win._queued_sync_status = mock.Mock(return_value="queued")  # type: ignore[method-assign]
        win._confirm_permanent_delete = mock.Mock()  # type: ignore[method-assign]
        win._clear_move_undo = mock.Mock()  # type: ignore[method-assign]
        win._message_rows_for_move = mock.Mock(return_value=[])  # type: ignore[method-assign]
        return win

    def _move(self, win: MainWindow, **kwargs) -> None:
        with (
            mock.patch("post.window.dismiss_popover"),
            mock.patch("post.window.GLib"),
        ):
            MainWindow._move_messages(
                win,
                "trash",
                ["1"],
                account_uid="acct",
                folder_name="INBOX",
                **kwargs,
            )

    def test_system_mail_delete_asks_first(self) -> None:
        win = self._window(permanent=True)
        self._move(win)
        win._confirm_permanent_delete.assert_called_once()
        self.assertEqual(win._confirm_permanent_delete.call_args.args[0], 1)
        win._clear_move_undo.assert_not_called()
        win._mail.submit_interactive.assert_not_called()

    def test_confirming_runs_the_delete(self) -> None:
        win = self._window(permanent=True)
        self._move(win)
        proceed = win._confirm_permanent_delete.call_args.args[1]
        with (
            mock.patch("post.window.dismiss_popover"),
            mock.patch("post.window.GLib"),
        ):
            proceed()
        win._confirm_permanent_delete.assert_called_once()
        win._mail.submit_interactive.assert_called_once()
        win._set_status.assert_called_with("Deleting 1 message(s)…")

    def test_other_accounts_are_not_asked(self) -> None:
        win = self._window(permanent=False)
        self._move(win)
        win._confirm_permanent_delete.assert_not_called()
        win._mail.submit_interactive.assert_called_once()

    def test_result_says_deleted_and_offers_no_undo(self) -> None:
        win = self._window(permanent=True)
        MainWindow._finalize_move_status_and_undo(
            win,
            "acct",
            "INBOX",
            "trash",
            ["1"],
            {"moved_uids": ["1"], "permanently_deleted": True},
        )
        win._set_status.assert_called_with("Deleted message")
        win._clear_move_undo.assert_called_once()
        self.assertIsNone(win._pending_move_undo)

    def test_other_accounts_keep_trash_status(self) -> None:
        win = self._window(permanent=False)
        MainWindow._finalize_move_status_and_undo(
            win,
            "acct",
            "INBOX",
            "trash",
            ["1"],
            {"moved_uids": ["1"], "destination_folder": "Trash",
             "destination_uids": ["9"]},
        )
        self.assertIn("Trash", win._set_status.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
