# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for compose WebKit editor helpers (#206 Phase A)."""

from __future__ import annotations

import unittest

from post.compose_editor import (
    build_editor_document,
    build_editor_script,
    compose_uri_opens_externally,
    editor_html_is_plain_equivalent,
    normalize_compose_link_url,
    stored_body_needs_rich_editor,
)
from post.mail.compose import html_body_fragment, plain_to_simple_html


def _editor_page() -> str:
    return build_editor_document() + build_editor_script()


class BuildEditorDocumentTests(unittest.TestCase):
    def test_escapes_plain_body(self) -> None:
        doc = build_editor_document(body_plain="Hello <script>alert(1)</script> {x}")
        self.assertIn("Hello &lt;script&gt;alert(1)&lt;/script&gt; {x}", doc)
        self.assertIn('contenteditable="plaintext-only"', doc)
        self.assertNotIn("<script>\n", doc)
        self.assertNotIn("__COMPOSE_BODY__", doc)
        self.assertNotIn("__COMPOSE_CSP__", doc)
        self.assertNotIn("__COMPOSE_COLOR_SCHEME__", doc)
        self.assertNotIn("__COMPOSE_CANVAS__", doc)
        self.assertNotIn("__IMG_FIT_CSS__", doc)
        script = build_editor_script()
        self.assertIn("window.__postCompose", script)
        self.assertNotIn("__COMPOSE_HANDLER__", script)
        self.assertNotIn("__COMPOSE_ACTION__", script)
        doc = script
        self.assertIn("increaseQuote", doc)
        self.assertIn("beginLink", doc)
        self.assertIn("KeyK", doc)
        self.assertIn("open-link", doc)
        self.assertIn("data-post-href", doc)
        self.assertIn("stampLinks", doc)
        self.assertIn('addEventListener("click"', doc)
        self.assertIn("}, true);", doc)

    def test_html_fragment_path(self) -> None:
        doc = build_editor_document(body_html="<b>Hi</b>")
        self.assertIn("<b>Hi</b>", doc)
        self.assertIn('contenteditable="true"', doc)
        self.assertNotIn("&lt;b&gt;", doc)

    def test_plain_mode_default(self) -> None:
        doc = build_editor_document(body_plain="Hello")
        self.assertIn('contenteditable="plaintext-only"', doc)

    def test_rich_mode_explicit(self) -> None:
        doc = build_editor_document(body_plain="Hello", edit_mode="true")
        self.assertIn('contenteditable="true"', doc)

    def test_promote_and_demote_helpers_in_document(self) -> None:
        doc = _editor_page()
        self.assertIn("promoteToRich", doc)
        self.assertIn("demoteToPlainIfAllowed", doc)
        self.assertIn("hasMeaningfulFormatting", doc)
        self.assertIn('addEventListener("paste"', doc)

    def test_body_undo_uses_page_stack(self) -> None:
        doc = _editor_page()
        self.assertIn('e.code === "KeyZ"', doc)
        self.assertIn('e.code === "KeyY"', doc)
        self.assertIn("function undoEdit()", doc)
        self.assertIn("function redoEdit()", doc)
        self.assertIn("function noteUserInput(", doc)
        self.assertIn("undoEdit: function () { undoEdit(); }", doc)
        self.assertIn("redoEdit: function () { redoEdit(); }", doc)
        self.assertIn("undoEdit();", doc)
        self.assertIn("redoEdit();", doc)
        self.assertNotIn('execCommand("undo"', doc)
        self.assertNotIn('execCommand("redo"', doc)
        self.assertNotIn('exec("undo")', doc)
        self.assertNotIn('exec("redo")', doc)

    def test_clipboard_html_requires_explicit_formatted_paste(self) -> None:
        doc = _editor_page()
        self.assertIn("pasteWithFormatting: false", doc)
        self.assertIn("window.__postCompose.pasteWithFormatting && pastedHtml", doc)
        self.assertIn('useHtml ? pastedHtml : clip.getData("text/plain")', doc)
        self.assertIn('useHtml ? "insertHTML" : "insertText"', doc)

    def test_quoted_html_uses_normal_whitespace(self) -> None:
        doc = build_editor_document()
        self.assertIn("blockquote.post_quote", doc)
        self.assertIn("white-space: normal", doc)
        self.assertIn("blockquote.post_quote p", doc)

    def test_images_fit_editor_width(self) -> None:
        doc = build_editor_document()
        self.assertRegex(
            doc,
            r"img\s*\{[^}]*max-width:\s*100%\s*!important",
        )
        self.assertRegex(
            doc,
            r"img\s*\{[^}]*height:\s*auto\s*!important",
        )

    def test_dark_shell_uses_single_color_scheme_and_canvas(self) -> None:
        doc = build_editor_document(body_plain="Hello", dark=True)
        self.assertIn('name="color-scheme" content="dark"', doc)
        self.assertIn("color-scheme: dark", doc)
        self.assertNotIn("color-scheme: light dark", doc)
        self.assertNotIn('name="color-scheme" content="light"', doc)
        self.assertIn("#1e1e1e", doc)
        self.assertNotIn("#ffffff", doc)
        self.assertNotIn("#eeeeee", doc)
        self.assertIn("CanvasText", doc)
        self.assertIn(".message-body .post-adapt-text", doc)

    def test_light_shell_uses_single_color_scheme_and_canvas(self) -> None:
        doc = build_editor_document(body_plain="Hello", dark=False)
        self.assertIn('name="color-scheme" content="light"', doc)
        self.assertIn("color-scheme: light", doc)
        self.assertNotIn("color-scheme: light dark", doc)
        self.assertNotIn('name="color-scheme" content="dark"', doc)
        self.assertIn("#ffffff", doc)
        self.assertNotIn("#1e1e1e", doc)
        self.assertNotIn("#eeeeee", doc)
        self.assertIn("CanvasText", doc)


class StoredBodyNeedsRichEditorTests(unittest.TestCase):
    def test_plain_wrapper_is_not_rich(self) -> None:
        plain = "Hello\nWorld"
        self.assertFalse(
            stored_body_needs_rich_editor(plain_to_simple_html(plain), plain)
        )

    def test_structural_html_without_formatting_is_not_rich(self) -> None:
        self.assertFalse(
            stored_body_needs_rich_editor("<div>Hello</div><div>World</div>", "Hello\nWorld")
        )

    def test_bold_html_is_rich(self) -> None:
        self.assertTrue(stored_body_needs_rich_editor("<b>Hello</b>", "Hello"))

    def test_post_quote_is_rich(self) -> None:
        html = '<blockquote class="post_quote"><p>Hi</p></blockquote>'
        self.assertTrue(stored_body_needs_rich_editor(html, "Hi"))

    def test_empty_html_is_not_rich(self) -> None:
        self.assertFalse(stored_body_needs_rich_editor(None, "Hello"))
        self.assertFalse(stored_body_needs_rich_editor("", "Hello"))

    def test_image_html_is_rich(self) -> None:
        self.assertTrue(
            stored_body_needs_rich_editor('<img src="cid:pic@post">', "")
        )

    def test_paste_captures_raster_images(self) -> None:
        doc = _editor_page()
        self.assertIn("clipboardImageFile", doc)
        self.assertIn("image/png", doc)
        self.assertIn("image/webp", doc)
        self.assertIn("insertInlineImage", doc)
        self.assertIn("data-post-cid", doc)
        self.assertIn('action: "inline-image"', doc)
        self.assertIn('querySelector("img")', doc)
        self.assertIn("htmlForHost", doc)


class EditorHtmlPlainEquivalentTests(unittest.TestCase):
    def test_plain_to_simple_html(self) -> None:
        plain = "Hello\nWorld"
        self.assertTrue(
            editor_html_is_plain_equivalent(plain_to_simple_html(plain), plain)
        )

    def test_escaped_text(self) -> None:
        plain = "a < b"
        self.assertTrue(editor_html_is_plain_equivalent("a &lt; b", plain))

    def test_br_newlines(self) -> None:
        plain = "a\nb"
        self.assertTrue(editor_html_is_plain_equivalent("a<br>b", plain))

    def test_contenteditable_div_wrappers(self) -> None:
        self.assertTrue(editor_html_is_plain_equivalent("<div>Hello</div>", "Hello"))
        self.assertTrue(
            editor_html_is_plain_equivalent(
                "<div>Hello</div><div>World</div>",
                "Hello\nWorld",
            )
        )
        self.assertTrue(
            editor_html_is_plain_equivalent(
                "<div>Hello</div><div><br></div>",
                "Hello",
            )
        )

    def test_trailing_space_stays_plain(self) -> None:
        # contenteditable often uses a literal trailing space or &nbsp;.
        self.assertTrue(editor_html_is_plain_equivalent("Hello ", "Hello "))
        self.assertTrue(editor_html_is_plain_equivalent("Hello&nbsp;", "Hello "))
        self.assertTrue(editor_html_is_plain_equivalent("Hello&nbsp;", "Hello"))
        self.assertTrue(editor_html_is_plain_equivalent("Hello\xa0", "Hello "))
        self.assertTrue(
            editor_html_is_plain_equivalent("<div>Hello&nbsp;</div>", "Hello ")
        )
        self.assertTrue(
            editor_html_is_plain_equivalent(
                '<span class="Apple-converted-space">&nbsp;</span>',
                " ",
            )
        )

    def test_editor_blocks_file_drop_insertion(self) -> None:
        doc = _editor_page()
        self.assertIn('addEventListener("drop"', doc)
        self.assertIn("e.preventDefault()", doc)

    def test_real_markup_not_equivalent(self) -> None:
        plain = "Hello"
        self.assertFalse(
            editor_html_is_plain_equivalent("<b>Hello</b>", plain)
        )
        self.assertFalse(
            editor_html_is_plain_equivalent(
                '<div style="font-weight:bold">Hello</div>',
                "Hello",
            )
        )


class NormalizeComposeLinkUrlTests(unittest.TestCase):
    def test_https_passthrough(self) -> None:
        self.assertEqual(
            normalize_compose_link_url("https://example.com/x"),
            "https://example.com/x",
        )

    def test_adds_https_when_missing_scheme(self) -> None:
        self.assertEqual(
            normalize_compose_link_url("example.com"),
            "https://example.com",
        )

    def test_mailto(self) -> None:
        self.assertEqual(
            normalize_compose_link_url("mailto:a@b.example"),
            "mailto:a@b.example",
        )
        self.assertEqual(
            normalize_compose_link_url("a@b.example"),
            "mailto:a@b.example",
        )

    def test_rejects_javascript(self) -> None:
        self.assertIsNone(normalize_compose_link_url("javascript:alert(1)"))
        self.assertIsNone(normalize_compose_link_url("data:text/html,x"))

    def test_empty(self) -> None:
        self.assertIsNone(normalize_compose_link_url("  "))


class ComposeUriOpensExternallyTests(unittest.TestCase):
    def test_allows_http_https_mailto(self) -> None:
        self.assertTrue(compose_uri_opens_externally("https://example.com"))
        self.assertTrue(compose_uri_opens_externally("http://example.com"))
        self.assertTrue(compose_uri_opens_externally("mailto:a@b.example"))

    def test_rejects_unsafe(self) -> None:
        self.assertFalse(compose_uri_opens_externally("javascript:alert(1)"))
        self.assertFalse(compose_uri_opens_externally("file:///tmp/x"))
        self.assertFalse(compose_uri_opens_externally(""))


class HtmlBodyFragmentTests(unittest.TestCase):
    def test_strips_document_wrappers(self) -> None:
        self.assertEqual(
            html_body_fragment("<html><body><b>Hi</b></body></html>"),
            "<b>Hi</b>",
        )


if __name__ == "__main__":
    unittest.main()
