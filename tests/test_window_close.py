# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""The main window disappears promptly on close (#561)."""

from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from post import app as post_app
from post.app import PostApplication
from post.window import MainWindow


class CloseCleanupTests(unittest.TestCase):
    def test_window_hides_after_saving_state_and_before_mail_shutdown(self) -> None:
        window = mock.Mock(_shutdown_in_progress=False)

        MainWindow._destroy_after_close_cleanup(window)

        self.assertTrue(window._shutdown_in_progress)
        calls = [name for name, _args, _kwargs in window.mock_calls]
        order = [
            calls.index("_persist_window_state"),
            calls.index("_close_auxiliary_windows"),
            calls.index("set_visible"),
            calls.index("_mail.shutdown_async"),
        ]
        self.assertEqual(order, sorted(order))
        window.set_visible.assert_called_once_with(False)
        window._mail.shutdown_async.assert_called_once_with(
            window._complete_destroy_after_shutdown
        )

    def test_close_request_during_shutdown_does_nothing(self) -> None:
        window = mock.Mock(_shutdown_in_progress=True)

        self.assertTrue(MainWindow._on_close_request(window))

        self.assertEqual(window.mock_calls, [])


class RelaunchDuringShutdownTests(unittest.TestCase):
    def _closing_window(self) -> MainWindow:
        window = MainWindow.__new__(MainWindow)
        window._shutdown_in_progress = True
        window.present = mock.Mock()
        window.open_compose_mailto = mock.Mock()
        return window

    def test_activate_does_not_present_closing_window(self) -> None:
        window = self._closing_window()
        application = SimpleNamespace(get_windows=lambda: [window])

        self.assertIsNone(post_app._ensure_main_window(application))

        window.present.assert_not_called()
        self.assertTrue(application._post_relaunch_requested)

    def test_mailto_during_shutdown_is_kept_for_the_relaunch(self) -> None:
        window = self._closing_window()
        application = SimpleNamespace(get_windows=lambda: [window])
        command_line = mock.Mock()
        command_line.get_arguments.return_value = ["post", "mailto:a@example.com"]

        PostApplication.do_command_line(application, command_line)

        window.open_compose_mailto.assert_not_called()
        self.assertTrue(application._post_relaunch_requested)
        self.assertEqual(application._pending_mailtos, ["mailto:a@example.com"])

    def _run_main(self, application: SimpleNamespace) -> mock.Mock:
        with (
            mock.patch.object(post_app, "PostApplication", return_value=application),
            mock.patch.object(post_app.os, "execv") as execv,
            mock.patch("post.logging_setup.configure_logging"),
            mock.patch("post.mail.search_debug.configure_search_debug_logging"),
            mock.patch("warnings.filterwarnings"),
        ):
            self.assertEqual(post_app.main(), 0)
        return execv

    def test_main_starts_a_fresh_process_when_asked_to_relaunch(self) -> None:
        application = SimpleNamespace(
            run=lambda _argv: 0,
            _post_relaunch_requested=True,
            _pending_mailtos=["mailto:a@example.com"],
        )

        execv = self._run_main(application)

        execv.assert_called_once_with(
            sys.executable,
            [sys.executable, "-m", "post.main", "mailto:a@example.com"],
        )

    def test_main_just_exits_without_a_relaunch_request(self) -> None:
        application = SimpleNamespace(run=lambda _argv: 0)

        execv = self._run_main(application)

        execv.assert_not_called()


if __name__ == "__main__":
    unittest.main()
