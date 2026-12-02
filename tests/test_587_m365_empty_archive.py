# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""An empty Microsoft 365 heavy folder must fetch its headers (#587)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gi.repository import Gio, GLib

from post.mail import folder_index_cache, folder_status_cache
from post.mail.camel_runtime import CamelHelperBusy
from post.mail.eds import MailService

_ACCOUNT = "acct"


class _Server:
    """A Camel folder whose summary fills from the server on refresh_info."""

    def __init__(self, server_count: int, *, cancelled_refreshes: int = 0) -> None:
        self.server_count = server_count
        self.cancelled_refreshes = cancelled_refreshes
        self.uids: list[str] = []
        self.refresh_calls = 0

        self.folder = mock.Mock()
        self.folder.refresh_info.side_effect = self._refresh
        self.folder.refresh_info_finish.side_effect = self._finish
        self.folder.get_message_count.side_effect = lambda: len(self.uids)

    def _refresh(self, _priority, _cancellable, callback, data) -> None:
        self.refresh_calls += 1
        callback(self.folder, mock.Mock(), data)

    def _finish(self, _result) -> None:
        if self.cancelled_refreshes:
            self.cancelled_refreshes -= 1
            raise GLib.Error.new_literal(
                Gio.io_error_quark(), "cancelled", Gio.IOErrorEnum.CANCELLED
            )
        self.uids = [str(number) for number in range(self.server_count)]


class _TemporaryStatusCache(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        for module, name in (
            (folder_status_cache, "status"),
            (folder_index_cache, "index"),
        ):
            patcher = mock.patch.object(
                module, "_CACHE_ROOT", Path(tmpdir.name) / name
            )
            patcher.start()
            self.addCleanup(patcher.stop)


class EmptyHeavyFolderTests(_TemporaryStatusCache):
    def _run_index(
        self,
        server: _Server,
        folder_name: str = "Archive",
        *,
        mail: MailService | None = None,
        backend: str = "microsoft365",
        allow_refresh: bool = True,
        max_slices: int = 60,
        graph_counts: object = "server",
    ):
        """Run slices as the window does, until done or ``max_slices``."""
        if mail is None:
            mail = self._service(backend)
        mail._open_folder_unlocked = mock.Mock(return_value=server.folder)
        io_thread = mock.Mock()
        io_thread.has_interactive_work_pending.return_value = False
        io_thread.pump_until.return_value = True
        counts = (
            (0, server.server_count) if graph_counts == "server" else graph_counts
        )
        cursor = None
        with (
            mock.patch("post.mail.eds.get_mail_io_thread", return_value=io_thread),
            mock.patch(
                "post.mail.eds.folder_get_uids",
                side_effect=lambda _folder: list(server.uids),
            ),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=0),
            mock.patch("post.mail.eds.folder_get_message_info"),
            mock.patch(
                "post.mail.eds.message_info_to_dict",
                side_effect=lambda _info, *, uid, backend: {
                    "uid": uid,
                    "subject": uid,
                },
            ),
            mock.patch(
                "post.mail.eds.graph_folder_counts.fetch_mail_folder_counts",
                return_value=counts,
            ),
        ):
            for _slice in range(max_slices):
                progress = mail._continue_heavy_folder_index_unlocked(
                    _ACCOUNT,
                    folder_name,
                    cursor=cursor,
                    allow_refresh=allow_refresh,
                )
                cursor = progress.cursor
                if progress.done:
                    break
        return progress

    def _service(self, backend: str = "microsoft365") -> MailService:
        mail = MailService(registry=mock.Mock())
        mail.get_account = mock.Mock(return_value=mock.Mock(backend=backend))
        mail._backend_for_account = mock.Mock(return_value=backend)
        mail._get_store_unlocked = mock.Mock()
        session = mock.Mock()
        session.get_oauth2_access_token_sync.return_value = (True, "token", 0)
        mail._ensure_session = mock.Mock(return_value=session)
        return mail

    def test_empty_archive_fetches_all_headers(self) -> None:
        server = _Server(30442)
        progress = self._run_index(server, max_slices=200)
        self.assertTrue(progress.done)
        self.assertEqual(len(progress.messages), 30442)
        self.assertGreaterEqual(server.refresh_calls, 1)

    def test_empty_trash_is_fetched(self) -> None:
        server = _Server(36)
        progress = self._run_index(server, "Deleted Items")
        self.assertTrue(progress.done)
        self.assertEqual(len(progress.messages), 36)

    def test_small_archive_is_fetched(self) -> None:
        server = _Server(500)
        progress = self._run_index(server)
        self.assertTrue(progress.done)
        self.assertEqual(len(progress.messages), 500)

    def test_cancelled_first_refresh_is_tried_again(self) -> None:
        server = _Server(500, cancelled_refreshes=1)
        progress = self._run_index(server)
        self.assertTrue(progress.done)
        self.assertEqual(server.refresh_calls, 2)
        self.assertEqual(len(progress.messages), 500)

    def test_folder_empty_on_server_refreshes_once(self) -> None:
        server = _Server(0)
        mail = self._service()
        self.assertTrue(self._run_index(server, mail=mail).done)
        self.assertEqual(server.refresh_calls, 1)
        self.assertTrue(self._run_index(server, mail=mail).done)
        self.assertEqual(server.refresh_calls, 1)

    def test_local_only_pass_leaves_the_refresh_for_later(self) -> None:
        server = _Server(500)
        mail = self._service()
        self._run_index(server, mail=mail, allow_refresh=False)
        self.assertEqual(server.refresh_calls, 0)
        progress = self._run_index(server, mail=mail)
        self.assertEqual(len(progress.messages), 500)

    def test_fully_downloaded_mid_size_archive_stops_refreshing(self) -> None:
        server = _Server(5000)
        progress = self._run_index(server)
        self.assertTrue(progress.done)
        self.assertEqual(len(progress.messages), 5000)
        self.assertLessEqual(server.refresh_calls, 2)
        self.assertTrue(progress.cursor.get("server_total_reached"))

    def test_mid_size_archive_stops_with_a_total_saved_by_the_poll(self) -> None:
        folder_status_cache.observe(_ACCOUNT, "Archive", 0, 5000, trusted=True)
        server = _Server(5000)
        progress = self._run_index(server)
        self.assertTrue(progress.done)
        self.assertLessEqual(server.refresh_calls, 2)
        self.assertTrue(progress.cursor.get("server_total_reached"))

    def test_reopened_complete_archive_does_not_refresh_again(self) -> None:
        server = _Server(5000)
        mail = self._service()
        self.assertTrue(self._run_index(server, mail=mail).done)
        refreshes = server.refresh_calls
        # Leaving the folder drops the session, and with it the Graph total.
        mail.clear_heavy_folder_index_session(_ACCOUNT, "Archive")
        progress = self._run_index(server, mail=mail)
        self.assertTrue(progress.done)
        self.assertEqual(server.refresh_calls, refreshes)
        self.assertTrue(progress.cursor.get("server_total_reached"))

    def test_reopened_archive_refreshes_when_graph_is_unreachable(self) -> None:
        server = _Server(5000)
        mail = self._service()
        self._run_index(server, mail=mail)
        refreshes = server.refresh_calls
        mail.clear_heavy_folder_index_session(_ACCOUNT, "Archive")
        progress = self._run_index(server, mail=mail, graph_counts=None)
        self.assertTrue(progress.done)
        self.assertGreater(server.refresh_calls, refreshes)

    def test_reopened_archive_with_new_server_mail_refreshes(self) -> None:
        server = _Server(5000)
        mail = self._service()
        self._run_index(server, mail=mail)
        refreshes = server.refresh_calls
        mail.clear_heavy_folder_index_session(_ACCOUNT, "Archive")
        server.server_count = 5040
        progress = self._run_index(server, mail=mail)
        self.assertGreater(server.refresh_calls, refreshes)
        self.assertEqual(len(progress.messages), 5040)


class WindowServerTotalTests(unittest.TestCase):
    @mock.patch("post.window.GLib")
    def test_reached_server_total_does_not_schedule_a_retry(
        self, glib: mock.Mock
    ) -> None:
        from post.window import MainWindow

        win = MainWindow.__new__(MainWindow)
        win._messages_load_generation = 1
        win._search_query = None
        win._current_account = mock.Mock(uid=_ACCOUNT)
        win._current_folder = "Archive"
        win._mail = mock.Mock()
        win._mail.get_folder_status_totals.return_value = (0, 5000)
        win._set_status = mock.Mock()
        win._message_sync_in_progress = True
        win._heavy_index_in_progress = (_ACCOUNT, "Archive")
        win._current_folder_messages = []
        win._message_total = 0
        win._message_list_view = mock.Mock()
        win._message_list_view.item_count.return_value = 0
        win._message_list_bound_count = 0
        win._heavy_pipeline_id = None
        win._start_background_heavy_folder_index = mock.Mock()
        win._remap_folder_message_uids = mock.Mock()
        win._update_message_status = mock.Mock()
        win._schedule_bind_unbound_heavy_messages = mock.Mock()
        win._apply_folder_messages = mock.Mock()

        progress = mock.Mock()
        progress.done = True
        progress.messages = [{"uid": str(number)} for number in range(5000)]
        progress.cursor = {"server_total_reached": True}
        progress.uid_remaps = {}

        with (
            mock.patch(
                "post.window.message_lists_equivalent_for_ui", return_value=True
            ),
            mock.patch("post.window.message_list_fingerprint", return_value="fp"),
        ):
            win._on_heavy_folder_index_progress(1, _ACCOUNT, "Archive", progress)

        glib.timeout_add.assert_not_called()
        self.assertFalse(win._message_sync_in_progress)
        self.assertIsNone(win._heavy_index_in_progress)


class GraphFolderCountPollTests(_TemporaryStatusCache):
    """The poll runs in the UI process, which holds no folder tree."""

    def _poll(self, folder_names: list[str], counts: dict) -> dict:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service, "account_may_contact_server", return_value=True
            ),
            mock.patch.object(
                service, "get_oauth2_access_token_for_account", return_value="token"
            ),
            mock.patch(
                "post.mail.eds.graph_folder_counts."
                "fetch_mail_folder_counts_by_display_name",
                return_value=counts,
            ),
        ):
            return service.get_account_folder_stats_via_graph(_ACCOUNT, folder_names)

    def test_counts_are_returned_and_the_archive_total_saved(self) -> None:
        stats = self._poll(
            ["Inbox", "Archive"], {"inbox": (7, 14), "archive": (3830, 30442)}
        )
        self.assertEqual(stats, {"Inbox": (7, 14), "Archive": (3830, 30442)})
        self.assertEqual(
            folder_status_cache.load(_ACCOUNT, "Archive"), (3830, 30442)
        )

    def test_nested_folder_does_not_get_top_level_counts(self) -> None:
        stats = self._poll(
            ["Inbox", "Projects/Inbox", "Projects/Archive"],
            {"inbox": (7, 14), "archive": (3830, 30442)},
        )
        self.assertEqual(stats, {"Inbox": (7, 14)})
        self.assertIsNone(
            folder_status_cache.load(_ACCOUNT, "Projects/Archive")
        )

    def test_failed_graph_request_uses_the_account_helper(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service, "account_may_contact_server", return_value=True
            ),
            mock.patch.object(
                service, "get_oauth2_access_token_for_account", return_value="token"
            ),
            mock.patch(
                "post.mail.eds.graph_folder_counts."
                "fetch_mail_folder_counts_by_display_name",
                return_value={},
            ),
            mock.patch.object(
                service,
                "get_account_folder_stats",
                return_value={"Inbox": (1, 2)},
            ) as helper_stats,
        ):
            stats = service.get_account_folder_stats_via_graph(_ACCOUNT, ["Inbox"])
        helper_stats.assert_called_once_with(_ACCOUNT)
        self.assertEqual(stats, {"Inbox": (1, 2)})

    def test_busy_helper_is_not_waited_for(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service, "account_may_contact_server", return_value=True
            ),
            mock.patch.object(
                service,
                "get_oauth2_access_token_for_account",
                side_effect=CamelHelperBusy("busy", busy_method="download"),
            ) as token,
            mock.patch(
                "post.mail.eds.graph_folder_counts."
                "fetch_mail_folder_counts_by_display_name"
            ) as fetch,
        ):
            stats = service.get_account_folder_stats_via_graph(_ACCOUNT, ["Inbox"])
        self.assertEqual(stats, {})
        fetch.assert_not_called()
        self.assertLessEqual(token.call_args.kwargs["wait_timeout"], 5.0)


class SidebarCountPollTests(unittest.TestCase):
    def test_poll_passes_the_sidebar_folder_names(self) -> None:
        from post.sidebar import MailSidebar

        sidebar = MailSidebar.__new__(MailSidebar)
        sidebar._folder_count_poll_generation = 1
        sidebar._account_folders = {
            _ACCOUNT: [{"full_name": "Inbox"}, {"full_name": "Archive"}]
        }
        sidebar._mail = mock.Mock()
        sidebar._mail.has_interactive_work_pending.return_value = False
        sidebar._mail.account_may_contact_server.return_value = True
        sidebar._mail.uses_graph_http_folder_counts.return_value = True
        sidebar._mail.get_account_folder_stats_via_graph.return_value = {}
        sidebar._mail.submit_job.side_effect = (
            lambda _name, worker, **_kwargs: worker()
        )

        with mock.patch("post.sidebar.schedule_on_gtk_main"):
            sidebar._poll_account_folder_counts_at(1, [_ACCOUNT], 0)

        sidebar._mail.get_account_folder_stats_via_graph.assert_called_once_with(
            _ACCOUNT, ["Inbox", "Archive"]
        )


if __name__ == "__main__":
    unittest.main()
