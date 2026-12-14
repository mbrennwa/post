# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#610 item 4: a System Mail settings save requested during a save is not lost."""

from __future__ import annotations

import unittest
from unittest import mock

from post.mail.accounts import LocalMailConfig
from post.settings_window import SettingsDialog


def _config(path: str) -> LocalMailConfig:
    return LocalMailConfig(
        enabled=False,
        mail_type="spool",
        path=path,
        from_name="Alice",
        from_address="alice@localhost",
    )


class LocalMailSaveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dialog = SettingsDialog.__new__(SettingsDialog)
        self.dialog._loading_settings = False
        self.dialog._saving = False
        self.dialog._save_again = False
        self.dialog._mail = mock.Mock()
        self.dialog._set_status = mock.Mock()
        self.dialog._show_error = mock.Mock()
        self.dialog._on_saved = mock.Mock()
        self.form = {"path": "/var/mail/first"}
        self.dialog._current_config = lambda: _config(self.form["path"])
        self.saved: list[str] = []
        self.workers: list = []

        class _Thread:
            def __init__(inner, target, daemon):
                inner.target = target

            def start(inner):
                self.workers.append(inner.target)

        patches = [
            mock.patch("post.settings_window.threading.Thread", _Thread),
            mock.patch(
                "post.settings_window.apply_local_mail_config",
                side_effect=lambda config: self.saved.append(config.path),
            ),
            mock.patch(
                "post.settings_window.GLib.idle_add",
                side_effect=lambda func, *args: func(*args),
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_edit_during_a_save_is_saved_afterwards(self) -> None:
        self.dialog._save_local_mail_config()
        self.form["path"] = "/var/mail/second"
        self.dialog._save_local_mail_config()  # while the first save runs
        self.assertEqual(len(self.workers), 1)

        self.workers.pop(0)()  # first save ends, a second one starts
        self.assertEqual(len(self.workers), 1)
        self.workers.pop(0)()

        self.assertEqual(self.saved, ["/var/mail/first", "/var/mail/second"])
        self.assertFalse(self.dialog._saving)
        self.dialog._on_saved.assert_called_once()

    def test_single_save_runs_once(self) -> None:
        self.dialog._save_local_mail_config()
        self.workers.pop(0)()
        self.assertEqual(self.saved, ["/var/mail/first"])
        self.assertEqual(self.workers, [])


if __name__ == "__main__":
    unittest.main()
