# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#568: translated special folders are handled by their role, not only by name."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from post.mail import folder_role_cache
from post.mail import folder_role_registry as registry
from post.mail import folder_status_cache
from post.mail.correspondents import folder_feeds_correspondents
from post.mail.folders import (
    filter_sidebar_folders,
    is_drafts_folder_name,
    is_sent_folder_name_fallback,
)
from post.mail.message_list_state import (
    OFFLINE_PRIORITY_ARCHIVE,
    OFFLINE_PRIORITY_JUNK,
    OFFLINE_PRIORITY_ORDINARY,
    OFFLINE_PRIORITY_TRASH,
    is_archive_folder_name,
    is_heavy_folder_name,
    is_junk_folder_name,
    is_trash_or_junk_folder_name,
    offline_folder_priority,
)

GERMAN_TREE = [
    {"full_name": "INBOX", "display_name": "Posteingang", "flags": registry.TYPE_INBOX},
    {"full_name": "Papierkorb", "display_name": "Papierkorb", "flags": registry.TYPE_TRASH},
    {"full_name": "Spamverdacht", "display_name": "Spamverdacht", "flags": registry.TYPE_JUNK},
    {"full_name": "Entwürfe", "display_name": "Entwürfe", "flags": registry.TYPE_DRAFTS},
    {"full_name": "Gesendet", "display_name": "Gesendet", "flags": registry.TYPE_SENT},
    {"full_name": "Archiv", "display_name": "Archiv", "flags": registry.TYPE_ARCHIVE},
    {"full_name": "Projekte", "display_name": "Projekte", "flags": 0},
]


class RegistryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        self.addCleanup(registry.reset_for_tests)


class TranslatedRolesFromTreeTests(RegistryTestCase):
    def setUp(self) -> None:
        super().setUp()
        registry.note_folder_tree("acct-de", GERMAN_TREE)

    def test_unknown_before_the_tree_is_seen(self) -> None:
        registry.reset_for_tests()
        self.assertFalse(is_heavy_folder_name("Papierkorb"))

    def test_heavy_and_kind_checks(self) -> None:
        for name in ("Papierkorb", "Spamverdacht", "Archiv"):
            self.assertTrue(is_heavy_folder_name(name), name)
            self.assertTrue(is_heavy_folder_name(name, "acct-de"), name)
        self.assertFalse(is_heavy_folder_name("Projekte"))
        self.assertFalse(is_heavy_folder_name("Gesendet"))
        self.assertTrue(is_archive_folder_name("Archiv", "acct-de"))
        self.assertTrue(is_junk_folder_name("Spamverdacht", "acct-de"))
        self.assertFalse(is_junk_folder_name("Papierkorb", "acct-de"))
        self.assertTrue(is_trash_or_junk_folder_name("Papierkorb", "acct-de"))

    def test_role_is_per_account(self) -> None:
        self.assertFalse(is_heavy_folder_name("Papierkorb", "acct-other"))

    def test_english_names_still_match(self) -> None:
        self.assertTrue(is_heavy_folder_name("Trash"))
        self.assertTrue(is_heavy_folder_name("[Gmail]/All Mail"))
        self.assertTrue(is_junk_folder_name("Spam"))

    def test_offline_priority(self) -> None:
        self.assertEqual(offline_folder_priority("Spamverdacht"), OFFLINE_PRIORITY_JUNK)
        self.assertEqual(offline_folder_priority("Papierkorb"), OFFLINE_PRIORITY_TRASH)
        self.assertEqual(
            offline_folder_priority("Archiv", account_uid="acct-de"),
            OFFLINE_PRIORITY_ARCHIVE,
        )
        self.assertEqual(offline_folder_priority("Projekte"), OFFLINE_PRIORITY_ORDINARY)

    def test_correspondents_skip_translated_junk_and_drafts(self) -> None:
        self.assertFalse(folder_feeds_correspondents("Spamverdacht", "acct-de"))
        self.assertFalse(folder_feeds_correspondents("Entwürfe", "acct-de"))
        self.assertTrue(folder_feeds_correspondents("Projekte", "acct-de"))
        self.assertTrue(folder_feeds_correspondents("Gesendet", "acct-de"))

    def test_drafts_and_sent_by_name_only(self) -> None:
        self.assertTrue(is_drafts_folder_name([], "Entwürfe", account_uid="acct-de"))
        self.assertTrue(is_sent_folder_name_fallback("Gesendet", "acct-de"))
        self.assertTrue(is_sent_folder_name_fallback("Gesendet"))
        self.assertFalse(is_sent_folder_name_fallback("Projekte", "acct-de"))

    def test_saved_counts_follow_trash_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            folder_status_cache, "_CACHE_ROOT", Path(directory)
        ):
            # Small trusted Trash totals are kept; Archive totals under 1000 are not.
            self.assertEqual(
                folder_status_cache.observe("acct-de", "Papierkorb", 0, 40, trusted=True),
                (0, 40),
            )
            self.assertEqual(
                folder_status_cache.load("acct-de", "Papierkorb"), (0, 40)
            )

    def test_virtual_and_post_folders_are_not_registered(self) -> None:
        registry.note_folder_tree(
            "acct-v",
            [
                {"full_name": ".#evolution/Trash", "flags": registry.TYPE_TRASH | 32},
                {"full_name": "Noselect", "flags": registry.TYPE_ARCHIVE | 1},
            ],
        )
        self.assertEqual(registry.role_of(".#evolution/Trash", "acct-v"), 0)
        self.assertEqual(registry.role_of("Noselect", "acct-v"), 0)

    def test_accounts_that_disagree_give_no_role_without_an_account(self) -> None:
        registry.note_folder_tree(
            "acct-x",
            [{"full_name": "Papierkorb", "flags": registry.TYPE_ARCHIVE}],
        )
        self.assertEqual(registry.role_of("Papierkorb"), 0)
        self.assertEqual(registry.role_of("Papierkorb", "acct-de"), registry.TYPE_TRASH)


class SavedServerRolesTests(RegistryTestCase):
    def test_saved_server_roles_are_used_before_folders_are_listed(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            folder_role_cache, "_CACHE_ROOT", Path(directory)
        ):
            folder_role_cache.save(
                "acct-gm",
                {registry.TYPE_TRASH: "[Google Mail]/Papierkorb"},
            )
            self.assertFalse(is_heavy_folder_name("[Google Mail]/Papierkorb", "acct-gm"))
            registry.load_saved_server_roles("acct-gm")
        self.assertTrue(is_heavy_folder_name("[Google Mail]/Papierkorb", "acct-gm"))

    def test_tree_role_wins_over_saved_server_role(self) -> None:
        registry.note_server_roles("acct-1", {registry.TYPE_ARCHIVE: "Ablage"})
        registry.note_folder_tree(
            "acct-1", [{"full_name": "Ablage", "flags": registry.TYPE_TRASH}]
        )
        self.assertEqual(registry.role_of("Ablage", "acct-1"), registry.TYPE_TRASH)


class SidebarVirtualFolderTests(unittest.TestCase):
    def test_virtual_trash_hidden_when_translated_trash_exists(self) -> None:
        folders = [
            {"full_name": "Papierkorb", "display_name": "Papierkorb", "flags": registry.TYPE_TRASH},
            {"full_name": ".#evolution/Trash", "display_name": "Papierkorb", "flags": registry.TYPE_TRASH | 32},
            {"full_name": ".#evolution/Junk", "display_name": "Spam", "flags": registry.TYPE_JUNK | 32},
        ]
        names = [f["full_name"] for f in filter_sidebar_folders(folders)]
        # No real Junk folder: the virtual one stays.
        self.assertEqual(names, ["Papierkorb", ".#evolution/Junk"])

    def test_english_names_still_hide_virtual_folders(self) -> None:
        folders = [
            {"full_name": "Trash", "display_name": "Trash", "flags": 0},
            {"full_name": ".#evolution/Trash", "display_name": "Trash", "flags": 32},
        ]
        self.assertEqual(
            [f["full_name"] for f in filter_sidebar_folders(folders)], ["Trash"]
        )


class ListFoldersFeedsRegistryTests(RegistryTestCase):
    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_list_folders_records_roles(self, _helpers_on) -> None:
        from post.mail.eds import MailService

        service = MailService(registry=mock.Mock())
        with mock.patch.object(service, "_camel_helper_call", return_value=GERMAN_TREE):
            service.list_folders("acct-de")
        self.assertTrue(is_heavy_folder_name("Papierkorb", "acct-de"))


if __name__ == "__main__":
    unittest.main()
