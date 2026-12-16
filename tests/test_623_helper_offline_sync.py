# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#623: only the window drives offline body sync, never the account helper."""

from __future__ import annotations

import unittest
from unittest import mock

from post.mail.eds import MailService


class HelperOfflineSyncTests(unittest.TestCase):
    def _service(self, bound: str | None) -> tuple[MailService, mock.Mock]:
        service = MailService(registry=mock.Mock())
        service._helper_bound_account_uid = bound
        coordinator = mock.Mock()
        service._offline_sync = coordinator
        service.list_accounts = mock.Mock(return_value=[mock.Mock(uid="acct-1")])
        return service, coordinator

    def test_helper_never_starts_account_body_sync(self) -> None:
        service, coordinator = self._service("acct-1")
        service.schedule_offline_body_sync()
        service.schedule_offline_body_sync("acct-1")
        # Also on the mail thread's background-resume hook.
        service._on_background_resume()
        coordinator.schedule_account.assert_not_called()
        # Arrival prefetch of new messages still runs in the helper.
        coordinator.resume_arrival_prefetch.assert_called_once()

    def test_window_still_schedules_it(self) -> None:
        service, coordinator = self._service(None)
        service.schedule_offline_body_sync()
        service.schedule_offline_body_sync("acct-2")
        self.assertEqual(
            [call.args[0] for call in coordinator.schedule_account.call_args_list],
            ["acct-1", "acct-2"],
        )


class DownsyncCooldownTests(unittest.TestCase):
    @mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True)
    def test_folder_that_hit_the_limit_waits(self, _helpers) -> None:
        from post.mail import eds
        from post.mail.camel_runtime import CamelHelperTimeout

        service = MailService(registry=mock.Mock())
        with mock.patch.object(
            service, "_camel_helper_call", side_effect=CamelHelperTimeout("slow")
        ) as call:
            with self.assertRaises(CamelHelperTimeout):
                service.offline_downsync_folder("acct", "Sent Items", "(x)")
            # Next round: skipped, the helper is not called (or killed) again.
            self.assertEqual(
                service.offline_downsync_folder("acct", "Sent Items", "(x)"),
                {"status": "skipped"},
            )
            self.assertEqual(call.call_count, 1)
        # Other folders are not affected; after the cooldown it is tried again.
        with mock.patch.object(
            service, "_camel_helper_call", return_value={"status": "ok"}
        ) as call:
            self.assertEqual(
                service.offline_downsync_folder("acct", "Drafts", "(x)"), {"status": "ok"}
            )
            with mock.patch(
                "post.mail.eds.time.monotonic",
                return_value=10**9 + eds._DOWNSYNC_COOLDOWN_SECONDS,
            ):
                service.offline_downsync_folder("acct", "Sent Items", "(x)")
            self.assertEqual(call.call_count, 2)


if __name__ == "__main__":
    unittest.main()
