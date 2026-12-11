# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""User-facing send error messages."""

from __future__ import annotations

import re
from collections.abc import Sequence

import gi

gi.require_version("GLib", "2.0")

from gi.repository import GLib


class SendError(Exception):
    """Send failed with a message suitable for display in the UI."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.user_message = message


class SentCopyNotFiled(SendError):
    """SMTP accepted the message, but the Sent copy was not stored."""


SENT_COPY_NOT_SAVED = (
    "The message was sent, but a copy could not be saved in Sent. "
    "It is still in Outbox."
)


SYSTEM_MAIL_EXTERNAL_RECIPIENTS = (
    "System mail can only send to addresses on this computer (user@localhost)."
)

_NO_LOCAL_MAIL_SERVER = (
    "No mail server is running on this computer. To send mail on the "
    "internet, choose a different From account or set up a local mail "
    "server (such as Postfix)."
)

_COULD_NOT_REACH_SERVER = (
    "Could not reach the mail server. Check your internet connection "
    "and account settings, then try again."
)

_SEND_TIMED_OUT = (
    "Sending took too long. Check your connection and try again."
)

_AUTH_FAILED = (
    "The mail server rejected your sign-in. Check your password or "
    "account settings, then try again."
)

_SECURE_CONNECTION_FAILED = (
    "Could not establish a secure connection to the mail server. "
    "Check your account security settings."
)

_GENERIC_SEND_FAILED = (
    "The message could not be sent. Check your account settings and try again."
)

ACCOUNT_TURNED_OFF = (
    "The account is turned off. Post will send your mail when you turn it on."
)

_MESSAGE_TOO_LARGE = "This message is too large to send."

_TOAST_SUBJECT_MAX = 48

MESSAGE_QUEUED = (
    "Message is in Outbox. Post will send it when the mail server can be reached."
)


class SendQueued(SendError):
    """Send did not go through now; the message stays in Outbox for a retry."""


class SendDeferred(SendQueued):
    """The server refused the message for now."""

    def __init__(
        self, message: str, *, target: str = "the message", reason: str = ""
    ) -> None:
        super().__init__(message)
        # Kept so a postponement that lasts too long can be reported (#583).
        self.target = target
        self.reason = reason


class SendTimedOut(SendQueued):
    """The server did not finish in time; the message stays in Outbox (#604)."""


class OutboxItemBusy(SendQueued):
    """Another sender or an open composer has this Outbox item (#604)."""


class AttachmentMissing(SendError):
    """A queued attachment file is gone, so the message is held (#604)."""

    def __init__(self, filename: str) -> None:
        super().__init__(
            f"The attachment {filename!r} is missing, so the message was not "
            "sent. Edit the message and attach the file again."
        )
        self.filename = filename


class SendRejected(SendError):
    """The server refused the message.

    The text quotes the server, so it must not be classified by its wording.
    """


_REJECTION_REASON_MAX = 200

# Camel translates these prefixes but keeps the SMTP command names. "DATP" is
# the spelling in the zh_CN translation.
_SMTP_COMMAND_ERROR = re.compile(
    r"^[^:：]{0,60}?(?:RCPT TO <(?P<address>[^>]*)>|MAIL FROM|DAT[AP]\b)"
    r"[^:：]*[:：](?P<reason>.*)$",
    re.DOTALL,
)

# Camel drops the three-digit reply code. When the server advertises
# ENHANCEDSTATUSCODES (Gmail does), Camel also drops the x.y.z status code, so
# only the wording is left; it then also cuts the first word of a reply that
# has no status code. Wording that usually means "temporary" is matched here;
# a postponement that lasts too long is held anyway (#583).
_TEMPORARY_REASON = re.compile(
    r"^4\.\d{1,3}\.\d{1,3}\b"
    r"|gr[ae]ylist"
    r"|temporar(?:y|il)"
    r"|try(?: it)?(?: again)? later"
    r"|retry later"
    r"|try again in "
    r"|at a later (?:point|time)"
    r"|service (?:is )?(?:not available|unavailable)"
    r"|too many (?:connections|concurrent|sessions)"
    r"|too busy|server busy|system busy"
    r"|rate[- ]?limit|throttl"
    r"|mailbox (?:is )?full|over (?:the )?quota|quota exceeded"
    r"|insufficient (?:system )?storage"
    r"|local error in processing",
    re.IGNORECASE,
)

# How long the server may keep postponing a message before it is held (#583).
POSTPONE_LIMIT_SECONDS = 24 * 60 * 60


def server_rejection_error(text: str) -> SendError | None:
    """The error to raise for a server's refusal, quoting its reason.

    Return None when *text* should be classified like any other send error.
    """
    command = _SMTP_COMMAND_ERROR.match(text.strip())
    reason = command.group("reason") if command else text
    reason = "".join(c for c in " ".join(reason.split()) if c.isprintable())
    if len(reason) > _REJECTION_REASON_MAX:
        reason = reason[: _REJECTION_REASON_MAX - 1] + "…"
    reason = reason.rstrip(". ") or "no reason given"
    address = command.group("address") if command else None
    target = f"the message to {address}" if address else "the message"

    permanent_code = re.match(r"5\.\d{1,3}\.\d{1,3}\b", reason)
    if not permanent_code and _TEMPORARY_REASON.search(reason):
        return SendDeferred(
            f"The mail server postponed {target}: {reason}. "
            "It is in Outbox and Post will try again.",
            target=target,
            reason=reason,
        )
    if command is None:
        return None
    # Sign-in, size and similar refusals have their own explanation. Network
    # wording does not apply: the server answered.
    if user_send_error_message(RuntimeError(reason)) not in (
        _GENERIC_SEND_FAILED,
        _SEND_TIMED_OUT,
        _COULD_NOT_REACH_SERVER,
    ):
        return None
    return SendRejected(f"The mail server rejected {target}: {reason}.")


def postponed_too_long_error(deferred: SendDeferred) -> SendRejected:
    """The error that holds a message the server postponed for too long."""
    reason = deferred.reason or "no reason given"
    return SendRejected(
        f"The mail server postponed {deferred.target} for more than a day: "
        f"{reason}."
    )


# Sends that run out of time this many times in a row are held (#604).
TIMEOUT_RETRY_LIMIT = 5


def timed_out_too_often_error(count: int) -> SendRejected:
    """The error that holds a message whose sends keep running out of time."""
    return SendRejected(
        f"Sending took too long {count} times in a row, so the message is "
        "held in Outbox. Check your connection, then send it again."
    )


def _raw_error_text(exc: BaseException) -> str:
    if isinstance(exc, SendError):
        return exc.user_message
    if isinstance(exc, GLib.Error):
        return exc.message or str(exc)
    message = str(exc).strip()
    if message.startswith("Could not send message:"):
        return message.removeprefix("Could not send message:").strip()
    return message


def _token_expired_user_message(text: str) -> str | None:
    # Lazy import: network_errors imports _is_localhost_refused from this module.
    from post.mail.network_errors import (
        TOKEN_EXPIRED_FOLDER_MESSAGE,
        matches_token_expired_text,
    )

    if not matches_token_expired_text(text):
        return None
    return TOKEN_EXPIRED_FOLDER_MESSAGE


def _is_localhost_refused(text: str) -> bool:
    lowered = text.lower()
    if "connection refused" not in lowered:
        return False
    return bool(
        re.search(r"127\.0\.0\.1|localhost|::1", lowered)
        or "local host" in lowered
    )


def _is_message_too_large_text(text: str) -> bool:
    lowered = text.lower()
    return (
        "errormessagesizeexceeded" in lowered
        or "message size exceeded" in lowered
        or "maximum supported size" in lowered
        or "too large to send" in lowered
    )


def format_outbound_item_label(
    subject: str | None,
    to: Sequence[str] | None = None,
) -> str:
    """Short label that identifies one Outbox item in a toast or dialog."""
    text = (subject or "").strip()
    if text:
        return f"“{_truncate_outbound_label(text)}”"
    if to:
        addr = (to[0] or "").strip()
        if addr:
            return f"The message to {_truncate_outbound_label(addr)}"
    return "“(no subject)”"


def name_outbound_in_reason(
    reason: str,
    subject: str | None = None,
    to: Sequence[str] | None = None,
) -> str:
    """Replace a vague 'this/the message' with the item's subject or recipient."""
    text = (reason or "").strip() or _GENERIC_SEND_FAILED
    label = format_outbound_item_label(subject, to)
    for prefix in ("This message ", "The message "):
        if text.startswith(prefix):
            return f"{label} {text[len(prefix):]}"
    return f"{label}: {text}"


def held_message_reason(reason: str | None, *, account_turned_off: bool) -> str:
    """What to say now about a message that was held earlier.

    The stored reason dates from the failed send. Advice about the account may
    no longer apply, and held messages are not retried by themselves (#642).
    """
    if account_turned_off:
        return "The account is turned off. Turn it on, then use Send Now in Outbox."
    text = (reason or "").strip()
    if text in ("", _GENERIC_SEND_FAILED):
        return "Use Send Now in Outbox to try again."
    return text


def _outbox_name(account: str | None) -> str:
    """'Outbox', with the account it belongs to when that is known."""
    return f"Outbox for {account}" if account else "Outbox"


def format_outbound_notice(
    text: str,
    *,
    subject: str | None = None,
    to: Sequence[str] | None = None,
    account: str | None = None,
) -> str:
    """Put the item and its account in front of a notice about one message."""
    label = format_outbound_item_label(subject, to)
    if account:
        label = f"{label} ({account})"
    return f"{label}: {text}"


def _outbox_failure_action(reason: str) -> str:
    """Actionable detail for an Outbox failure toast (why / what to do next)."""
    text = (reason or "").strip() or _GENERIC_SEND_FAILED
    if text == _GENERIC_SEND_FAILED:
        return "Check your account settings and try again."
    for prefix in (
        "The message could not be sent. ",
        "This message could not be sent. ",
        "This message ",
        "The message ",
    ):
        if text.startswith(prefix):
            rest = text[len(prefix) :].strip()
            if not rest:
                break
            if rest.startswith("is "):
                return f"It {rest}"
            if rest[0].islower():
                return rest[0].upper() + rest[1:]
            return rest
    return text


def format_sent_copy_failure_toast(
    *,
    subject: str | None = None,
    to: Sequence[str] | None = None,
    account: str | None = None,
) -> str:
    """Toast when SMTP succeeded and the Sent copy was not stored."""
    if subject or to:
        label = format_outbound_item_label(subject, to)
        return (
            f"{label} was sent, but a copy could not be saved in Sent. "
            f"The message is still in {_outbox_name(account)}."
        )
    if account:
        return (
            "The message was sent, but a copy could not be saved in Sent. "
            f"It is still in {_outbox_name(account)}."
        )
    return SENT_COPY_NOT_SAVED


def format_outbox_failure_toast(
    reason: str,
    *,
    count: int = 1,
    subject: str | None = None,
    to: Sequence[str] | None = None,
    account: str | None = None,
) -> str:
    """Outbox send-failure toast: could not send, still in Outbox, then what to do.

    Order is fixed (#488): (1) named failure, (2) still in Outbox, (3) action/reason.
    *account* is the display label of the account whose Outbox has the message.
    """
    text = (reason or "").strip() or _GENERIC_SEND_FAILED
    if "could not be sent" in text.lower() and "still in Outbox" in text:
        return text

    action = _outbox_failure_action(text)
    outbox = _outbox_name(account)
    if count > 1:
        lead = f"{count} messages could not be sent. They are still in {outbox}."
    elif subject is not None or to:
        label = format_outbound_item_label(subject, to)
        lead = f"{label} could not be sent. The message is still in {outbox}."
    else:
        lead = f"Message could not be sent. The message is still in {outbox}."
    return f"{lead} {action}"


def _truncate_outbound_label(text: str) -> str:
    if len(text) <= _TOAST_SUBJECT_MAX:
        return text
    return text[: _TOAST_SUBJECT_MAX - 1] + "…"


def user_send_error_message(exc: BaseException) -> str:
    """Return a short, user-friendly explanation for a send failure."""
    if isinstance(exc, (SendQueued, SendRejected)):
        return exc.user_message
    if isinstance(exc, SendError):
        token_message = _token_expired_user_message(exc.user_message)
        if token_message is not None:
            return token_message
        if _is_message_too_large_text(exc.user_message):
            return _MESSAGE_TOO_LARGE
        return exc.user_message

    if isinstance(exc, TimeoutError):
        return _SEND_TIMED_OUT

    if isinstance(exc, ValueError):
        text = str(exc).strip()
        lowered = text.lower()
        if "not valid" in lowered or "invalid address" in lowered:
            return text
        if (
            "at least one recipient" in lowered
            or "no recipients" in lowered
            or "to address" in lowered
        ):
            return "Add a recipient in the To field"
        if "line break" in lowered:
            return text
        if "linefeed" in lowered or "carriage return" in lowered:
            return "Recipient addresses must not contain line breaks."

    text = _raw_error_text(exc)
    lowered = text.lower()

    if _is_localhost_refused(text):
        return _NO_LOCAL_MAIL_SERVER

    if "connection refused" in lowered or "could not connect" in lowered:
        return _COULD_NOT_REACH_SERVER

    if "timed out" in lowered or "timeout" in lowered:
        return _SEND_TIMED_OUT

    token_message = _token_expired_user_message(text)
    if token_message is not None:
        return token_message

    if _is_message_too_large_text(text):
        return _MESSAGE_TOO_LARGE

    if any(
        token in lowered
        for token in (
            "authentication",
            "auth failed",
            "invalid credentials",
            "login failed",
            "username and password",
        )
    ):
        return _AUTH_FAILED

    if any(
        token in lowered
        for token in ("certificate", "tls", "ssl", "handshake")
    ):
        return _SECURE_CONNECTION_FAILED

    if "no mail transport" in lowered:
        return "This account is not set up for sending mail."

    if "no from address" in lowered:
        return "This account has no From address configured."

    if "at least one recipient" in lowered:
        return "Add a recipient in the To field"

    if "to address" in lowered:
        return "Add a recipient in the To field"

    return _GENERIC_SEND_FAILED


def is_compose_validation_error(exc: BaseException) -> bool:
    """Return True when send failed due to invalid compose input, not the network."""
    if isinstance(exc, ValueError):
        text = str(exc).strip().lower()
    elif isinstance(exc, SendError):
        text = exc.user_message.lower()
    else:
        return False
    return (
        "line break" in text
        or "linefeed" in text
        or "carriage return" in text
        or "not valid" in text
        or "invalid address" in text
        or "no valid addresses" in text
    )


def is_permanent_send_error(exc: BaseException) -> bool:
    """Return True when retrying this send will not succeed without a user change."""
    if isinstance(exc, SentCopyNotFiled):
        return False
    if isinstance(exc, SendQueued):
        return False
    if isinstance(exc, SendRejected):
        return True
    if isinstance(exc, TimeoutError):
        return False
    from post.mail.network_errors import (
        is_queueable_network_error,
        is_sign_in_required_error,
    )

    if is_sign_in_required_error(exc):
        return False
    if is_queueable_network_error(exc):
        return False
    if is_compose_validation_error(exc):
        return True
    mapped = user_send_error_message(exc)
    raw = _raw_error_text(exc)
    combined = f"{mapped} {raw}".lower()
    if _is_message_too_large_text(combined):
        return True
    if any(
        token in combined
        for token in (
            "not set up for sending",
            "no from address",
            "system mail can only send",
            "too large to send",
        )
    ):
        return True
    return isinstance(exc, (SendError, ValueError))
