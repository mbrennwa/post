# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""IMAP sent copies go to the server's Sent folder (#569)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from post.mail import folder_role_cache
from post.mail.folders import (
    apply_folder_roles,
    find_sent_folder,
    folder_roles_from_setup,
)

try:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    from post.mail.eds import MailService

    _HAVE_CAMEL = True
except (ImportError, ValueError):  # pragma: no cover - environment dependent
    _HAVE_CAMEL = False

SENT = 5120
SENT_KEY = "Submission:Mail Submission:sent-folder:f"


def _folders(*names: str) -> list[dict]:
    return [{"full_name": name, "display_name": name, "flags": 0} for name in names]


def _resolve(folders: list[dict], setup: dict[str, str]) -> list[dict]:
    return apply_folder_roles(
        folders, configured={}, server=folder_roles_from_setup(setup)
    )


class SentRoleTests(unittest.TestCase):
    def test_camel_key_matches_the_library(self) -> None:
        if not _HAVE_CAMEL:
            self.skipTest("Camel typelib not installed")
        self.assertEqual(Camel.STORE_SETUP_SENT_FOLDER, SENT_KEY)
        self.assertEqual(int(Camel.FolderInfoFlags.TYPE_SENT), SENT)

    def test_server_sent_beats_a_preferred_name(self) -> None:
        folders = _folders("Sent", "Sent Items", "Sent Messages")
        resolved = _resolve(folders, {SENT_KEY: "Sent"})
        self.assertEqual(find_sent_folder(resolved)["full_name"], "Sent")

    def test_translated_server_folder_is_found(self) -> None:
        resolved = _resolve(_folders("Gesendet", "Sent"), {SENT_KEY: "Gesendet"})
        self.assertEqual(find_sent_folder(resolved)["full_name"], "Gesendet")

    def test_name_ranking_applies_without_an_answer(self) -> None:
        resolved = _resolve(_folders("Sent", "Sent Items"), {})
        self.assertEqual(find_sent_folder(resolved)["full_name"], "Sent Items")


@unittest.skipUnless(_HAVE_CAMEL, "Camel typelib not installed")
class SentCopyFolderTests(unittest.TestCase):
    """The whole path: Camel's answer, the folder list, the sent-copy choice."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.object(
            folder_role_cache, "_CACHE_ROOT", Path(directory.name)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _service(self, *, sent_setting: str, connected: bool = True) -> MailService:
        service = MailService(registry=mock.Mock())
        service.get_account = mock.Mock(
            return_value=mock.Mock(identity_uid="id-1", backend="imapx")
        )
        service._backend_for_account = mock.Mock(return_value="imapx")
        service._configured_folder_roles = mock.Mock(return_value={})
        submission = mock.Mock()
        submission.get_use_sent_folder.return_value = True
        submission.get_sent_folder.return_value = sent_setting
        identity = mock.Mock()
        identity.has_extension.return_value = True
        identity.get_extension.return_value = submission
        service.registry.ref_source.return_value = identity

        store = mock.Mock()
        status = Camel.ServiceConnectionStatus
        store.get_connection_status.return_value = (
            status.CONNECTED if connected else status.DISCONNECTED
        )
        store.get_online.return_value = connected
        store.initial_setup_sync.return_value = (True, {SENT_KEY: "Sent"})

        def list_folders(account_uid: str) -> list[dict]:
            return service._apply_folder_roles_unlocked(
                account_uid, store, _folders("Sent", "Sent Messages")
            )

        service._list_folders_unlocked = list_folders
        return service

    def test_default_setting_uses_the_server_folder(self) -> None:
        for setting in ("", "folder://local/Sent"):
            with self.subTest(setting=setting):
                service = self._service(sent_setting=setting)
                self.assertEqual(service._sent_folder_name_unlocked("acct-1"), "Sent")

    def test_account_setting_wins(self) -> None:
        service = self._service(sent_setting="folder://acct-1/Sent%20Messages")
        self.assertEqual(
            service._sent_folder_name_unlocked("acct-1"), "Sent Messages"
        )

    def test_offline_start_reuses_the_saved_folder(self) -> None:
        self._service(sent_setting="")._sent_folder_name_unlocked("acct-1")
        offline = self._service(sent_setting="", connected=False)
        self.assertEqual(offline._sent_folder_name_unlocked("acct-1"), "Sent")


if __name__ == "__main__":
    unittest.main()
