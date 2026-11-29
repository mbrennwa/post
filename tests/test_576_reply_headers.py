# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A reopened message keeps the thread headers it was stored with (#576)."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

import gi

gi.require_version("Camel", "1.2")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Camel, Gio

from post.compose_window import ComposeWindow
from post.mail.compose import build_draft_mime_message
from post.mail.draft_queue import QueuedDraft, enqueue_draft, read_queued_draft
from post.mail.eds import MailService
from post.mail.send_queue import QueuedOutboundMessage

ORIGINAL = "<original@example.com>"
ROOT = "<root@example.com>"
CHAIN = f"{ROOT} {ORIGINAL}"


class _Entry:
    def __init__(self) -> None:
        self.text = ""

    def set_text(self, text: str) -> None:
        self.text = text

    def get_text(self) -> str:
        return self.text


def _open(mode: str, message: dict | None = None) -> ComposeWindow:
    """A prefilled compose window with the widgets replaced."""
    window = ComposeWindow.__new__(ComposeWindow)
    window._mode = mode
    window._reply_to = None
    window._draft_message = message
    window._draft_message_uid = (message or {}).get("uid")
    window._outbox_queue_id = "queued" if mode == "outbox" else None
    window._user_edited = False
    window._selected_account = lambda: mock.Mock(uid="acct-a")
    for name in ("_to_entry", "_cc_entry", "_bcc_entry", "_subject_entry"):
        setattr(window, name, _Entry())
    window._body_view = mock.Mock()
    window._body_view.get_plain.return_value = "b"
    window._body_view.expand_inline_images.side_effect = lambda html: html
    window._resolve_outbound_body_html = lambda _body: None
    for name in (
        "_remember_message_inline_images",
        "_set_body_from_stored",
        "_place_body_cursor_at_start",
        "_refresh_attachments_ui",
    ):
        setattr(window, name, mock.Mock())
    with mock.patch("post.compose_window.get_account_signature", return_value=""):
        window._prefill_fields_impl()
    return window


def _thread_headers(window: ComposeWindow) -> list[tuple[str | None, str | None]]:
    """``(In-Reply-To, References)`` as used by Send and by Save Draft."""
    return [
        window._collect_draft_fields(for_draft=for_draft)[6:8]
        for for_draft in (False, True)
    ]


def _read_back(**headers: str | None) -> dict:
    """Build a draft, serialise and parse it, and read it as the reader does."""
    message = build_draft_mime_message(
        from_name="A",
        from_address="a@example.com",
        to=["b@example.com"],
        cc=None,
        bcc=None,
        subject="s",
        body="b",
        **headers,
    )
    output = Gio.MemoryOutputStream.new_resizable()
    message.write_to_output_stream_sync(output, None)
    output.close(None)
    parsed = Camel.MimeMessage.new()
    parsed.construct_from_input_stream_sync(
        Gio.MemoryInputStream.new_from_bytes(output.steal_as_bytes()), None
    )
    service = MailService(registry=mock.Mock())
    service._folder_index_row = mock.Mock(return_value=None)
    service._update_cached_message_flags = mock.Mock()
    service._calendar_invite_for_mime = mock.Mock(return_value=None)
    return service._message_result_from_mime(
        "acct-a",
        "Drafts",
        mock.Mock(),
        parsed,
        actual_uid="42",
        requested_uid="42",
        info=None,
    )


class ReopenedHeaderTests(unittest.TestCase):
    def test_queued_draft_keeps_both_headers(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch(
            "post.mail.draft_queue.draft_queue_dir", return_value=directory.name
        ):
            queue_id = enqueue_draft(
                QueuedDraft(
                    account_uid="acct-a",
                    drafts_folder_name="Drafts",
                    to=["b@example.com"],
                    cc=None,
                    bcc=None,
                    subject="s",
                    body="b",
                    in_reply_to=ORIGINAL,
                    references=CHAIN,
                )
            )
            message = read_queued_draft(
                queue_id, account_uid="acct-a", from_label="a"
            )
            window = _open("draft", message)

        self.assertEqual(_thread_headers(window), [(ORIGINAL, CHAIN)] * 2)

    def test_server_draft_is_read_with_in_reply_to(self) -> None:
        message = _read_back(in_reply_to=ORIGINAL, references=CHAIN)

        self.assertEqual(message["in_reply_to"], ORIGINAL)
        self.assertEqual(message["references"], CHAIN)

    def test_server_draft_never_replies_to_itself(self) -> None:
        message = _read_back(in_reply_to=ORIGINAL, references=CHAIN)
        self.assertTrue(message["message_id"])

        window = _open("draft", message)

        self.assertEqual(_thread_headers(window), [(ORIGINAL, CHAIN)] * 2)

    def test_draft_that_is_no_reply_gains_no_headers(self) -> None:
        message = _read_back()
        self.assertTrue(message["message_id"])

        window = _open("draft", message)

        self.assertEqual(_thread_headers(window), [(None, None)] * 2)

    def test_comment_in_stored_in_reply_to_is_dropped(self) -> None:
        window = _open("draft", {"in_reply_to": f"{ORIGINAL} (note)"})

        self.assertEqual(_thread_headers(window), [(ORIGINAL, None)] * 2)

    def test_send_again_keeps_both_headers(self) -> None:
        message = {
            "message_id": "<sent@example.com>",
            "in_reply_to": ORIGINAL,
            "references": CHAIN,
        }

        window = _open("send-again", message)

        self.assertEqual(_thread_headers(window), [(ORIGINAL, CHAIN)] * 2)

    def test_outbox_edit_keeps_both_headers(self) -> None:
        queued = QueuedOutboundMessage(
            account_uid="acct-a",
            to=["b@example.com"],
            cc=None,
            bcc=None,
            subject="s",
            body="b",
            in_reply_to=ORIGINAL,
            references=CHAIN,
        )
        with (
            mock.patch(
                "post.compose_window.load_queued_outbound_message",
                return_value=queued,
            ),
            mock.patch(
                "post.compose_window.load_queued_attachments", return_value=[]
            ),
        ):
            window = _open("outbox")

        self.assertEqual(_thread_headers(window), [(ORIGINAL, CHAIN)] * 2)


if __name__ == "__main__":
    unittest.main()
