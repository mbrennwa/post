# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""The composer sends what it shows and does not lose work (#606)."""

from __future__ import annotations

import io
import os
import time
import unittest
from unittest import mock

# WebKitGTK network process often needs this in CI/headless environments.
os.environ.setdefault("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", "1")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
gi.require_version("WebKit", "6.0")

from gi.repository import GLib, Gtk

from post.compose_editor import ComposeBodyEditor
from post.compose_window import ComposeWindow, OutboundSendRequest, run_outbound_send
from post.mail import camel_ipc
from post.mail.compose import (
    compose_html_quote_prefill,
    reflow_editor_html_quote_for_shell,
)
from post.mail.eds import MailAccount, MailService
from post.window import MainWindow

_ORIGINAL = {"from": "Ann <ann@example.com>", "date_received": "2026-10-01"}


def _account() -> MailAccount:
    return MailAccount(
        uid="acct-1",
        name="Test",
        email="user@example.com",
        backend="imapx",
        identity_uid=None,
        from_name="User",
        from_address="user@example.com",
        transport_uid="transport-1",
    )


def _pump(seconds: float, until=None) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        context.iteration(False)
        if until is not None and until():
            return
        time.sleep(0.005)


class _WindowTestCase(unittest.TestCase):
    """Real compose windows; idle callbacks and mail workers run on demand."""

    @classmethod
    def setUpClass(cls) -> None:
        if not Gtk.is_initialized():
            Gtk.init()

    def setUp(self) -> None:
        self.idles: list = []
        self.workers: list = []
        self.windows: list = []
        self.mail = mock.Mock()
        self.mail.list_sendable_accounts.return_value = [_account()]
        self.mail.submit_interactive.side_effect = (
            lambda _name, fn, *a, **k: self.workers.append((fn, a, k))
        )
        for patcher in (
            mock.patch(
                "post.compose_window.GLib.idle_add",
                side_effect=lambda fn, *a: self.idles.append((fn, a)),
            ),
            mock.patch("post.compose_window.get_account_signature", return_value=""),
            mock.patch.object(ComposeWindow, "_load_correspondents", lambda _s: None),
            mock.patch("post.compose_window.apply_window_icon", lambda _w: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [w.destroy() for w in self.windows])

    def _open(self, mode: str = "new", **kwargs) -> ComposeWindow:
        window = ComposeWindow(
            parent=Gtk.Window(),
            mail=self.mail,
            account=_account(),
            set_status=lambda _message: None,
            mode=mode,
            **kwargs,
        )
        self.windows.append(window)
        return window

    def _drain(self) -> None:
        for _ in range(3):
            idles, self.idles = self.idles, []
            for fn, args in idles:
                fn(*args)
            workers, self.workers = self.workers, []
            for fn, args, kwargs in workers:
                fn(*args, **kwargs)


class RecipientToggleTests(_WindowTestCase):
    def test_filled_field_cannot_be_hidden(self) -> None:
        window = self._open()
        for entry, row, button, toggle in (
            (window._cc_entry, window._cc_row, window._cc_toggle_btn,
             window._on_toggle_cc),
            (window._bcc_entry, window._bcc_row, window._bcc_toggle_btn,
             window._on_toggle_bcc),
        ):
            toggle(button)
            entry.set_text("a@example.com")
            self.assertFalse(button.get_sensitive())
            toggle(button)
            self.assertTrue(row.get_visible())

            entry.set_text("")
            self.assertTrue(button.get_sensitive())
            toggle(button)
            self.assertFalse(row.get_visible())

    def test_prefilled_field_is_locked_on_opening(self) -> None:
        window = self._open(
            "draft",
            draft_message={"cc": "a@example.com", "bcc": "b@example.com"},
        )
        self.assertFalse(window._cc_toggle_btn.get_sensitive())
        self.assertFalse(window._bcc_toggle_btn.get_sensitive())


class DraftAttachmentTests(_WindowTestCase):
    def _open_draft(self) -> ComposeWindow:
        return self._open(
            "draft",
            draft_folder_name="Drafts",
            draft_message_uid="7",
            draft_message={
                "to": "a@example.com",
                "subject": "s",
                "attachments": [
                    {"index": 0, "filename": "a.txt", "mime_type": "text/plain"},
                    {"index": 1, "filename": "b.txt", "mime_type": "text/plain"},
                ],
            },
        )

    def test_send_and_save_wait_and_added_files_are_kept(self) -> None:
        self.mail.read_attachment_data.side_effect = [("a.txt", b"a"), ("b.txt", b"b")]
        window = self._open_draft()
        self.assertTrue(window._forward_attachments_block_actions())
        self.assertFalse(window._send_btn.get_sensitive())
        added = mock.Mock(filename="new.txt", mime_type="text/plain", data=b"n")
        window._attachments.append(added)

        self._drain()

        self.assertFalse(window._forward_attachments_block_actions())
        self.assertEqual(
            [a.filename for a in window._attachments], ["a.txt", "b.txt", "new.txt"]
        )

    def test_partial_load_keeps_blocking_and_can_be_retried(self) -> None:
        self.mail.read_attachment_data.side_effect = [("a.txt", b"a"), OSError("gone")]
        window = self._open_draft()
        with mock.patch("post.compose_window.show_error_toast"):
            self._drain()
        self.assertTrue(window._forward_attachments_block_actions())
        self.assertEqual(window._attachments, [])

        self.mail.read_attachment_data.side_effect = [("a.txt", b"a"), ("b.txt", b"b")]
        window._on_retry_forward_attachments_clicked(Gtk.Button())
        self._drain()

        self.assertEqual(len(window._attachments), 2)
        self.assertFalse(window._forward_attachments_block_actions())


class SaveSendAndQuitTests(_WindowTestCase):
    def _edited(self) -> ComposeWindow:
        window = self._open()
        window._to_entry.set_text("a@example.com")
        window._subject_entry.set_text("s")
        return window

    def test_typing_during_a_save_stays_unsaved(self) -> None:
        window = self._edited()
        window._begin_save_draft(close_when_done=False)
        window._subject_entry.set_text("changed meanwhile")
        with mock.patch("post.compose_window.show_toast"):
            window._on_save_draft_finished(
                window._draft_save_generation, None, ("Drafts", "1")
            )
        self.assertTrue(window.has_unsaved_changes())

    def test_save_and_close_saves_again_after_later_typing(self) -> None:
        window = self._edited()
        window._dismiss = mock.Mock()
        window._begin_save_draft(close_when_done=True)
        window._subject_entry.set_text("changed meanwhile")
        with mock.patch("post.compose_window.show_toast"):
            window._on_save_draft_finished(
                window._draft_save_generation, None, ("Drafts", "1")
            )
            window._dismiss.assert_not_called()
            self.assertEqual(len(self.workers), 2)
            self.assertEqual(self.workers[-1][2]["subject"], "changed meanwhile")
            window._on_save_draft_finished(
                window._draft_save_generation, None, ("Drafts", "2")
            )
        window._dismiss.assert_called_once()

    def test_draft_without_an_id_owns_nothing(self) -> None:
        window = self._edited()
        window._begin_save_draft(close_when_done=False)
        with mock.patch("post.compose_window.show_toast"):
            window._on_save_draft_finished(
                window._draft_save_generation, None, ("Drafts", "")
            )
        self.assertIsNone(window._owned_draft)

    def _send(self, window: ComposeWindow, persist_error: Exception | None) -> None:
        with mock.patch(
            "post.compose_window.persist_outbound_send", side_effect=persist_error
        ), mock.patch(
            "post.compose_window.get_send_delay_seconds", return_value=0
        ):
            self.mail.get_account.return_value = _account()
            window._on_send_clicked()
            self.assertFalse(window.get_visible())
            self.assertFalse(window.has_unsaved_changes())
            self._drain()

    def test_window_returns_when_the_message_cannot_be_stored(self) -> None:
        window = self._edited()
        window.destroy = mock.Mock()
        with mock.patch("post.compose_window.show_error_toast") as toast:
            self._send(window, OSError("disk full"))
        window.destroy.assert_not_called()
        self.assertTrue(window.get_visible())
        self.assertTrue(window.has_unsaved_changes())
        self.assertIn("disk full", toast.call_args.args[1])
        # The window's own send count is released again.
        self.assertEqual(
            self.mail.begin_outbound_send.call_count,
            self.mail.end_outbound_send.call_count,
        )
        del window.destroy

    def test_window_closes_once_the_message_is_in_outbox(self) -> None:
        window = self._edited()
        window.destroy = mock.Mock()
        self._send(window, None)
        window.destroy.assert_called_once()
        del window.destroy

    def test_quit_continues_only_if_the_window_closes(self) -> None:
        window = self._edited()
        resume = mock.Mock()
        self.idles.clear()
        window.close_for_quit(resume)
        window._on_unsaved_close_response(mock.Mock(), "cancel")
        self.assertEqual(self.idles, [])

        window.close_for_quit(resume)
        window._on_unsaved_close_response(mock.Mock(), "discard")
        self.assertIn((resume, ()), self.idles)

    def test_quitting_asks_about_unsaved_compose_windows(self) -> None:
        clean = mock.Mock(has_unsaved_changes=mock.Mock(return_value=False))
        dirty = mock.Mock(has_unsaved_changes=mock.Mock(return_value=True))
        main = MainWindow.__new__(MainWindow)
        main._shutdown_in_progress = False
        main._compose_windows = [clean, dirty]

        with mock.patch("post.window.GLib.idle_add") as idle:
            self.assertTrue(main._on_close_request())

        dirty.close_for_quit.assert_called_once_with(main._resume_close)
        clean.close_for_quit.assert_not_called()
        idle.assert_not_called()


class ClosedWindowTests(_WindowTestCase):
    def test_discarded_window_is_not_asked_about_again(self) -> None:
        main = MainWindow.__new__(MainWindow)
        main._compose_windows = []
        window = self._open()
        MainWindow._track_window(main._compose_windows, window)
        window.present()
        window._subject_entry.set_text("s")
        self.assertTrue(main._confirm_unsaved_compose())

        window._on_unsaved_close_response(window._unsaved_dialog, "discard")

        self.assertEqual(main._compose_windows, [])
        self.assertFalse(main._confirm_unsaved_compose())
        self.assertFalse(window.get_visible())

    def test_hidden_window_stays_tracked(self) -> None:
        windows: list = []
        window = self._open()
        MainWindow._track_window(windows, window)
        window.present()
        window.set_visible(False)
        self.assertEqual(windows, [window])


class SendCallbackTests(unittest.TestCase):
    def test_validation_failure_is_reported_to_the_composer(self) -> None:
        mail = mock.Mock()
        mail.submit_interactive.side_effect = lambda _n, fn, **k: fn(**k)
        mail.get_account.side_effect = ValueError("no such account")
        failed, persisted = mock.Mock(), mock.Mock()
        with mock.patch(
            "post.compose_window.GLib.idle_add", side_effect=lambda fn, *a: fn(*a)
        ):
            run_outbound_send(
                mail=mail,
                parent=None,
                set_status=mock.Mock(),
                on_outbox_changed=None,
                on_draft_saved=None,
                request=OutboundSendRequest("acct-1", ["a@example.com"], None, None,
                                            "s", "b"),
                on_persisted=persisted,
                on_failed=failed,
            )
        failed.assert_called_once()
        persisted.assert_not_called()


class EditorTests(unittest.TestCase):
    """The page script, run in a real WebView."""

    @classmethod
    def setUpClass(cls) -> None:
        if not Gtk.is_initialized():
            Gtk.init()

    def _load(self, fragment: str) -> ComposeBodyEditor:
        editor = ComposeBodyEditor()
        self.changes: list = []
        editor.connect_changed(lambda: self.changes.append(1))
        editor.set_html_fragment(fragment)
        _pump(10, until=lambda: editor._loaded)
        _pump(0.2)
        return editor

    def _js(self, editor: ComposeBodyEditor, change: str) -> None:
        self.changes.clear()
        editor._run_js(
            "{const e = document.getElementById('editor');"
            f"{change};e.dispatchEvent(new Event('input'));}}"
        )
        _pump(10, until=lambda: bool(self.changes))
        self.assertTrue(self.changes)

    def test_only_real_changes_count_as_modified(self) -> None:
        editor = self._load(
            '<div>Hi <a href="http://wrong.example/">link</a> '
            '<img src="data:image/png;base64,AAAA"></div>'
        )
        self._js(editor, "null")
        self.assertFalse(editor.is_modified())

        self._js(
            editor,
            "e.querySelector('a').setAttribute('href', 'http://right.example/')",
        )
        self.assertTrue(editor.is_modified())

        window = mock.Mock(
            _mode="draft",
            _draft_body_plain_snapshot=editor.get_plain(),
            _draft_body_html='<a href="http://wrong.example/">link</a>',
            _body_view=editor,
        )
        sent = ComposeWindow._resolve_outbound_body_html(window, editor.get_plain())
        self.assertIn("right.example", sent)
        self.assertNotIn("wrong.example", sent)

    def _reply(self) -> tuple[ComposeBodyEditor, str]:
        source = "<p>original</p>"
        editor = self._load(
            compose_html_quote_prefill(
                mode="reply",
                reply_to=_ORIGINAL,
                quoted_html_source=source,
                signature=None,
                message_appearance="adapt_text",
            )
        )
        editor.connect_html_for_color_scheme(
            lambda html, dark: reflow_editor_html_quote_for_shell(
                html,
                mode="reply",
                quoted_html_source=source,
                dark=dark,
                message_appearance="adapt_text",
            )
        )
        return editor, source

    def test_theme_switch_keeps_text_below_and_inside_the_quote(self) -> None:
        editor, _source = self._reply()
        self._js(editor, "e.insertAdjacentHTML('beforeend', '<div>below</div>')")
        editor._on_app_dark_changed()
        self.assertIn("below", editor.get_html())

        _pump(10, until=lambda: editor._loaded)
        self._js(
            editor,
            "e.querySelector('blockquote.post_quote p').append(' inline answer')",
        )
        editor._on_app_dark_changed()
        self.assertIn("inline answer", editor.get_html())
        self.assertIn("below", editor.get_html())


class QuoteTests(unittest.TestCase):
    def test_adapt_text_quote_keeps_angle_brackets(self) -> None:
        quoted = compose_html_quote_prefill(
            mode="reply",
            reply_to=_ORIGINAL,
            quoted_html_source="<p>see &lt;report.pdf&gt;</p>",
            signature=None,
            message_appearance="adapt_text",
        )
        self.assertIn("&#x3C;report.pdf&#x3E;", quoted)


class AppendDraftTests(unittest.TestCase):
    def _append(self, before: list[str], after: list[str]) -> str | None:
        service = MailService.__new__(MailService)
        folder = mock.Mock()
        folder.append_message_sync.return_value = (True, None)
        service._invalidate_folder_index = mock.Mock()
        service._draft_message_info = mock.Mock()
        service._open_folder_unlocked = mock.Mock(return_value=folder)
        with mock.patch(
            "post.mail.eds.folder_get_uids", side_effect=[before, after]
        ):
            return service._append_draft_unlocked(
                "acct-1", "Drafts", mock.Mock(), cancellable=mock.Mock()
            )

    def test_id_is_never_guessed(self) -> None:
        self.assertEqual(self._append(["1", "2"], ["1", "2", "3"]), "3")
        self.assertIsNone(self._append(["1", "2"], ["1", "2"]))
        self.assertIsNone(self._append(["1"], ["1", "2", "3"]))


class IpcSizeTests(unittest.TestCase):
    def test_oversized_message_is_refused_before_writing(self) -> None:
        stream = io.BytesIO()
        with mock.patch.object(camel_ipc, "MAX_FRAME_BYTES", 10):
            with self.assertRaises(ValueError):
                camel_ipc.write_message(stream, {"data": b"x" * 20})
        self.assertEqual(stream.getvalue(), b"")


if __name__ == "__main__":
    unittest.main()
