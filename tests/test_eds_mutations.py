# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from post.mail.camel_helper import ALLOWED_METHODS
from post.mail.eds import (
    MailService,
    _FolderMessageIndex,
    _INTERACTIVE_HELPER_METHODS,
)
from post.mail.fetch_policy import MESSAGE_READ_MAX_SECONDS


class DraftDispatchTests(unittest.TestCase):
    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=False)
    @mock.patch("post.mail.eds.run_on_mail_thread")
    def test_save_draft_uses_mail_thread(
        self, run_on_mail_thread, _helpers_off
    ) -> None:
        run_on_mail_thread.return_value = ("Drafts", "7")
        service = MailService(registry=mock.Mock())

        result = service.save_draft(
            "acct-1",
            subject="Hi",
            body="Body",
        )

        run_on_mail_thread.assert_called_once()
        self.assertEqual(
            run_on_mail_thread.call_args.args[0].__name__,
            "_save_draft_unlocked",
        )
        self.assertEqual(result, ("Drafts", "7"))

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_save_draft_uses_helper_when_enabled(self, _helpers_on) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", return_value=("Drafts", "9")
        ) as helper_call:
            result = service.save_draft("acct-1", subject="Hi", body="Body")
        self.assertEqual(result, ("Drafts", "9"))
        helper_call.assert_called_once()
        self.assertEqual(helper_call.call_args.args[0], "save_draft")

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_empty_folder_uses_helper_when_enabled(self, _helpers_on) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_camel_helper_call",
            return_value={"removed_count": 3},
        ) as helper_call:
            result = service.empty_folder("acct-1", "Trash")
        self.assertEqual(result["removed_count"], 3)
        helper_call.assert_called_once_with(
            "empty_folder", "acct-1", ["acct-1", "Trash"]
        )

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_delete_folder_uses_helper_when_enabled(self, _helpers_on) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", return_value=None
        ) as helper_call:
            service.delete_folder("acct-1", "Old")
        helper_call.assert_called_once_with(
            "delete_folder", "acct-1", ["acct-1", "Old"]
        )

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_create_and_rename_folder_use_helper_when_enabled(
        self, _helpers_on
    ) -> None:
        """#572: the window process's store does not know the folders."""
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_camel_helper_call",
            side_effect=["Parent/New", "Parent/Renamed"],
        ) as helper_call, mock.patch.object(
            service, "_create_folder_unlocked"
        ) as local_create, mock.patch.object(
            service, "_rename_folder_unlocked"
        ) as local_rename:
            created = service.create_folder("acct-1", "Parent", "New")
            renamed = service.rename_folder("acct-1", "Parent/New", "Renamed")
        self.assertEqual(created, "Parent/New")
        self.assertEqual(renamed, "Parent/Renamed")
        self.assertEqual(
            helper_call.call_args_list,
            [
                mock.call("create_folder", "acct-1", ["acct-1", "Parent", "New"]),
                mock.call(
                    "rename_folder", "acct-1", ["acct-1", "Parent/New", "Renamed"]
                ),
            ],
        )
        local_create.assert_not_called()
        local_rename.assert_not_called()

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_folder_operations_preempt_helper_work_first(self, _helpers_on) -> None:
        """#572: background downloads are stopped first; a refresh is not."""
        service = MailService(registry=mock.Mock())
        events: list[str] = []
        with mock.patch.object(
            service,
            "preempt_account_helper_op",
            side_effect=lambda uid, scope: events.append(f"preempt {uid} {scope}"),
        ), mock.patch.object(
            service,
            "_camel_helper_call",
            side_effect=lambda method, *_a, **_k: events.append(method) or "X",
        ):
            service.create_folder("acct-1", None, "New")
            service.rename_folder("acct-1", "Old", "New")
            service.delete_folder("acct-1", "New")
        self.assertEqual(
            events,
            [
                "preempt acct-1 background",
                "create_folder",
                "preempt acct-1 background",
                "rename_folder",
                "preempt acct-1 background",
                "delete_folder",
            ],
        )

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_failed_preempt_does_not_stop_the_operation(self, _helpers_on) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "preempt_account_helper_op", side_effect=RuntimeError("gone")
        ), mock.patch.object(
            service, "_camel_helper_call", return_value="Renamed"
        ) as helper_call:
            self.assertEqual(service.rename_folder("acct-1", "Old", "Renamed"), "Renamed")
        helper_call.assert_called_once()

    def test_folder_mutations_are_allowed_in_helper(self) -> None:
        for method in ("create_folder", "rename_folder", "delete_folder"):
            self.assertIn(method, ALLOWED_METHODS)

    def test_create_folder_unlocked_returns_full_name_under_parent(self) -> None:
        """#572: Camel's folder info can hold only the last name part."""
        service = MailService(registry=mock.Mock())
        service.get_account = mock.Mock(return_value=mock.Mock(backend="imapx"))
        store = mock.Mock()
        service._get_store_unlocked = mock.Mock(return_value=store)
        cases = [
            # (parent, reported full_name, expected)
            ("Parent", "Child", "Parent/Child"),
            ("Parent", "Parent/Child", "Parent/Child"),
            ("Parent", None, "Parent/Child"),
            (None, "Child", "Child"),
            (None, None, "Child"),
        ]
        for parent, reported, expected in cases:
            with self.subTest(parent=parent, reported=reported):
                # A struct with a field, no get_full_name method.
                store.create_folder_sync.return_value = mock.Mock(
                    spec=["full_name"], full_name=reported
                )
                self.assertEqual(
                    service._create_folder_unlocked("acct-1", parent, "Child"),
                    expected,
                )

    def test_save_draft_unlocked_appends_locally(self) -> None:
        service = MailService(registry=mock.Mock())
        account = mock.Mock()
        account.from_address = "user@example.com"
        account.from_name = "User"
        account.email = "user@example.com"
        service.get_account = mock.Mock(return_value=account)
        service._drafts_folder_name_unlocked = mock.Mock(return_value="Drafts")
        service._append_draft_unlocked = mock.Mock(return_value="draft-1")

        with mock.patch(
            "post.mail.eds.build_draft_mime_message",
            return_value=mock.Mock(),
        ):
            folder_name, uid = service._save_draft_unlocked(
                "acct-1",
                to=["bob@example.com"],
                cc=None,
                bcc=None,
                subject="Hi",
                body="Body",
                body_html=None,
                in_reply_to=None,
                references=None,
                existing_uid=None,
                drafts_folder_name=None,
            )

        service._append_draft_unlocked.assert_called_once()
        self.assertEqual((folder_name, uid), ("Drafts", "draft-1"))

    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_read_compose_attachments_uses_camel_helper(
        self, _helpers_on
    ) -> None:
        service = MailService(registry=mock.Mock())
        payload = [
            {
                "filename": "notes.txt",
                "mime_type": "text/plain",
                "data": b"hello",
            }
        ]
        with mock.patch.object(
            service,
            "_camel_helper_call",
            return_value=payload,
        ) as helper_call:
            result = service.read_compose_attachments("acct-1", "INBOX", "1")

        helper_call.assert_called_once_with(
            "read_compose_attachment_payloads",
            "acct-1",
            ["acct-1", "INBOX", "1"],
            timeout=MESSAGE_READ_MAX_SECONDS + 60.0,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].filename, "notes.txt")
        self.assertEqual(result[0].mime_type, "text/plain")
        self.assertEqual(result[0].data, b"hello")
        self.assertIn("read_compose_attachment_payloads", ALLOWED_METHODS)
        self.assertIn(
            "read_compose_attachment_payloads", _INTERACTIVE_HELPER_METHODS
        )

    def test_read_attachment_data_uses_camel_helper(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_camel_helper_call",
            return_value=("file.txt", b"data"),
        ) as helper_call:
            result = service.read_attachment_data("acct-1", "INBOX", "1", 0)

        helper_call.assert_called_once_with(
            "read_attachment_data",
            "acct-1",
            ["acct-1", "INBOX", "1", 0],
        )
        self.assertEqual(result, ("file.txt", b"data"))

    def test_toggle_message_seen_uses_local_first(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_local_first_toggle_flag",
            return_value={"updates": [], "queued": True},
        ) as local_first:
            service.toggle_message_seen("acct-1", "INBOX", "42")

        local_first.assert_called_once_with(
            "acct-1", "INBOX", "42", flag_name="seen"
        )

    def test_move_messages_to_trash_uses_local_first(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_local_first_transfer",
            return_value={"moved_uids": ["1"], "queued": True},
        ) as local_first:
            result = service.move_messages_to_trash("acct-1", "INBOX", ["1"])

        local_first.assert_called_once_with(
            "acct-1",
            "INBOX",
            ["1"],
            op_type="move_to_trash",
            destination_folder=None,
            message_rows=None,
        )
        self.assertEqual(result["queued"], True)

    def test_archive_messages_uses_local_first(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service,
            "_local_first_transfer",
            return_value={"moved_uids": ["1"], "queued": True},
        ) as local_first:
            service.archive_messages("acct-1", "INBOX", ["1"])

        local_first.assert_called_once_with(
            "acct-1",
            "INBOX",
            ["1"],
            op_type="archive",
            destination_folder=None,
            message_rows=None,
        )


class FolderIndexInvalidationTests(unittest.TestCase):
    def test_invalidate_folder_index_keeps_correspondent_cache(self) -> None:
        service = MailService(registry=mock.Mock())
        cached = [mock.Mock()]
        service._correspondent_indexes["acct-1"] = cached

        service.invalidate_folder_index("acct-1", "Drafts")

        self.assertIs(service._correspondent_indexes.get("acct-1"), cached)

    def test_invalidate_correspondent_index_clears_cache(self) -> None:
        service = MailService(registry=mock.Mock())
        service._correspondent_indexes["acct-1"] = [mock.Mock()]

        service.invalidate_correspondent_index("acct-1")

        self.assertNotIn("acct-1", service._correspondent_indexes)


class InboxFolderNameTests(unittest.TestCase):
    def test_get_inbox_folder_name_uses_cached_tree(self) -> None:
        service = MailService(registry=mock.Mock())
        service._folder_tree_cache["acct-1"] = [
            {
                "full_name": "[Gmail]/Inbox",
                "display_name": "Inbox",
                "folder_type": 1,
            }
        ]

        with mock.patch.object(service, "list_folders") as list_folders:
            inbox = service.get_inbox_folder_name("acct-1")

        list_folders.assert_not_called()
        self.assertEqual(inbox, "[Gmail]/Inbox")

    def test_guess_inbox_from_folder_index(self) -> None:
        service = MailService(registry=mock.Mock())
        with mock.patch(
            "post.mail.eds.folder_index_cache.cached_folder_names",
            return_value=["Sent", "Inbox", "Archive"],
        ):
            self.assertEqual(
                service.guess_inbox_from_folder_index("acct-1"), "Inbox"
            )

    def test_guess_inbox_from_folder_index_prefers_newer_spelling(self) -> None:
        service = MailService(registry=mock.Mock())

        def _load(_account: str, folder_name: str):
            if folder_name == "INBOX":
                return ([{"uid": "old", "sort_date": 100}], 0, 56)
            if folder_name == "Inbox":
                return ([{"uid": "new", "sort_date": 200}], 0, 8)
            return None

        with mock.patch(
            "post.mail.eds.folder_index_cache.cached_folder_names",
            return_value=["INBOX", "Inbox", "Archive"],
        ), mock.patch(
            "post.mail.eds.folder_index_cache.load",
            side_effect=_load,
        ):
            self.assertEqual(
                service.guess_inbox_from_folder_index("acct-1"), "Inbox"
            )


class ListFoldersOfflineBootstrapTests(unittest.TestCase):
    def test_offline_uses_local_bootstrap_when_no_memory_cache(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = False
        local_folders = [
            {
                "full_name": "INBOX",
                "display_name": "Inbox",
                "unread": -1,
                "total": -1,
                "flags": 1024,
            }
        ]

        with mock.patch.object(
            service,
            "_list_folders_from_local_store_unlocked",
            return_value=local_folders,
        ) as local_bootstrap:
            result = service._list_folders_unlocked("acct-1")

        local_bootstrap.assert_called_once_with("acct-1")
        self.assertEqual(result, local_folders)
        self.assertEqual(service._folder_tree_cache["acct-1"], local_folders)

    def test_offline_prefers_memory_cache_over_local_bootstrap(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = False
        cached = [{"full_name": "Sent", "display_name": "Sent"}]
        service._folder_tree_cache["acct-1"] = cached

        with mock.patch.object(
            service,
            "_list_folders_from_local_store_unlocked",
        ) as local_bootstrap:
            result = service._list_folders_unlocked("acct-1")

        local_bootstrap.assert_not_called()
        self.assertEqual(result, cached)

    def test_server_failure_falls_back_to_local_bootstrap(self) -> None:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        service = MailService(registry=mock.Mock())
        service._network_available = True
        store = mock.Mock()
        store.get_folder_info_sync.side_effect = GLib.Error.new_literal(
            GLib.quark_from_string("g-io-error-quark"),
            "Network is unreachable",
            39,
        )
        local_folders = [{"full_name": "INBOX", "display_name": "Inbox"}]

        with (
            mock.patch.object(service, "_get_store_unlocked", return_value=store),
            mock.patch.object(
                service,
                "_list_folders_from_local_store_unlocked",
                return_value=local_folders,
            ) as local_bootstrap,
        ):
            result = service._list_folders_unlocked("acct-1")

        local_bootstrap.assert_called_once_with("acct-1")
        self.assertEqual(result, local_folders)

    def test_sign_in_failure_falls_back_to_local_bootstrap(self) -> None:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        service = MailService(registry=mock.Mock())
        service._network_available = True
        store = mock.Mock()
        store.get_folder_info_sync.side_effect = GLib.Error.new_literal(
            GLib.quark_from_string("g-io-error-quark"),
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043",
            4,
        )
        local_folders = [{"full_name": "INBOX", "display_name": "Inbox"}]

        with (
            mock.patch.object(service, "_get_store_unlocked", return_value=store),
            mock.patch.object(
                service,
                "_list_folders_from_local_store_unlocked",
                return_value=local_folders,
            ) as local_bootstrap,
        ):
            result = service._list_folders_unlocked("acct-1")

        local_bootstrap.assert_called_once_with("acct-1")
        self.assertEqual(result, local_folders)
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_null_folder_info_does_not_cache_empty(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        cached = [{"full_name": "Inbox", "display_name": "Inbox"}]
        service._folder_tree_cache["acct-1"] = list(cached)
        store = mock.Mock()
        store.get_folder_info_sync.return_value = None

        with mock.patch.object(service, "_get_store_unlocked", return_value=store):
            result = service._list_folders_unlocked("acct-1")

        self.assertEqual(result, cached)
        self.assertEqual(service._folder_tree_cache["acct-1"], cached)

    def test_null_folder_info_without_cache_raises(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        store = mock.Mock()
        store.get_folder_info_sync.return_value = None

        with (
            mock.patch.object(service, "_get_store_unlocked", return_value=store),
            mock.patch.object(
                service,
                "_list_folders_from_local_store_unlocked",
                return_value=[],
            ),
        ):
            with self.assertRaises(RuntimeError):
                service._list_folders_unlocked("acct-1")

        self.assertNotIn("acct-1", service._folder_tree_cache)

    def test_cancelled_folder_list_raises(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        service = MailService(registry=mock.Mock())
        cancellable = Gio.Cancellable()
        cancellable.cancel()

        with self.assertRaises(GLib.Error) as ctx:
            service._list_folders_unlocked("acct-1", cancellable=cancellable)
        self.assertTrue(
            ctx.exception.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED)
        )

    def test_cancelled_folder_list_uses_cache(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        service = MailService(registry=mock.Mock())
        cached = [{"full_name": "Inbox", "display_name": "Inbox"}]
        service._folder_tree_cache["acct-1"] = cached
        cancellable = Gio.Cancellable()
        cancellable.cancel()

        result = service._list_folders_unlocked("acct-1", cancellable=cancellable)
        self.assertEqual(result, cached)


class OfflineTransferQueueTests(unittest.TestCase):
    def test_transfer_queues_when_offline(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = False
        folder = mock.Mock()
        folder.get_full_name.return_value = "Trash"
        source_folder = mock.Mock()
        service._open_folder_unlocked = mock.Mock(return_value=source_folder)
        service._transfer_uids_in_folder = mock.Mock(return_value=["1"])

        with mock.patch.object(
            service,
            "_queue_transfer_operation_unlocked",
            return_value={"moved_uids": ["1"], "queued": True},
        ) as queue_transfer:
            result = service._transfer_messages_unlocked(
                "acct-1",
                "INBOX",
                ["1"],
                folder,
                op_type="move_to_trash",
            )

        queue_transfer.assert_called_once()
        self.assertTrue(result.get("queued"))

    def test_transfer_queues_when_goa_needs_sign_in(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        service.set_account_connect_health("acct-1", "needs_sign_in")
        folder = mock.Mock()
        folder.get_full_name.return_value = "Trash"
        source_folder = mock.Mock()
        service._open_folder_unlocked = mock.Mock(return_value=source_folder)
        service._transfer_uids_in_folder = mock.Mock(return_value=["1"])

        with mock.patch.object(
            service,
            "_queue_transfer_operation_unlocked",
            return_value={"moved_uids": ["1"], "queued": True},
        ) as queue_transfer:
            result = service._transfer_messages_unlocked(
                "acct-1",
                "INBOX",
                ["1"],
                folder,
                op_type="move_to_trash",
            )

        queue_transfer.assert_called_once()
        self.assertTrue(result.get("queued"))

    def test_transfer_queues_on_sign_in_error(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Trash"
        dest.freeze = mock.Mock()
        dest.thaw = mock.Mock()
        source = mock.Mock()
        source.freeze = mock.Mock()
        source.thaw = mock.Mock()
        source.transfer_messages_to_sync.side_effect = RuntimeError(
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043"
        )
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service.get_account_transfer_state = mock.Mock(return_value="idle")
        service.set_account_transfer_state = mock.Mock()

        with mock.patch.object(
            service,
            "_queue_transfer_operation_unlocked",
            return_value={"moved_uids": ["1"], "queued": True},
        ) as queue_transfer:
            result = service._transfer_messages_unlocked(
                "acct-1",
                "INBOX",
                ["1"],
                dest,
                op_type="move_to_trash",
            )

        queue_transfer.assert_called_once()
        self.assertTrue(result.get("queued"))
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")


class TransferUidFilterTests(unittest.TestCase):
    def test_empty_filtered_transfer_raises(self) -> None:
        service = MailService(registry=mock.Mock())
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        source_folder = mock.Mock()
        service._open_folder_unlocked = mock.Mock(return_value=source_folder)
        service._transfer_uids_in_folder = mock.Mock(return_value=[])

        with self.assertRaises(ValueError) as ctx:
            service._transfer_messages_unlocked(
                "acct-1",
                "INBOX",
                ["AQMkADAwATM0MDAAMS0"],
                dest,
                op_type="archive",
            )
        self.assertIn("No matching messages", str(ctx.exception))

    def test_transfer_uids_keeps_opaque_graph_uids(self) -> None:
        folder = mock.Mock()
        opaque = "AQMkADAwATM0MDAAMS0"
        with mock.patch(
            "post.mail.eds.folder_get_message_info",
            return_value=mock.Mock(),
        ):
            uids = MailService._transfer_uids_in_folder(folder, [opaque, "0", ""])
        self.assertEqual(uids, [opaque])


class TransferFinalizeTests(unittest.TestCase):
    def test_transfer_returns_even_when_finalize_soft_fails(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        dest.get_unread_message_count.return_value = 0
        dest.get_message_count.return_value = 1
        source = mock.Mock()
        source.transfer_messages_to_sync.return_value = (True, ["dest-1"])
        source.get_unread_message_count.return_value = 0
        source.get_message_count.return_value = 0
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._remove_messages_from_cache = mock.Mock()
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(return_value=(-1, -1))
        service._update_cached_folder_counts = mock.Mock()
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()

        result = service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            ["opaque-1"],
            dest,
            op_type="archive",
        )

        self.assertEqual(result["moved_uids"], ["opaque-1"])
        self.assertEqual(result["destination_folder"], "Archive")
        service._finalize_folder_transfer_unlocked.assert_called_once()
        dest.synchronize_message_sync.assert_called()
        service._prune_folder_summary_uids_unlocked.assert_called_once_with(
            source, ["opaque-1"]
        )

    def test_finalize_skips_sync_and_refresh_for_microsoft365(self) -> None:
        service = MailService(registry=mock.Mock())
        service._accounts_by_uid["acct-1"] = mock.Mock(backend="microsoft365")
        source = mock.Mock()
        dest = mock.Mock()
        service._commit_folder_transfer_unlocked = mock.Mock()

        service._finalize_folder_transfer_unlocked(
            "acct-1",
            source,
            dest,
            source_folder_name="Inbox",
            dest_name="Archive",
        )

        service._commit_folder_transfer_unlocked.assert_not_called()
        source.refresh_info_sync.assert_not_called()
        dest.refresh_info_sync.assert_not_called()

    def test_finalize_soft_fails_when_refresh_cancelled(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        service = MailService(registry=mock.Mock())
        service._accounts_by_uid["acct-1"] = mock.Mock(backend="imapx")
        source = mock.Mock()
        dest = mock.Mock()

        def cancelled_refresh(_cancellable=None) -> None:
            raise GLib.Error.new_literal(
                Gio.io_error_quark(),
                "Operation was cancelled",
                Gio.IOErrorEnum.CANCELLED,
            )

        source.refresh_info_sync.side_effect = cancelled_refresh
        service._commit_folder_transfer_unlocked = mock.Mock()

        # Should not raise — soft-fail after successful move.
        service._finalize_folder_transfer_unlocked(
            "acct-1",
            source,
            dest,
            source_folder_name="Inbox",
            dest_name="Archive",
        )

    def test_transfer_freezes_folders_around_camel_call(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        dest.get_unread_message_count.return_value = 0
        dest.get_message_count.return_value = 1
        source = mock.Mock()
        source.transfer_messages_to_sync.return_value = (True, ["dest-1"])
        source.get_unread_message_count.return_value = 0
        source.get_message_count.return_value = 0
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._remove_messages_from_cache = mock.Mock()
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(return_value=(-1, -1))
        service._update_cached_folder_counts = mock.Mock()
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()

        service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            ["opaque-1"],
            dest,
            op_type="archive",
        )

        source.freeze.assert_called_once()
        dest.freeze.assert_called_once()
        source.thaw.assert_called_once()
        dest.thaw.assert_called_once()
        service._prune_folder_summary_uids_unlocked.assert_called_once()

    def test_transfer_timeout_soft_succeeds_when_source_uids_gone(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        dest.get_unread_message_count.return_value = 1
        dest.get_message_count.return_value = 1
        source = mock.Mock()
        source.get_unread_message_count.return_value = 0
        source.get_message_count.return_value = 0

        def timed_out_transfer(*_args, **_kwargs):
            raise GLib.Error.new_literal(
                Gio.io_error_quark(),
                "Operation was cancelled",
                Gio.IOErrorEnum.CANCELLED,
            )

        source.transfer_messages_to_sync.side_effect = timed_out_transfer
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._uids_missing_from_folder_unlocked = mock.Mock(
            return_value=["opaque-1"]
        )
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._remove_messages_from_cache = mock.Mock()
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(return_value=(-1, -1))
        service._update_cached_folder_counts = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()

        result = service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            ["opaque-1"],
            dest,
            op_type="archive",
        )

        self.assertEqual(result["moved_uids"], ["opaque-1"])
        service._finalize_folder_transfer_unlocked.assert_called_once()
        service._remove_messages_from_cache.assert_called_once()
        service._prune_folder_summary_uids_unlocked.assert_called_once_with(
            source, ["opaque-1"]
        )

    def test_transfer_timeout_raises_when_uids_still_present(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        source = mock.Mock()

        def timed_out_transfer(*_args, **_kwargs):
            raise GLib.Error.new_literal(
                Gio.io_error_quark(),
                "Operation was cancelled",
                Gio.IOErrorEnum.CANCELLED,
            )

        source.transfer_messages_to_sync.side_effect = timed_out_transfer
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._uids_missing_from_folder_unlocked = mock.Mock(return_value=[])

        with self.assertRaises(TimeoutError):
            service._transfer_messages_unlocked(
                "acct-1",
                "Inbox",
                ["opaque-1"],
                dest,
                op_type="archive",
            )


class FolderSummaryPruneTests(unittest.TestCase):
    def test_prune_removes_uids_touches_and_emits_changed(self) -> None:
        import gi

        gi.require_version("Camel", "1.2")
        from gi.repository import Camel

        folder = mock.Mock()
        summary = mock.Mock()
        summary.remove_uids.return_value = True
        folder.get_folder_summary.return_value = summary
        changes = mock.Mock()
        with mock.patch.object(Camel.FolderChangeInfo, "new", return_value=changes):
            MailService._prune_folder_summary_uids_unlocked(
                folder, ["opaque-1", "opaque-2"]
            )

        summary.remove_uids.assert_called_once_with(["opaque-1", "opaque-2"])
        summary.touch.assert_called_once()
        summary.save.assert_called_once()
        self.assertEqual(changes.remove_uid.call_count, 2)
        folder.changed.assert_called_once_with(changes)

    def test_prune_falls_back_to_remove_uid(self) -> None:
        import gi

        gi.require_version("Camel", "1.2")
        from gi.repository import Camel

        folder = mock.Mock()
        summary = mock.Mock()
        summary.remove_uids.side_effect = RuntimeError("batch unsupported")
        summary.remove_uid.return_value = True
        folder.get_folder_summary.return_value = summary
        changes = mock.Mock()
        with mock.patch.object(Camel.FolderChangeInfo, "new", return_value=changes):
            MailService._prune_folder_summary_uids_unlocked(folder, ["uid-1"])

        summary.remove_uid.assert_called_once_with("uid-1")
        summary.touch.assert_called_once()
        summary.save.assert_called_once()

    def test_prune_failure_does_not_raise(self) -> None:
        folder = mock.Mock()
        folder.get_folder_summary.side_effect = RuntimeError("no summary")
        MailService._prune_folder_summary_uids_unlocked(folder, ["uid-1"])


class TransferBusyStateTests(unittest.TestCase):
    def test_transfer_clears_busy_state_on_success(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        dest.get_unread_message_count.return_value = 0
        dest.get_message_count.return_value = 1
        source = mock.Mock()
        source.transfer_messages_to_sync.return_value = (True, ["dest-1"])
        source.get_unread_message_count.return_value = 0
        source.get_message_count.return_value = 0
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._remove_messages_from_cache = mock.Mock()
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(return_value=(-1, -1))
        service._update_cached_folder_counts = mock.Mock()
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()

        service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            ["opaque-1"],
            dest,
            op_type="archive",
        )

        self.assertEqual(service.get_account_transfer_state("acct-1"), "idle")

    def test_m365_transfer_fails_fast_while_busy(self) -> None:
        service = MailService(registry=mock.Mock())
        service._network_available = True
        service._accounts_by_uid["acct-1"] = mock.Mock(backend="microsoft365")
        service.set_account_transfer_state("acct-1", "busy")
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        source = mock.Mock()
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])

        with self.assertRaises(RuntimeError) as ctx:
            service._transfer_messages_unlocked(
                "acct-1",
                "Inbox",
                ["opaque-1"],
                dest,
                op_type="archive",
            )
        self.assertIn("still in progress", str(ctx.exception))
        source.transfer_messages_to_sync.assert_not_called()

    def test_timeout_escalates_to_not_responding_then_clears(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        service = MailService(registry=mock.Mock())
        service._network_available = True
        service._accounts_by_uid["acct-1"] = mock.Mock(backend="microsoft365")
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        source = mock.Mock()
        states: list[str] = []

        def timed_out_transfer(*_args, **_kwargs):
            states.append(service.get_account_transfer_state("acct-1"))
            # Simulate the watchdog timer firing while Camel is blocked.
            service.set_account_transfer_state("acct-1", "not_responding")
            states.append(service.get_account_transfer_state("acct-1"))
            raise GLib.Error.new_literal(
                Gio.io_error_quark(),
                "Operation was cancelled",
                Gio.IOErrorEnum.CANCELLED,
            )

        source.transfer_messages_to_sync.side_effect = timed_out_transfer
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=["opaque-1"])
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._uids_missing_from_folder_unlocked = mock.Mock(
            return_value=["opaque-1"]
        )
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()
        service._remove_messages_from_cache = mock.Mock()
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(return_value=(-1, -1))
        service._update_cached_folder_counts = mock.Mock()

        result = service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            ["opaque-1"],
            dest,
            op_type="archive",
        )

        self.assertEqual(result["moved_uids"], ["opaque-1"])
        self.assertIn("busy", states)
        self.assertIn("not_responding", states)
        self.assertEqual(service.get_account_transfer_state("acct-1"), "idle")

    def test_timeout_soft_success_keeps_earlier_batch_destination_uids(self) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        gi.require_version("GLib", "2.0")
        from gi.repository import Gio, GLib

        from post.mail import eds as eds_mod

        service = MailService(registry=mock.Mock())
        service._network_available = True
        service._accounts_by_uid["acct-1"] = mock.Mock(backend="microsoft365")
        dest = mock.Mock()
        dest.get_full_name.return_value = "Archive"
        source = mock.Mock()

        batch_uids = [f"src-{i}" for i in range(eds_mod._TRANSFER_MESSAGE_BATCH_SIZE + 1)]

        def transfer(batch, *_args, **_kwargs):
            if len(batch) == 1:
                raise GLib.Error.new_literal(
                    Gio.io_error_quark(),
                    "Operation was cancelled",
                    Gio.IOErrorEnum.CANCELLED,
                )
            return True, [f"dest-{uid}" for uid in batch]

        source.transfer_messages_to_sync.side_effect = transfer
        service._open_folder_unlocked = mock.Mock(return_value=source)
        service._transfer_uids_in_folder = mock.Mock(return_value=batch_uids)
        service._message_dicts_for_uids_unlocked = mock.Mock(return_value=[])
        service._uids_missing_from_folder_unlocked = mock.Mock(
            return_value=batch_uids
        )
        service._finalize_folder_transfer_unlocked = mock.Mock()
        service._prune_folder_summary_uids_unlocked = mock.Mock()
        service._remove_messages_from_cache = mock.Mock()
        service._find_moved_uids_in_folder_unlocked = mock.Mock(return_value=[])
        service._merge_moved_messages_into_dest_cache_unlocked = mock.Mock(
            return_value=(-1, -1)
        )

        result = service._transfer_messages_unlocked(
            "acct-1",
            "Inbox",
            batch_uids,
            dest,
            op_type="archive",
        )

        self.assertEqual(result["moved_uids"], batch_uids)
        self.assertEqual(
            result["destination_uids"],
            [f"dest-{uid}" for uid in batch_uids[:-1]],
        )


class RemoveMessagesFromCacheTests(unittest.TestCase):
    def test_merge_dest_cache_preserves_existing_rows_without_dest_uids(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._folder_indexes[("acct-1", "Archive")] = _FolderMessageIndex(
            messages=[{"uid": f"old-{i}", "flags": {"seen": True}} for i in range(20)],
            unread=0,
            total=20,
        )
        with mock.patch("post.mail.eds.folder_index_cache.save") as save:
            unread, total = service._merge_moved_messages_into_dest_cache_unlocked(
                "acct-1",
                "Archive",
                source_messages=[
                    {
                        "uid": "src-1",
                        "subject": "test3",
                        "flags": {"seen": True},
                    }
                ],
                destination_uids=[],
                moved_count=1,
            )
        self.assertEqual(total, 21)
        self.assertEqual(unread, 0)
        index = service._folder_indexes[("acct-1", "Archive")]
        self.assertEqual(len(index.messages), 20)
        self.assertFalse(any(message.get("uid") == "src-1" for message in index.messages))
        save.assert_called_once()

    def test_merge_dest_cache_prepends_when_dest_uids_known(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._folder_indexes[("acct-1", "Archive")] = _FolderMessageIndex(
            messages=[{"uid": "old-1", "flags": {"seen": True}}],
            unread=0,
            total=1,
        )
        with mock.patch("post.mail.eds.folder_index_cache.save"):
            unread, total = service._merge_moved_messages_into_dest_cache_unlocked(
                "acct-1",
                "Archive",
                source_messages=[
                    {"uid": "src-1", "subject": "Hi", "flags": {"seen": False}}
                ],
                destination_uids=["dest-1"],
                moved_count=1,
            )
        index = service._folder_indexes[("acct-1", "Archive")]
        self.assertEqual(index.messages[0]["uid"], "dest-1")
        self.assertEqual(index.messages[0]["subject"], "Hi")
        self.assertEqual(total, 2)
        self.assertEqual(unread, 1)

    def test_remove_persists_updated_index_to_disk(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._folder_indexes[("acct-1", "Archive")] = _FolderMessageIndex(
            messages=[
                {"uid": "keep-1", "flags": {"seen": True}},
                {"uid": "gone-1", "flags": {"seen": True}},
            ],
            unread=0,
            total=2,
        )
        with mock.patch("post.mail.eds.folder_index_cache.save") as save:
            service._remove_messages_from_cache(
                "acct-1", "Archive", ["gone-1"], unread=0, total=1
            )
        save.assert_called_once_with(
            "acct-1",
            "Archive",
            [{"uid": "keep-1", "flags": {"seen": True}}],
            0,
            1,
        )
        index = service._folder_indexes[("acct-1", "Archive")]
        self.assertEqual([m["uid"] for m in index.messages], ["keep-1"])
        self.assertEqual(index.total, 1)


class ArchiveCountTests(unittest.TestCase):
    def test_archive_read_count_uses_moved_uids(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._build_folder_index_unlocked = mock.Mock(
            return_value=_FolderMessageIndex(
                messages=[
                    {"uid": "opaque-1", "flags": {"seen": True}},
                    {"uid": "opaque-2", "flags": {"seen": False}},
                ],
                unread=1,
                total=2,
            )
        )
        service._archive_messages_unlocked = mock.Mock(
            return_value={"moved_uids": ["opaque-1"]}
        )

        result = service._archive_read_messages_unlocked("acct-1", "INBOX")
        self.assertEqual(result["archived_count"], 1)
        service._build_folder_index_unlocked.assert_called_once_with(
            "acct-1", "INBOX", sync=False
        )
        service._archive_messages_unlocked.assert_called_once_with(
            "acct-1", "INBOX", ["opaque-1"]
        )

    def test_archive_all_count_uses_moved_uids(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._build_folder_index_unlocked = mock.Mock(
            return_value=_FolderMessageIndex(
                messages=[
                    {"uid": "a"},
                    {"uid": "b"},
                ],
                unread=0,
                total=2,
            )
        )
        service._archive_messages_unlocked = mock.Mock(
            return_value={"moved_uids": []}
        )

        result = service._archive_all_messages_unlocked("acct-1", "INBOX")
        self.assertEqual(result["archived_count"], 0)
        service._build_folder_index_unlocked.assert_called_once_with(
            "acct-1", "INBOX", sync=False
        )

    def test_archive_read_unflagged_uses_local_index(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._build_folder_index_unlocked = mock.Mock(
            return_value=_FolderMessageIndex(
                messages=[
                    {"uid": "r1", "flags": {"seen": True, "flagged": False}},
                    {"uid": "r2", "flags": {"seen": True, "flagged": True}},
                    {"uid": "u1", "flags": {"seen": False, "flagged": False}},
                ],
                unread=1,
                total=3,
            )
        )
        service._archive_messages_unlocked = mock.Mock(
            return_value={"moved_uids": ["r1"]}
        )

        result = service._archive_read_unflagged_messages_unlocked("acct-1", "INBOX")
        self.assertEqual(result["archived_count"], 1)
        service._build_folder_index_unlocked.assert_called_once_with(
            "acct-1", "INBOX", sync=False
        )
        service._archive_messages_unlocked.assert_called_once_with(
            "acct-1", "INBOX", ["r1"]
        )

    def test_count_read_unflagged_uses_local_index(self) -> None:
        from post.mail.eds import _FolderMessageIndex

        service = MailService(registry=mock.Mock())
        service._build_folder_index_unlocked = mock.Mock(
            return_value=_FolderMessageIndex(
                messages=[
                    {"uid": "r1", "flags": {"seen": True, "flagged": False}},
                    {"uid": "r2", "flags": {"seen": True, "flagged": True}},
                ],
                unread=0,
                total=2,
            )
        )
        self.assertEqual(
            service._count_read_unflagged_messages_unlocked("acct-1", "INBOX"),
            1,
        )
        service._build_folder_index_unlocked.assert_called_once_with(
            "acct-1", "INBOX", sync=False
        )


class BulkArchiveHelperRoutingTests(unittest.TestCase):
    """Bulk Archive selects via helper folder list + local-first (#461)."""

    def _messages(self) -> list[dict]:
        return [
            {"uid": "r1", "flags": {"seen": True, "flagged": False}},
            {"uid": "r2", "flags": {"seen": True, "flagged": True}},
            {"uid": "u1", "flags": {"seen": False, "flagged": False}},
        ]

    def test_archive_read_uses_helper_list_and_archive_messages(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service,
                "get_folder_messages",
                return_value=(self._messages(), 1, 3, "local"),
            ) as get_folder,
            mock.patch.object(
                service,
                "archive_messages",
                return_value={"moved_uids": ["r1", "r2"]},
            ) as archive,
            mock.patch("post.mail.eds.run_on_mail_thread") as run_mail,
        ):
            result = service.archive_read_messages("acct-1", "INBOX")

        get_folder.assert_called_once_with(
            "acct-1", "INBOX", sync=False, full=True
        )
        archive.assert_called_once_with("acct-1", "INBOX", ["r1", "r2"], message_rows=mock.ANY)
        run_mail.assert_not_called()
        self.assertEqual(result["archived_count"], 2)

    def test_archive_read_unflagged_uses_helper_list(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service,
                "get_folder_messages",
                return_value=(self._messages(), 1, 3, "local"),
            ),
            mock.patch.object(
                service,
                "archive_messages",
                return_value={"moved_uids": ["r1"]},
            ) as archive,
            mock.patch("post.mail.eds.run_on_mail_thread") as run_mail,
        ):
            result = service.archive_read_unflagged_messages("acct-1", "INBOX")

        archive.assert_called_once_with("acct-1", "INBOX", ["r1"], message_rows=mock.ANY)
        run_mail.assert_not_called()
        self.assertEqual(result["archived_count"], 1)

    def test_archive_all_uses_helper_list(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service,
                "get_folder_messages",
                return_value=(self._messages(), 1, 3, "local"),
            ),
            mock.patch.object(
                service,
                "archive_messages",
                return_value={"moved_uids": ["r1", "r2", "u1"]},
            ) as archive,
            mock.patch("post.mail.eds.run_on_mail_thread") as run_mail,
        ):
            result = service.archive_all_messages("acct-1", "INBOX")

        archive.assert_called_once_with("acct-1", "INBOX", ["r1", "r2", "u1"], message_rows=mock.ANY)
        run_mail.assert_not_called()
        self.assertEqual(result["archived_count"], 3)

    def test_archive_all_empty_selection_skips_archive_messages(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service,
                "get_folder_messages",
                return_value=([], 0, 0, "local"),
            ),
            mock.patch.object(service, "archive_messages") as archive,
            mock.patch("post.mail.eds.run_on_mail_thread") as run_mail,
        ):
            result = service.archive_all_messages("acct-1", "INBOX")

        archive.assert_not_called()
        run_mail.assert_not_called()
        self.assertEqual(result["archived_count"], 0)
        self.assertEqual(result["source_folder_unread"], 0)
        self.assertEqual(result["source_folder_total"], 0)

    def test_count_read_unflagged_uses_helper_list(self) -> None:
        service = MailService(registry=mock.Mock())
        with (
            mock.patch.object(
                service,
                "get_folder_messages",
                return_value=(self._messages(), 1, 3, "local"),
            ),
            mock.patch("post.mail.eds.run_on_mail_thread") as run_mail,
        ):
            count = service.count_read_unflagged_messages("acct-1", "INBOX")

        self.assertEqual(count, 1)
        run_mail.assert_not_called()

    def test_bulk_archive_skips_pending_local_removals(self) -> None:
        service = MailService(registry=mock.Mock())
        with tempfile.TemporaryDirectory() as pending_dir:
            with mock.patch(
                "post.mail.pending_removals.pending_removals_dir",
                return_value=pending_dir,
            ):
                service._note_pending_local_removals("acct-1", "INBOX", ["r1"])
                with (
                    mock.patch.object(
                        service,
                        "get_folder_messages",
                        return_value=(self._messages(), 1, 3, "local"),
                    ),
                    mock.patch.object(
                        service,
                        "archive_messages",
                        return_value={"moved_uids": ["r2"]},
                    ) as archive,
                ):
                    result = service.archive_read_messages("acct-1", "INBOX")

                archive.assert_called_once_with("acct-1", "INBOX", ["r2"], message_rows=mock.ANY)
                self.assertEqual(result["archived_count"], 1)


class FolderMessagePageTests(unittest.TestCase):
    def test_archive_page_continues_past_the_first_screen(self) -> None:
        service = MailService(registry=mock.Mock())
        messages = [{"uid": str(i), "subject": "s", "flags": {}} for i in range(1200)]
        service._store_folder_index(
            "acct-1",
            "Archive",
            _FolderMessageIndex(messages=messages, unread=3, total=1200),
        )

        first, _unread, total, _source = service._get_folder_messages_unlocked(
            "acct-1", "Archive", sync=False
        )
        older, _unread2, total2, _source2 = service._get_folder_messages_unlocked(
            "acct-1", "Archive", sync=False, offset=500, limit=500
        )

        self.assertEqual([row["uid"] for row in first], [str(i) for i in range(500)])
        self.assertEqual(
            [row["uid"] for row in older], [str(i) for i in range(500, 1000)]
        )
        self.assertEqual(total, 1200)
        self.assertEqual(total2, 1200)

    def test_summary_page_reads_the_stored_index(self) -> None:
        service = MailService(registry=mock.Mock())
        messages = [{"uid": str(i), "subject": "s", "flags": {}} for i in range(800)]
        service._store_folder_index(
            "acct-1",
            "Archive",
            _FolderMessageIndex(messages=messages, unread=1, total=800),
        )
        page, _unread, total, source = service.peek_folder_summary_page(
            "acct-1", "Archive", offset=500, limit=500
        )
        self.assertEqual([row["uid"] for row in page], [str(i) for i in range(500, 800)])
        self.assertEqual(total, 800)
        self.assertEqual(source, "memory")
