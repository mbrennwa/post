# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Mail content must not run script, load remote pages or open odd links."""

from __future__ import annotations

import http.server
import json
import os
import threading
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
from post.mail.calendar_invite import invite_join_url, parse_ics_invite
from post.open_uri import open_uri_externally
from post.reader.pane import MessageReaderPane


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<p>remote page</p>")

    def log_message(self, *_args) -> None:
        pass


class _RecordingServer(http.server.ThreadingHTTPServer):
    """Also counts bare connections, which send no request."""

    def process_request(self, request, client_address) -> None:
        self.connections += 1
        super().process_request(request, client_address)


def _pump(seconds: float, until=None) -> None:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        context.iteration(False)
        if until is not None and until():
            return
        time.sleep(0.005)


class HostileMailWebViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not Gtk.is_initialized():
            Gtk.init()

    def setUp(self) -> None:
        self.server = _RecordingServer(("127.0.0.1", 0), _RecordingHandler)
        self.server.hits = []
        self.server.connections = 0
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _hostile_body(self) -> str:
        beacon = f"new Image().src='{self.base}/script'"
        return (
            "<p>Hello</p>"
            f'<link rel="preconnect" href="{self.base}">'
            f'<LINK/title=">" rel=preconnect href="{self.base}">'
            f'<img src="x:" onerror="{beacon}">'
            f"<script>{beacon}</script>"
            f'<svg onload="{beacon}"></svg>'
            f'<img src="{self.base}/pixel">'
            f'<iframe src="{self.base}/frame"></iframe>'
            f'<meta http-equiv="refresh" content="0;url={self.base}/refresh">'
        )

    def test_composer_runs_only_its_own_script(self) -> None:
        editor = ComposeBodyEditor()
        changes: list[str] = []
        editor.connect_changed(lambda: changes.append(editor.get_plain()))
        editor.set_html_fragment(self._hostile_body())
        _pump(3)

        # Post's script still reports edits.
        editor._run_js(
            "const e = document.getElementById('editor');"
            "e.insertAdjacentText('afterbegin', 'typed ');"
            "e.dispatchEvent(new Event('input'));"
        )
        _pump(5, until=lambda: bool(changes))

        self.assertTrue(changes)
        self.assertIn("typed", editor.get_plain())
        self.assertIn("Hello", editor.get_plain())
        self.assertEqual(self.server.hits, [])
        self.assertEqual(self.server.connections, 0)
        self.assertEqual(editor.web_view.get_uri(), "about:blank")

    def test_reader_does_not_follow_meta_refresh(self) -> None:
        noop = mock.Mock()
        opened: list[str] = []
        pane = MessageReaderPane(
            on_reply=noop,
            on_reply_all=noop,
            on_forward=noop,
            on_unsubscribe=noop,
            on_add_to_calendar=noop,
            on_attachment_clicked=noop,
            on_attachment_context_menu=noop,
            on_open_uri=opened.append,
            on_new_message_to=noop,
            on_search_messages_from=noop,
            can_search_messages=lambda: False,
        )
        pane._current_message = {"subject": "x"}
        pane._current_body = {"html": self._hostile_body(), "plain": None}
        pane._allow_remote = False
        pane._show_reader_document()
        _pump(3)

        self.assertEqual(self.server.hits, [])
        self.assertEqual(self.server.connections, 0)
        self.assertEqual(pane._web_view.get_uri(), "about:blank")
        self.assertEqual(opened, [])

        # The document itself is shown: with remote content on, its picture loads.
        pane._allow_remote = True
        pane._show_reader_document()
        _pump(5, until=lambda: bool(self.server.hits))
        _pump(1)
        self.assertEqual(self.server.hits, ["/pixel"])


    def test_pasted_html_does_not_connect(self) -> None:
        editor = ComposeBodyEditor()
        editor.set_html_fragment("<p>Hello</p>")
        _pump(2)
        pasted = f'a<link rel="preconnect" href="{self.base}">b'
        editor._run_js(
            "document.getElementById('editor').focus();"
            f"document.execCommand('insertHTML', false, {json.dumps(pasted)});"
        )
        _pump(3)
        changes: list[str] = []
        editor.connect_changed(lambda: changes.append(editor.get_plain()))
        editor._run_js(
            "document.getElementById('editor').dispatchEvent(new Event('input'));"
        )
        _pump(5, until=lambda: bool(changes))

        self.assertIn("ab", editor.get_plain())
        self.assertEqual(self.server.connections, 0)


class LinkSchemeTests(unittest.TestCase):
    def test_only_web_and_mail_links_are_launched(self) -> None:
        for uri in ("file:///etc/passwd", "smb://host/share", "x-app:run", "nope"):
            errors: list[str] = []
            with mock.patch.object(Gtk, "UriLauncher") as launcher:
                open_uri_externally(mock.Mock(), uri, on_error=errors.append)
            launcher.new.assert_not_called()
            self.assertEqual(errors, ["Could not open link"], uri)
        for uri in ("https://example.com/", "HTTP://example.com/", "mailto:a@b.c"):
            with mock.patch.object(Gtk, "UriLauncher") as launcher:
                open_uri_externally(mock.Mock(), uri)
            launcher.new.assert_called_once_with(uri)

    def test_mailto_link_cannot_attach_files(self) -> None:
        """#595: the desktop hands mailto: back to Post, which would attach."""
        with mock.patch.object(Gtk, "UriLauncher") as launcher:
            open_uri_externally(
                mock.Mock(),
                "mailto:a@b.c?subject=Hi&attach=/home/u/.ssh/id_rsa"
                "&ATTACHMENT=file:///etc/passwd&body=x",
            )
        launcher.new.assert_called_once_with("mailto:a@b.c?subject=Hi&body=x")

    def test_invite_link_must_be_a_web_link(self) -> None:
        for prop in ("URL", "X-MICROSOFT-SKYPETEAMSMEETINGURL"):
            invite = parse_ics_invite(
                "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:x\n"
                f"DTSTART:20260101T100000Z\n{prop}:file:///etc/passwd\n"
                "END:VEVENT\nEND:VCALENDAR\n"
            )
            self.assertFalse(invite["meeting_url"], prop)
            self.assertIsNone(invite_join_url(invite))
        self.assertIsNone(invite_join_url({"meeting_url": "smb://host/share"}))


if __name__ == "__main__":
    unittest.main()
