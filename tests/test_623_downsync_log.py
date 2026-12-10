# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A killed offline downsync names its folder in the log (#623)."""

from __future__ import annotations

import unittest
from unittest import mock

from post.mail.camel_runtime import CamelHelperTimeout
from post.mail.eds import MailService


class DownsyncTimeoutLogTests(unittest.TestCase):
    def _service(self, side_effect) -> MailService:
        service = MailService(registry=mock.Mock())
        service._camel_helper_call = mock.Mock(side_effect=side_effect)
        return service

    def test_helper_timeout_logs_the_folder_and_is_reraised(self) -> None:
        service = self._service(CamelHelperTimeout("timed out"))
        with mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True):
            with self.assertLogs("post.mail.eds", level="WARNING") as logs:
                with self.assertRaises(CamelHelperTimeout):
                    service.offline_downsync_folder(
                        "d515dadb29f239de3085a6cf398bbda10c438b60", "Archive", "(all)"
                    )
        text = "\n".join(logs.output)
        self.assertIn("folder='Archive'", text)
        self.assertIn("account=d515dadb", text)
        self.assertNotIn("d515dadb29f2", text)

    def test_a_normal_result_is_returned_without_a_warning(self) -> None:
        service = self._service(None)
        service._camel_helper_call = mock.Mock(return_value={"status": "ok"})
        with mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True):
            with self.assertNoLogs("post.mail.eds", level="WARNING"):
                result = service.offline_downsync_folder("acct", "Archive", "(all)")
        self.assertEqual(result, {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
