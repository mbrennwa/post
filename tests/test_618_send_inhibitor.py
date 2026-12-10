# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hold a suspend inhibitor while a message is being sent (#618)."""

from __future__ import annotations

import unittest
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk

from post.mail.eds import MailService
from post.window import MainWindow


class OutboundActivityNotificationTests(unittest.TestCase):
    def _service(self) -> tuple[MailService, list[bool]]:
        service = MailService(registry=mock.Mock())
        events: list[bool] = []
        service.set_outbound_activity_listener(events.append)
        return service, events

    def test_notifies_only_when_count_goes_between_zero_and_one(self) -> None:
        service, events = self._service()
        service._begin_outbound_send()
        service._begin_outbound_send()
        self.assertEqual(events, [True])
        service._end_outbound_send()
        self.assertEqual(events, [True])
        service._end_outbound_send()
        self.assertEqual(events, [True, False])

    def test_stray_end_without_begin_does_not_start_anything(self) -> None:
        service, events = self._service()
        service._end_outbound_send()
        self.assertNotIn(True, events)

    def test_reset_after_wait_timeout_reports_stopped(self) -> None:
        service, events = self._service()
        service._begin_outbound_send()
        service._reset_outbound_send_counter_after_timeout()
        self.assertEqual(events, [True, False])
        self.assertFalse(service.outbound_sends_pending())

    def test_failing_listener_does_not_break_the_send_counter(self) -> None:
        service = MailService(registry=mock.Mock())
        service.set_outbound_activity_listener(mock.Mock(side_effect=RuntimeError))
        service._begin_outbound_send()
        self.assertTrue(service.outbound_sends_pending())
        service._end_outbound_send()
        self.assertFalse(service.outbound_sends_pending())


class WindowSendInhibitorTests(unittest.TestCase):
    def _window(self, *, pending: bool) -> tuple[MainWindow, mock.Mock, mock.Mock]:
        window = MainWindow.__new__(MainWindow)
        window._send_inhibit_cookie = 0
        mail = mock.Mock()
        mail.outbound_sends_pending.return_value = pending
        application = mock.Mock()
        application.inhibit.return_value = 42
        window._mail = mail
        window.get_application = lambda: application
        return window, mail, application

    def test_inhibits_suspend_while_sending_and_releases_after(self) -> None:
        window, mail, application = self._window(pending=True)
        window._sync_send_inhibitor()
        application.inhibit.assert_called_once()
        self.assertIs(application.inhibit.call_args.args[0], window)
        self.assertEqual(
            application.inhibit.call_args.args[1], Gtk.ApplicationInhibitFlags.SUSPEND
        )
        self.assertEqual(window._send_inhibit_cookie, 42)

        window._sync_send_inhibitor()
        application.inhibit.assert_called_once()

        mail.outbound_sends_pending.return_value = False
        window._sync_send_inhibitor()
        application.uninhibit.assert_called_once_with(42)
        self.assertEqual(window._send_inhibit_cookie, 0)

    def test_nothing_held_when_no_send_is_in_progress(self) -> None:
        window, _mail, application = self._window(pending=False)
        window._sync_send_inhibitor()
        application.inhibit.assert_not_called()
        application.uninhibit.assert_not_called()

    def test_failed_inhibit_is_not_remembered_as_held(self) -> None:
        window, _mail, application = self._window(pending=True)
        application.inhibit.side_effect = RuntimeError("no session")
        window._sync_send_inhibitor()
        self.assertEqual(window._send_inhibit_cookie, 0)

    def test_release_is_a_no_op_when_nothing_is_held(self) -> None:
        window, _mail, application = self._window(pending=False)
        window._release_send_inhibitor()
        application.uninhibit.assert_not_called()

    def test_release_on_shutdown_drops_a_held_inhibitor(self) -> None:
        window, _mail, application = self._window(pending=True)
        window._sync_send_inhibitor()
        window._release_send_inhibitor()
        application.uninhibit.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main()
