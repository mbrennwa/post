# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Per-account Camel helper IPC and supervisor (#437)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

from post.mail.camel_ipc import read_message, write_message
from post.mail.camel_helper import attach_ipc_goa_ensure
from post.mail.camel_runtime import (
    AccountCamelRuntime,
    CamelHelperBusy,
    CamelHelperError,
    CamelHelperRetired,
    CamelHelperShutdown,
    CamelHelperTimeout,
    CamelRuntimePool,
    camel_helpers_enabled,
    ipc_goa_ensure,
    remember_ipc_goa_ensure,
)

_FAKE_HELPER = textwrap.dedent(
    """
    import os, sys, time, threading, queue
    from post.mail.camel_ipc import read_message, write_message

    account = sys.argv[1] if len(sys.argv) > 1 else "acct"
    stdout = sys.stdout.buffer
    stdin = sys.stdin.buffer
    write_message(stdout, {"type": "ready", "account_uid": account, "pid": os.getpid()})
    incoming = queue.Queue()
    cancel_event = threading.Event()
    heavy_cancel_event = threading.Event()
    folder_refresh_cancel_event = threading.Event()

    def reader():
        while True:
            msg = read_message(stdin)
            if msg is None:
                incoming.put(None)
                return
            # Apply cancel immediately so a long call can observe it (#482).
            if msg.get("type") == "cancel":
                cancel_event.set()
                continue
            if msg.get("type") == "cancel_heavy_index":
                heavy_cancel_event.set()
                continue
            if msg.get("type") == "cancel_folder_refresh":
                folder_refresh_cancel_event.set()
                continue
            if msg.get("type") == "summary_page":
                write_message(
                    stdout,
                    {
                        "type": "result",
                        "id": msg.get("id"),
                        "ok": True,
                        "result": [[{"uid": "older"}], 0, 20, "memory"],
                    },
                )
                continue
            if msg.get("type") == "read_cached":
                cached = (
                    None
                    if msg.get("folder_name") == "Uncached"
                    else {"uid": msg.get("message_uid"), "cached": True}
                )
                write_message(
                    stdout,
                    {
                        "type": "result",
                        "id": msg.get("id"),
                        "ok": True,
                        "result": cached,
                    },
                )
                continue
            incoming.put(msg)

    threading.Thread(target=reader, daemon=True).start()
    while True:
        msg = incoming.get()
        if msg is None:
            break
        if msg.get("type") == "shutdown":
            write_message(stdout, {"type": "bye", "id": msg.get("id")})
            break
        if msg.get("type") != "call":
            continue
        method = msg.get("method")
        args = msg.get("args") or []
        if method == "ping":
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": True,
                    "result": {"ok": True, "pid": os.getpid(), "account_uid": account},
                },
            )
        elif method == "sleep_for_test":
            seconds = float(args[0]) if args else 0
            deadline = time.monotonic() + seconds
            cancelled = False
            while time.monotonic() < deadline:
                if cancel_event.is_set():
                    cancelled = True
                    break
                time.sleep(0.05)
            cancel_event.clear()
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": True,
                    "result": {"slept": args[0] if args else 0, "cancelled": cancelled},
                },
            )
        elif method == "sleep_until_heavy_cancel_for_test":
            seconds = float(args[0]) if args else 0
            deadline = time.monotonic() + seconds
            cancelled = False
            while time.monotonic() < deadline:
                if heavy_cancel_event.is_set():
                    cancelled = True
                    break
                time.sleep(0.05)
            heavy_cancel_event.clear()
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": True,
                    "result": {"slept": args[0] if args else 0, "cancelled": cancelled},
                },
            )
        elif method == "sleep_until_folder_refresh_cancel_for_test":
            seconds = float(args[0]) if args else 0
            deadline = time.monotonic() + seconds
            cancelled = False
            while time.monotonic() < deadline:
                if folder_refresh_cancel_event.is_set():
                    cancelled = True
                    break
                time.sleep(0.05)
            folder_refresh_cancel_event.clear()
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": True,
                    "result": {"slept": args[0] if args else 0, "cancelled": cancelled},
                },
            )
        else:
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": False,
                    "error": f"unknown {method}",
                    "error_type": "ValueError",
                },
            )
    """
)


# The real helper loop, with the mail service stubbed so no account is touched.
_STUB_MAIL_HELPER = textwrap.dedent(
    """
    import types
    from post.mail import camel_helper, camel_paths

    camel_paths.configure_helper_camel_dirs = lambda uid: ("unused", "unused")
    camel_helper._build_mail_service = lambda uid: types.SimpleNamespace()
    raise SystemExit(camel_helper.main(["--account-uid", "stub-account"]))
    """
)


class CamelHelperExitTests(unittest.TestCase):
    """An idle helper must exit cleanly while its stdin reader waits (#561)."""

    def _start_helper(self) -> subprocess.Popen:
        env = os.environ.copy()
        src = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.Popen(
            [sys.executable, "-c", _STUB_MAIL_HELPER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
        )

        def cleanup() -> None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

        self.addCleanup(cleanup)
        ready = read_message(proc.stdout)
        assert ready is not None
        self.assertEqual(ready["type"], "ready")
        return proc

    def _assert_clean_exit(self, proc: subprocess.Popen) -> None:
        returncode = proc.wait(timeout=10.0)
        stderr = proc.stderr.read().decode("utf-8", errors="replace")
        self.assertEqual(returncode, 0, stderr)
        self.assertNotIn("Fatal Python error", stderr)

    def test_shutdown_message_exits_cleanly(self) -> None:
        proc = self._start_helper()
        write_message(proc.stdin, {"type": "shutdown", "id": "shutdown"})
        reply = read_message(proc.stdout)
        assert reply is not None
        self.assertEqual(reply["type"], "bye")
        self._assert_clean_exit(proc)

    def test_closed_stdin_exits_cleanly(self) -> None:
        proc = self._start_helper()
        proc.stdin.close()
        self._assert_clean_exit(proc)


class CamelPoolShutdownTests(unittest.TestCase):
    def test_shutdown_all_stops_helpers_in_parallel(self) -> None:
        """One slow helper must not delay stopping the others (#561)."""
        barrier = threading.Barrier(3, timeout=2.0)
        stopped: list[str] = []
        pool = CamelRuntimePool()
        for uid in ("acct-a", "acct-b", "acct-c"):

            def shutdown(uid: str = uid) -> None:
                # Passes only when all three shutdowns are in progress at once.
                barrier.wait()
                stopped.append(uid)

            pool._runtimes[uid] = mock.Mock(shutdown=shutdown)

        pool.shutdown_all()

        self.assertEqual(sorted(stopped), ["acct-a", "acct-b", "acct-c"])
        self.assertEqual(pool._runtimes, {})


class CamelIpcTests(unittest.TestCase):
    def test_roundtrip_bytes(self) -> None:
        import io

        buf = io.BytesIO()
        write_message(buf, {"type": "result", "ok": True, "result": b"hi"})
        buf.seek(0)
        msg = read_message(buf)
        assert msg is not None
        self.assertEqual(msg["result"], b"hi")

    def test_read_message_tolerates_short_reads(self) -> None:
        """Raw pipes may return less than requested; must loop (#445)."""
        import io

        class ShortRead(io.BytesIO):
            def __init__(self, data: bytes, chunk: int) -> None:
                super().__init__(data)
                self._chunk = chunk

            def read(self, size: int | None = -1) -> bytes:  # noqa: A003
                if size is None or size < 0:
                    return super().read(size)
                return super().read(min(size, self._chunk))

        payload = {"type": "result", "ok": True, "result": {"body": "x" * 100_000}}
        full = io.BytesIO()
        write_message(full, payload)
        blob = full.getvalue()
        msg = read_message(ShortRead(blob, chunk=4096))
        assert msg is not None
        self.assertTrue(msg["ok"])
        self.assertEqual(len(msg["result"]["body"]), 100_000)

    def test_ipc_goa_ensure_keeps_failed_and_ok_only(self) -> None:
        self.assertEqual(ipc_goa_ensure({"goa_ensure": "failed"}), "failed")
        self.assertEqual(ipc_goa_ensure({"goa_ensure": "ok"}), "ok")
        self.assertIsNone(ipc_goa_ensure({"goa_ensure": "cancelled"}))
        self.assertIsNone(ipc_goa_ensure({}))
        dest: list[str] = ["ok"]
        remember_ipc_goa_ensure(dest, {"goa_ensure": "failed"})
        self.assertEqual(dest, ["failed"])
        remember_ipc_goa_ensure(dest, {"goa_ensure": "cancelled"})
        self.assertEqual(dest, ["failed"])

    def test_attach_ipc_goa_ensure_on_success_and_error(self) -> None:
        mail = mock.Mock()
        mail.take_helper_ipc_goa_outcome.return_value = "failed"
        payload = attach_ipc_goa_ensure(
            {"type": "result", "ok": True, "result": []}, mail
        )
        self.assertEqual(payload["goa_ensure"], "failed")
        mail.take_helper_ipc_goa_outcome.return_value = "cancelled"
        payload = attach_ipc_goa_ensure(
            {"type": "result", "ok": False, "error": "cancelled"}, mail
        )
        self.assertNotIn("goa_ensure", payload)


class CamelHelperBlockedLogTests(unittest.TestCase):
    def test_waiting_call_logs_the_inflight_method(self) -> None:
        import logging
        import threading
        import time

        from post.mail import camel_runtime

        runtime = AccountCamelRuntime(account_uid="acct-a")
        entered = threading.Event()
        release = threading.Event()

        def slow(
            method: str,
            args: list,
            kwargs: dict,
            *,
            timeout: float | None,
            goa_ensure_out: list[str] | None = None,
        ) -> dict:
            del method, args, kwargs, timeout, goa_ensure_out
            entered.set()
            release.wait(timeout=5.0)
            return {"ok": True}

        runtime._call_unlocked = slow  # type: ignore[method-assign]
        holder = threading.Thread(
            target=lambda: runtime.call("offline_downsync_folder", timeout=10.0),
            name="holder",
            daemon=True,
        )
        holder.start()
        self.assertTrue(entered.wait(timeout=2.0))
        waiter_done = threading.Event()

        def waiter() -> None:
            runtime.call("read_message", timeout=10.0)
            waiter_done.set()

        with (
            mock.patch.object(camel_runtime, "_BLOCKED_LOG_AFTER", 0.05),
            mock.patch.object(camel_runtime, "_BLOCKED_LOG_REPEAT", 10.0),
            self.assertLogs("post.mail.camel_runtime", level=logging.WARNING) as logs,
        ):
            threading.Thread(target=waiter, name="waiter", daemon=True).start()
            time.sleep(0.3)
            release.set()
            self.assertTrue(waiter_done.wait(timeout=3.0))
        holder.join(timeout=2.0)
        text = "\n".join(logs.output)
        self.assertIn("camel helper call blocked", text)
        self.assertIn("method=read_message", text)
        self.assertIn("behind=offline_downsync_folder", text)
        self.assertIn("account=acct-a", text)
        self.assertIn("camel helper call unblocked", text)


class CamelHelpersEnabledTests(unittest.TestCase):
    def test_disabled_in_helper_process(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"POST_MAIL_CAMEL_HELPER_PROCESS": "1"},
            clear=False,
        ):
            self.assertFalse(camel_helpers_enabled())

    def test_helpers_always_on_in_ui(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("POST_MAIL_CAMEL_HELPER_PROCESS", None)
            self.assertTrue(camel_helpers_enabled())


class FakeHelperRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._script = Path(self._tmpdir.name) / "fake_helper.py"
        self._script.write_text(_FAKE_HELPER, encoding="utf-8")
        self._env = os.environ.copy()
        src = str(Path(__file__).resolve().parents[1] / "src")
        self._env["PYTHONPATH"] = src + os.pathsep + self._env.get("PYTHONPATH", "")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _patch_runtime(self, runtime: AccountCamelRuntime) -> AccountCamelRuntime:
        account_uid = runtime.account_uid
        script = str(self._script)
        env = self._env

        def _cmd() -> list[str]:
            return [sys.executable, script, account_uid]

        runtime._helper_command = _cmd  # type: ignore[method-assign]
        original_start = runtime._start_unlocked

        def _start() -> None:
            with mock.patch.dict(os.environ, env, clear=False):
                original_start()

        runtime._start_unlocked = _start  # type: ignore[method-assign]
        return runtime

    def test_ping_roundtrip(self) -> None:
        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            result = runtime.call("ping", ["acct-a"], timeout=10.0)
            self.assertTrue(result["ok"])
            self.assertEqual(result["account_uid"], "acct-a")
            self.assertIsInstance(result["pid"], int)
        finally:
            runtime.kill()

    def test_timeout_kills_helper(self) -> None:
        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            with self.assertRaises(CamelHelperTimeout):
                runtime.call("sleep_for_test", [5.0], timeout=0.3)
            self.assertTrue(runtime._proc is None or runtime._proc.poll() is not None)
        finally:
            runtime.kill()

    def test_two_accounts_isolated(self) -> None:
        """Killing account A must not prevent account B from answering."""
        a = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        b = self._patch_runtime(AccountCamelRuntime(account_uid="acct-b"))
        try:
            self.assertTrue(a.call("ping", ["acct-a"], timeout=10.0)["ok"])
            self.assertTrue(b.call("ping", ["acct-b"], timeout=10.0)["ok"])
            with self.assertRaises(CamelHelperTimeout):
                a.call("sleep_for_test", [5.0], timeout=0.2)
            result = b.call("ping", ["acct-b"], timeout=10.0)
            self.assertTrue(result["ok"])
            self.assertEqual(result["account_uid"], "acct-b")
        finally:
            a.kill()
            b.kill()

    def test_pool_kill_account(self) -> None:
        pool = CamelRuntimePool()
        self._patch_runtime(pool.get("acct-a"))
        self._patch_runtime(pool.get("acct-b"))
        try:
            self.assertTrue(pool.call("acct-a", "ping", ["acct-a"], timeout=10.0)["ok"])
            self.assertTrue(pool.call("acct-b", "ping", ["acct-b"], timeout=10.0)["ok"])
            pool.kill_account("acct-a")
            self.assertTrue(pool.call("acct-b", "ping", ["acct-b"], timeout=10.0)["ok"])
        finally:
            pool.kill_account("acct-a")
            pool.kill_account("acct-b")

    def test_restart_after_death_without_extra_kill(self) -> None:
        """Dead helper must respawn on next call; reap must not SIGKILL (#445)."""
        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            self.assertTrue(runtime.call("ping", ["acct-a"], timeout=10.0)["ok"])
            first_pid = runtime._proc.pid if runtime._proc else None
            self.assertIsNotNone(first_pid)
            runtime.kill()
            # Process gone; next call must start a fresh helper.
            result = runtime.call("ping", ["acct-a"], timeout=10.0)
            self.assertTrue(result["ok"])
            second_pid = runtime._proc.pid if runtime._proc else None
            self.assertIsNotNone(second_pid)
            self.assertNotEqual(first_pid, second_pid)
        finally:
            runtime.kill()

    def test_stale_reader_finish_is_ignored(self) -> None:
        """A reader for a replaced helper must not fail requests or fire died (#445, #620)."""
        runtime = AccountCamelRuntime(account_uid="acct-a")
        fired: list[int] = []
        runtime._on_died = lambda uid: fired.append(1)
        current = mock.Mock()
        stale = mock.Mock()
        runtime._proc = current
        runtime._alive = True
        pending = {"event": threading.Event(), "msg": None}
        runtime._pending["r1"] = pending
        runtime._finish_reader(stale)
        self.assertTrue(runtime._alive)
        self.assertFalse(pending["event"].is_set())
        self.assertEqual(fired, [])
        runtime._finish_reader(current)
        self.assertFalse(runtime._alive)
        self.assertTrue(pending["event"].is_set())
        self.assertEqual(pending["msg"]["error_type"], "CamelHelperError")
        self.assertEqual(fired, [1])

    def test_camel_runtime_compiles_without_syntax_warning(self) -> None:
        """No return/break/continue leaves a finally block (PEP 765, #620)."""
        import warnings

        import post.mail.camel_runtime as module

        source = Path(module.__file__).read_text(encoding="utf-8")
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            compile(source, module.__file__, "exec")

    def test_request_cancel_unblocks_sleep_without_serial(self) -> None:
        """Cancel must free a long call so a following call can run (#482)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            results: dict[str, object] = {}

            def long_call() -> None:
                results["sleep"] = runtime.call(
                    "sleep_for_test", [5.0], timeout=10.0
                )

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            runtime.request_cancel()
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
            sleep_result = results.get("sleep")
            self.assertIsInstance(sleep_result, dict)
            assert isinstance(sleep_result, dict)
            self.assertTrue(sleep_result.get("cancelled"))
            # Serial is free for another call.
            self.assertTrue(runtime.call("ping", ["acct-a"], timeout=10.0)["ok"])
        finally:
            runtime.kill()

    def test_cancel_heavy_index_unblocks_without_serial(self) -> None:
        """Search on another account must abort a heavy-folder refresh (#513)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            results: dict[str, object] = {}

            def long_call() -> None:
                results["sleep"] = runtime.call(
                    "sleep_until_heavy_cancel_for_test", [5.0], timeout=10.0
                )

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            runtime.request_cancel_heavy_index()
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
            sleep_result = results.get("sleep")
            self.assertIsInstance(sleep_result, dict)
            assert isinstance(sleep_result, dict)
            self.assertTrue(sleep_result.get("cancelled"))
            self.assertTrue(runtime.call("ping", ["acct-a"], timeout=10.0)["ok"])
        finally:
            runtime.kill()

    def test_summary_page_returns_while_a_call_is_in_flight(self) -> None:
        """Scrolling Archive must not wait for the header fetch (#513)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            def long_call() -> None:
                runtime.call("sleep_for_test", [5.0], timeout=10.0)

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            page = runtime.peek_summary_page("Archive", offset=500, limit=500)
            self.assertEqual(page[0], [{"uid": "older"}])
            self.assertEqual(page[2], 20)
            self.assertTrue(worker.is_alive())
            runtime.request_cancel()
            worker.join(timeout=3.0)
        finally:
            runtime.kill()

    def test_summary_page_returns_while_a_call_is_in_flight(self) -> None:
        """Scrolling Archive must not wait for the header fetch (#513)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            def long_call() -> None:
                runtime.call("sleep_for_test", [5.0], timeout=10.0)

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            page = runtime.peek_summary_page("Archive", offset=500, limit=500)
            self.assertEqual(page[0], [{"uid": "older"}])
            self.assertEqual(page[2], 20)
            self.assertTrue(worker.is_alive())
            runtime.request_cancel()
            worker.join(timeout=3.0)
        finally:
            runtime.kill()

    def test_cancel_folder_refresh_unblocks_without_serial(self) -> None:
        """An interactive read must abort folder refresh without the lock (#494)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            results: dict[str, object] = {}

            def long_call() -> None:
                results["sleep"] = runtime.call(
                    "sleep_until_folder_refresh_cancel_for_test",
                    [5.0],
                    timeout=10.0,
                )

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            runtime.request_cancel_folder_refresh()
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
            sleep_result = results.get("sleep")
            self.assertIsInstance(sleep_result, dict)
            assert isinstance(sleep_result, dict)
            self.assertTrue(sleep_result.get("cancelled"))
            self.assertTrue(runtime.call("ping", ["acct-a"], timeout=10.0)["ok"])
        finally:
            runtime.kill()

    def test_cached_read_returns_while_a_call_is_in_flight(self) -> None:
        """A cached read must not queue behind a long helper call (#549)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            runtime.call("ping", ["acct-a"], timeout=10.0)

            def long_call() -> None:
                runtime.call("sleep_for_test", [5.0], timeout=10.0)

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            started = time.monotonic()
            result = runtime.peek_cached_message("INBOX", "42", mark_seen=True)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertEqual(result, {"uid": "42", "cached": True})
            self.assertTrue(worker.is_alive())
            runtime.request_cancel()
            worker.join(timeout=3.0)
        finally:
            runtime.kill()

    def test_cached_read_miss_is_none(self) -> None:
        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            runtime.call("ping", ["acct-a"], timeout=10.0)
            self.assertIsNone(
                runtime.peek_cached_message("Uncached", "42", mark_seen=True)
            )
        finally:
            runtime.kill()

    def test_cached_read_does_not_start_a_helper(self) -> None:
        runtime = AccountCamelRuntime(account_uid="acct-a")
        self.assertIsNone(
            runtime.peek_cached_message("INBOX", "42", mark_seen=True)
        )
        self.assertFalse(runtime.is_running())
        pool = CamelRuntimePool()
        self.assertIsNone(
            pool.peek_cached_message("acct-a", "INBOX", "42", mark_seen=True)
        )
        self.assertIsNone(pool.runtime_if_any("acct-a"))

    def test_wait_notice_fires_once_for_a_long_wait(self) -> None:
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            def long_call() -> None:
                runtime.call("sleep_for_test", [3.0], timeout=10.0)

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            notices: list[tuple[str | None, float]] = []
            with mock.patch("post.mail.camel_runtime._WAIT_NOTICE_AFTER", 0.3):
                with self.assertRaises(CamelHelperBusy):
                    runtime.call(
                        "ping",
                        ["acct-a"],
                        timeout=10.0,
                        wait_timeout=1.0,
                        on_wait=lambda method, busy_for: notices.append(
                            (method, busy_for)
                        ),
                    )
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0][0], "sleep_for_test")
            runtime.request_cancel()
            worker.join(timeout=4.0)
        finally:
            runtime.kill()

    def test_interactive_wait_timeout_leaves_holder_running(self) -> None:
        """Giving up on the lock must not kill the helper (#494)."""
        import threading
        import time

        runtime = self._patch_runtime(AccountCamelRuntime(account_uid="acct-a"))
        try:
            def long_call() -> None:
                runtime.call("sleep_for_test", [2.0], timeout=10.0)

            worker = threading.Thread(target=long_call, daemon=True)
            worker.start()
            time.sleep(0.2)
            pid = runtime._proc.pid if runtime._proc is not None else None
            self.assertIsNotNone(pid)
            with self.assertRaises(CamelHelperBusy) as raised:
                runtime.call("ping", ["acct-a"], timeout=10.0, wait_timeout=0.4)
            # Nothing was sent: this must never read as a server timeout (#549).
            self.assertNotIsInstance(raised.exception, CamelHelperTimeout)
            self.assertEqual(raised.exception.busy_method, "sleep_for_test")
            self.assertTrue(worker.is_alive())
            self.assertEqual(runtime._proc.pid if runtime._proc else None, pid)
            worker.join(timeout=4.0)
            self.assertFalse(worker.is_alive())
            self.assertTrue(runtime.call("ping", ["acct-a"], timeout=10.0)["ok"])
            self.assertEqual(runtime._proc.pid if runtime._proc else None, pid)
        finally:
            runtime.kill()


class HelperKillRaceTests(unittest.TestCase):
    """A kill or reset must not leave calls waiting for their timeout (#644)."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        script = Path(self._tmpdir.name) / "fake_helper.py"
        script.write_text(_FAKE_HELPER, encoding="utf-8")
        src = str(Path(__file__).resolve().parents[1] / "src")
        env_patch = mock.patch.dict(
            os.environ,
            {"PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        # Patch the class so runtimes the pool creates later use the fake too.
        def _cmd(runtime: AccountCamelRuntime) -> list[str]:
            return [sys.executable, str(script), runtime.account_uid]

        cmd_patch = mock.patch.object(AccountCamelRuntime, "_helper_command", _cmd)
        cmd_patch.start()
        self.addCleanup(cmd_patch.stop)
        self.pool = CamelRuntimePool()
        self.addCleanup(self.pool.shutdown_all)
        self.addCleanup(self._tmpdir.cleanup)

    @staticmethod
    def _start(target, results: dict, key: str) -> threading.Thread:
        def run() -> None:
            try:
                results[key] = target()
            except Exception as exc:  # noqa: BLE001 - recorded for asserts
                results[key] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _wait_busy(runtime: AccountCamelRuntime, method: str) -> None:
        import time

        deadline = time.monotonic() + 5.0
        # Busy is set before the helper starts; wait until the request is sent.
        while runtime._busy_snapshot()[0] != method or not runtime._pending:
            if time.monotonic() > deadline:
                raise AssertionError(f"{method} never started")
            time.sleep(0.02)

    def test_kill_fails_inflight_call_at_once(self) -> None:
        import time

        runtime = self.pool.get("acct-a")
        results: dict = {}
        worker = self._start(
            lambda: runtime.call("sleep_for_test", [10.0], timeout=60.0),
            results,
            "sleep",
        )
        self._wait_busy(runtime, "sleep_for_test")
        started = time.monotonic()
        runtime.kill(notify_died=False)
        worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 3.0)
        error = results["sleep"]
        self.assertIsInstance(error, CamelHelperError)
        self.assertNotIsInstance(error, CamelHelperTimeout)
        self.assertIn("camel helper process exited", str(error))

    def test_restart_fails_requests_of_old_process(self) -> None:
        runtime = AccountCamelRuntime(account_uid="acct-a")
        pending = {"event": threading.Event(), "msg": None}
        runtime._pending["old"] = pending
        try:
            runtime.ensure_started()
            self.assertTrue(pending["event"].is_set())
            self.assertEqual(pending["msg"]["error"], "camel helper process exited")
            self.assertEqual(runtime._pending, {})
        finally:
            runtime.kill()

    def test_invalidate_and_kill_moves_waiting_call_to_new_runtime(self) -> None:
        import time

        old = self.pool.get("acct-a")
        old_pid = self.pool.call("acct-a", "ping", ["acct-a"], timeout=10.0)["pid"]
        results: dict = {}
        # A slow "invalidate" holds the lock while a folder list queues behind.
        invalidator = self._start(
            lambda: self.pool.invalidate_and_kill(
                "acct-a", "sleep_for_test", [0.5], timeout=10.0, notify_died=False
            ),
            results,
            "invalidate",
        )
        self._wait_busy(old, "sleep_for_test")
        started = time.monotonic()
        waiter = self._start(
            lambda: self.pool.call("acct-a", "ping", ["acct-a"], timeout=10.0),
            results,
            "ping",
        )
        invalidator.join(timeout=5.0)
        waiter.join(timeout=5.0)
        self.assertFalse(waiter.is_alive())
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIsNone(results["invalidate"])
        ping = results["ping"]
        self.assertIsInstance(ping, dict)
        self.assertTrue(ping["ok"])
        self.assertNotEqual(ping["pid"], old_pid)
        self.assertTrue(old.retired)
        self.assertIsNone(old._proc)
        current = self.pool.runtime_if_any("acct-a")
        self.assertIsNotNone(current)
        self.assertIsNot(current, old)

    def test_kill_account_does_not_respawn_retired_runtime(self) -> None:
        old = self.pool.get("acct-a")
        results: dict = {}
        holder = self._start(
            lambda: old.call("sleep_for_test", [10.0], timeout=60.0),
            results,
            "holder",
        )
        self._wait_busy(old, "sleep_for_test")
        # One caller holds the old runtime directly, one goes through the pool.
        stale = self._start(
            lambda: old.call("ping", ["acct-a"], timeout=10.0), results, "stale"
        )
        pooled = self._start(
            lambda: self.pool.call("acct-a", "ping", ["acct-a"], timeout=10.0),
            results,
            "pooled",
        )
        self.pool.kill_account("acct-a", notify_died=False)
        for thread in (holder, stale, pooled):
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
        self.assertIsInstance(results["holder"], CamelHelperError)
        self.assertIsInstance(results["stale"], CamelHelperRetired)
        self.assertTrue(results["pooled"]["ok"])
        self.assertIsNone(old._proc)
        self.assertIsNot(self.pool.runtime_if_any("acct-a"), old)

    def test_shutdown_does_not_respawn_helpers(self) -> None:
        old = self.pool.get("acct-a")
        results: dict = {}
        holder = self._start(
            lambda: self.pool.call("acct-a", "sleep_for_test", [10.0], timeout=60.0),
            results,
            "holder",
        )
        self._wait_busy(old, "sleep_for_test")
        waiter = self._start(
            lambda: self.pool.call("acct-a", "ping", ["acct-a"], timeout=10.0),
            results,
            "waiter",
        )
        self.pool.shutdown_all()
        holder.join(timeout=10.0)
        waiter.join(timeout=10.0)
        self.assertFalse(holder.is_alive())
        self.assertFalse(waiter.is_alive())
        self.assertIsInstance(results["holder"], CamelHelperError)
        self.assertIsInstance(results["waiter"], CamelHelperError)
        self.assertIsNone(old._proc)
        self.assertIsNone(self.pool.runtime_if_any("acct-a"))
        # A retry after the shutdown (as eds does) must fail, not spawn.
        with self.assertRaises(CamelHelperShutdown):
            self.pool.call("acct-a", "ping", ["acct-a"], timeout=10.0)
        self.assertIsNone(self.pool.runtime_if_any("acct-a"))
        ran = threading.Event()
        self.pool.submit_worker("acct-a", ran.set)
        self.assertTrue(ran.wait(timeout=2.0))


class PreemptInteractiveReadTests(unittest.TestCase):
    def _mail(self):
        from post.mail.eds import MailService

        mail = MailService.__new__(MailService)
        mail.preempt_account_helper_op = mock.Mock()
        mail.cancel_account_heavy_folder_index = mock.Mock()
        mail._camel_pool = mock.Mock()
        mail.cancel_helper_op = mock.Mock()
        mail.cancel_heavy_folder_index_refresh = mock.Mock()
        mail.cancel_folder_refresh = mock.Mock()
        return mail

    def test_helper_path_cancels_all_three_holders(self) -> None:
        mail = self._mail()
        with mock.patch("post.mail.eds.camel_helpers_enabled", return_value=True):
            mail.preempt_interactive_read("acct")
        mail.preempt_account_helper_op.assert_called_once_with("acct", "all")
        mail.cancel_account_heavy_folder_index.assert_called_once_with("acct")
        mail._camel_pool.request_cancel_folder_refresh.assert_called_once_with(
            "acct"
        )
        mail.cancel_helper_op.assert_not_called()
        mail.cancel_folder_refresh.assert_not_called()

    def test_in_process_path_cancels_local_holders(self) -> None:
        mail = self._mail()
        with mock.patch("post.mail.eds.camel_helpers_enabled", return_value=False):
            mail.preempt_interactive_read("acct")
        mail.cancel_helper_op.assert_called_once_with("all")
        mail.cancel_heavy_folder_index_refresh.assert_called_once_with()
        mail.cancel_folder_refresh.assert_called_once_with()
        mail.preempt_account_helper_op.assert_not_called()
        mail._camel_pool.request_cancel_folder_refresh.assert_not_called()
