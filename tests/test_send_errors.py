# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import unittest

from gi.repository import GLib

from post.mail.send_errors import (
    SendError,
    SYSTEM_MAIL_EXTERNAL_RECIPIENTS,
    SentCopyNotFiled,
    format_outbox_failure_toast,
    held_message_reason,
    format_sent_copy_failure_toast,
    is_compose_validation_error,
    is_permanent_send_error,
    user_send_error_message,
)


class SendErrorMessageTests(unittest.TestCase):
    def test_send_error_uses_user_message(self) -> None:
        exc = SendError("Please try again later.")
        self.assertEqual(user_send_error_message(exc), "Please try again later.")

    def test_localhost_connection_refused(self) -> None:
        exc = GLib.Error.new_literal(
            GLib.quark_from_string("g-io-error-quark"),
            "Could not connect to 127.0.0.1: Connection refused",
            39,
        )
        message = user_send_error_message(exc)
        self.assertIn("No mail server is running", message)
        self.assertNotIn("127.0.0.1", message)

    def test_runtime_error_wrapper(self) -> None:
        exc = RuntimeError(
            "Could not send message: Could not connect to mail.example.com: Connection refused"
        )
        message = user_send_error_message(exc)
        self.assertIn("Could not reach the mail server", message)

    def test_timeout(self) -> None:
        self.assertIn(
            "too long",
            user_send_error_message(TimeoutError()),
        )

    def test_system_mail_external_message_is_preserved(self) -> None:
        exc = SendError(SYSTEM_MAIL_EXTERNAL_RECIPIENTS)
        self.assertIn("System mail can only send", user_send_error_message(exc))

    def test_invalid_address_value_error(self) -> None:
        exc = ValueError('The address "@xyz" is not valid.')
        self.assertEqual(user_send_error_message(exc), 'The address "@xyz" is not valid.')

    def test_empty_to_value_error(self) -> None:
        exc = ValueError("At least one To address is required")
        self.assertEqual(
            user_send_error_message(exc),
            "Add a recipient in the To field",
        )

    def test_header_line_break_value_error(self) -> None:
        exc = ValueError("Subject must not contain line breaks.")
        self.assertEqual(user_send_error_message(exc), "Subject must not contain line breaks.")

    def test_is_compose_validation_error(self) -> None:
        self.assertTrue(
            is_compose_validation_error(ValueError("Subject must not contain line breaks."))
        )
        self.assertTrue(
            is_compose_validation_error(SendError("Subject must not contain line breaks."))
        )
        self.assertTrue(
            is_compose_validation_error(
                ValueError(
                    "Header values may not contain linefeed or carriage return characters"
                )
            )
        )
        self.assertFalse(is_compose_validation_error(SendError("SMTP failed")))
        self.assertFalse(is_compose_validation_error(TimeoutError()))

    def test_stdlib_header_newline_value_error(self) -> None:
        exc = ValueError(
            "Header values may not contain linefeed or carriage return characters"
        )
        self.assertEqual(
            user_send_error_message(exc),
            "Recipient addresses must not contain line breaks.",
        )

    def test_send_queued_message(self) -> None:
        from post.mail.send_errors import MESSAGE_QUEUED, SendQueued

        exc = SendQueued(MESSAGE_QUEUED)
        self.assertEqual(user_send_error_message(exc), MESSAGE_QUEUED)

    def test_expired_refresh_token_is_sign_in_copy(self) -> None:
        from post.mail.network_errors import TOKEN_EXPIRED_FOLDER_MESSAGE

        exc = GLib.Error.new_literal(
            GLib.quark_from_string("goa-error-quark"),
            "Failed to refresh access token (goa-error-quark, 4): AADSTS70043: "
            "The refresh token has expired or is invalid",
            4,
        )
        self.assertEqual(user_send_error_message(exc), TOKEN_EXPIRED_FOLDER_MESSAGE)
        self.assertEqual(
            user_send_error_message(SendError(exc.message)),
            TOKEN_EXPIRED_FOLDER_MESSAGE,
        )
        self.assertFalse(is_permanent_send_error(exc))
        self.assertFalse(is_permanent_send_error(SendError(exc.message)))

    def test_message_too_large(self) -> None:
        exc = GLib.Error.new_literal(
            GLib.quark_from_string("g-io-error-quark"),
            "ErrorMessageSizeExceeded: The message exceeds the maximum "
            "supported size., The message exceeds the maximum supported size.",
            36,
        )
        self.assertEqual(
            user_send_error_message(exc),
            "This message is too large to send.",
        )
        self.assertTrue(is_permanent_send_error(exc))
        self.assertTrue(
            is_permanent_send_error(
                SendError(
                    "ErrorMessageSizeExceeded: The message exceeds the "
                    "maximum supported size."
                )
            )
        )

    def test_is_permanent_send_error(self) -> None:
        from post.mail.send_errors import MESSAGE_QUEUED, SendQueued

        self.assertTrue(is_permanent_send_error(SendError("SMTP failed")))
        self.assertTrue(
            is_permanent_send_error(SendError(SYSTEM_MAIL_EXTERNAL_RECIPIENTS))
        )
        self.assertTrue(
            is_permanent_send_error(ValueError("Subject must not contain line breaks."))
        )
        self.assertFalse(is_permanent_send_error(SendQueued(MESSAGE_QUEUED)))
        self.assertFalse(is_permanent_send_error(TimeoutError()))

    def test_outbox_failure_toast(self) -> None:
        self.assertEqual(
            format_outbox_failure_toast("This message is too large to send."),
            "Message could not be sent. The message is still in Outbox. "
            "It is too large to send.",
        )
        self.assertEqual(
            format_outbox_failure_toast(
                "This message is too large to send.",
                subject="Coauthors draft",
            ),
            "“Coauthors draft” could not be sent. The message is still in Outbox. "
            "It is too large to send.",
        )
        self.assertEqual(
            format_outbox_failure_toast(
                "This message is too large to send.",
                to=["alice@example.com"],
            ),
            "The message to alice@example.com could not be sent. "
            "The message is still in Outbox. It is too large to send.",
        )
        self.assertEqual(
            format_outbox_failure_toast("This message is too large to send.", count=3),
            "3 messages could not be sent. They are still in Outbox. "
            "It is too large to send.",
        )
        self.assertEqual(
            format_outbox_failure_toast(
                "This message is too large to send.",
                count=3,
                subject="Coauthors draft",
            ),
            "3 messages could not be sent. They are still in Outbox. "
            "It is too large to send.",
        )
        from post.mail.network_errors import TOKEN_EXPIRED_FOLDER_MESSAGE

        self.assertEqual(
            format_outbox_failure_toast(
                TOKEN_EXPIRED_FOLDER_MESSAGE,
                subject="test",
            ),
            "“test” could not be sent. The message is still in Outbox. "
            f"{TOKEN_EXPIRED_FOLDER_MESSAGE}",
        )


    def test_held_message_reason_is_not_stale(self) -> None:
        generic = (
            "The message could not be sent. "
            "Check your account settings and try again."
        )
        retry = "Use Send Now in Outbox to try again."
        too_large = "This message is too large to send."
        for stored, turned_off, expected in (
            (generic, False, retry),
            (None, False, retry),
            (too_large, False, too_large),
            (
                generic,
                True,
                "The account is turned off. Turn it on, then use Send Now in Outbox.",
            ),
        ):
            with self.subTest(stored=stored, turned_off=turned_off):
                self.assertEqual(
                    held_message_reason(stored, account_turned_off=turned_off),
                    expected,
                )

    def test_outbox_failure_toast_names_the_account(self) -> None:
        self.assertEqual(
            format_outbox_failure_toast(
                "The message could not be sent. "
                "Check your account settings and try again.",
                subject="Hello",
                account="me@example.com",
            ),
            "“Hello” could not be sent. The message is still in Outbox for "
            "me@example.com. Check your account settings and try again.",
        )
        self.assertEqual(
            format_outbox_failure_toast(
                "This message is too large to send.",
                count=2,
                account="me@example.com and work@example.com",
            ),
            "2 messages could not be sent. They are still in Outbox for "
            "me@example.com and work@example.com. It is too large to send.",
        )


class SentCopyNotFiledTests(unittest.TestCase):
    def test_filing_failure_is_not_permanent_and_says_the_message_was_sent(self) -> None:
        exc = SentCopyNotFiled("The message was sent, but a copy could not be saved in Sent.")
        self.assertFalse(is_permanent_send_error(exc))
        toast = format_sent_copy_failure_toast(
            subject="Hello", to=["user@example.com"]
        )
        self.assertIn("was sent", toast)
        self.assertIn("still in Outbox", toast)
        self.assertNotIn("could not be sent", toast)
