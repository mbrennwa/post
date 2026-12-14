# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from post.mail.accounts import LocalMailConfig
from post.mail.compose import build_plain_mime_message, envelope_recipient_addresses
from post.mail.local_delivery import (
    all_recipients_local,
    can_deliver_locally,
    deliver_local_message,
    deliver_to_maildir,
    deliver_to_spool,
    is_local_recipient,
    is_mailbox_owner,
)


class LocalRecipientTests(unittest.TestCase):
    def test_localhost_is_local(self) -> None:
        self.assertTrue(
            is_local_recipient(
                "user@localhost",
                local_address="mbrennwa@localhost",
            )
        )

    def test_external_is_not_local(self) -> None:
        self.assertFalse(
            is_local_recipient(
                "user@example.com",
                local_address="mbrennwa@localhost",
            )
        )

    def test_all_recipients_must_be_local(self) -> None:
        self.assertTrue(
            all_recipients_local(
                to=["mbrennwa@localhost"],
                cc=["other@localhost"],
                bcc=None,
                local_address="mbrennwa@localhost",
            )
        )
        self.assertFalse(
            all_recipients_local(
                to=["mbrennwa@localhost"],
                cc=["other@example.com"],
                bcc=None,
                local_address="mbrennwa@localhost",
            )
        )


class MailboxOwnerTests(unittest.TestCase):
    """#600: only the owner's mail goes straight into the System Mail mailbox."""

    def setUp(self) -> None:
        patcher = mock.patch(
            "post.mail.local_delivery.getpass.getuser", return_value="alice"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        host = mock.patch(
            "post.mail.local_delivery.socket.gethostname", return_value="box.lan"
        )
        host.start()
        self.addCleanup(host.stop)

    def test_owner_addresses(self) -> None:
        for address in ("me@example.com", "alice@localhost", "Alice@BOX", "alice", "alice@box.lan"):
            self.assertTrue(
                is_mailbox_owner(address, local_address="me@example.com"), address
            )

    def test_other_users_are_local_but_not_the_owner(self) -> None:
        for address in ("bob@localhost", "bob", "bob@box.lan"):
            self.assertFalse(
                is_mailbox_owner(address, local_address="me@example.com"), address
            )
            self.assertTrue(
                is_local_recipient(address, local_address="me@example.com"), address
            )

    def test_from_domain_does_not_make_an_address_local(self) -> None:
        self.assertFalse(
            is_local_recipient("colleague@example.com", local_address="me@example.com")
        )
        self.assertFalse(
            all_recipients_local(
                to=["colleague@example.com"],
                cc=None,
                bcc=None,
                local_address="me@example.com",
            )
        )

    def test_only_owner_mail_is_written_to_the_mailbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = LocalMailConfig(
                enabled=True,
                mail_type="maildir",
                path=tmp,
                from_name="Alice",
                from_address="alice@localhost",
            )
            self.assertTrue(
                can_deliver_locally(config, to=["alice@localhost"], cc=None, bcc=["alice"])
            )
            for to in (["bob@localhost"], ["alice@localhost", "bob"], ["bob@example.com"]):
                self.assertFalse(
                    can_deliver_locally(config, to=to, cc=None, bcc=None), to
                )


class LocalDeliveryTests(unittest.TestCase):
    def test_deliver_to_spool_appends_mbox_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spool = os.path.join(tmp, "mbox")
            with open(spool, "wb") as handle:
                handle.write(b"")

            deliver_to_spool(
                spool,
                b"Subject: hello\n\nBody text\n",
                envelope_from="sender@localhost",
            )

            with open(spool, "rb") as handle:
                data = handle.read()
            self.assertIn(b"From sender@localhost", data)
            self.assertIn(b"Subject: hello", data)
            self.assertIn(b"Body text", data)

    def test_deliver_to_maildir_writes_new_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deliver_to_maildir(tmp, b"Subject: hi\n\nHello\n")
            new_dir = os.path.join(tmp, "new")
            self.assertTrue(os.path.isdir(new_dir))
            names = os.listdir(new_dir)
            self.assertEqual(len(names), 1)
            with open(os.path.join(new_dir, names[0]), "rb") as handle:
                self.assertIn(b"Subject: hi", handle.read())

    def test_deliver_local_message_omits_bcc_from_maildir_bytes(self) -> None:
        to = ["bob@localhost"]
        bcc = ["secret@localhost"]
        self.assertEqual(
            envelope_recipient_addresses(to, bcc=bcc),
            ["bob@localhost", "secret@localhost"],
        )
        self.assertTrue(
            all_recipients_local(
                to=to,
                cc=None,
                bcc=bcc,
                local_address="alice@localhost",
            )
        )

        message = build_plain_mime_message(
            from_name="Alice",
            from_address="alice@localhost",
            to=to,
            cc=None,
            bcc=bcc,
            subject="Private",
            body="Hello",
            include_bcc_header=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            config = LocalMailConfig(
                enabled=True,
                mail_type="maildir",
                path=tmp,
                from_name="Alice",
                from_address="alice@localhost",
            )
            deliver_local_message(config, message, envelope_from="alice@localhost")
            new_dir = os.path.join(tmp, "new")
            names = os.listdir(new_dir)
            self.assertEqual(len(names), 1)
            with open(os.path.join(new_dir, names[0]), "rb") as handle:
                data = handle.read()
            self.assertNotIn(b"Bcc:", data)
            self.assertNotIn(b"secret@localhost", data)
            self.assertIn(b"To:", data)
            self.assertIn(b"bob@localhost", data)
