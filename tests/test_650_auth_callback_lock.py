# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#650: Camel's sign-in callback must not wait for MailService._lock.

Folder create, rename and delete hold ``_lock`` across the Camel server call.
When that call reconnects (e.g. after a cancelled folder refresh), Camel signs
in again and reports the outcome from its own thread. If the report needed
``_lock``, both waited until the 120 s helper timeout.
"""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from post.mail.eds import MailService


def _account(uid: str, transport_uid: str | None = None) -> mock.Mock:
    account = mock.Mock()
    account.uid = uid
    account.transport_uid = transport_uid
    return account


class AuthCallbackLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MailService(registry=mock.Mock())
        self.service._accounts_by_uid = {
            "acct-1": _account("acct-1", transport_uid="smtp-1"),
        }
        self._release = threading.Event()
        self._held = threading.Event()

        def hold_lock() -> None:
            with self.service._lock:
                self._held.set()
                self._release.wait(10)

        self._holder = threading.Thread(target=hold_lock, daemon=True)
        self._holder.start()
        self.assertTrue(self._held.wait(5))

    def tearDown(self) -> None:
        self._release.set()
        self._holder.join(5)

    def _run_while_lock_held(self, func, *args) -> object:
        result: dict[str, object] = {}
        worker = threading.Thread(
            target=lambda: result.setdefault("value", func(*args)), daemon=True
        )
        worker.start()
        worker.join(2)
        self.assertFalse(
            worker.is_alive(), f"{func.__name__} waited for MailService._lock"
        )
        return result.get("value")

    def test_auth_outcome_does_not_need_the_service_lock(self) -> None:
        self._run_while_lock_held(self.service._on_service_auth_outcome, "acct-1", False)
        self.assertEqual(
            self._run_while_lock_held(self.service.get_account_connect_health, "acct-1"),
            "needs_sign_in",
        )
        self._run_while_lock_held(self.service._on_service_auth_outcome, "acct-1", True)
        self.assertEqual(self.service.get_account_connect_health("acct-1"), "ok")

    def test_account_lookup_does_not_need_the_service_lock(self) -> None:
        lookup = self.service._account_uid_for_service
        self.assertEqual(self._run_while_lock_held(lookup, "acct-1"), "acct-1")
        self.assertEqual(self._run_while_lock_held(lookup, "smtp-1"), "acct-1")


if __name__ == "__main__":
    unittest.main()
