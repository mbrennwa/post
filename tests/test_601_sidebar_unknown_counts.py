# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#601 review: unknown counts must not blank a folder row's counts."""

from __future__ import annotations

import unittest
from unittest import mock

from post.sidebar import MailSidebar


class UnknownCountsTests(unittest.TestCase):
    def _sidebar(self) -> MailSidebar:
        sidebar = MailSidebar.__new__(MailSidebar)
        sidebar._account_folders = {}
        sidebar._heavy_status_pending = set()
        sidebar._network_available = True
        sidebar._all_folder_listboxes = mock.Mock(return_value=[])
        return sidebar

    def test_unknown_counts_leave_an_ordinary_row_alone(self) -> None:
        sidebar = self._sidebar()
        sidebar.update_folder_row("acct", "Projects", -1, -1)
        sidebar._all_folder_listboxes.assert_not_called()

    def test_known_counts_still_update(self) -> None:
        sidebar = self._sidebar()
        sidebar.update_folder_row("acct", "Projects", 2, 10)
        sidebar._all_folder_listboxes.assert_called_once()


if __name__ == "__main__":
    unittest.main()
