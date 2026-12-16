# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#624: folders that are not open are refreshed in the background, one at a time."""

from __future__ import annotations

import time
import unittest
from unittest import mock

from post.mail import eds
from post.mail.eds import MailService

NOSELECT = 1


def _tree() -> list[dict]:
    return [
        {"full_name": "INBOX", "flags": 0},
        {"full_name": "Sent", "flags": 0},
        {"full_name": "Archive", "flags": 0},
        {"full_name": "Trash", "flags": 0},
        {"full_name": "Projects", "flags": NOSELECT},
        {"full_name": "Projects/2026", "flags": 0},
        {"full_name": ".post/Outbox", "flags": 0},
    ]


class StaleFolderChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        self.service._folder_tree_cache["acct"] = _tree()

    def pick(self) -> str | None:
        return self.service._stale_folder_to_refresh("acct")

    def test_never_refreshed_first_in_tree_order(self) -> None:
        self.assertEqual(self.pick(), "INBOX")

    def test_skips_heavy_noselect_and_local_folders(self) -> None:
        now = time.time()
        for name in ("INBOX", "Sent", "Projects/2026"):
            self.service._folder_refreshed_at[("acct", name)] = now - 1000
        self.service._folder_refreshed_at[("acct", "Sent")] = now - 2000
        self.assertEqual(self.pick(), "Sent")  # oldest of the eligible ones

    def test_recently_refreshed_folders_are_left_alone(self) -> None:
        now = time.time()
        for name in ("INBOX", "Sent", "Projects/2026"):
            self.service._folder_refreshed_at[("acct", name)] = now - 10
        self.assertIsNone(self.pick())

    def test_no_folder_list_yet(self) -> None:
        self.service._folder_tree_cache.clear()
        self.assertIsNone(self.pick())


class RefreshOneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        self.service._folder_tree_cache["acct"] = _tree()
        self.folder = mock.Mock()
        self.service._open_folder_unlocked = mock.Mock(return_value=self.folder)
        self.service._update_index_after_background_refresh = mock.Mock()
        self.service.account_may_contact_server = mock.Mock(return_value=True)
        patcher = mock.patch("post.mail.eds.account_is_user_offline", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_refreshes_preemptibly_and_records_it(self) -> None:
        with mock.patch.object(
            self.service, "_best_effort_scope", wraps=self.service._best_effort_scope
        ) as scope:
            self.service._refresh_one_stale_folder("acct")
        scope.assert_called_once_with(eds._BACKGROUND_REFRESH_TIMEOUT_SECONDS)
        self.folder.refresh_info_sync.assert_called_once()
        self.assertIsNotNone(self.service.folder_refreshed_at("acct", "INBOX"))
        self.service._update_index_after_background_refresh.assert_called_once_with(
            "acct", "INBOX"
        )
        # Opened without starting a new connection.
        self.assertFalse(self.service._open_folder_unlocked.call_args.kwargs["allow_online"])

    def test_skips_when_the_account_cannot_reach_the_server(self) -> None:
        self.service.account_may_contact_server = mock.Mock(return_value=False)
        self.service._refresh_one_stale_folder("acct")
        self.folder.refresh_info_sync.assert_not_called()

    def test_skips_when_the_user_took_the_account_offline(self) -> None:
        with mock.patch("post.mail.eds.account_is_user_offline", return_value=True):
            self.service._refresh_one_stale_folder("acct")
        self.folder.refresh_info_sync.assert_not_called()

    def test_a_cancelled_refresh_is_not_recorded(self) -> None:
        from gi.repository import Gio, GLib

        self.folder.refresh_info_sync.side_effect = GLib.Error.new_literal(
            Gio.io_error_quark(), "Operation was cancelled", Gio.IOErrorEnum.CANCELLED
        )
        self.service._refresh_one_stale_folder("acct")
        self.assertIsNone(self.service.folder_refreshed_at("acct", "INBOX"))


class IndexAfterRefreshTests(unittest.TestCase):
    """#601 review: keep (and update) the saved list instead of dropping it."""

    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        self.built = eds._FolderMessageIndex(messages=[{"uid": "1"}, {"uid": "2"}], unread=1, total=2)
        self.service._build_folder_index_unlocked = mock.Mock(return_value=self.built)

    def test_folder_with_a_list_is_rebuilt_and_saved(self) -> None:
        self.service._folder_indexes[("acct", "Sent")] = eds._FolderMessageIndex(
            messages=[{"uid": "1"}], unread=0, total=1
        )
        with mock.patch("post.mail.eds.folder_index_cache.load", return_value=None), \
                mock.patch("post.mail.eds.folder_index_cache.save") as save, \
                mock.patch("post.mail.eds.folder_index_cache.invalidate") as invalidate:
            self.service._update_index_after_background_refresh("acct", "Sent")
        self.service._build_folder_index_unlocked.assert_called_once_with("acct", "Sent", sync=False)
        self.assertEqual(len(self.service._folder_indexes[("acct", "Sent")].messages), 2)
        save.assert_called_once()
        invalidate.assert_not_called()

    def test_folder_without_a_list_is_left_alone(self) -> None:
        with mock.patch("post.mail.eds.folder_index_cache.load", return_value=None), \
                mock.patch("post.mail.eds.folder_index_cache.save") as save:
            self.service._update_index_after_background_refresh("acct", "Sent")
        self.service._build_folder_index_unlocked.assert_not_called()
        save.assert_not_called()


class SchedulingTests(unittest.TestCase):
    def _run_loop(self, ticks: int, *, run_jobs: bool):
        service = MailService(registry=mock.Mock())
        service._refresh_one_stale_folder = mock.Mock()
        io_thread = mock.Mock()
        sleeps: list[float] = []

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) > ticks:
                raise SystemExit  # end the loop thread
            if run_jobs:
                for call in io_thread.submit_background.call_args_list[len(ran):]:
                    call.args[0]()
                    ran.append(call)

        ran: list = []
        started: list = []
        with mock.patch("post.mail.eds.get_mail_io_thread", return_value=io_thread), \
                mock.patch("post.mail.eds.time.sleep", side_effect=fake_sleep), \
                mock.patch("post.mail.eds.threading.Thread") as thread_cls:
            thread_cls.side_effect = lambda target, name, daemon: started.append(target) or mock.Mock()
            service.start_background_folder_refresh("acct")
            with self.assertRaises(SystemExit):
                started[0]()
        return service, io_thread, sleeps

    def test_loop_queues_background_jobs(self) -> None:
        service, io_thread, sleeps = self._run_loop(3, run_jobs=True)
        self.assertEqual(sleeps[0], eds._BACKGROUND_REFRESH_INTERVAL_SECONDS)
        self.assertEqual(io_thread.submit_background.call_count, 3)
        service._refresh_one_stale_folder.assert_called_with("acct")

    def test_jobs_do_not_stack_while_the_mail_thread_is_busy(self) -> None:
        _service, io_thread, _sleeps = self._run_loop(5, run_jobs=False)
        self.assertEqual(io_thread.submit_background.call_count, 1)


if __name__ == "__main__":
    unittest.main()
