# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A confirmed-empty folder clears its address counts (#544).

An empty index that is not confirmed (failed open, summary not loaded) keeps
the previous counts.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from post.mail import correspondent_cache
from post.mail.eds import MailService, _FolderMessageIndex

ACCOUNT = "acct"

_TREE = [
    {"full_name": "INBOX", "display_name": "Inbox", "flags": 1024},
    {"full_name": "Sent", "display_name": "Sent", "flags": 5120},
    {"full_name": "Trash", "display_name": "Trash", "flags": 3072},
]


def _sent() -> list[dict]:
    return [
        {"uid": f"s{i}", "to": "Bob <bob@work.example>", "sort_date": 1000 + i}
        for i in range(2)
    ]


def _inbox(uid: str = "i1", email: str = "nina@work.example") -> list[dict]:
    return [{"uid": uid, "from": f"<{email}>", "sort_date": 2000}]


def _index(messages: list[dict], **kwargs) -> _FolderMessageIndex:
    return _FolderMessageIndex(
        messages=list(messages), unread=0, total=len(messages), **kwargs
    )


class _TempCacheCase(unittest.TestCase):
    """A private correspondent cache and the helpers to fill it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(
            correspondent_cache, "_CACHE_ROOT", Path(tmp.name)
        )
        patch.start()
        self.addCleanup(patch.stop)

    def _service(self) -> MailService:
        service = MailService(registry=mock.Mock())
        service._folder_tree_cache = {ACCOUNT: list(_TREE)}
        service._pending_uids_for_folder = mock.Mock(return_value=set())
        return service

    @staticmethod
    def _store(service, folder: str, messages, **kwargs) -> None:
        service._store_folder_index(ACCOUNT, folder, _index(messages, **kwargs))

    @staticmethod
    def _counts(service) -> dict[str, tuple[int, int]]:
        return {
            item.email: (item.sent_count, item.received_count)
            for item in service._get_correspondents_unlocked(ACCOUNT)
        }


class ConfirmedEmptyFolder(_TempCacheCase):
    def test_only_folder_cleared_and_stays_cleared_after_restart(self) -> None:
        service = self._service()
        self._store(service, "Sent", _sent())
        before = correspondent_cache.stamp(ACCOUNT)

        self._store(service, "Sent", [], confirmed_empty=True)

        self.assertNotEqual(correspondent_cache.stamp(ACCOUNT), before)
        self.assertEqual(service.get_correspondents_cached(ACCOUNT), [])
        self.assertEqual(self._counts(service), {})
        self.assertEqual(self._counts(self._service()), {})

    def test_other_folders_keep_their_counts(self) -> None:
        service = self._service()
        self._store(service, "INBOX", _inbox())
        self._store(service, "Sent", _sent())

        self._store(service, "Sent", [], confirmed_empty=True)

        expected = {"nina@work.example": (0, 1)}
        self.assertEqual(self._counts(service), expected)
        self.assertEqual(self._counts(self._service()), expected)

    def test_stale_reader_picks_up_the_cleared_file(self) -> None:
        writer = self._service()
        self._store(writer, "Sent", _sent())
        reader = self._service()
        self.assertIn("bob@work.example", self._counts(reader))

        self._store(writer, "Sent", [], confirmed_empty=True)

        self.assertEqual(self._counts(reader), {})
        self.assertEqual(reader.get_correspondents_cached(ACCOUNT), [])

    def test_unconfirmed_empty_keeps_history(self) -> None:
        service = self._service()
        self._store(service, "Sent", _sent())

        self._store(service, "Sent", [])

        expected = {"bob@work.example": (2, 0)}
        self.assertEqual(self._counts(service), expected)
        self.assertEqual(self._counts(self._service()), expected)

    def test_confirmed_empty_without_cache_creates_no_file(self) -> None:
        service = self._service()

        self._store(service, "Sent", [], confirmed_empty=True)

        self.assertIsNone(correspondent_cache.stamp(ACCOUNT))

    def test_refill_after_clearing_counts_once(self) -> None:
        service = self._service()
        self._store(service, "Sent", _sent())
        self._store(service, "Sent", [], confirmed_empty=True)

        self._store(service, "Sent", _sent())
        self._store(service, "Sent", _sent())

        self.assertEqual(self._counts(service), {"bob@work.example": (2, 0)})


class ConfirmedEmptyDetection(unittest.TestCase):
    """Which Camel results count as a confirmed-empty folder."""

    def _build(
        self,
        *,
        sync: bool,
        count: int = 0,
        folder_missing: bool = False,
        refresh_error: Exception | None = None,
    ) -> _FolderMessageIndex:
        service = MailService(registry=mock.Mock())
        folder = mock.Mock()
        folder.get_message_count.return_value = count
        folder.refresh_info_sync.side_effect = refresh_error
        service._open_folder_unlocked = mock.Mock(
            return_value=None if folder_missing else folder
        )
        service._backend_for_account = mock.Mock(return_value="imapx")
        service.set_account_connect_health = mock.Mock()
        with (
            mock.patch("post.mail.eds.folder_get_uids", return_value=[]),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=0),
            mock.patch(
                "post.mail.eds.is_sign_in_required_error", return_value=True
            ),
        ):
            return service._build_folder_index_unlocked(ACCOUNT, "Sent", sync=sync)

    def test_refreshed_empty_folder_is_confirmed(self) -> None:
        self.assertTrue(self._build(sync=True).confirmed_empty)

    def test_without_refresh_is_not_confirmed(self) -> None:
        self.assertFalse(self._build(sync=False).confirmed_empty)

    def test_failed_refresh_is_not_confirmed(self) -> None:
        from gi.repository import Gio, GLib

        error = GLib.Error.new_literal(
            Gio.io_error_quark(), "sign in", Gio.IOErrorEnum.FAILED
        )
        self.assertFalse(
            self._build(sync=True, refresh_error=error).confirmed_empty
        )

    def test_missing_folder_is_not_confirmed(self) -> None:
        self.assertFalse(
            self._build(sync=True, folder_missing=True).confirmed_empty
        )

    def test_empty_summary_with_messages_counted_is_not_confirmed(self) -> None:
        self.assertFalse(self._build(sync=True, count=3).confirmed_empty)


class EmptyTrash(_TempCacheCase):
    def setUp(self) -> None:
        super().setUp()
        self.service = self._service()
        self._store(self.service, "INBOX", _inbox())
        self._store(self.service, "Trash", _inbox("t1", "old@shop.example"))

    def _empty(self, *, remaining: list[str]) -> None:
        folder = mock.Mock()
        folder.get_message_count.return_value = len(remaining)
        self.service._require_folder_unlocked = mock.Mock(return_value=folder)
        self.service._update_cached_folder_counts = mock.Mock()
        with (
            mock.patch(
                "post.mail.eds.folder_get_uids",
                side_effect=[["t1"], remaining],
            ),
            mock.patch("post.mail.eds.folder_get_unread_count", return_value=0),
        ):
            self.service._empty_folder_unlocked(ACCOUNT, "Trash")

    def test_counts_cleared_and_stay_cleared_after_refresh(self) -> None:
        self._empty(remaining=[])
        self.service._build_folder_index_unlocked = mock.Mock(
            return_value=_index([])
        )
        self.service._get_folder_messages_unlocked(ACCOUNT, "Trash", sync=True)

        counts = self._counts(self.service)
        self.assertEqual(counts, {"nina@work.example": (0, 1)})

    def test_leftover_messages_keep_history(self) -> None:
        self._empty(remaining=["t1"])

        counts = self._counts(self.service)
        self.assertIn("old@shop.example", counts)

    def test_helper_call_drops_this_process_copy(self) -> None:
        self.service._camel_helper_call = mock.Mock(return_value={})
        with mock.patch(
            "post.mail.eds.camel_helpers_enabled", return_value=True
        ):
            self.service.empty_folder(ACCOUNT, "Trash")

        self.assertNotIn((ACCOUNT, "Trash"), self.service._folder_indexes)


if __name__ == "__main__":
    unittest.main()
