# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""#610 item 1: a helper's sign-in asks the window for a password."""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from post.mail.camel_helper import PasswordPrompter
from post.mail.camel_runtime import AccountCamelRuntime, CamelHelperTimeout
from post.mail.eds import MailService

# A helper that signs in like the real one: through PasswordPrompter.
_FAKE_HELPER = textwrap.dedent(
    """
    import os, sys, threading, queue, time
    from post.mail.camel_ipc import read_message, write_message
    from post.mail.camel_helper import PasswordPrompter

    stdout = sys.stdout.buffer
    stdin = sys.stdin.buffer
    prompter = PasswordPrompter(lambda event: write_message(stdout, event))
    write_message(stdout, {"type": "ready", "account_uid": sys.argv[1], "pid": os.getpid()})
    incoming = queue.Queue()

    def reader():
        while True:
            msg = read_message(stdin)
            if msg is None:
                prompter.cancel_all()
                incoming.put(None)
                return
            if msg.get("type") == "password_reply":
                prompter.answer(msg)
                continue
            incoming.put(msg)

    threading.Thread(target=reader, daemon=True).start()
    while True:
        msg = incoming.get()
        if msg is None or msg.get("type") == "shutdown":
            break
        if msg.get("method") == "sign_in":
            password = prompter("Work IMAP", "PLAIN", "check_mail", "svc-1")
            write_message(stdout, {"type": "result", "id": msg["id"], "ok": True,
                                   "result": {"password": password}})
        elif msg.get("method") == "sleep":
            time.sleep(float(msg["args"][0]))
            write_message(stdout, {"type": "result", "id": msg["id"], "ok": True, "result": 1})
    """
)


class HelperPasswordPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        script = Path(self._dir.name) / "fake_helper.py"
        script.write_text(_FAKE_HELPER, encoding="utf-8")
        src = str(Path(__file__).resolve().parents[1] / "src")
        env = {"PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
        self.runtime = AccountCamelRuntime(account_uid="acct-a")
        self.runtime._helper_command = lambda: [sys.executable, str(script), "acct-a"]  # type: ignore[method-assign]
        original_start = self.runtime._start_unlocked

        def start() -> None:
            with mock.patch.dict(os.environ, env, clear=False):
                original_start()

        self.runtime._start_unlocked = start  # type: ignore[method-assign]
        self.addCleanup(self.runtime.kill)

    def test_sign_in_gets_the_password_from_the_window(self) -> None:
        asked: list[tuple] = []

        def prompt(account_uid: str, event: dict) -> str:
            asked.append((account_uid, event["account_label"], event["reason"], event["service_uid"]))
            return "s3cret"

        self.runtime.set_password_prompt_callback(prompt)
        result = self.runtime.call("sign_in", [], timeout=10.0)
        self.assertEqual(result, {"password": "s3cret"})
        self.assertEqual(asked, [("acct-a", "Work IMAP", "check_mail", "svc-1")])

    def test_cancelled_dialog_answers_none(self) -> None:
        self.runtime.set_password_prompt_callback(lambda _uid, _event: None)
        self.assertEqual(self.runtime.call("sign_in", [], timeout=10.0), {"password": None})

    def test_no_window_prompt_answers_none(self) -> None:
        self.assertEqual(self.runtime.call("sign_in", [], timeout=10.0), {"password": None})

    def test_open_dialog_pauses_the_call_timeout(self) -> None:
        def slow_user(_uid: str, _event: dict) -> str:
            time.sleep(1.2)  # longer than the call timeout
            return "typed"

        self.runtime.set_password_prompt_callback(slow_user)
        result = self.runtime.call("sign_in", [], timeout=0.5)
        self.assertEqual(result, {"password": "typed"})

    def test_timeout_still_applies_without_a_dialog(self) -> None:
        with self.assertRaises(CamelHelperTimeout):
            self.runtime.call("sleep", [3.0], timeout=0.4)


class PrompterTests(unittest.TestCase):
    def test_answer_releases_the_waiting_sign_in(self) -> None:
        events: list[dict] = []
        prompter = PasswordPrompter(events.append)
        result: list = []
        thread = threading.Thread(
            target=lambda: result.append(prompter("A", None, None, None))
        )
        thread.start()
        while not events:
            time.sleep(0.01)
        prompter.answer({"prompt_id": events[0]["prompt_id"], "password": "pw"})
        thread.join(5)
        self.assertEqual(result, ["pw"])

    def test_cancel_all_releases_with_no_password(self) -> None:
        events: list[dict] = []
        prompter = PasswordPrompter(events.append)
        result: list = []
        thread = threading.Thread(
            target=lambda: result.append(prompter("A", None, None, None))
        )
        thread.start()
        while not events:
            time.sleep(0.01)
        prompter.cancel_all()
        thread.join(5)
        self.assertEqual(result, [None])


class WindowAnswerTests(unittest.TestCase):
    def test_window_prompt_is_used_with_the_helper_details(self) -> None:
        service = MailService(registry=mock.Mock())
        prompt = mock.Mock(return_value="pw")
        service.set_password_prompt(prompt)
        answer = service._answer_helper_password_prompt(
            "acct-a",
            {"account_label": "Work", "mechanism": "PLAIN", "reason": "send_mail", "service_uid": "svc"},
        )
        self.assertEqual(answer, "pw")
        prompt.assert_called_once_with("Work", "PLAIN", "send_mail", "svc")

    def test_no_window_prompt(self) -> None:
        service = MailService(registry=mock.Mock())
        self.assertIsNone(service._answer_helper_password_prompt("acct-a", {}))


if __name__ == "__main__":
    unittest.main()
