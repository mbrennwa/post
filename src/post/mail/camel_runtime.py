# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""UI-side supervisor for per-account Camel helper processes (#437 / #422)."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .camel_ipc import read_message, write_message

log = logging.getLogger(__name__)

_HELPER_PROCESS_ENV = "POST_MAIL_CAMEL_HELPER_PROCESS"
_DEFAULT_JOB_TIMEOUT = 120.0
# First WARNING once a call has been queued behind another helper RPC this long.
# Repeat while it is still waiting so a stall shows up in the log (#422).
_BLOCKED_LOG_AFTER = 1.0
_BLOCKED_LOG_REPEAT = 10.0
# A caller that opted in is told once it has waited this long on a busy helper,
# so the reader can say why it is still loading (#549).
_WAIT_NOTICE_AFTER = 2.0
# A cached read answers from disk in milliseconds; past this the helper is
# treated as unable to serve it and the caller takes the serialized read (#549).
_CACHED_READ_PEEK_SECONDS = 5.0


def camel_helpers_enabled() -> bool:
    """True when the UI should spawn per-account Camel helpers.

    Always ``True`` in the product UI. Returns ``False`` only inside a helper
    process (``POST_MAIL_CAMEL_HELPER_PROCESS=1``) so helpers do not nest.
    """
    if os.environ.get(_HELPER_PROCESS_ENV) == "1":
        return False
    return True


class CamelHelperError(RuntimeError):
    """Raised when a helper call fails or the process is killed."""

    def __init__(
        self,
        message: str,
        *,
        error_type: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.details = details or {}


class CamelHelperTimeout(CamelHelperError):
    """Raised when a helper job exceeds the watchdog timeout."""


class CamelHelperBusy(CamelHelperError):
    """Raised when a call gave up waiting for the helper to finish another call.

    Deliberately not a ``CamelHelperTimeout``: nothing was sent, the server was
    never contacted, and the holder keeps running. Treating it as a timeout made
    the reader claim "the server did not respond" (#549).
    """

    def __init__(
        self,
        message: str,
        *,
        busy_method: str | None = None,
        busy_for: float = 0.0,
    ) -> None:
        super().__init__(message, error_type="CamelHelperBusy")
        self.busy_method = busy_method
        self.busy_for = busy_for


class CamelHelperRetired(CamelHelperError):
    """Raised when a call reaches a runtime the pool has already dropped (#644).

    ``CamelRuntimePool`` catches it and retries on the account's current
    runtime, so callers outside this module never see it.
    """

    def __init__(self, account_uid: str) -> None:
        super().__init__(
            f"camel helper runtime for {account_uid} was retired",
            error_type="CamelHelperRetired",
        )


class CamelHelperShutdown(CamelHelperError):
    """Raised for calls made after ``CamelRuntimePool.shutdown_all`` (#644).

    Post is quitting: the call must fail rather than start a new helper.
    """

    def __init__(self, account_uid: str) -> None:
        super().__init__(
            f"camel helpers are shut down; not starting one for {account_uid}",
            error_type="CamelHelperShutdown",
        )


# A retired runtime is replaced before its lock is released, so one retry
# normally suffices; the bound only stops a loop if kills keep racing (#644).
_RETIRED_RETRIES = 3
_HELPER_EXITED_MSG = {
    "type": "result",
    "ok": False,
    "error": "camel helper process exited",
    "error_type": "CamelHelperError",
}


def ipc_goa_ensure(msg: dict[str, Any] | None) -> str | None:
    """Return a helper EnsureCredentials outcome suitable for UI health.

    ``cancelled`` and missing values are omitted so a preempted folder list
    does not clear or set Needs sign-in (#168, #478).
    """
    if not isinstance(msg, dict):
        return None
    outcome = msg.get("goa_ensure")
    if outcome in ("ok", "failed"):
        return str(outcome)
    return None


def remember_ipc_goa_ensure(dest: list[str], msg: dict[str, Any] | None) -> None:
    """Store ``ipc_goa_ensure(msg)`` in ``dest``, replacing any previous value."""
    outcome = ipc_goa_ensure(msg)
    if outcome is None:
        return
    dest.clear()
    dest.append(outcome)


@dataclass
class AccountCamelRuntime:
    """One helper child for a single ``account_uid``."""

    account_uid: str
    _proc: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _serial: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _pending: dict[str, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _reader_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _alive: bool = field(default=False, init=False)
    _on_died: Callable[[str], None] | None = field(default=None, init=False, repr=False)
    _on_started: Callable[[str], None] | None = field(
        default=None, init=False, repr=False
    )
    _on_event: Callable[[str, dict], None] | None = field(
        default=None, init=False, repr=False
    )
    # (account_uid, prompt event) -> password or None. Camel signs in inside
    # the helper, which cannot show a dialog, so it asks this process (#610).
    _on_password_prompt: Callable[[str, dict], str | None] | None = field(
        default=None, init=False, repr=False
    )
    # Password dialogs open for this helper; its calls do not time out meanwhile.
    _prompts_open: int = field(default=0, init=False)
    _died_fired: bool = field(default=False, init=False)
    _busy_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _busy_method: str | None = field(default=None, init=False, repr=False)
    _busy_started: float | None = field(default=None, init=False, repr=False)
    # Set once the pool has dropped this runtime: it must never start another
    # helper, or the account ends up with two processes on one cache (#644).
    _retired: bool = field(default=False, init=False)

    def retire(self) -> None:
        """Stop this runtime from starting helpers or taking new calls (#644)."""
        with self._lock:
            self._retired = True

    @property
    def retired(self) -> bool:
        with self._lock:
            return self._retired

    def set_died_callback(self, callback: Callable[[str], None] | None) -> None:
        self._on_died = callback

    def set_started_callback(self, callback: Callable[[str], None] | None) -> None:
        """Run after this helper is ready, before the call that started it."""
        self._on_started = callback

    def set_event_callback(
        self, callback: Callable[[str, dict], None] | None
    ) -> None:
        """Receive progress events the helper pushes while a call runs (#537)."""
        self._on_event = callback

    def set_password_prompt_callback(
        self, callback: Callable[[str, dict], str | None] | None
    ) -> None:
        """Answer the helper's password requests (#610)."""
        self._on_password_prompt = callback

    def _prompt_open(self) -> bool:
        with self._lock:
            return self._prompts_open > 0

    def _answer_password_prompt(self, msg: dict) -> None:
        """Ask for a password on a worker thread and send the answer back.

        Not on the reader thread: results and events must keep flowing while
        the dialog is open.
        """
        prompt_id = msg.get("prompt_id")
        with self._lock:
            self._prompts_open += 1

        def run() -> None:
            password: str | None = None
            try:
                callback = self._on_password_prompt
                if callback is not None:
                    password = callback(self.account_uid, msg)
            except Exception:
                log.warning(
                    "password prompt failed account=%s",
                    self.account_uid,
                    exc_info=True,
                )
            finally:
                with self._lock:
                    try:
                        if self._proc is not None and self._proc.stdin is not None:
                            write_message(
                                self._proc.stdin,
                                {
                                    "type": "password_reply",
                                    "prompt_id": prompt_id,
                                    "password": password,
                                },
                            )
                    except Exception:
                        log.debug(
                            "could not send password reply account=%s",
                            self.account_uid,
                            exc_info=True,
                        )
                    self._prompts_open = max(0, self._prompts_open - 1)

        threading.Thread(
            target=run,
            name=f"camel-password-prompt-{self.account_uid[:8]}",
            daemon=True,
        ).start()

    def _dispatch_event(self, msg: dict) -> None:
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(self.account_uid, msg)
        except Exception:
            log.debug(
                "helper event callback failed account=%s",
                self.account_uid,
                exc_info=True,
            )

    def is_running(self) -> bool:
        with self._lock:
            proc = self._proc
            return proc is not None and proc.poll() is None and self._alive

    def ensure_started(self) -> None:
        started = False
        with self._lock:
            if self._retired:
                raise CamelHelperRetired(self.account_uid)
            if self._proc is not None and self._proc.poll() is None and self._alive:
                return
            self._start_unlocked()
            started = True
        if not started:
            return
        callback = self._on_started
        if callback is None:
            return
        try:
            callback(self.account_uid)
        except Exception:
            log.warning(
                "helper contact-state seed failed account=%s",
                self.account_uid,
                exc_info=True,
            )

    def _helper_command(self) -> list[str]:
        return [
            sys.executable,
            "-m",
            "post.mail.camel_helper",
            "--account-uid",
            self.account_uid,
        ]

    def _start_unlocked(self) -> None:
        # Only SIGKILL a still-living child. Reaping an already-dead process
        # avoids exit_code=-9 storms when retries race (#445).
        proc = self._proc
        if proc is not None and proc.poll() is None:
            self._stop_unlocked(kill=True)
        else:
            self._reap_dead_unlocked()
        env = os.environ.copy()
        env[_HELPER_PROCESS_ENV] = "1"
        # Ensure src layout works the same as ``python3 -m post.main``.
        cmd = self._helper_command()
        log.info(
            "spawning camel helper account=%s cmd=%s",
            self.account_uid,
            cmd,
        )
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
        )
        self._alive = False
        # Requests sent to an earlier process can never be answered (#644).
        self._fail_pending_unlocked()
        assert self._proc.stdout is not None
        ready = read_message(self._proc.stdout)
        if ready is None or ready.get("type") != "ready":
            self._stop_unlocked(kill=True, notify_died=False)
            raise CamelHelperError(
                f"camel helper for {self.account_uid} did not become ready"
            )
        self._alive = True
        self._died_fired = False
        self._reader_thread = threading.Thread(
            target=self._reader_main,
            name=f"camel-helper-reader-{self.account_uid[:8]}",
            daemon=True,
        )
        self._reader_thread.start()
        # Drain stderr so a chatty helper cannot block.
        threading.Thread(
            target=self._drain_stderr,
            name=f"camel-helper-stderr-{self.account_uid[:8]}",
            daemon=True,
        ).start()

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in iter(proc.stderr.readline, b""):
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                # Promote helper diagnostics: crashes otherwise only show up as
                # "camel helper process exited" on the UI side (#437).
                log.warning("camel-helper[%s]: %s", self.account_uid[:8], text)
        except Exception:
            log.debug("stderr drain failed account=%s", self.account_uid, exc_info=True)

    def _reader_main(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        exit_code: int | None = None
        try:
            while True:
                msg = read_message(proc.stdout)
                if msg is None:
                    break
                if msg.get("type") == "event":
                    if msg.get("event") == "password_prompt":
                        self._answer_password_prompt(msg)
                    else:
                        self._dispatch_event(msg)
                    continue
                if msg.get("type") != "result":
                    continue
                req_id = str(msg.get("id") or "")
                with self._lock:
                    pending = self._pending.pop(req_id, None)
                if pending is None:
                    continue
                pending["msg"] = msg
                pending["event"].set()
        except Exception:
            log.warning(
                "helper reader exited account=%s",
                self.account_uid,
                exc_info=True,
            )
        finally:
            if proc is not None:
                try:
                    exit_code = proc.wait(timeout=0.5)
                except Exception:
                    exit_code = proc.poll()
                # stdout EOF with poll() still None usually means a short IPC
                # read desync or a still-writing child — not a clean exit.
                if exit_code is None:
                    try:
                        os.kill(proc.pid, 0)
                        still_alive = True
                    except OSError:
                        still_alive = False
                    if still_alive:
                        log.warning(
                            "camel helper stdout closed while process still "
                            "alive account=%s pid=%s; killing to resync IPC",
                            self.account_uid,
                            proc.pid,
                        )
                        try:
                            proc.kill()
                            exit_code = proc.wait(timeout=2.0)
                        except Exception:
                            exit_code = proc.poll()
            log.warning(
                "camel helper reader stopped account=%s exit_code=%s",
                self.account_uid,
                exit_code,
            )
            self._finish_reader(proc)

    def _finish_reader(self, proc: subprocess.Popen) -> None:
        """Fail pending requests and report death once the reader has stopped.

        Kept out of the ``finally`` block of ``_reader_main`` so it can return
        early without a ``return`` in ``finally`` (PEP 765, #620).
        """
        with self._lock:
            # Ignore stale readers after kill/respawn (#445).
            if self._proc is not proc:
                return
            self._alive = False
            self._fail_pending_unlocked()
        self._fire_died()

    def _fail_pending_unlocked(self) -> None:
        """Wake every waiting request with a helper-exited error.

        Called with ``_lock`` held whenever the process goes away. A kill or
        restart clears ``_proc`` first, so the old reader treats itself as
        stale and skips this; without it the callers would sit until their
        own timeout (#644).
        """
        for pending in self._pending.values():
            pending["msg"] = dict(_HELPER_EXITED_MSG)
            pending["event"].set()
        self._pending.clear()

    def _fire_died(self) -> None:
        """Notify once per helper lifetime (natural exit or kill/timeout, #503)."""
        with self._lock:
            if self._died_fired:
                return
            self._died_fired = True
            callback = self._on_died
        if callback is None:
            return
        try:
            callback(self.account_uid)
        except Exception:
            log.debug("on_died callback failed", exc_info=True)

    def _busy_snapshot(self) -> tuple[str | None, float]:
        """Return the in-flight helper method and how long it has been running."""
        with self._busy_lock:
            method = self._busy_method
            started = self._busy_started
        if started is None:
            return method, 0.0
        return method, max(0.0, time.monotonic() - started)

    def _set_busy(self, method: str) -> None:
        with self._busy_lock:
            self._busy_method = method
            self._busy_started = time.monotonic()

    def _clear_busy(self) -> None:
        with self._busy_lock:
            self._busy_method = None
            self._busy_started = None

    def call(
        self,
        method: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        *,
        timeout: float | None = _DEFAULT_JOB_TIMEOUT,
        wait_timeout: float | None = None,
        on_wait: Callable[[str | None, float], None] | None = None,
        goa_ensure_out: list[str] | None = None,
    ) -> Any:
        """Run ``method`` in the helper; raise on failure / timeout / kill.

        When the helper reports an EnsureCredentials result, it is appended to
        ``goa_ensure_out`` before this method returns or raises.

        ``wait_timeout`` bounds how long this call waits for ``_serial``. On
        expiry the holding call keeps running and this helper is not killed.
        ``on_wait(busy_method, busy_for)`` is called once if the wait lasts
        ``_WAIT_NOTICE_AFTER`` seconds.
        """
        self._acquire_serial_for(
            method, wait_timeout=wait_timeout, on_wait=on_wait
        )
        try:
            # The pool may have dropped this runtime while we waited (#644).
            if self.retired:
                raise CamelHelperRetired(self.account_uid)
            self._set_busy(method)
            try:
                return self._call_unlocked(
                    method,
                    args or [],
                    kwargs or {},
                    timeout=timeout,
                    goa_ensure_out=goa_ensure_out,
                )
            finally:
                self._clear_busy()
        finally:
            self._serial.release()

    def _acquire_serial_for(
        self,
        method: str,
        *,
        wait_timeout: float | None = None,
        on_wait: Callable[[str | None, float], None] | None = None,
    ) -> None:
        """Take ``_serial``, logging when this call waits on a busy helper.

        ``wait_timeout`` raises ``CamelHelperBusy`` without killing the
        helper. Interactive reads use it so the reader can leave
        "Loading message…" (#494).
        """
        if self._serial.acquire(blocking=False):
            return
        wait_started = time.monotonic()
        deadline = (
            None
            if wait_timeout is None
            else wait_started + max(0.0, wait_timeout)
        )
        next_log = wait_started + _BLOCKED_LOG_AFTER
        logged = False
        notified = on_wait is None
        while True:
            now = time.monotonic()
            if not notified and now - wait_started >= _WAIT_NOTICE_AFTER:
                notified = True
                busy_method, busy_for = self._busy_snapshot()
                try:
                    on_wait(busy_method, busy_for)
                except Exception:
                    log.debug("helper wait notice failed", exc_info=True)
            if deadline is not None and now >= deadline:
                busy_method, busy_for = self._busy_snapshot()
                raise CamelHelperBusy(
                    "gave up waiting for camel helper lock "
                    f"account={self.account_uid} method={method} "
                    f"behind={busy_method or 'unknown'} "
                    f"busy_for={busy_for:.1f}s wait={wait_timeout:.0f}s",
                    busy_method=busy_method,
                    busy_for=busy_for,
                )
            if now >= next_log:
                busy_method, busy_for = self._busy_snapshot()
                waited = now - wait_started
                log.warning(
                    "camel helper call blocked account=%s method=%s behind=%s "
                    "busy_for=%.1fs waited=%.1fs thread=%s",
                    self.account_uid,
                    method,
                    busy_method or "unknown",
                    busy_for,
                    waited,
                    threading.current_thread().name,
                )
                logged = True
                next_log = now + _BLOCKED_LOG_REPEAT
            remaining = next_log - time.monotonic()
            slice_timeout = max(0.05, min(0.25, remaining))
            if deadline is not None:
                slice_timeout = min(
                    slice_timeout, max(0.05, deadline - time.monotonic())
                )
            if self._serial.acquire(timeout=slice_timeout):
                break
        if logged:
            log.warning(
                "camel helper call unblocked account=%s method=%s waited=%.1fs "
                "thread=%s",
                self.account_uid,
                method,
                time.monotonic() - wait_started,
                threading.current_thread().name,
            )

    def request_cancel(self, scope: str = "all") -> None:
        """Ask the helper to cancel its in-flight Camel op without taking ``_serial`` (#482).

        Safe to call while another thread holds ``call()`` / ``_serial`` waiting
        for a long ``offline_downsync_folder``. The helper must keep reading
        stdin while that call runs.

        ``scope="background"`` cancels only downsync / prefetch work, never a
        message read the user is waiting for (#537).
        """
        with self._lock:
            if self._proc is None or self._proc.stdin is None or not self._alive:
                return
            try:
                write_message(
                    self._proc.stdin, {"type": "cancel", "scope": scope}
                )
            except Exception:
                log.debug(
                    "helper cancel write failed account=%s",
                    self.account_uid,
                    exc_info=True,
                )

    def peek_summary_page(
        self,
        folder_name: str,
        *,
        offset: int,
        limit: int,
        timeout: float = 30.0,
    ) -> Any:
        """Read a summary page without waiting for the in-flight helper call.

        Archive header fetch holds ``_serial`` for a long time. Scrolling the
        list must still reach rows already in the helper summary.
        """
        self.ensure_started()
        return self._side_request(
            {
                "type": "summary_page",
                "folder_name": folder_name,
                "offset": offset,
                "limit": limit,
            },
            timeout=timeout,
            label="summary page",
        )

    def peek_cached_message(
        self,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool,
        timeout: float = _CACHED_READ_PEEK_SECONDS,
    ) -> Any:
        """Read a message from the local cache without waiting for ``_serial``.

        Returns ``None`` when no helper is running or the helper has no local
        copy it can serve right now; the caller then takes the serialized read.
        A cached read needs no server, so it must not queue behind a long
        helper call such as a queue flush (#549).
        """
        if not self.is_running():
            return None
        return self._side_request(
            {
                "type": "read_cached",
                "folder_name": folder_name,
                "message_uid": message_uid,
                "mark_seen": mark_seen,
            },
            timeout=timeout,
            label="cached read",
        )

    def _side_request(
        self, payload: dict[str, Any], *, timeout: float, label: str
    ) -> Any:
        """Send a request the helper answers while another call is running.

        These bypass ``_serial``: the helper reads stdin while a call runs and
        answers them from memory or the local cache.
        """
        req_id = uuid.uuid4().hex
        event = threading.Event()
        pending: dict[str, Any] = {"event": event, "msg": None}
        with self._lock:
            if self._proc is None or self._proc.stdin is None or not self._alive:
                raise CamelHelperError(
                    f"camel helper not running for {self.account_uid}"
                )
            self._pending[req_id] = pending
            write_message(self._proc.stdin, {**payload, "id": req_id})
        finished = event.wait(timeout=max(0.1, timeout))
        if not finished:
            with self._lock:
                self._pending.pop(req_id, None)
            raise CamelHelperTimeout(
                f"camel helper {label} timed out for {self.account_uid}"
            )
        msg = pending.get("msg") or {}
        if not msg.get("ok"):
            err = str(msg.get("error") or f"camel helper {label} failed")
            raise CamelHelperError(err, error_type=str(msg.get("error_type") or ""))
        return msg.get("result")

    def request_cancel_heavy_index(self) -> None:
        """Stop an in-flight heavy-folder refresh without taking ``_serial``.

        Search on another account must abort Archive header fetch in this
        helper. The refresh cancellable lives in the helper process.
        """
        self._request_cancel_message("cancel_heavy_index", "heavy-index cancel")

    def request_cancel_folder_refresh(self) -> None:
        """Stop an in-flight folder refresh without taking ``_serial`` (#494).

        Interactive reads use this so ``refresh_info`` on a non-heavy folder
        does not pin the reader. The cancellable lives in the helper process.
        """
        self._request_cancel_message(
            "cancel_folder_refresh", "folder-refresh cancel"
        )

    def _request_cancel_message(self, msg_type: str, label: str) -> None:
        with self._lock:
            if self._proc is None or self._proc.stdin is None or not self._alive:
                return
            try:
                write_message(self._proc.stdin, {"type": msg_type})
            except Exception:
                log.debug(
                    "helper %s write failed account=%s",
                    label,
                    self.account_uid,
                    exc_info=True,
                )

    def _call_unlocked(
        self,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        timeout: float | None,
        goa_ensure_out: list[str] | None = None,
    ) -> Any:
        self.ensure_started()
        req_id = uuid.uuid4().hex
        event = threading.Event()
        pending: dict[str, Any] = {"event": event, "msg": None}
        with self._lock:
            if self._proc is None or self._proc.stdin is None or not self._alive:
                raise CamelHelperError(f"camel helper not running for {self.account_uid}")
            self._pending[req_id] = pending
            try:
                write_message(
                    self._proc.stdin,
                    {
                        "type": "call",
                        "id": req_id,
                        "method": method,
                        "args": args,
                        "kwargs": kwargs,
                    },
                )
            except ValueError:
                self._pending.pop(req_id, None)
                raise
        finished = self._wait_for_result(event, timeout)
        if not finished:
            log.warning(
                "camel helper timeout account=%s method=%s timeout=%s",
                self.account_uid,
                method,
                timeout,
            )
            self.kill()
            raise CamelHelperTimeout(
                f"camel helper timed out for {self.account_uid} method={method}"
            )
        msg = pending.get("msg") or {}
        if goa_ensure_out is not None:
            remember_ipc_goa_ensure(goa_ensure_out, msg)
        if not msg.get("ok"):
            err = str(msg.get("error") or "camel helper call failed")
            err_type = str(msg.get("error_type") or "CamelHelperError")
            details = msg.get("error_details")
            if not isinstance(details, dict):
                details = None
            if err_type == "CamelHelperTimeout":
                raise CamelHelperTimeout(err, error_type=err_type, details=details)
            raise CamelHelperError(
                f"{err_type}: {err}",
                error_type=err_type,
                details=details,
            )
        return msg.get("result")

    def _wait_for_result(self, event: threading.Event, timeout: float | None) -> bool:
        """Wait for a call's result; a password dialog pauses the timeout (#610).

        The call is signing in and waits for the user. Killing the helper under
        an open dialog would lose the password; the timeout starts over once
        the dialog closes.
        """
        if timeout is None:
            return event.wait()
        limit = max(0.1, timeout)
        deadline = time.monotonic() + limit
        while True:
            if event.wait(timeout=min(0.25, max(0.0, deadline - time.monotonic()))):
                return True
            if self._prompt_open():
                deadline = time.monotonic() + limit
            elif time.monotonic() >= deadline:
                return event.is_set()

    def submit_worker(self, func: Callable[[], None]) -> None:
        """Run a UI-side worker for this account.

        Does **not** hold the IPC serial lock for the whole worker — only
        ``call()`` serializes helper RPC — so a long background folder sync
        cannot pin the lock before ``read_message`` is even sent (#437).
        """

        def runner() -> None:
            try:
                func()
            except Exception:
                log.debug(
                    "account worker failed account=%s",
                    self.account_uid,
                    exc_info=True,
                )

        threading.Thread(
            target=runner,
            name=f"camel-account-worker-{self.account_uid[:8]}",
            daemon=True,
        ).start()

    def kill(self, *, notify_died: bool = True) -> None:
        with self._lock:
            # Mark fired first so the reader thread cannot treat this kill as
            # a crash and schedule a flush (#519).
            if not notify_died:
                self._died_fired = True
            self._stop_unlocked(kill=True, notify_died=notify_died)

    def shutdown(self, *, timeout: float = 5.0) -> None:
        with self._lock:
            proc = self._proc
            if proc is None:
                return
            if proc.poll() is None and proc.stdin is not None and self._alive:
                try:
                    write_message(proc.stdin, {"type": "shutdown", "id": "shutdown"})
                except Exception:
                    log.debug("shutdown write failed", exc_info=True)
            deadline = time.monotonic() + max(0.1, timeout)
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self._stop_unlocked(kill=True, notify_died=False)

    def _reap_dead_unlocked(self) -> None:
        """Drop handles for an already-exited helper without SIGKILL (#445)."""
        proc = self._proc
        if proc is None:
            self._alive = False
            return
        if proc.poll() is None:
            # Still running — do not clear ``_alive`` here (would force a
            # mid-call kill on the next ensure_started).
            return
        self._alive = False
        try:
            proc.wait(timeout=0.1)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        self._proc = None

    def _stop_unlocked(self, *, kill: bool, notify_died: bool = True) -> None:
        proc = self._proc
        had_proc = proc is not None
        self._alive = False
        # The reader of a killed process sees ``_proc`` replaced and skips
        # failing requests, so fail them here (#644).
        self._fail_pending_unlocked()
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if kill:
                    proc.kill()
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            self._proc = None
        # Reader skips on_died when ``_proc`` is already cleared; fire here so
        # watchdog/timeout/kill still release flush leases (#503 Phase 4).
        # Intentional shutdown/ready-failure pass notify_died=False.
        if had_proc and notify_died:
            self._fire_died()


@dataclass
class CamelRuntimePool:
    """Spawn / route / kill per-account Camel helpers."""

    _runtimes: dict[str, AccountCamelRuntime] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _on_account_died: Callable[[str], None] | None = field(
        default=None, init=False, repr=False
    )
    _on_helper_started: Callable[[str], None] | None = field(
        default=None, init=False, repr=False
    )
    _on_helper_event: Callable[[str, dict], None] | None = field(
        default=None, init=False, repr=False
    )
    _on_password_prompt: Callable[[str, dict], str | None] | None = field(
        default=None, init=False, repr=False
    )
    # Set by shutdown_all: calls still in flight at quit must not start
    # helpers again (#644).
    _closed: bool = field(default=False, init=False)

    def set_account_died_callback(
        self, callback: Callable[[str], None] | None
    ) -> None:
        self._on_account_died = callback

    def set_helper_started_callback(
        self, callback: Callable[[str], None] | None
    ) -> None:
        """Push UI gate state into a helper before its first real call (#519)."""
        self._on_helper_started = callback
        with self._lock:
            for runtime in self._runtimes.values():
                runtime.set_started_callback(callback)

    def set_helper_event_callback(
        self, callback: Callable[[str, dict], None] | None
    ) -> None:
        """Forward helper progress events (``type == "event"``) to *callback*."""
        self._on_helper_event = callback
        with self._lock:
            for runtime in self._runtimes.values():
                runtime.set_event_callback(callback)

    def set_password_prompt_callback(
        self, callback: Callable[[str, dict], str | None] | None
    ) -> None:
        """Answer helpers' password requests in this process (#610)."""
        self._on_password_prompt = callback
        with self._lock:
            for runtime in self._runtimes.values():
                runtime.set_password_prompt_callback(callback)

    def get(self, account_uid: str) -> AccountCamelRuntime:
        with self._lock:
            if self._closed:
                raise CamelHelperShutdown(account_uid)
            runtime = self._runtimes.get(account_uid)
            if runtime is None or runtime.retired:
                runtime = AccountCamelRuntime(account_uid=account_uid)
                runtime.set_died_callback(self._handle_died)
                self._runtimes[account_uid] = runtime
            runtime.set_started_callback(self._on_helper_started)
            runtime.set_event_callback(self._on_helper_event)
            runtime.set_password_prompt_callback(self._on_password_prompt)
            return runtime

    def runtime_if_any(self, account_uid: str) -> AccountCamelRuntime | None:
        with self._lock:
            return self._runtimes.get(account_uid)

    def running_account_uids(self) -> list[str]:
        with self._lock:
            return [
                uid
                for uid, runtime in self._runtimes.items()
                if runtime.is_running()
            ]

    def _handle_died(self, account_uid: str) -> None:
        callback = self._on_account_died
        if callback is not None:
            try:
                callback(account_uid)
            except Exception:
                log.debug("account died callback failed", exc_info=True)

    def call(
        self,
        account_uid: str,
        method: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        *,
        timeout: float | None = _DEFAULT_JOB_TIMEOUT,
        wait_timeout: float | None = None,
        on_wait: Callable[[str | None, float], None] | None = None,
        goa_ensure_out: list[str] | None = None,
    ) -> Any:
        attempt = 0
        while True:
            try:
                return self.get(account_uid).call(
                    method,
                    args,
                    kwargs,
                    timeout=timeout,
                    wait_timeout=wait_timeout,
                    on_wait=on_wait,
                    goa_ensure_out=goa_ensure_out,
                )
            except CamelHelperRetired:
                # Queued behind a reset or kill: run on the new runtime (#644).
                attempt += 1
                if attempt >= _RETIRED_RETRIES:
                    raise
                log.info(
                    "camel helper call moved to new runtime account=%s method=%s",
                    account_uid,
                    method,
                )

    def invalidate_and_kill(
        self,
        account_uid: str,
        method: str,
        args: list[Any] | None = None,
        *,
        timeout: float | None = _DEFAULT_JOB_TIMEOUT,
        notify_died: bool = True,
    ) -> None:
        """Run ``method`` in the helper, then drop and kill it, under one lock.

        Taking the call lock once for both steps means no queued call can slip
        in between and be killed in flight (#644). Waiting callers then find
        this runtime retired and move to a fresh one. Helper errors from
        ``method`` are logged and ignored: the kill happens either way.
        """
        with self._lock:
            runtime = self._runtimes.get(account_uid)
        if runtime is None:
            return
        # Otherwise the kill shows up only as an unexplained exit_code=-9.
        log.info(
            "resetting camel helper account=%s via=%s", account_uid, method
        )
        runtime._acquire_serial_for(method)
        try:
            if runtime.retired:
                return
            try:
                runtime.call(method, args, timeout=timeout)
            except CamelHelperError:
                log.debug(
                    "helper %s failed for %s; killing helper",
                    method,
                    account_uid,
                    exc_info=True,
                )
            # Drop from the pool before releasing the lock, so a waiter that
            # retries gets a new runtime rather than this one again.
            with self._lock:
                if self._runtimes.get(account_uid) is runtime:
                    self._runtimes.pop(account_uid)
            runtime.retire()
            runtime.kill(notify_died=notify_died)
        finally:
            runtime._serial.release()

    def request_cancel(self, account_uid: str, scope: str = "all") -> None:
        """Cancel in-flight helper Camel work for ``account_uid`` (#482)."""
        with self._lock:
            runtime = self._runtimes.get(account_uid)
        if runtime is not None:
            runtime.request_cancel(scope)

    def request_cancel_heavy_index(self, account_uid: str) -> None:
        """Stop heavy-folder refresh in ``account_uid``'s helper."""
        with self._lock:
            runtime = self._runtimes.get(account_uid)
        if runtime is not None:
            runtime.request_cancel_heavy_index()

    def request_cancel_folder_refresh(self, account_uid: str) -> None:
        """Stop folder refresh in ``account_uid``'s helper (#494)."""
        with self._lock:
            runtime = self._runtimes.get(account_uid)
        if runtime is not None:
            runtime.request_cancel_folder_refresh()

    def peek_summary_page(
        self,
        account_uid: str,
        folder_name: str,
        *,
        offset: int,
        limit: int,
        timeout: float = 30.0,
    ) -> Any:
        attempt = 0
        while True:
            try:
                return self.get(account_uid).peek_summary_page(
                    folder_name, offset=offset, limit=limit, timeout=timeout
                )
            except CamelHelperRetired:
                attempt += 1
                if attempt >= _RETIRED_RETRIES:
                    raise

    def peek_cached_message(
        self,
        account_uid: str,
        folder_name: str,
        message_uid: str,
        *,
        mark_seen: bool,
    ) -> Any:
        """Local-cache read that does not wait for the helper's call lock (#549)."""
        with self._lock:
            runtime = self._runtimes.get(account_uid)
        if runtime is None:
            return None
        return runtime.peek_cached_message(
            folder_name, message_uid, mark_seen=mark_seen
        )

    def submit_worker(self, account_uid: str, func: Callable[[], None]) -> None:
        try:
            runtime = self.get(account_uid)
        except CamelHelperShutdown:
            # Still run it: its helper calls fail cleanly, and the caller may
            # be waiting on a callback the worker delivers (#644).
            runtime = AccountCamelRuntime(account_uid=account_uid)
        runtime.submit_worker(func)

    def kill_account(self, account_uid: str, *, notify_died: bool = True) -> None:
        with self._lock:
            runtime = self._runtimes.pop(account_uid, None)
        if runtime is not None:
            # Callers still holding this runtime must not respawn it (#644).
            runtime.retire()
            runtime.kill(notify_died=notify_died)

    def shutdown_all(self) -> None:
        """Stop every helper at once, so one slow helper delays only itself (#561)."""
        with self._lock:
            self._closed = True
            runtimes = list(self._runtimes.values())
            self._runtimes.clear()
        # Calls failed by the shutdown, or still queued, must not respawn (#644).
        for runtime in runtimes:
            runtime.retire()
        threads = [
            threading.Thread(
                target=runtime.shutdown, daemon=True, name="camel-helper-shutdown"
            )
            for runtime in runtimes
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
