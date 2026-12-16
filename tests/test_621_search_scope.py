# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#621: search must not drop hits silently."""

from __future__ import annotations

import unittest
from unittest import mock

from post.mail import camel_util
from post.mail.eds import MailService
from post.mail.search import parse_search_query


class GrowingSummaryTests(unittest.TestCase):
    def test_message_added_after_the_uid_list_was_read_is_returned(self) -> None:
        """IDLE or a background refresh adds "3" between list and search."""
        folder = mock.Mock()
        folder.get_full_name.return_value = "INBOX"
        with mock.patch.object(
            camel_util, "_folder_search_sync", return_value=["1", "3"]
        ), mock.patch.object(
            camel_util, "folder_get_uids", return_value=["1", "2", "3"]
        ):
            hits = camel_util.folder_search_uids(folder, "(x)", ["1", "2"])
        self.assertEqual(sorted(hits), ["1", "3"])

    def test_hit_missing_even_after_rereading_is_logged(self) -> None:
        folder = mock.Mock()
        folder.get_full_name.return_value = "INBOX"
        with mock.patch.object(
            camel_util, "_folder_search_sync", return_value=["1", "9"]
        ), mock.patch.object(
            camel_util, "folder_get_uids", return_value=["1", "2"]
        ), self.assertLogs("post.mail.camel_util", "WARNING") as logs:
            hits = camel_util.folder_search_uids(folder, "(x)", ["1", "2"])
        self.assertEqual(hits, ["1"])
        self.assertIn("dropped 1 hit", logs.output[0])

    def test_no_reread_when_every_hit_is_in_scope(self) -> None:
        folder = mock.Mock()
        with mock.patch.object(
            camel_util, "_folder_search_sync", return_value=["1"]
        ), mock.patch.object(camel_util, "folder_get_uids") as reread:
            self.assertEqual(camel_util.folder_search_uids(folder, "(x)", ["1", "2"]), ["1"])
        reread.assert_not_called()


class SkippedHitTests(unittest.TestCase):
    def test_hits_without_message_info_are_logged(self) -> None:
        service = MailService(registry=mock.Mock())
        service._open_folder_unlocked = mock.Mock(return_value=mock.Mock())
        service._backend_for_account = mock.Mock(return_value="imapx")
        service._folder_search_uids_unlocked = mock.Mock(return_value={"1", "2"})
        cancellable = mock.Mock()
        cancellable.is_cancelled.return_value = False
        with mock.patch("post.mail.eds.folder_get_uids", return_value=["1", "2"]), \
                mock.patch("post.mail.eds.folder_get_unread_count", return_value=0), \
                mock.patch(
                    "post.mail.eds.folder_get_message_info",
                    side_effect=lambda _f, uid: mock.Mock() if uid == "1" else None,
                ), mock.patch(
                    "post.mail.eds.message_info_to_dict",
                    side_effect=lambda _i, uid, backend: {"uid": uid},
                ), self.assertLogs("post.mail.eds", "WARNING") as logs:
            messages, _unread, _source = service._search_single_folder_index_unlocked(
                "acct-1", "INBOX", parse_search_query("subject:x"), cancellable=cancellable
            )
        self.assertEqual([m["uid"] for m in messages], ["1"])
        self.assertTrue(any("skipped 1 hit" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
