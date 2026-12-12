# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for account not-online badge helper (#168)."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
import unittest
from unittest import mock

from post.mail.account_status import (
    TOOLTIP_ACCOUNT_OFFLINE,
    TOOLTIP_NEEDS_SIGN_IN,
    TOOLTIP_NETWORK_OFFLINE,
    TOOLTIP_NOT_CONNECTED,
    TOOLTIP_TRANSFER_BUSY,
    TOOLTIP_TRANSFER_NOT_RESPONDING,
    account_not_online_badge,
)
from post.mail.camel_runtime import CamelHelperError
from post.mail.eds import FlushSendQueueResult, MailService
from post.mail.send_errors import SendError, SendQueued
from post.mail.network_errors import (
    MESSAGE_NOT_CACHED_SIGN_IN,
    SIGN_IN_FOLDER_MESSAGE,
    TOKEN_EXPIRED_FOLDER_MESSAGE,
    format_attachment_error,
    format_folder_load_error,
    format_message_read_error,
    format_sign_in_required_log,
    log_mail_error,
)


class AccountNotOnlineBadgeTests(unittest.TestCase):
    def test_user_offline_takes_precedence(self) -> None:
        show, tip = account_not_online_badge(
            user_online=False,
            connect_health="needs_sign_in",
            network_available=True,
            remote_account=True,
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_ACCOUNT_OFFLINE)

    def test_needs_sign_in(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="needs_sign_in",
            network_available=True,
            remote_account=True,
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_NEEDS_SIGN_IN)

    def test_not_connected(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="not_connected",
            network_available=True,
            remote_account=True,
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_NOT_CONNECTED)

    def test_network_offline_for_remote(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="ok",
            network_available=False,
            remote_account=True,
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_NETWORK_OFFLINE)

    def test_healthy_hides_badge(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="ok",
            network_available=True,
            remote_account=True,
        )
        self.assertFalse(show)
        self.assertEqual(tip, "")

    def test_transfer_busy_shows_badge(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="ok",
            network_available=True,
            remote_account=True,
            transfer_state="busy",
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_TRANSFER_BUSY)

    def test_transfer_not_responding_shows_badge(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="ok",
            network_available=True,
            remote_account=True,
            transfer_state="not_responding",
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_TRANSFER_NOT_RESPONDING)

    def test_needs_sign_in_beats_transfer_busy(self) -> None:
        show, tip = account_not_online_badge(
            user_online=True,
            connect_health="needs_sign_in",
            network_available=True,
            remote_account=True,
            transfer_state="busy",
        )
        self.assertTrue(show)
        self.assertEqual(tip, TOOLTIP_NEEDS_SIGN_IN)


class FolderLoadErrorFormatTests(unittest.TestCase):
    def test_token_expired_is_user_facing(self) -> None:
        exc = RuntimeError(
            'Failed to obtain an access token for "user@example.com": '
            "AADSTS70043: The refresh token has expired"
        )
        self.assertEqual(format_folder_load_error(exc), TOKEN_EXPIRED_FOLDER_MESSAGE)

    def test_auth_failure_is_user_facing(self) -> None:
        exc = RuntimeError("Authentication failed for account")
        self.assertEqual(format_folder_load_error(exc), SIGN_IN_FOLDER_MESSAGE)

    def test_generic_error_hides_raw_details(self) -> None:
        message = format_folder_load_error(RuntimeError("g-io-error-quark: weird dump"))
        self.assertNotIn("g-io-error-quark", message)
        self.assertEqual(message, "Could not load folders for this account.")

    def test_sign_in_log_omits_aadsts_dump(self) -> None:
        exc = RuntimeError(
            'Failed to obtain an access token for "user@example.com": '
            "AADSTS70043: The refresh token has expired"
        )
        detail = format_sign_in_required_log(exc)
        self.assertNotIn("AADSTS", detail)
        self.assertNotIn("user@example.com", detail)
        self.assertIn("sign-in", detail.casefold())

    def test_log_mail_error_sign_in_is_warning_without_traceback(self) -> None:
        logger = mock.Mock()
        exc = RuntimeError(
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043"
        )
        log_mail_error(logger, "Failed to list folders for acct", exc)
        logger.warning.assert_called_once()
        args = logger.warning.call_args[0]
        self.assertEqual(args[0], "%s: %s")
        self.assertEqual(args[1], "Failed to list folders for acct")
        self.assertNotIn("AADSTS", args[2])
        logger.exception.assert_not_called()

    def test_log_mail_error_shutdown_is_debug(self) -> None:
        from post.mail.camel_runtime import CamelHelperShutdown

        logger = mock.Mock()
        log_mail_error(logger, "Failed to refresh", CamelHelperShutdown("acct"))
        logger.debug.assert_called_once()
        logger.warning.assert_not_called()
        logger.exception.assert_not_called()


class MessageReadErrorFormatTests(unittest.TestCase):
    def test_token_expired_is_user_facing(self) -> None:
        exc = RuntimeError(
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043"
        )
        self.assertEqual(
            format_message_read_error(exc, cached=True),
            TOKEN_EXPIRED_FOLDER_MESSAGE,
        )

    def test_uncached_sign_in_uses_dedicated_copy(self) -> None:
        exc = RuntimeError(
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043"
        )
        self.assertEqual(
            format_message_read_error(exc, cached=False),
            MESSAGE_NOT_CACHED_SIGN_IN,
        )

    def test_revoked_google_grant_is_sign_in(self) -> None:
        from post.mail.network_errors import is_sign_in_required_error

        exc = RuntimeError(
            "invalid_grant: Token has been expired or revoked."
        )
        self.assertTrue(is_sign_in_required_error(exc))
        self.assertEqual(
            format_message_read_error(exc, cached=False),
            MESSAGE_NOT_CACHED_SIGN_IN,
        )

    def test_generic_error_hides_raw_details(self) -> None:
        message = format_message_read_error(
            RuntimeError("g-io-error-quark: weird dump")
        )
        self.assertNotIn("g-io-error-quark", message)
        self.assertEqual(message, "Could not read this message.")

    def test_attachment_auth_error_hides_quark(self) -> None:
        exc = RuntimeError(
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043"
        )
        message = format_attachment_error(exc)
        self.assertEqual(message, MESSAGE_NOT_CACHED_SIGN_IN)
        self.assertNotIn("AADSTS", message)
        self.assertNotIn("goa-error", message)

    def test_attachment_unavailable_uses_user_message(self) -> None:
        from post.mail.eds import MessageNotAvailableError, MessageUnavailableReason

        exc = MessageNotAvailableError(
            "42",
            "INBOX",
            reason=MessageUnavailableReason.NOT_CACHED_SIGN_IN,
        )
        self.assertEqual(format_attachment_error(exc), MESSAGE_NOT_CACHED_SIGN_IN)


class FlushSendQueueResultTests(unittest.TestCase):
    def _queued(self, account_uid: str = "acct-1") -> mock.Mock:
        queued = mock.Mock()
        queued.account_uid = account_uid
        queued.to = ["to@example.com"]
        queued.cc = None
        queued.bcc = None
        queued.subject = "Hi"
        queued.body = "Body"
        queued.body_html = None
        queued.in_reply_to = None
        queued.references = None
        queued.send_error = None
        queued.send_after = None
        return queued

    @contextmanager
    def _flush_patches(self, queued_items: list) -> Iterator[mock.Mock]:
        with (
            mock.patch(
                "post.mail.eds.list_queued_outbound_messages",
                return_value=queued_items,
            ),
            mock.patch("post.mail.eds.is_outbound_ready_to_send", return_value=True),
            mock.patch("post.mail.eds.load_queued_attachments", return_value=[]),
            mock.patch("post.mail.eds.OutboxLock"),
            mock.patch(
                "post.mail.eds.load_queued_outbound_message",
                side_effect=lambda queue_id: dict(queued_items)[queue_id],
            ),
            mock.patch("post.mail.eds.park_outbound_message") as park,
        ):
            yield park

    def test_flush_surfaces_send_error(self) -> None:
        service = MailService(registry=mock.Mock())
        queued = self._queued()

        with self._flush_patches([("q1", queued)]):
            service._is_outbound_delivery_claimed = mock.Mock(return_value=False)
            service._begin_outbound_send = mock.Mock()
            service._end_outbound_send = mock.Mock()
            service._send_message_unlocked = mock.Mock(
                side_effect=SendError("Sign-in required")
            )
            result = service._flush_send_queue_unlocked(force=True)

        self.assertIsInstance(result, FlushSendQueueResult)
        self.assertEqual(result.sent, 0)
        self.assertTrue(result.sign_in_required)
        self.assertEqual(result.failed_account_uid, "acct-1")
        self.assertEqual(result.parked_count, 0)
        self.assertIsNone(result.error_message)

    def test_flush_continues_after_permanent_error(self) -> None:
        service = MailService(registry=mock.Mock())
        first = self._queued("acct-1")
        second = self._queued("acct-2")

        with self._flush_patches([("q1", first), ("q2", second)]) as park:
            service._is_outbound_delivery_claimed = mock.Mock(return_value=False)
            service._begin_outbound_send = mock.Mock()
            service._end_outbound_send = mock.Mock()
            service._send_message_unlocked = mock.Mock(
                side_effect=[
                    SendError("This message is too large to send."),
                    None,
                ]
            )
            result = service._flush_send_queue_unlocked(force=True)

        self.assertEqual(result.sent, 1)
        self.assertEqual(result.parked_count, 1)
        self.assertIn("too large to send", result.error_message or "")
        self.assertIn("still in Outbox", result.error_message or "")
        self.assertIn("Hi", result.error_message or "")
        park.assert_called_once_with("q1", "This message is too large to send.")
        self.assertEqual(service._send_message_unlocked.call_count, 2)

    def test_flush_names_the_accounts_of_held_messages(self) -> None:
        service = MailService(registry=mock.Mock())
        service.account_label = mock.Mock(side_effect=lambda uid: f"{uid}@example.com")
        items = [("q1", self._queued("acct-1")), ("q2", self._queued("acct-2"))]

        with self._flush_patches(items):
            service._send_message_unlocked = mock.Mock(
                side_effect=SendError("This message is too large to send.")
            )
            result = service._flush_send_queue_unlocked(force=True)

        self.assertEqual(result.parked_count, 2)
        self.assertIn(
            "still in Outbox for acct-1@example.com and acct-2@example.com.",
            result.error_message or "",
        )

    def _service_with_disabled_account(self) -> MailService:
        source = mock.Mock()
        source.get_uid.return_value = "acct-1"
        source.get_display_name.return_value = "off@example.com"
        source.get_extension.return_value.get_identity_uid.return_value = None
        registry = mock.Mock()
        registry.list_enabled.return_value = []
        registry.ref_source.side_effect = {"acct-1": source}.get
        registry.check_enabled.return_value = False
        return MailService(registry=registry)

    def test_label_of_a_disabled_account(self) -> None:
        service = self._service_with_disabled_account()

        self.assertEqual(service.account_label("acct-1"), "off@example.com")
        self.assertTrue(service.account_is_turned_off("acct-1"))
        self.assertIsNone(service.account_label("removed"))
        self.assertFalse(service.account_is_turned_off("removed"))

    def test_account_labels(self) -> None:
        service = MailService(registry=mock.Mock())
        names = {"a": "a@example.com", "b": "b@example.com", "c": "c@example.com"}
        service.account_label = mock.Mock(side_effect=names.get)

        self.assertEqual(service.account_labels(["a", "a"]), "a@example.com")
        self.assertEqual(
            service.account_labels(["a", "b", "c"]),
            "a@example.com, b@example.com and c@example.com",
        )
        self.assertIsNone(service.account_labels(["a", "gone"]))
        self.assertIsNone(service.account_labels([]))

    def test_flush_skips_rest_of_account_on_sign_in(self) -> None:
        service = MailService(registry=mock.Mock())
        first = self._queued("acct-1")
        second = self._queued("acct-1")
        other = self._queued("acct-2")

        with self._flush_patches(
            [("q1", first), ("q2", second), ("q3", other)]
        ):
            service._is_outbound_delivery_claimed = mock.Mock(return_value=False)
            service._begin_outbound_send = mock.Mock()
            service._end_outbound_send = mock.Mock()
            service._send_message_unlocked = mock.Mock(
                side_effect=[SendError("Sign-in required"), None]
            )
            result = service._flush_send_queue_unlocked(force=True)

        self.assertTrue(result.sign_in_required)
        self.assertEqual(result.sent, 1)
        self.assertEqual(service._send_message_unlocked.call_count, 2)

    def test_flush_skips_rest_of_account_on_send_queued(self) -> None:
        service = MailService(registry=mock.Mock())
        first = self._queued("acct-1")
        second = self._queued("acct-1")
        other = self._queued("acct-2")

        with self._flush_patches([("q1", first), ("q2", second), ("q3", other)]):
            service._is_outbound_delivery_claimed = mock.Mock(return_value=False)
            service._begin_outbound_send = mock.Mock()
            service._end_outbound_send = mock.Mock()
            service._send_message_unlocked = mock.Mock(
                side_effect=SendQueued("Message queued for sending when you're back online.")
            )
            result = service._flush_send_queue_unlocked(force=True)

        # The account that could not be reached is left alone; another
        # account still gets its turn (#604).
        self.assertEqual(result.sent, 0)
        self.assertEqual(service._send_message_unlocked.call_count, 2)

    def test_flush_skips_parked_unless_forced(self) -> None:
        service = MailService(registry=mock.Mock())
        queued = self._queued()
        queued.send_error = "This message is too large to send."

        with self._flush_patches([("q1", queued)]):
            service._is_outbound_delivery_claimed = mock.Mock(return_value=False)
            service._begin_outbound_send = mock.Mock()
            service._end_outbound_send = mock.Mock()
            service._send_message_unlocked = mock.Mock()
            skipped = service._flush_send_queue_unlocked(force=False)
            retried = service._flush_send_queue_unlocked(force=True)

        self.assertEqual(skipped.sent, 0)
        service._send_message_unlocked.assert_called_once()
        self.assertEqual(retried.sent, 1)

    def test_connect_health_round_trip(self) -> None:
        service = MailService(registry=mock.Mock())
        seen: list[str] = []
        service.set_account_health_changed_callback(
            lambda uid: seen.append(uid) or False
        )
        with mock.patch("post.mail.eds.GLib.idle_add", side_effect=lambda fn, *a: fn(*a)):
            service.set_account_connect_health("acct-1", "needs_sign_in")
            self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")
            service.set_account_connect_health("acct-1", "ok")
            self.assertEqual(service.get_account_connect_health("acct-1"), "ok")
        self.assertEqual(seen, ["acct-1", "acct-1"])


class GoaEnsureConnectHealthTests(unittest.TestCase):
    """EnsureCredentials outcome drives sidebar connect health (#478)."""

    def _goa_service(self, *, goa_on_mail_account: bool = False) -> MailService:
        """Build a service whose GOA extension matches real EDS layout.

        Mail Account sources do not carry the GOA extension; it lives on the
        collection parent. ``goa_on_mail_account=True`` covers the rare case.
        """
        registry = mock.Mock()
        mail = mock.Mock()
        mail.has_extension.side_effect = lambda name: (
            name == "GNOME Online Accounts" and goa_on_mail_account
        )
        mail.get_uid.return_value = "acct-1"
        mail.get_parent.return_value = "collection-1"
        mail.get_display_name.return_value = "M365"

        parent = mock.Mock()
        parent.has_extension.side_effect = lambda name: name == "GNOME Online Accounts"
        parent.get_uid.return_value = "collection-1"
        parent.get_parent.return_value = ""
        parent.get_display_name.return_value = "M365"
        goa = mock.Mock()
        goa.get_account_id.return_value = "goa-1"
        parent.get_extension.return_value = goa
        if goa_on_mail_account:
            mail.get_extension.return_value = goa

        def ref_source(uid: str):
            if uid == "acct-1":
                return mail
            if uid == "collection-1":
                return parent
            return None

        registry.ref_source.side_effect = ref_source
        registry.list_sources.return_value = [mail, parent]
        return MailService(registry=registry)

    def test_apply_failed_sets_needs_sign_in(self) -> None:
        service = self._goa_service()
        service._apply_goa_ensure_outcome("acct-1", "failed")
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_apply_ok_clears_needs_sign_in(self) -> None:
        service = self._goa_service()
        service.set_account_connect_health("acct-1", "needs_sign_in")
        service._apply_goa_ensure_outcome("acct-1", "ok")
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")

    def test_apply_cancelled_leaves_health_unchanged(self) -> None:
        service = self._goa_service()
        service.set_account_connect_health("acct-1", "ok")
        service._apply_goa_ensure_outcome("acct-1", "cancelled")
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")
        service.set_account_connect_health("acct-1", "needs_sign_in")
        service._apply_goa_ensure_outcome("acct-1", "cancelled")
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_prepare_failure_sets_needs_sign_in(self) -> None:
        service = self._goa_service()
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="failed"
        ):
            service._prepare_account_credentials_unlocked("acct-1")
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_prepare_skips_when_goa_only_missing(self) -> None:
        registry = mock.Mock()
        mail = mock.Mock()
        mail.has_extension.return_value = False
        mail.get_uid.return_value = "acct-1"
        mail.get_parent.return_value = ""
        mail.get_display_name.return_value = "IMAP"
        registry.ref_source.return_value = mail
        registry.list_sources.return_value = [mail]
        service = MailService(registry=registry)
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="failed"
        ) as ensure:
            service._prepare_account_credentials_unlocked("acct-1")
        ensure.assert_not_called()
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")

    def test_folder_list_probes_goa_via_parent_collection(self) -> None:
        service = self._goa_service()
        service._network_available = True
        store = mock.Mock()
        root = mock.Mock()
        store.get_folder_info_sync.return_value = root
        with (
            mock.patch(
                "post.mail.eds.ensure_goa_credentials", return_value="failed"
            ) as ensure,
            mock.patch.object(service, "_get_store_unlocked", return_value=store),
            mock.patch("post.mail.eds.walk_folder_info") as walk,
        ):
            walk.side_effect = lambda _root, folders: folders.append(
                {"full_name": "INBOX", "display_name": "Inbox"}
            )
            result = service._list_folders_unlocked("acct-1")
        ensure.assert_called_once()
        self.assertEqual(result[0]["full_name"], "INBOX")
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_folder_list_cancelled_ensure_leaves_ok(self) -> None:
        service = self._goa_service()
        service._network_available = True
        store = mock.Mock()
        root = mock.Mock()
        store.get_folder_info_sync.return_value = root
        with (
            mock.patch(
                "post.mail.eds.ensure_goa_credentials", return_value="cancelled"
            ),
            mock.patch.object(service, "_get_store_unlocked", return_value=store),
            mock.patch("post.mail.eds.walk_folder_info") as walk,
        ):
            walk.side_effect = lambda _root, folders: folders.append(
                {"full_name": "INBOX", "display_name": "Inbox"}
            )
            service._list_folders_unlocked("acct-1")
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")

    def test_graph_token_miss_probes_goa(self) -> None:
        service = self._goa_service()
        with (
            mock.patch.object(
                service, "get_oauth2_access_token_for_account", return_value=None
            ),
            mock.patch(
                "post.mail.eds.run_on_mail_thread",
                side_effect=lambda fn, *a, **k: fn(*a, **k),
            ),
            mock.patch.object(
                service, "_probe_goa_connect_health_unlocked", return_value="failed"
            ) as probe,
            mock.patch.object(
                service, "get_account_folder_stats", return_value={}
            ),
        ):
            service.get_account_folder_stats_via_graph("acct-1", ["INBOX"])
        probe.assert_called_once_with("acct-1")

    def test_read_gate_cancelled_does_not_set_needs_sign_in(self) -> None:
        service = self._goa_service()
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="cancelled"
        ):
            ready = service._goa_credentials_ready_for_read_unlocked("acct-1")
        self.assertFalse(ready)
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")

    def test_read_gate_uses_parent_goa(self) -> None:
        service = self._goa_service()
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="failed"
        ) as ensure:
            ready = service._goa_credentials_ready_for_read_unlocked("acct-1")
        ensure.assert_called_once()
        self.assertFalse(ready)
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_ipc_outcome_failed_wins_and_cancelled_is_ignored(self) -> None:
        service = self._goa_service()
        service.reset_helper_ipc_goa_outcome()
        service._apply_goa_ensure_outcome("acct-1", "ok")
        service._apply_goa_ensure_outcome("acct-1", "cancelled")
        service._apply_goa_ensure_outcome("acct-1", "failed")
        service._apply_goa_ensure_outcome("acct-1", "ok")
        self.assertEqual(service.take_helper_ipc_goa_outcome(), "failed")
        self.assertIsNone(service.take_helper_ipc_goa_outcome())

    def test_helper_success_applies_failed_goa_to_ui_health(self) -> None:
        """Cached folder list must still badge Needs sign-in (#478)."""
        service = self._goa_service()
        service._camel_pool = mock.Mock()

        def fake_call(*_args, **kwargs):
            kwargs["goa_ensure_out"].append("failed")
            return [{"full_name": "Inbox"}]

        service._camel_pool.call.side_effect = fake_call
        result = service._camel_helper_call_once(
            "list_folders", "acct-1", ["acct-1"]
        )
        self.assertEqual(result[0]["full_name"], "Inbox")
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_helper_error_still_applies_failed_goa(self) -> None:
        service = self._goa_service()
        service._camel_pool = mock.Mock()

        def fake_call(*_args, **kwargs):
            kwargs["goa_ensure_out"].append("failed")
            raise CamelHelperError(
                "GLib.Error: NotAuthorized refresh token",
                error_type="GLib.Error",
            )

        service._camel_pool.call.side_effect = fake_call
        with self.assertRaises(CamelHelperError):
            service._camel_helper_call_once(
                "get_oauth2_access_token_for_account", "acct-1", ["acct-1"]
            )
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_helper_call_without_goa_outcome_leaves_health(self) -> None:
        service = self._goa_service()
        service.set_account_connect_health("acct-1", "needs_sign_in")
        service._camel_pool = mock.Mock()
        service._camel_pool.call.return_value = []
        service._camel_helper_call_once("list_folders", "acct-1", ["acct-1"])
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")


class EnsureAccountReadyToSendTests(unittest.TestCase):
    """Send preflight refuses dead GOA / needs_sign_in (#488)."""

    def _goa_service(self) -> MailService:
        registry = mock.Mock()
        mail = mock.Mock()
        mail.has_extension.side_effect = lambda name: False
        mail.get_uid.return_value = "acct-1"
        mail.get_parent.return_value = "collection-1"
        mail.get_display_name.return_value = "M365"

        parent = mock.Mock()
        parent.has_extension.side_effect = lambda name: name == "GNOME Online Accounts"
        parent.get_uid.return_value = "collection-1"
        parent.get_parent.return_value = ""
        parent.get_display_name.return_value = "M365"
        goa = mock.Mock()
        goa.get_account_id.return_value = "goa-1"
        parent.get_extension.return_value = goa

        def ref_source(uid: str):
            if uid == "acct-1":
                return mail
            if uid == "collection-1":
                return parent
            return None

        registry.ref_source.side_effect = ref_source
        registry.list_sources.return_value = [mail, parent]
        return MailService(registry=registry)

    def test_needs_sign_in_raises(self) -> None:
        service = self._goa_service()
        service.set_account_connect_health("acct-1", "needs_sign_in")
        with self.assertRaises(SendError) as ctx:
            service._ensure_account_ready_to_send_unlocked("acct-1")
        self.assertEqual(str(ctx.exception), TOKEN_EXPIRED_FOLDER_MESSAGE)

    def test_goa_failed_raises_and_sets_health(self) -> None:
        service = self._goa_service()
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="failed"
        ):
            with self.assertRaises(SendError) as ctx:
                service._ensure_account_ready_to_send_unlocked("acct-1")
        self.assertEqual(str(ctx.exception), TOKEN_EXPIRED_FOLDER_MESSAGE)
        self.assertEqual(service.get_account_connect_health("acct-1"), "needs_sign_in")

    def test_goa_ok_does_not_raise(self) -> None:
        service = self._goa_service()
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="ok"
        ):
            service._ensure_account_ready_to_send_unlocked("acct-1")
        self.assertEqual(service.get_account_connect_health("acct-1"), "ok")

    def test_non_goa_only_checks_health(self) -> None:
        registry = mock.Mock()
        mail = mock.Mock()
        mail.has_extension.return_value = False
        mail.get_uid.return_value = "acct-1"
        mail.get_parent.return_value = ""
        mail.get_display_name.return_value = "IMAP"
        registry.ref_source.return_value = mail
        registry.list_sources.return_value = [mail]
        service = MailService(registry=registry)
        with mock.patch(
            "post.mail.eds.ensure_goa_credentials", return_value="failed"
        ) as ensure:
            service._ensure_account_ready_to_send_unlocked("acct-1")
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
