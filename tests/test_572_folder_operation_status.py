# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#572: folder operations show progress while they wait for the helper."""

from __future__ import annotations

import unittest
from unittest import mock

from post.sidebar import MailSidebar


class FolderOperationStatusTests(unittest.TestCase):
    def _sidebar(self) -> tuple[MailSidebar, list[str], list]:
        sidebar = MailSidebar.__new__(MailSidebar)
        statuses: list[str] = []
        submitted: list = []
        sidebar._set_status = statuses.append
        sidebar._mail = mock.Mock()
        sidebar._mail.submit_interactive.side_effect = (
            lambda name, worker: submitted.append((name, worker))
        )
        return sidebar, statuses, submitted

    def test_progress_status_is_shown_before_the_call_runs(self) -> None:
        sidebar, statuses, submitted = self._sidebar()
        sidebar._run_folder_operation(
            lambda: "Renamed",
            success_status="Renamed folder to Renamed",
            on_success=lambda _r: None,
            error_heading="Could not rename folder",
            progress_status="Renaming folder to Renamed…",
        )
        self.assertEqual(statuses, ["Renaming folder to Renamed…"])
        self.assertEqual([name for name, _w in submitted], ["folder_operation"])

    def test_no_progress_status_when_not_given(self) -> None:
        sidebar, statuses, _submitted = self._sidebar()
        sidebar._run_folder_operation(
            lambda: None,
            success_status="Done",
            on_success=lambda _r: None,
            error_heading="Failed",
        )
        self.assertEqual(statuses, [])

    def test_rename_menu_passes_a_progress_status(self) -> None:
        sidebar, _statuses, _submitted = self._sidebar()
        sidebar._context_target = {
            "account_uid": "acct-1",
            "folder_name": "Archiv aktuell",
            "display_name": "Archiv aktuell",
        }
        sidebar._widget = mock.Mock()
        sidebar._dialog_parent = lambda _w: mock.Mock()
        with mock.patch(
            "post.sidebar.prompt_folder_name", return_value="Archiv aktuell EMPTY"
        ), mock.patch.object(sidebar, "_run_folder_operation") as run:
            sidebar._on_rename_folder_activate()
        self.assertEqual(
            run.call_args.kwargs["progress_status"],
            "Renaming folder to Archiv aktuell EMPTY…",
        )


if __name__ == "__main__":
    unittest.main()
