# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Post uses the server's special folders, not look-alikes (#564)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from post.mail import folder_role_cache
from post.mail.folders import (
    apply_folder_roles,
    find_archive_folder,
    find_drafts_folder,
    find_sent_folder,
    find_trash_folder,
    folder_roles_from_setup,
)

try:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel, GLib

    from post.mail.eds import MailService

    _HAVE_CAMEL = True
except (ImportError, ValueError):  # pragma: no cover - environment dependent
    _HAVE_CAMEL = False

TYPE_MASK = 64512
INBOX = 1024
TRASH = 3072
JUNK = 4096
SENT = 5120
ARCHIVE = 11264
DRAFTS = 12288
NOSELECT = 1
VIRTUAL_TRASH = 3314

# Shape of ``Camel.Store.initial_setup_sync`` on a Gmail account: Camel skips
# Sent there, and guesses Archive by name because the server marks none.
GMAIL_SETUP = {
    "Backend:Imapx Backend:real-trash-path:s": "[Google Mail]/Bin",
    "Backend:Imapx Backend:use-real-trash-path:b": "true",
    "Backend:Imapx Backend:real-junk-path:s": "[Google Mail]/Spam",
    "Backend:Imapx Backend:use-real-junk-path:b": "true",
    "Submission:Mail Composition:drafts-folder:f": "[Google Mail]/Drafts",
    "Account:Mail Account:archive-folder:f": "Archive",
}


def _folder(full_name: str, flags: int = 0) -> dict:
    return {
        "full_name": full_name,
        "display_name": full_name.rsplit("/", 1)[-1],
        "flags": flags,
        "unread": 0,
        "total": 0,
    }


def _gmail_folders() -> list[dict]:
    """The tree as Camel hands it over: server markers removed."""
    return [
        _folder("INBOX", INBOX),
        _folder("Archive"),
        _folder("Deleted Messages"),
        _folder("Drafts"),
        _folder("Sent"),
        _folder("Sent Messages"),
        _folder("Trash"),
        _folder("[Google Mail]", NOSELECT),
        _folder("[Google Mail]/All Mail"),
        _folder("[Google Mail]/Bin"),
        _folder("[Google Mail]/Drafts"),
        _folder("[Google Mail]/Sent Mail"),
        _folder("[Google Mail]/Spam"),
        _folder(".#evolution/Trash", VIRTUAL_TRASH),
    ]


def _name(folder: dict | None) -> str | None:
    return folder["full_name"] if folder else None


def _trash(folders: list[dict]) -> str | None:
    return _name(find_trash_folder(folders, trash_type=TRASH, type_mask=TYPE_MASK))


def _roles_of(folders: list[dict], folder_type: int) -> list[str]:
    return [
        folder["full_name"]
        for folder in folders
        if folder["flags"] & TYPE_MASK == folder_type
        and not folder["full_name"].startswith(".#evolution/")
    ]


class ServerRoleTests(unittest.TestCase):
    def _resolved(self, configured: dict[int, str] | None = None) -> list[dict]:
        return apply_folder_roles(
            _gmail_folders(),
            configured=configured or {},
            server=folder_roles_from_setup(GMAIL_SETUP),
        )

    def test_server_folders_beat_look_alikes(self) -> None:
        folders = self._resolved()
        self.assertEqual(_trash(folders), "[Google Mail]/Bin")
        self.assertEqual(_name(find_drafts_folder(folders)), "[Google Mail]/Drafts")
        self.assertEqual(_name(find_archive_folder(folders)), "Archive")
        self.assertEqual(_roles_of(folders, JUNK), ["[Google Mail]/Spam"])

    def test_sent_is_not_taken_from_camel_setup(self) -> None:
        setup = dict(GMAIL_SETUP)
        setup["Submission:Mail Submission:sent-folder:f"] = "Sent"
        self.assertNotIn(SENT, folder_roles_from_setup(setup))
        folders = self._resolved()
        self.assertEqual(_name(find_sent_folder(folders)), "[Google Mail]/Sent Mail")

    def test_account_settings_beat_the_server(self) -> None:
        folders = self._resolved({DRAFTS: "Drafts", ARCHIVE: "[Google Mail]/All Mail"})
        self.assertEqual(_roles_of(folders, DRAFTS), ["Drafts"])
        self.assertEqual(_roles_of(folders, ARCHIVE), ["[Google Mail]/All Mail"])

    def test_configured_trash_typed_by_camel_stays_the_only_trash(self) -> None:
        tree = _gmail_folders()
        next(f for f in tree if f["full_name"] == "Trash")["flags"] = TRASH
        folders = apply_folder_roles(
            tree, configured={}, server=folder_roles_from_setup(GMAIL_SETUP)
        )
        self.assertEqual(_roles_of(folders, TRASH), ["Trash"])
        self.assertEqual(_trash(folders), "Trash")

    def test_missing_configured_folder_falls_back_to_the_server(self) -> None:
        folders = self._resolved({DRAFTS: "No such folder"})
        self.assertEqual(_roles_of(folders, DRAFTS), ["[Google Mail]/Drafts"])

    def test_unselectable_and_inbox_folders_get_no_role(self) -> None:
        folders = apply_folder_roles(
            _gmail_folders(),
            configured={DRAFTS: "INBOX"},
            server={TRASH: "[Google Mail]", JUNK: "INBOX"},
        )
        self.assertEqual(_roles_of(folders, INBOX), ["INBOX"])
        self.assertEqual(_roles_of(folders, TRASH), [])

    def test_input_tree_is_not_modified(self) -> None:
        tree = _gmail_folders()
        apply_folder_roles(
            tree, configured={}, server=folder_roles_from_setup(GMAIL_SETUP)
        )
        self.assertEqual(tree, _gmail_folders())


class NameRankingTests(unittest.TestCase):
    def test_trash_preference_ignores_list_order(self) -> None:
        names = ["Deleted", "Deleted Messages", "Bin", "Trash", "Deleted Items"]
        folders = [_folder(name) for name in names]
        for expected in reversed(names):
            self.assertEqual(_trash(folders), expected)
            folders = [f for f in folders if f["full_name"] != expected]

    def test_drafts_and_archive_prefer_the_plural(self) -> None:
        folders = [_folder("Draft"), _folder("Drafts")]
        self.assertEqual(_name(find_drafts_folder(folders)), "Drafts")
        folders = [_folder("Archives"), _folder("Archive")]
        self.assertEqual(_name(find_archive_folder(folders)), "Archive")

    def test_unselectable_folder_is_skipped(self) -> None:
        folders = [_folder("Drafts", NOSELECT), _folder("Draft")]
        self.assertEqual(_name(find_drafts_folder(folders)), "Draft")

    def test_virtual_trash_is_the_last_resort(self) -> None:
        folders = [_folder(".#evolution/Trash", VIRTUAL_TRASH)]
        self.assertEqual(_trash(folders), ".#evolution/Trash")


@unittest.skipUnless(_HAVE_CAMEL, "Camel typelib not installed")
class ServerRoleLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(
            folder_role_cache, "_CACHE_ROOT", Path(directory.name)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = mock.Mock()
        self.store.initial_setup_sync.return_value = (True, dict(GMAIL_SETUP))
        self._set_connected(True)
        self.service = self._service()

    def _service(self) -> MailService:
        service = MailService(registry=mock.Mock())
        service._backend_for_account = mock.Mock(return_value="imapx")
        return service

    def _set_connected(self, connected: bool) -> None:
        status = Camel.ServiceConnectionStatus
        self.store.get_connection_status.return_value = (
            status.CONNECTED if connected else status.DISCONNECTED
        )
        self.store.get_online.return_value = connected

    def _lookup(self, service: MailService | None = None) -> dict[int, str]:
        service = service or self.service
        return service._server_folder_roles_unlocked("acct-1", self.store)

    def test_asks_camel_once_while_connected(self) -> None:
        self.assertEqual(self._lookup()[TRASH], "[Google Mail]/Bin")
        self.assertEqual(self._lookup()[TRASH], "[Google Mail]/Bin")
        self.assertEqual(self.store.initial_setup_sync.call_count, 1)

    def test_offline_start_reuses_the_saved_answer(self) -> None:
        self._lookup()
        self.store.initial_setup_sync.reset_mock()
        self._set_connected(False)
        self.assertEqual(
            self._lookup(self._service())[TRASH], "[Google Mail]/Bin"
        )
        self.store.initial_setup_sync.assert_not_called()

    def test_camel_is_not_asked_without_network(self) -> None:
        self.service._network_available = False
        self.assertEqual(self._lookup(), {})
        self.store.initial_setup_sync.assert_not_called()

    def test_asks_after_an_offline_start(self) -> None:
        self._set_connected(False)
        self.assertEqual(self._lookup(), {})
        self._set_connected(True)
        self.assertEqual(self._lookup()[DRAFTS], "[Google Mail]/Drafts")

    def test_failure_keeps_the_saved_answer(self) -> None:
        self._lookup()
        self.store.initial_setup_sync.side_effect = GLib.Error("boom")
        with self.assertLogs("post.mail.eds", level="WARNING"):
            roles = self._lookup(self._service())
        self.assertEqual(roles[DRAFTS], "[Google Mail]/Drafts")

    def test_empty_answer_does_not_replace_the_saved_one(self) -> None:
        self._lookup()
        self.store.initial_setup_sync.return_value = (True, {})
        self.assertEqual(
            self._lookup(self._service())[TRASH], "[Google Mail]/Bin"
        )

    def test_other_backends_are_not_asked(self) -> None:
        self.service._backend_for_account = mock.Mock(return_value="microsoft365")
        self.assertEqual(self._lookup(), {})
        self.store.initial_setup_sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
