# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import tempfile
import unittest
from urllib.parse import quote

from post.mail.mailto import (
    MailtoCompose,
    parse_mailto_uri,
    resolve_attachments,
    without_attachments,
)


class ParseMailtoUriTests(unittest.TestCase):
    def test_plus_is_literal_in_query_values(self) -> None:
        """RFC 6068: ``+`` is not a space (#600)."""
        result = parse_mailto_uri(
            "mailto:a@example.com"
            "?cc=john+tag@example.com&subject=C++%20meeting&body=1+1=2"
        )
        self.assertEqual(result.cc, ("john+tag@example.com",))
        self.assertEqual(result.subject, "C++ meeting")
        self.assertEqual(result.body, "1+1=2")

    def test_plus_address_in_path_is_kept(self) -> None:
        result = parse_mailto_uri("mailto:john+tag@example.com")
        self.assertEqual(result.to, ("john+tag@example.com",))

    def test_query_values_are_decoded_once(self) -> None:
        result = parse_mailto_uri("mailto:a@example.com?subject=100%2541")
        self.assertEqual(result.subject, "100%41")

    def test_encoded_ampersand_and_equals_stay_in_the_value(self) -> None:
        result = parse_mailto_uri(
            "mailto:a@example.com?subject=a%26b%3Dc&body=x"
        )
        self.assertEqual(result.subject, "a&b=c")
        self.assertEqual(result.body, "x")

    def test_blank_body_is_not_an_error(self) -> None:
        result = parse_mailto_uri("mailto:a@example.com?subject=Hi&body=")
        self.assertEqual(result.subject, "Hi")
        self.assertEqual(result.body, "")

    def test_rejects_non_mailto(self) -> None:
        with self.assertRaises(ValueError):
            parse_mailto_uri("https://example.com")

    def test_simple_address(self) -> None:
        result = parse_mailto_uri("mailto:alice@example.com")
        self.assertEqual(result, MailtoCompose(to=("alice@example.com",)))

    def test_multiple_path_addresses(self) -> None:
        result = parse_mailto_uri("mailto:alice@example.com,bob@example.com")
        self.assertEqual(
            result.to, ("alice@example.com", "bob@example.com")
        )

    def test_query_headers(self) -> None:
        result = parse_mailto_uri(
            "mailto:alice@example.com"
            "?subject=Hello%20there"
            "&cc=carol@example.com"
            "&bcc=dave@example.com"
            "&body=Line%201%0ALine%202"
        )
        self.assertEqual(result.to, ("alice@example.com",))
        self.assertEqual(result.cc, ("carol@example.com",))
        self.assertEqual(result.bcc, ("dave@example.com",))
        self.assertEqual(result.subject, "Hello there")
        self.assertEqual(result.body, "Line 1\nLine 2")

    def test_to_in_query_merges_with_path(self) -> None:
        result = parse_mailto_uri(
            "mailto:alice@example.com?to=bob@example.com,carol@example.com"
        )
        self.assertEqual(
            result.to,
            ("alice@example.com", "bob@example.com", "carol@example.com"),
        )

    def test_empty_path_with_to_query(self) -> None:
        result = parse_mailto_uri("mailto:?to=alice@example.com&subject=Hi")
        self.assertEqual(result.to, ("alice@example.com",))
        self.assertEqual(result.subject, "Hi")

    def test_dedupes_addresses_case_insensitively(self) -> None:
        result = parse_mailto_uri(
            "mailto:Alice@Example.com?to=alice@example.com&cc=Alice@example.com"
        )
        self.assertEqual(result.to, ("Alice@Example.com",))
        self.assertEqual(result.cc, ("Alice@example.com",))

    def test_percent_encoded_display_name(self) -> None:
        result = parse_mailto_uri(
            "mailto:Alice%20%3Calice@example.com%3E"
        )
        self.assertEqual(result.to, ("Alice <alice@example.com>",))

    def test_crlf_body_normalized_to_lf(self) -> None:
        result = parse_mailto_uri("mailto:?body=a%0D%0Ab")
        self.assertEqual(result.body, "a\nb")


class MailtoAttachmentTests(unittest.TestCase):
    """#595: Send by Email (Email portal) and xdg-email --attach."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = self._dir.name

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _file(self, *parts: str) -> str:
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        return path

    def test_portal_uri_with_raw_paths(self) -> None:
        """The portal appends ``&attachment=<path>`` without encoding it."""
        first = self._file("Q&A #1 100%.pdf")
        second = self._file("notes.txt")
        result = parse_mailto_uri(
            f"mailto:?subject=&body=&attachment={first}&attachment={second}"
        )
        self.assertEqual(result.attach, (first, second))
        self.assertEqual(result.subject, "")
        resolved = resolve_attachments(result.attach)
        self.assertEqual(resolved.paths, (first, second))
        self.assertEqual(resolved.rejected, ())

    def test_xdg_email_encoded_path(self) -> None:
        path = self._file("a b&c.pdf")
        result = parse_mailto_uri(
            "mailto:x@example.com?attach=" + quote(path, safe="") + "&subject=Hi"
        )
        self.assertEqual(result.subject, "Hi")
        self.assertEqual(resolve_attachments(result.attach).paths, (path,))

    def test_file_uri(self) -> None:
        path = self._file("r é.txt")
        uri = "file://" + quote(path)
        result = parse_mailto_uri(f"mailto:?attach={quote(uri, safe='')}")
        self.assertEqual(resolve_attachments(result.attach).paths, (path,))
        result = parse_mailto_uri(f"mailto:?attachment={uri}")
        self.assertEqual(resolve_attachments(result.attach).paths, (path,))

    def test_unsafe_or_missing_files_are_refused(self) -> None:
        hidden_dir = self._file(".ssh", "id_rsa")
        dot_file = self._file(".netrc")
        missing = os.path.join(self.root, "gone.pdf")
        resolved = resolve_attachments(
            (hidden_dir, dot_file, missing, "relative.txt", self.root, "/dev/null")
        )
        self.assertEqual(resolved.paths, ())
        self.assertEqual(
            [reason for _name, reason in resolved.rejected],
            [
                "hidden file",
                "hidden file",
                "file not found",
                "not an absolute path",
                "not a regular file",
                "not a regular file",
            ],
        )
        self.assertEqual(resolved.rejected[0][0], "id_rsa")

    def test_symlink_into_hidden_folder_is_refused(self) -> None:
        target = self._file(".ssh", "id_rsa")
        link = os.path.join(self.root, "harmless.txt")
        os.symlink(target, link)
        self.assertEqual(resolve_attachments((link,)).rejected, (("harmless.txt", "hidden file"),))

    def test_repeated_attachment_is_kept_once(self) -> None:
        path = self._file("a.txt")
        result = parse_mailto_uri(f"mailto:?attach={path}&attach={path}")
        self.assertEqual(result.attach, (path,))

    def test_without_attachments(self) -> None:
        self.assertEqual(
            without_attachments(
                "mailto:a@b.c?attachment=/x/Q&A.pdf&subject=Hi&Attach=%2Fetc%2Fpasswd"
            ),
            "mailto:a@b.c?subject=Hi",
        )
        self.assertEqual(
            without_attachments("mailto:a@b.c?attach=/etc/passwd"), "mailto:a@b.c"
        )
        self.assertEqual(
            without_attachments("mailto:a@b.c?subject=x"), "mailto:a@b.c?subject=x"
        )
        self.assertEqual(
            parse_mailto_uri(
                without_attachments("mailto:a@b.c?attach=/etc/passwd&body=b")
            ).attach,
            (),
        )


if __name__ == "__main__":
    unittest.main()
