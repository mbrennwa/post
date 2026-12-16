# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Per-account Camel helper process (#437 / #422 Phase 3).

One OS process owns one account's ``MailSession`` and a private ``post-mail-io``
thread. The UI process talks JSON-IPC (stdin/stdout) and can kill this process
without taking down other accounts.

Run::

    python3 -m post.mail.camel_helper --account-uid <uid>
"""

from __future__ import annotations

import argparse
import logging
import os
import queue
import sys
import threading
import traceback
from typing import Any

log = logging.getLogger(__name__)

# Methods the UI may invoke on the helper's MailService (JSON-serializable I/O).
ALLOWED_METHODS = frozenset(
    {
        "ping",
        "sleep_for_test",
        "sleep_until_heavy_cancel_for_test",
        "sleep_until_folder_refresh_cancel_for_test",
        "get_oauth2_access_token_for_account",
        "list_folders",
        "get_folder_stats",
        "get_account_folder_stats",
        "list_messages",
        "list_messages_page",
        "get_folder_messages",
        "read_message",
        "read_attachment_data",
        "read_compose_attachment_payloads",
        "save_draft",
        "delete_draft",
        "empty_folder",
        "create_folder",
        "rename_folder",
        "delete_folder",
        "move_messages",
        "move_messages_immediate",
        "archive_messages",
        "move_messages_to_trash",
        "apply_local_mutation",
        "restore_cancelled_transfer_messages",
        "restore_moved_messages",
        "flush_next_account_operation",
        "toggle_message_seen",
        "toggle_message_flagged",
        "toggle_messages_seen",
        "toggle_messages_flagged",
        "set_messages_seen",
        "set_messages_flagged",
        "mark_message_read",
        "flush_send_queue",
        "flush_account_send_queue",
        "flush_account_draft_queue",
        "deliver_outbound_queue_item",
        "continue_heavy_folder_index",
        "search_folder_messages",
        "get_correspondents",
        "invalidate_account_connection",
        "set_network_available",
        "apply_account_connect_health",
        "go_online_sync",
        "list_offline_downsync_folders",
        "offline_downsync_folder",
        "synchronize_folder_message",
    }
)


# How long a sign-in waits for the user to answer the password dialog.
_PASSWORD_PROMPT_TIMEOUT_SECONDS = 600.0


class PasswordPrompter:
    """Ask the window process for a password (#610).

    Camel signs in inside this helper, which cannot show a dialog. The prompt
    goes out as a ``password_prompt`` event; the window shows its dialog and
    answers with a ``password_reply`` message on stdin.
    """

    def __init__(self, write: Any) -> None:
        self._write = write
        self._lock = threading.Lock()
        self._waiting: dict[str, dict[str, Any]] = {}

    def __call__(
        self,
        account_label: str,
        mechanism: str | None,
        reason: str | None = None,
        service_uid: str | None = None,
    ) -> str | None:
        import uuid

        prompt_id = uuid.uuid4().hex
        slot: dict[str, Any] = {"event": threading.Event(), "password": None}
        with self._lock:
            self._waiting[prompt_id] = slot
        try:
            self._write(
                {
                    "type": "event",
                    "event": "password_prompt",
                    "prompt_id": prompt_id,
                    "account_label": account_label,
                    "mechanism": mechanism,
                    "reason": reason,
                    "service_uid": service_uid,
                }
            )
            if not slot["event"].wait(_PASSWORD_PROMPT_TIMEOUT_SECONDS):
                log.warning("password prompt got no answer for %s", account_label)
                return None
            password = slot["password"]
            return password if isinstance(password, str) and password else None
        finally:
            with self._lock:
                self._waiting.pop(prompt_id, None)

    def answer(self, msg: dict[str, Any]) -> None:
        with self._lock:
            slot = self._waiting.get(str(msg.get("prompt_id") or ""))
        if slot is not None:
            slot["password"] = msg.get("password")
            slot["event"].set()

    def cancel_all(self) -> None:
        """Release every waiting sign-in (the window went away)."""
        with self._lock:
            slots = list(self._waiting.values())
        for slot in slots:
            slot["event"].set()


def _configure_logging() -> None:
    level_name = (os.environ.get("POST_LOG_LEVEL") or "WARNING").upper()
    level = getattr(logging, level_name, logging.WARNING)
    logging.basicConfig(
        level=level,
        format="%(levelname)s camel-helper %(message)s",
        stream=sys.stderr,
    )


def _build_mail_service(account_uid: str):
    from post.mail.eds import MailService
    from post.mail.io_thread import get_mail_io_thread

    # Ensure Camel.init / mail thread exist in this process before connect.
    get_mail_io_thread()
    return MailService.connect(account_uid=account_uid)


def _sleep_for_test(mail: Any, seconds: float) -> dict[str, Any]:
    """Interruptible sleep so ``cancel`` can free helper ``_serial`` in tests (#482)."""
    import time

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    cancellable = Gio.Cancellable()
    register = getattr(mail, "_register_helper_op_cancellable", None)
    clear = getattr(mail, "_clear_helper_op_cancellable", None)
    if callable(register):
        register(cancellable)
    try:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if cancellable.is_cancelled():
                return {"slept": seconds, "cancelled": True}
            time.sleep(0.05)
        return {"slept": seconds}
    finally:
        if callable(clear):
            clear(cancellable)


def _sleep_until_folder_refresh_cancel_for_test(
    mail: Any, seconds: float
) -> dict[str, Any]:
    """Wait until ``cancel_folder_refresh`` aborts the folder-refresh cancellable."""
    import time

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    cancellable = Gio.Cancellable()
    register = getattr(mail, "_register_folder_refresh_cancellable", None)
    unregister = getattr(mail, "_unregister_folder_refresh_cancellable", None)
    if callable(register):
        register(cancellable)
    try:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if cancellable.is_cancelled():
                return {"slept": seconds, "cancelled": True}
            time.sleep(0.05)
        return {"slept": seconds, "cancelled": False}
    finally:
        if callable(unregister):
            unregister(cancellable)


def _sleep_until_heavy_cancel_for_test(mail: Any, seconds: float) -> dict[str, Any]:
    """Wait until ``cancel_heavy_index`` aborts the heavy-folder cancellable."""
    import time

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    cancellable = Gio.Cancellable()
    register = getattr(mail, "_register_heavy_index_refresh_cancellable", None)
    unregister = getattr(mail, "_unregister_heavy_index_refresh_cancellable", None)
    if callable(register):
        register(cancellable)
    try:
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if cancellable.is_cancelled():
                return {"slept": seconds, "cancelled": True}
            time.sleep(0.05)
        return {"slept": seconds, "cancelled": False}
    finally:
        if callable(unregister):
            unregister(cancellable)


def _dispatch(mail: Any, method: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
    if method == "ping":
        return {"ok": True, "pid": os.getpid(), "account_uid": args[0] if args else None}
    if method == "sleep_for_test":
        seconds = float(args[0]) if args else 0.0
        return _sleep_for_test(mail, seconds)
    if method == "sleep_until_heavy_cancel_for_test":
        seconds = float(args[0]) if args else 0.0
        return _sleep_until_heavy_cancel_for_test(mail, seconds)
    if method == "sleep_until_folder_refresh_cancel_for_test":
        seconds = float(args[0]) if args else 0.0
        return _sleep_until_folder_refresh_cancel_for_test(mail, seconds)
    if method not in ALLOWED_METHODS:
        raise PermissionError(f"method not allowed in camel helper: {method}")
    func = getattr(mail, method, None)
    if func is None or not callable(func):
        raise AttributeError(f"MailService has no method {method!r}")
    result = func(*args, **kwargs)
    if method == "continue_heavy_folder_index" and len(args) >= 2:
        # Send the newest page, plus how many summary rows exist. The window
        # must not treat the page length as the indexed count (#513).
        from post.mail.message_list_state import MESSAGE_LIST_UI_BIND_CAP

        full = list(getattr(result, "messages", []) or [])
        return {
            "messages": full[:MESSAGE_LIST_UI_BIND_CAP],
            "unread": int(getattr(result, "unread", -1)),
            "total": int(getattr(result, "total", len(full))),
            "indexed": len(full),
            "done": bool(getattr(result, "done", False)),
            "cursor": dict(getattr(result, "cursor", {}) or {}),
            "uid_remaps": dict(getattr(result, "uid_remaps", {}) or {}),
            "warning": getattr(result, "warning", ""),
        }
    return result


def _cancel_helper_op(mail: Any, msg: dict[str, Any]) -> None:
    """Cancel the in-flight op; ``scope`` limits it to background work (#537)."""
    cancel_op = getattr(mail, "cancel_helper_op", None)
    if not callable(cancel_op):
        return
    scope = msg.get("scope")
    if scope in ("all", "background"):
        cancel_op(scope)
    else:
        cancel_op()


def _result_payload(req_id: Any, result: Any) -> dict[str, Any]:
    return {"type": "result", "id": req_id, "ok": True, "result": result}


def attach_ipc_goa_ensure(payload: dict[str, Any], mail: Any) -> dict[str, Any]:
    """Add the call's EnsureCredentials outcome so the UI can badge the account.

    The probe updates connect health inside this process. Without this field
    the UI keeps the default ``ok`` and the sidebar looks online (#478).
    """
    take = getattr(mail, "take_helper_ipc_goa_outcome", None)
    if not callable(take):
        return payload
    try:
        outcome = take()
    except Exception:
        log.debug("could not read helper GOA outcome", exc_info=True)
        return payload
    if outcome in ("ok", "failed"):
        payload["goa_ensure"] = outcome
    return payload


def _write_summary_page(
    mail: Any, msg: dict[str, Any], stdout: Any, account_uid: str
) -> None:
    """Answer a list page from memory while another helper call is running."""
    from post.mail.camel_ipc import write_message

    try:
        result = mail.peek_folder_summary_page(
            account_uid,
            str(msg.get("folder_name") or ""),
            offset=int(msg.get("offset") or 0),
            limit=int(msg.get("limit") or 500),
        )
        write_message(stdout, _result_payload(msg.get("id"), result))
    except Exception as exc:
        log.debug("summary page failed", exc_info=True)
        write_message(stdout, _error_payload(msg.get("id"), exc))


def _write_cached_read(
    mail: Any, msg: dict[str, Any], stdout: Any, account_uid: str
) -> None:
    """Answer a read from the local cache while another helper call runs (#549).

    Runs on its own thread: it must not block the loop that drains ``cancel``
    while a call is in flight, and it never goes through the mail I/O thread
    (the thread a long call occupies). A result of ``None`` means "no local
    copy to serve right now"; the UI then takes the serialized read.
    """
    from post.mail.camel_ipc import write_message

    def _answer() -> None:
        try:
            result = mail.read_cached_message(
                account_uid,
                str(msg.get("folder_name") or ""),
                str(msg.get("message_uid") or ""),
                mark_seen=bool(msg.get("mark_seen", True)),
            )
            write_message(stdout, _result_payload(msg.get("id"), result))
        except Exception as exc:
            log.debug("cached read failed", exc_info=True)
            write_message(stdout, _error_payload(msg.get("id"), exc))

    threading.Thread(
        target=_answer, name="camel-helper-cached-read", daemon=True
    ).start()


def _error_payload(req_id: Any, exc: BaseException) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": "result",
        "id": req_id,
        "ok": False,
        "error": str(exc) or repr(exc),
        "error_type": type(exc).__name__,
        "traceback": traceback.format_exc(),
    }
    # Preserve MessageNotAvailableError.reason across IPC — without it
    # the UI treats every miss as VANISHED and removes the list row
    # (wrong for GOA/sign-in cache misses on M365).
    try:
        from post.mail.eds import MessageNotAvailableError

        if isinstance(exc, MessageNotAvailableError):
            payload["error_details"] = {
                "message_uid": exc.message_uid,
                "folder_name": exc.folder_name,
                "reason": exc.reason,
                "size_bytes": exc.size_bytes,
            }
    except Exception:
        pass
    return payload


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    parser = argparse.ArgumentParser(description="Post per-account Camel helper")
    parser.add_argument("--account-uid", required=True)
    args = parser.parse_args(argv)
    account_uid = args.account_uid

    # Mark this process as a helper so nested code does not spawn helpers.
    os.environ["POST_MAIL_CAMEL_HELPER_PROCESS"] = "1"

    # ``kill -USR1 <helper pid>`` dumps every thread's Python stack to stderr
    # (which the UI forwards to post.log), so a wedged helper can be diagnosed
    # without attaching a debugger (#549).
    try:
        import faulthandler
        import signal

        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)
    except Exception:
        log.debug("faulthandler SIGUSR1 not available", exc_info=True)

    from post.mail.camel_paths import configure_helper_camel_dirs

    # Private Camel dirs — do not share ~/.local/share/evolution across helpers (#445).
    data_dir, cache_dir = configure_helper_camel_dirs(account_uid)
    log.info(
        "camel helper dirs account=%s data=%s cache=%s",
        account_uid,
        data_dir,
        cache_dir,
    )

    from post.mail.camel_ipc import read_message, write_message

    log.info("starting camel helper account=%s pid=%s", account_uid, os.getpid())
    try:
        mail = _build_mail_service(account_uid)
    except Exception:
        log.exception("failed to connect MailService in helper")
        return 1

    # Unbuffered: the stdin reader thread is still blocked in ``read`` when the
    # helper returns after ``shutdown``. A buffered reader holds a lock there,
    # which made Python wait about a second and then abort at exit (#561).
    stdin = sys.stdin.buffer.raw
    stdout = sys.stdout.buffer
    try:
        from post.mail.eds import set_helper_event_sink

        # Progress events (e.g. "downloading message") reach the UI mid-call.
        set_helper_event_sink(lambda event: write_message(stdout, event))
    except Exception:
        log.debug("could not install helper event sink", exc_info=True)
    # Camel schedules IMAP IDLE with a timer on the global default main
    # context. The window's GTK loop runs it; here nothing did, so IDLE never
    # started and new mail reached Post only through polls (#659).
    try:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        threading.Thread(
            target=GLib.MainLoop().run,
            name="camel-helper-default-context",
            daemon=True,
        ).start()
    except Exception:
        log.debug("could not run the default main context", exc_info=True)
    # Keep folders that are not open current, one at a time (#624).
    try:
        mail.start_background_folder_refresh(account_uid)
    except Exception:
        log.debug("could not start the background folder refresh", exc_info=True)
    # Passwords are asked for in the window, which can show a dialog (#610).
    prompter = PasswordPrompter(lambda event: write_message(stdout, event))
    try:
        mail.set_password_prompt(prompter)
    except Exception:
        log.debug("could not install helper password prompt", exc_info=True)
    write_message(
        stdout,
        {"type": "ready", "account_uid": account_uid, "pid": os.getpid()},
    )

    # Stdin reader stays alive while a call runs so ``cancel`` can preempt
    # offline downsync without waiting for the call to finish (#482).
    incoming: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _stdin_reader() -> None:
        try:
            while True:
                try:
                    msg = read_message(stdin)
                except Exception:
                    log.exception("IPC read failed")
                    prompter.cancel_all()
                    incoming.put(None)
                    return
                if msg is None:
                    prompter.cancel_all()
                    incoming.put(None)
                    return
                if msg.get("type") == "password_reply":
                    # Answered here: the call that asked is still running and
                    # the main loop only drains cancels meanwhile (#610).
                    prompter.answer(msg)
                    continue
                incoming.put(msg)
        except Exception:
            log.exception("stdin reader crashed")
            incoming.put(None)

    threading.Thread(
        target=_stdin_reader,
        name="camel-helper-stdin",
        daemon=True,
    ).start()

    while True:
        msg = incoming.get()
        if msg is None:
            log.info("helper stdin closed account=%s", account_uid)
            return 0
        msg_type = msg.get("type")
        if msg_type == "shutdown":
            cancel_op = getattr(mail, "cancel_helper_op", None)
            if callable(cancel_op):
                cancel_op()
            write_message(stdout, {"type": "bye", "id": msg.get("id")})
            return 0
        if msg_type == "cancel":
            _cancel_helper_op(mail, msg)
            continue
        if msg_type == "cancel_heavy_index":
            cancel_heavy = getattr(mail, "cancel_heavy_folder_index_refresh", None)
            if callable(cancel_heavy):
                cancel_heavy()
            continue
        if msg_type == "cancel_folder_refresh":
            cancel_refresh = getattr(mail, "cancel_folder_refresh", None)
            if callable(cancel_refresh):
                cancel_refresh()
            continue
        if msg_type == "summary_page":
            _write_summary_page(mail, msg, stdout, account_uid)
            continue
        if msg_type == "read_cached":
            _write_cached_read(mail, msg, stdout, account_uid)
            continue
        if msg_type != "call":
            write_message(
                stdout,
                {
                    "type": "result",
                    "id": msg.get("id"),
                    "ok": False,
                    "error": f"unknown message type {msg_type!r}",
                    "error_type": "ValueError",
                },
            )
            continue
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        call_args = msg.get("args") or []
        call_kwargs = msg.get("kwargs") or {}
        if not isinstance(call_args, list):
            call_args = []
        if not isinstance(call_kwargs, dict):
            call_kwargs = {}

        done = threading.Event()
        box: dict[str, Any] = {}

        def _run_call(
            mid: str = method,
            cargs: list[Any] = call_args,
            ckwargs: dict[str, Any] = call_kwargs,
        ) -> None:
            reset = getattr(mail, "reset_helper_ipc_goa_outcome", None)
            if callable(reset):
                try:
                    reset()
                except Exception:
                    log.debug("could not reset helper GOA outcome", exc_info=True)
            try:
                box["result"] = _dispatch(mail, mid, cargs, ckwargs)
                box["ok"] = True
            except BaseException as exc:
                box["exc"] = exc
                box["ok"] = False
                log.debug(
                    "helper call failed method=%s account=%s",
                    mid,
                    account_uid,
                    exc_info=True,
                )
            finally:
                done.set()

        worker = threading.Thread(
            target=_run_call,
            name=f"camel-helper-call-{method[:24]}",
            daemon=True,
        )
        worker.start()

        # Drain cancel/shutdown while the call runs; UI still serializes calls.
        shutdown_requested = False
        while not done.wait(timeout=0.05):
            try:
                extra = incoming.get_nowait()
            except queue.Empty:
                continue
            if extra is None:
                cancel_op = getattr(mail, "cancel_helper_op", None)
                if callable(cancel_op):
                    cancel_op()
                done.wait(timeout=30.0)
                return 0
            extra_type = extra.get("type")
            if extra_type == "cancel":
                _cancel_helper_op(mail, extra)
            elif extra_type == "cancel_heavy_index":
                cancel_heavy = getattr(
                    mail, "cancel_heavy_folder_index_refresh", None
                )
                if callable(cancel_heavy):
                    cancel_heavy()
            elif extra_type == "cancel_folder_refresh":
                cancel_refresh = getattr(mail, "cancel_folder_refresh", None)
                if callable(cancel_refresh):
                    cancel_refresh()
            elif extra_type == "summary_page":
                _write_summary_page(mail, extra, stdout, account_uid)
            elif extra_type == "read_cached":
                _write_cached_read(mail, extra, stdout, account_uid)
            elif extra_type == "shutdown":
                cancel_op = getattr(mail, "cancel_helper_op", None)
                if callable(cancel_op):
                    cancel_op()
                shutdown_requested = True
                done.wait(timeout=30.0)
                write_message(stdout, {"type": "bye", "id": extra.get("id")})
                return 0
            elif extra_type == "call":
                # Should not happen while UI holds _serial; re-queue after.
                incoming.put(extra)

        worker.join(timeout=1.0)
        if shutdown_requested:
            return 0
        if box.get("ok"):
            payload = _result_payload(req_id, box.get("result"))
        else:
            payload = _error_payload(
                req_id, box.get("exc") or RuntimeError("helper call failed")
            )
        try:
            write_message(stdout, attach_ipc_goa_ensure(payload, mail))
        except ValueError as exc:
            # Too large for one frame: report it instead of exiting.
            error = _error_payload(req_id, exc)
            write_message(stdout, attach_ipc_goa_ensure(error, mail))


if __name__ == "__main__":
    raise SystemExit(main())
