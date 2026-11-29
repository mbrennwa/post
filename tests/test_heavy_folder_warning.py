# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Nonfatal UID discovery failures reach the UI without discarding rows."""

from __future__ import annotations

import unittest
from unittest import mock

from gi.repository import Gio, GLib

from post.mail.eds import (
    HeavyFolderIndexProgress,
    MailService,
    _heavy_progress_from_helper,
)


class HeavyFolderWarningTests(unittest.TestCase):
    def test_discovery_failure_sets_warning_and_does_not_repeat_search(self):
        mail = MailService.__new__(MailService)
        mail._backend_for_account = mock.Mock(return_value="imapx")
        rows = {"1": {"uid": "1"}}
        session = {}
        with (
            mock.patch("post.mail.eds.folder_get_uids", return_value=["1"]),
            mock.patch("post.mail.eds.folder_status_cache.load", return_value=None),
            mock.patch(
                "post.mail.eds.folder_status_cache.status_total_is_trusted",
                return_value=False,
            ),
            mock.patch(
                "post.mail.eds.folder_search_all_uids",
                side_effect=RuntimeError("discovery failed"),
            ) as search,
        ):
            for _ in range(2):
                result = mail._heavy_folder_imap_extra_uids(
                    object(), "acct", "Archive", rows,
                    known_total=1000, session=session, already_tried=False,
                )
                self.assertEqual(result, [])
        search.assert_called_once()
        self.assertEqual(rows, {"1": {"uid": "1"}})
        self.assertEqual(session["uid_search_warning"], "Folder refresh incomplete")

    def test_offline_and_cancelled_discovery_stay_quiet(self):
        errors = [
            RuntimeError("must be working online"),
            GLib.Error.new_literal(
                Gio.io_error_quark(), "Cancelled", Gio.IOErrorEnum.CANCELLED
            ),
        ]
        for error in errors:
            with self.subTest(error=error):
                mail = MailService.__new__(MailService)
                mail._backend_for_account = mock.Mock(return_value="imapx")
                session = {}
                with (
                    mock.patch("post.mail.eds.folder_get_uids", return_value=[]),
                    mock.patch("post.mail.eds.folder_status_cache.load", return_value=None),
                    mock.patch(
                        "post.mail.eds.folder_status_cache.status_total_is_trusted",
                        return_value=False,
                    ),
                    mock.patch("post.mail.eds.folder_search_all_uids", side_effect=error),
                ):
                    mail._heavy_folder_imap_extra_uids(
                        object(), "acct", "Archive", {},
                        known_total=1000, session=session, already_tried=False,
                    )
                self.assertNotIn("uid_search_warning", session)

    def test_warning_survives_helper_transport_once_with_cached_rows(self):
        from post.mail.camel_helper import _dispatch

        mail = MailService.__new__(MailService)
        session = {"uid_search_warning": "Folder refresh incomplete"}
        mail._heavy_index_sessions = {("acct", "Archive"): session}
        rows = [{"uid": "1"}]
        mail._continue_heavy_folder_index_unlocked = mock.Mock(
            side_effect=lambda *args, **kwargs: HeavyFolderIndexProgress(
                rows, 0, 1000, False, cursor={"pending_server_refresh": True}
            )
        )
        with (
            mock.patch("post.mail.eds.camel_helpers_enabled", return_value=False),
            mock.patch("post.mail.eds.run_on_mail_thread", side_effect=lambda fn: fn()),
        ):
            raw = _dispatch(mail, "continue_heavy_folder_index", ["acct", "Archive"], {})
            progress = _heavy_progress_from_helper(raw)
            second = mail.continue_heavy_folder_index("acct", "Archive")
        self.assertEqual(progress.warning, "Folder refresh incomplete")
        self.assertEqual(progress.messages, rows)
        self.assertTrue(progress.cursor["pending_server_refresh"])
        self.assertFalse(progress.done)
        self.assertEqual(second.warning, "")

    def test_ui_toasts_once_and_ignores_stale_progress(self):
        from post.window import MainWindow

        win = MainWindow.__new__(MainWindow)
        win._messages_load_generation = 1
        win._search_query = None
        win._current_account = mock.Mock(uid="acct")
        win._current_folder = "Archive"
        win._mail = mock.Mock()
        win._mail.get_folder_status_totals.return_value = None
        win._heavy_pipeline_id = None
        win._set_status = mock.Mock()
        win._current_folder_messages = [{"uid": "1"}]
        win._message_list_view = mock.Mock()
        win._message_list_view.item_count.return_value = 1
        win._message_list_bound_count = 1
        win._schedule_bind_unbound_heavy_messages = mock.Mock()
        win._apply_folder_messages = mock.Mock()
        progress = HeavyFolderIndexProgress(
            [{"uid": "1"}], 0, 1000, False, warning="Folder refresh incomplete"
        )
        with (
            mock.patch("post.window.show_toast") as toast,
            mock.patch("post.window.message_lists_equivalent_for_ui", return_value=True),
            mock.patch("post.window.message_list_fingerprint", return_value="fp"),
        ):
            for load_id in (0, 1, 1):
                win._on_heavy_folder_index_progress(
                    load_id, "acct", "Archive", progress
                )
        toast.assert_called_once_with(win, "Folder refresh incomplete")
        win._apply_folder_messages.assert_not_called()
        self.assertEqual(win._current_folder_messages, [{"uid": "1"}])


if __name__ == "__main__":
    unittest.main()
