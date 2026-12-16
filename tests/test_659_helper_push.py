# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#659: new mail pushed into a helper's Camel summary reaches the local list."""

from __future__ import annotations

import unittest
from unittest import mock

from post.mail.eds import MailService, MailSession, _FolderMessageIndex


def _row(uid: str) -> dict:
    return {"uid": uid, "subject": f"m{uid}", "date": "2026-12-16T10:00:00"}


class FilterDriverTests(unittest.TestCase):
    def test_no_driver_for_inbox_filtering(self) -> None:
        session = MailSession.__new__(MailSession)
        for kind in ("incoming", "junktest"):
            self.assertIsNone(session.do_get_filter_driver(kind, None))

    def test_driver_for_other_requests(self) -> None:
        session = mock.Mock(spec=MailSession)
        with mock.patch("post.mail.eds.Camel.FilterDriver.new", return_value="driver"):
            self.assertEqual(MailSession.do_get_filter_driver(session, "other", None), "driver")


class LocalSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        self.service._backend_for_account = mock.Mock(return_value="imapx")
        self.folder = mock.Mock()
        self.service._registered_open_folder = mock.Mock(return_value=self.folder)
        self.summary = ["1", "2"]
        patcher = mock.patch(
            "post.mail.eds.folder_get_uids", side_effect=lambda _f: list(self.summary)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.index = _FolderMessageIndex(messages=[_row("1"), _row("2")], unread=0, total=2)

    def check(self) -> bool:
        return self.service._local_summary_has_new_uids("acct", "INBOX", self.index)

    def test_new_uid_in_summary(self) -> None:
        self.assertFalse(self.check())
        self.summary.append("3")
        self.assertTrue(self.check())

    def test_same_unlisted_uid_triggers_once(self) -> None:
        """A UID the builder skips must not cause a rebuild every re-read."""
        self.summary.append("bad")
        self.assertTrue(self.check())
        self.assertFalse(self.check())
        self.summary.append("4")
        self.assertTrue(self.check())

    def test_pending_removal_is_not_new(self) -> None:
        self.summary.append("3")
        self.service._pending_local_removals[("acct", "INBOX")] = {"3"}
        self.assertFalse(self.check())

    def test_only_imap_and_only_open_folders(self) -> None:
        self.summary.append("3")
        self.service._backend_for_account = mock.Mock(return_value="microsoft365")
        self.assertFalse(self.check())
        self.service._backend_for_account = mock.Mock(return_value="imapx")
        self.service._registered_open_folder = mock.Mock(return_value=None)
        self.assertFalse(self.check())


class LocalListRebuildTests(unittest.TestCase):
    def test_local_list_rebuilds_from_summary_when_new_mail_arrived(self) -> None:
        service = MailService(registry=mock.Mock())
        service._store_folder_index(
            "acct", "INBOX", _FolderMessageIndex(messages=[_row("1")], unread=0, total=1)
        )
        rebuilt = _FolderMessageIndex(messages=[_row("2"), _row("1")], unread=1, total=2)
        with mock.patch.object(
            service, "_local_summary_has_new_uids", return_value=True
        ), mock.patch.object(
            service, "_build_folder_index_unlocked", return_value=rebuilt
        ) as build:
            page, _unread, total, source = service._get_folder_messages_unlocked(
                "acct", "INBOX", sync=False
            )
        build.assert_called_once_with("acct", "INBOX", sync=False)
        self.assertEqual([m["uid"] for m in page], ["2", "1"])
        self.assertEqual((total, source), (2, "local"))

    def test_local_list_uses_memory_without_new_mail(self) -> None:
        service = MailService(registry=mock.Mock())
        service._store_folder_index(
            "acct", "INBOX", _FolderMessageIndex(messages=[_row("1")], unread=0, total=1)
        )
        with mock.patch.object(
            service, "_local_summary_has_new_uids", return_value=False
        ), mock.patch.object(service, "_build_folder_index_unlocked") as build:
            _page, _u, _t, source = service._get_folder_messages_unlocked(
                "acct", "INBOX", sync=False
            )
        build.assert_not_called()
        self.assertEqual(source, "memory")


if __name__ == "__main__":
    unittest.main()
