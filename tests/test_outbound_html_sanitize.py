# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sent and saved mail must not pass on another sender's active markup."""

from __future__ import annotations

import unittest

from test_606_composer import _WindowTestCase

from post.reader.html import sanitize_outbound_html, strip_theme_locked_text_colors


class SanitizeOutboundHtmlTests(unittest.TestCase):
    def test_active_markup_is_removed(self) -> None:
        out = sanitize_outbound_html(
            '<p onclick="x()">Hi<img src="x:" onerror="x()"></p>'
            "<script>x()</script><style>p{}</style>"
            '<iframe src="https://example.com/">frame</iframe>'
            '<svg onload="x()"><a href="javascript:x()">s</a></svg>'
            '<meta http-equiv="refresh" content="0;url=https://example.com/">'
            '<link rel="preconnect" href="https://example.com/">'
            '<base href="https://example.com/">'
            '<form action="https://example.com/"><input name="p">ok</form>'
            '<object data="x"><embed src="x"></object><!--note-->'
        )
        self.assertEqual(out, "<p>Hi<img></p>ok")

    def test_unsafe_link_targets_are_removed(self) -> None:
        for target in (
            "javascript:x()",
            " JaVaScRiPt:x()",
            "java&#x09;script:x()",
            "&#106;avascript:x()",
            "data:text/html,x",
            "file:///etc/passwd",
            "vbscript:x",
        ):
            out = sanitize_outbound_html(f'<a href="{target}">t</a>')
            self.assertEqual(out, "<a>t</a>", target)
        out = sanitize_outbound_html('<img src="data:image/svg+xml,x">')
        self.assertEqual(out, "<img>")

    def test_ordinary_formatting_is_kept(self) -> None:
        source = (
            '<div style="white-space:pre-wrap">a &amp; b&nbsp;c<br></div>'
            '<blockquote class="post_quote" type="cite">'
            '<table cellpadding="0"><tr><td bgcolor="#fff" colspan="2">'
            '<a href="https://example.com/?a=1&amp;b=2">l</a>'
            '<a href="mailto:a@example.com">m</a>'
            '<img src="cid:one@post" alt="5&quot; disk">'
            '<img src="data:image/png;base64,AAAA">'
            '<font color="red" face="serif">f</font>'
            "</td></tr></table></blockquote>"
        )
        self.assertEqual(sanitize_outbound_html(source), source)

    def test_quoted_markup_cannot_leave_the_quote(self) -> None:
        out = sanitize_outbound_html(
            "<blockquote><div></span></table><b>x</div>y</blockquote>"
        )
        self.assertEqual(out, "<blockquote><div><b>x</b></div>y</blockquote>")

    def test_optional_end_tags_do_not_add_empty_paragraphs(self) -> None:
        out = sanitize_outbound_html("<div><p>a<p>b</div>")
        self.assertEqual(out, "<div><p>a<p>b</div>")

    def test_text_cannot_become_markup(self) -> None:
        out = sanitize_outbound_html("a < b <3 <<script></script>img>")
        self.assertNotIn("<img", out)
        self.assertNotIn("<script", out)
        self.assertIn("a &lt; b", out)

    def test_empty_body_stays_empty(self) -> None:
        self.assertIsNone(sanitize_outbound_html(None))
        self.assertEqual(sanitize_outbound_html(""), "")


class ComposerOutputTests(_WindowTestCase):
    _HOSTILE = (
        '<p onclick="x()">Hello <b>there</b></p>'
        '<img src="https://example.com/a.png" onerror="x()">'
        '<a href="javascript:x()">link</a>'
    )

    def _collected_html(self, mode: str, **kwargs) -> str:
        window = self._open(mode, **kwargs)
        return window._collect_draft_fields(for_draft=True)[5]

    def test_every_route_into_a_message_is_sanitized(self) -> None:
        original = {"from": "a@example.com", "body_html": self._HOSTILE}
        stored = {"body_html": self._HOSTILE, "body_plain": ""}
        for mode, kwargs in (
            ("reply", {"reply_to": original}),
            ("forward", {"reply_to": original}),
            ("draft", {"draft_message": stored}),
            ("send-again", {"draft_message": stored}),
        ):
            with self.subTest(mode):
                out = self._collected_html(mode, **kwargs)
                self.assertIn("<b>there</b>", out)
                self.assertIn("https://example.com/a.png", out)
                for unwanted in ("onclick", "onerror", "javascript:"):
                    self.assertNotIn(unwanted, out)


class AttributeEscapingTests(unittest.TestCase):
    def test_rewriting_keeps_attribute_values(self) -> None:
        for source in (
            '<img alt="5&quot; disk">',
            '<p title="say &quot;hi&quot;">',
            '<a href="?a=1&amp;copy;=2">',
        ):
            self.assertEqual(strip_theme_locked_text_colors(source), source)


if __name__ == "__main__":
    unittest.main()
