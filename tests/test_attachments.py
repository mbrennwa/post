# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from post.mail.helpers import write_temp_attachment


class WriteTempAttachmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.mkdtemp()
        self._patch = mock.patch(
            "gi.repository.GLib.get_user_runtime_dir", return_value=self._tmpdir
        )
        self._patch.start()
        self._directory = os.path.join(self._tmpdir, "post", "attachments")

    def tearDown(self) -> None:
        self._patch.stop()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_writes_file(self) -> None:
        data = b"hello attachment"
        path = write_temp_attachment("report.pdf", data)
        self.assertTrue(os.path.isfile(path))
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), data)

    def test_sanitizes_path_separators(self) -> None:
        path = write_temp_attachment("../../etc/passwd", b"x")
        self.assertEqual(os.path.basename(path), ".._.._etc_passwd")
        self.assertEqual(os.path.dirname(path), self._directory)

    def test_avoids_collision(self) -> None:
        first = write_temp_attachment("photo.png", b"first")
        second = write_temp_attachment("photo.png", b"second")
        self.assertNotEqual(first, second)
        self.assertEqual(os.path.basename(second), "photo-1.png")
        with open(first, "rb") as handle:
            self.assertEqual(handle.read(), b"first")
        with open(second, "rb") as handle:
            self.assertEqual(handle.read(), b"second")

    def test_directory_and_file_are_private(self) -> None:
        path = write_temp_attachment("report.pdf", b"x")
        self.assertEqual(stat.S_IMODE(os.stat(self._directory).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_tightens_existing_directory(self) -> None:
        os.makedirs(self._directory)
        os.chmod(self._directory, 0o777)
        write_temp_attachment("report.pdf", b"x")
        self.assertEqual(stat.S_IMODE(os.stat(self._directory).st_mode), 0o700)

    def test_does_not_write_through_symlinks(self) -> None:
        os.makedirs(self._directory)
        existing = os.path.join(self._tmpdir, "existing")
        with open(existing, "wb") as handle:
            handle.write(b"keep")
        missing = os.path.join(self._tmpdir, "missing")
        os.symlink(existing, os.path.join(self._directory, "note.txt"))
        os.symlink(missing, os.path.join(self._directory, "note-1.txt"))

        path = write_temp_attachment("note.txt", b"new")

        self.assertEqual(os.path.basename(path), "note-2.txt")
        with open(existing, "rb") as handle:
            self.assertEqual(handle.read(), b"keep")
        self.assertFalse(os.path.exists(missing))

    def test_does_not_use_shared_temp_directory(self) -> None:
        with mock.patch("gi.repository.GLib.get_tmp_dir") as get_tmp_dir:
            write_temp_attachment("report.pdf", b"x")
        get_tmp_dir.assert_not_called()


if __name__ == "__main__":
    unittest.main()
