# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#622: a long server refresh stops in time and the folder shows its local summary."""

from __future__ import annotations

import threading
import unittest
from unittest import mock

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

from post.mail import eds
from post.mail.eds import MailService


def _cancelled() -> GLib.Error:
    return GLib.Error.new_literal(
        Gio.io_error_quark(), "Operation was cancelled", Gio.IOErrorEnum.CANCELLED
    )


class _Folder:
    """A folder whose refresh blocks until cancelled, or fails as told."""

    def __init__(self, *, error: GLib.Error | None = None) -> None:
        self.error = error

    def refresh_info_sync(self, cancellable) -> None:
        if self.error is not None:
            raise self.error
        done = threading.Event()
        cancellable.connect(lambda *_a: done.set())
        done.wait(5)
        raise _cancelled()

    def get_message_count(self) -> int:
        return 2


class SlowRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        patches = [
            mock.patch("post.mail.eds.folder_get_uids", return_value=["1", "2"]),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=0),
            mock.patch(
                "post.mail.eds.folder_get_message_info",
                side_effect=lambda _f, uid: mock.Mock(),
            ),
            mock.patch(
                "post.mail.eds.message_info_to_dict",
                side_effect=lambda _info, uid, backend: {"uid": uid, "subject": uid},
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def build(self, folder) -> eds._FolderMessageIndex:
        self.service._open_folder_unlocked = mock.Mock(return_value=folder)
        return self.service._build_folder_index_unlocked("acct", "Sent Items", sync=True)

    def test_time_limit_shows_the_local_summary(self) -> None:
        with mock.patch.object(eds, "_SERVER_REFRESH_LIMIT_SECONDS", 0.2):
            index = self.build(_Folder())
        self.assertEqual(sorted(m["uid"] for m in index.messages), ["1", "2"])
        self.assertFalse(index.refreshed)

    def test_server_timeout_shows_the_local_summary(self) -> None:
        error = GLib.Error.new_literal(
            Gio.io_error_quark(), "Socket I/O timed out", Gio.IOErrorEnum.TIMED_OUT
        )
        index = self.build(_Folder(error=error))
        self.assertEqual(len(index.messages), 2)
        self.assertFalse(index.refreshed)

    def test_other_cancellation_still_raises(self) -> None:
        """A preempt (not the time limit) cancels the whole load, as before."""
        with self.assertRaises(GLib.Error):
            self.build(_Folder(error=_cancelled()))

    def test_local_source_when_the_refresh_did_not_finish(self) -> None:
        partial = eds._FolderMessageIndex(
            messages=[{"uid": "1"}], unread=0, total=1, refreshed=False
        )
        with mock.patch.object(
            self.service, "_build_folder_index_unlocked", return_value=partial
        ):
            *_rest, source = self.service._get_folder_messages_unlocked(
                "acct", "Sent Items", sync=True
            )
        self.assertEqual(source, "local")


class CallLimitTests(unittest.TestCase):
    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_refreshing_loads_get_a_longer_helper_limit(self, _helpers) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", return_value=[[], 0, 0, "server"]
        ) as call:
            service.get_folder_messages("acct", "Sent Items", sync=True)
            service.list_messages_page("acct", "Sent Items", sync=True)
            service.get_folder_messages("acct", "Sent Items", sync=False)
        timeouts = [c.kwargs.get("timeout") for c in call.call_args_list]
        self.assertEqual(
            timeouts,
            [
                eds._SERVER_REFRESH_CALL_TIMEOUT_SECONDS,
                eds._SERVER_REFRESH_CALL_TIMEOUT_SECONDS,
                120.0,
            ],
        )
        self.assertGreater(
            eds._SERVER_REFRESH_CALL_TIMEOUT_SECONDS, eds._SERVER_REFRESH_LIMIT_SECONDS
        )


if __name__ == "__main__":
    unittest.main()
