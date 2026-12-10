# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""List keys are not queue IDs or UIDs: Outbox menu and drag-and-drop (#607)."""

from __future__ import annotations

import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gdk, Gtk

from post.mail.dnd import MessageTransferPayload
from post.mail.message_id import format_message_id
from post.message_list_view import VirtualMessageList
from post.message_transfer import MessageTransfer
from post.window import MainWindow

_OUTBOX = "Post Outbox"


def _outbox_window(queue_id: str) -> MainWindow:
    window = MainWindow.__new__(MainWindow)
    window._current_account = mock.Mock(uid="acct-a")
    window._current_folder = _OUTBOX
    window._current_folder_messages = []
    window._context_message_uids = [format_message_id("acct-a", _OUTBOX, queue_id)]
    window._send_delay_scheduler = mock.Mock()
    window._announce_send_now = mock.Mock()
    window._open_compose_from_outbox = mock.Mock()
    window._move_outbox_to_drafts = mock.Mock()
    return window


class OutboxMenuTests(unittest.TestCase):
    def test_send_now_passes_the_queue_id_not_the_list_key(self) -> None:
        window = _outbox_window("1700000-abc")

        window._on_message_menu_outbox_send_now()

        window._send_delay_scheduler.send_now.assert_called_once_with("1700000-abc")

    def test_edit_passes_the_queue_id(self) -> None:
        window = _outbox_window("1700000-abc")

        window._on_message_menu_outbox_edit()

        window._open_compose_from_outbox.assert_called_once_with("1700000-abc")

    def test_move_to_drafts_passes_the_queue_id(self) -> None:
        window = _outbox_window("1700000-abc")

        window._on_message_menu_outbox_move_drafts()

        window._move_outbox_to_drafts.assert_called_once_with("1700000-abc")

    def test_a_bare_queue_id_still_works(self) -> None:
        window = _outbox_window("1700000-abc")
        window._context_message_uids = ["1700000-abc"]

        window._on_message_menu_outbox_send_now()

        window._send_delay_scheduler.send_now.assert_called_once_with("1700000-abc")


class DragAndDropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not Gtk.is_initialized():
            Gtk.init()

    def test_drag_payload_carries_uids_not_list_keys(self) -> None:
        keys = [
            format_message_id("acct-a", "INBOX", "11"),
            format_message_id("acct-a", "INBOX", "12"),
        ]
        self.assertEqual(
            VirtualMessageList._drag_message_uids(keys, "acct-a", "INBOX"),
            ["11", "12"],
        )

    def test_drag_is_refused_for_rows_of_another_folder(self) -> None:
        keys = [
            format_message_id("acct-a", "INBOX", "11"),
            format_message_id("acct-a", "Archive", "12"),
        ]
        self.assertEqual(
            VirtualMessageList._drag_message_uids(keys, "acct-a", "INBOX"), []
        )

    def test_a_folder_row_accepts_what_the_list_offers(self) -> None:
        """The drop target's formats must match the drag source's (#607)."""
        payload = MessageTransferPayload("acct-a", "INBOX", ("11",))
        provider = Gdk.ContentProvider.new_for_value(MessageTransfer(payload))
        target = Gtk.DropTarget.new(MessageTransfer.__gtype__, Gdk.DragAction.MOVE)

        self.assertTrue(
            provider.ref_formats().match(target.get_formats()),
        )

    def test_the_old_mime_format_target_never_matched(self) -> None:
        provider = Gdk.ContentProvider.new_for_value(
            MessageTransfer(MessageTransferPayload("a", "INBOX", ("1",)))
        )
        mime = Gdk.ContentFormats.new(["application/x-post-message-transfer"])
        self.assertFalse(provider.ref_formats().match(mime))

    def test_folder_row_drop_moves_the_dragged_uids(self) -> None:
        from post.sidebar import MailSidebar

        dropped: list[tuple] = []
        sidebar = MailSidebar.__new__(MailSidebar)
        sidebar._on_messages_dropped = lambda *args: dropped.append(args)
        row = Gtk.ListBoxRow()
        row.account_uid = "acct-a"
        row.folder_name = "Archive"
        sidebar._setup_folder_row_drop(row)
        target = next(
            c for c in row.observe_controllers() if isinstance(c, Gtk.DropTarget)
        )

        payload = MessageTransferPayload("acct-a", "INBOX", ("11", "12"))
        accepted = target.emit("drop", MessageTransfer(payload), 0.0, 0.0)

        self.assertTrue(accepted)
        self.assertEqual(dropped, [("acct-a", "INBOX", "Archive", ["11", "12"])])


class MoveByUidTests(unittest.TestCase):
    def test_move_looks_rows_up_by_list_key_but_moves_uids(self) -> None:
        window = MainWindow.__new__(MainWindow)
        key = format_message_id("acct-a", "INBOX", "11")
        window._message_list_view = mock.Mock()
        window._message_list_view.get_message.side_effect = (
            lambda k: {"uid": "11", "subject": "s"} if k == key else None
        )
        window._current_folder_messages = []
        window._clear_move_undo = mock.Mock()
        window._sidebar = mock.Mock()
        window._mail = mock.Mock()
        window._set_status = mock.Mock()

        window._move_messages_to_folder("acct-a", "INBOX", "Archive", ["11"])

        window._mail.submit_interactive.assert_called_once()
        worker = window._mail.submit_interactive.call_args.args[1]
        with mock.patch("post.window.GLib.idle_add") as idle_add:
            worker()
        args, kwargs = window._mail.move_messages.call_args
        self.assertEqual(args[3], ["11"])
        self.assertEqual([row["uid"] for row in kwargs["message_rows"]], ["11"])
        self.assertEqual(idle_add.call_args.args[4], [key])


if __name__ == "__main__":
    unittest.main()
