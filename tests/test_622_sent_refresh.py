# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sent is refreshed after a send the server filed itself (#622)."""

from __future__ import annotations

import time
import unittest
from unittest import mock

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Camel", "1.2")

from gi.repository import GLib

from post.mail import eds
from post.mail.eds import MailService


def _service() -> MailService:
    service = MailService(registry=mock.Mock())
    service._network_available = True
    service._invalidate_folder_index = mock.Mock()
    return service


class ScheduleAfterSendTests(unittest.TestCase):
    def test_server_saved_copy_schedules_a_sent_refresh(self) -> None:
        service = _service()
        service._append_to_sent_folder_unlocked = mock.Mock(return_value=True)
        service._schedule_sent_refresh_after_send = mock.Mock()

        service._append_sent_copy_and_finish_queue_item(
            "acct-1",
            mock.Mock(),
            None,
            send_start=time.monotonic(),
            server_saved_copy=True,
        )

        service._schedule_sent_refresh_after_send.assert_called_once_with("acct-1")

    def test_a_copy_filed_by_post_schedules_no_refresh(self) -> None:
        service = _service()
        service._append_to_sent_folder_unlocked = mock.Mock(return_value=True)
        service._schedule_sent_refresh_after_send = mock.Mock()

        service._append_sent_copy_and_finish_queue_item(
            "acct-1",
            mock.Mock(),
            None,
            send_start=time.monotonic(),
            server_saved_copy=False,
        )

        service._schedule_sent_refresh_after_send.assert_not_called()

    def test_refresh_is_scheduled_even_when_the_local_copy_fails(self) -> None:
        service = _service()
        service._append_to_sent_folder_unlocked = mock.Mock(
            side_effect=RuntimeError("boom")
        )
        service._schedule_sent_refresh_after_send = mock.Mock()

        with self.assertLogs("post.mail.eds", level="ERROR"):
            service._append_sent_copy_and_finish_queue_item(
                "acct-1",
                mock.Mock(),
                None,
                send_start=time.monotonic(),
                server_saved_copy=True,
            )

        service._schedule_sent_refresh_after_send.assert_called_once_with("acct-1")

    def test_timers_use_the_configured_delays(self) -> None:
        service = _service()
        with mock.patch("post.mail.eds.threading.Timer") as timer_cls:
            service._schedule_sent_refresh_after_send("acct-1")

        delays = [call.args[0] for call in timer_cls.call_args_list]
        self.assertEqual(delays, list(eds._SENT_REFRESH_DELAYS_SECONDS))
        self.assertEqual(timer_cls.return_value.start.call_count, len(delays))
        self.assertTrue(timer_cls.return_value.daemon)

    def test_timer_queues_the_refresh_as_background_work(self) -> None:
        service = _service()
        io_thread = mock.Mock()
        with mock.patch("post.mail.eds.get_mail_io_thread", return_value=io_thread):
            service._queue_sent_refresh("acct-1")

        io_thread.submit_background.assert_called_once_with(
            service._refresh_server_sent_folder, "acct-1"
        )


class RefreshServerSentFolderTests(unittest.TestCase):
    def _ready(self) -> tuple[MailService, mock.Mock]:
        service = _service()
        folder = mock.Mock()
        service._server_sent_folder_name_unlocked = mock.Mock(
            return_value="Sent Items"
        )
        service._open_folder_unlocked = mock.Mock(return_value=folder)
        return service, folder

    def test_refreshes_the_server_sent_folder_and_records_the_time(self) -> None:
        service, folder = self._ready()
        before = time.time()

        service._refresh_server_sent_folder("acct-1")

        folder.refresh_info_sync.assert_called_once()
        service._open_folder_unlocked.assert_called_once_with(
            "acct-1", "Sent Items", allow_online=False
        )
        service._invalidate_folder_index.assert_called_once_with(
            "acct-1", "Sent Items"
        )
        stamp = service.folder_refreshed_at("acct-1", "Sent Items")
        self.assertIsNotNone(stamp)
        self.assertGreaterEqual(stamp, before)

    def test_a_failed_refresh_is_logged_and_does_not_raise(self) -> None:
        service, folder = self._ready()
        folder.refresh_info_sync.side_effect = GLib.Error.new_literal(
            GLib.quark_from_string("g-io-error-quark"), "offline", 0
        )

        with self.assertLogs("post.mail.eds", level="INFO"):
            service._refresh_server_sent_folder("acct-1")

        self.assertIsNone(service.folder_refreshed_at("acct-1", "Sent Items"))
        service._invalidate_folder_index.assert_not_called()

    def test_an_unexpected_error_does_not_raise(self) -> None:
        service, _folder = self._ready()
        service._open_folder_unlocked.side_effect = RuntimeError("no store")

        with self.assertLogs("post.mail.eds", level="INFO"):
            service._refresh_server_sent_folder("acct-1")

    def test_skipped_while_offline(self) -> None:
        service, folder = self._ready()
        service._network_available = False

        service._refresh_server_sent_folder("acct-1")

        service._open_folder_unlocked.assert_not_called()
        folder.refresh_info_sync.assert_not_called()

    def test_skipped_without_a_server_sent_folder(self) -> None:
        service, folder = self._ready()
        service._server_sent_folder_name_unlocked.return_value = None

        service._refresh_server_sent_folder("acct-1")

        service._open_folder_unlocked.assert_not_called()

    def test_refreshes_close_together_are_folded_into_one(self) -> None:
        service, folder = self._ready()

        service._refresh_server_sent_folder("acct-1")
        service._refresh_server_sent_folder("acct-1")

        folder.refresh_info_sync.assert_called_once()

    def test_a_later_refresh_runs_again(self) -> None:
        service, folder = self._ready()
        service._note_folder_refreshed("acct-1", "Sent Items")
        service._folder_refreshed_at[("acct-1", "Sent Items")] -= (
            eds._SENT_REFRESH_MIN_GAP_SECONDS + 1
        )

        service._refresh_server_sent_folder("acct-1")

        folder.refresh_info_sync.assert_called_once()


class ServerSentFolderNameTests(unittest.TestCase):
    def test_uses_the_cached_folder_tree_by_role(self) -> None:
        service = _service()
        tree = [{"full_name": "Sent Items"}]
        service._folder_tree_cache["acct-1"] = tree
        service._list_folders_unlocked = mock.Mock()

        with mock.patch(
            "post.mail.eds.find_sent_folder", return_value={"full_name": "Sent Items"}
        ) as find:
            self.assertEqual(
                service._server_sent_folder_name_unlocked("acct-1"), "Sent Items"
            )

        find.assert_called_once_with(tree, allow_name_fallback=False)
        service._list_folders_unlocked.assert_not_called()

    def test_lists_folders_when_the_cache_has_no_sent_role(self) -> None:
        service = _service()
        service._list_folders_unlocked = mock.Mock(return_value=[{"x": 1}])

        with mock.patch(
            "post.mail.eds.find_sent_folder",
            side_effect=[None, {"full_name": "Sent"}],
        ):
            self.assertEqual(
                service._server_sent_folder_name_unlocked("acct-1"), "Sent"
            )

    def test_none_when_there_is_no_sent_folder(self) -> None:
        service = _service()
        service._list_folders_unlocked = mock.Mock(return_value=[])

        with mock.patch("post.mail.eds.find_sent_folder", return_value=None):
            self.assertIsNone(service._server_sent_folder_name_unlocked("acct-1"))


if __name__ == "__main__":
    unittest.main()
