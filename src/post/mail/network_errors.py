# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Classify network/auth mail failures and format folder-load errors."""

from __future__ import annotations

import logging

import gi

gi.require_version("GLib", "2.0")

from gi.repository import GLib

from .camel_runtime import CamelHelperBusy
from .send_errors import SendDeferred, SendRejected, _is_localhost_refused

OFFLINE_FOLDER_MESSAGE = "Offline — folders unavailable until you reconnect."
OFFLINE_MESSAGE_READ_MESSAGE = (
    "Offline — this message isn't available until you reconnect."
)
MESSAGE_READ_TIMEOUT_MESSAGE = (
    "The mail server did not respond in time. Select the message again to retry."
)
# The account's helper was busy with another call (for example a queue flush)
# for the whole wait. The server was never contacted (#549).
HELPER_BUSY_MESSAGE = (
    "Mail is still busy syncing this account. "
    "Select the message again in a moment."
)
SERVER_TIMEOUT_FOLDER_MESSAGE = (
    "The mail server did not respond in time. Try again in a moment."
)
SIGN_IN_FOLDER_MESSAGE = (
    "Sign-in required — reconnect this account to load folders."
)
TOKEN_EXPIRED_FOLDER_MESSAGE = (
    "Sign-in expired — open Settings → Online Accounts to reconnect."
)
MESSAGE_NOT_CACHED_SIGN_IN = (
    "This message isn't cached. Sign-in expired — open Settings → "
    "Online Accounts to reconnect."
)

_TOKEN_EXPIRED_TOKENS = (
    "access token",
    "refresh token",
    "aadsts",
    "goa-error",
    "oauth",
)


def matches_token_expired_text(text: str) -> bool:
    """Return True when *text* looks like an expired/invalid OAuth token error."""
    lowered = text.lower()
    return any(token in lowered for token in _TOKEN_EXPIRED_TOKENS)


def is_queueable_network_error(exc: BaseException) -> bool:
    """Return True when a send failure may succeed if retried later."""
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, GLib.Error):
        text = exc.message or str(exc)
        if _is_localhost_refused(text):
            return False
        lowered = text.lower()
        return any(
            token in lowered
            for token in (
                "could not connect",
                "connection refused",
                "network is unreachable",
                "no route to host",
                "name or service not known",
                "temporary failure",
                "timed out",
                "timeout",
                "i/o error",
                "connection reset",
                "broken pipe",
                "network error",
            )
        )
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, GLib.Error):
        return exc.message or str(exc)
    return str(exc)


# Evidence that the machine cannot reach the server at all.
_CONNECTIVITY_TOKENS = (
    "could not connect",
    "connection refused",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "temporary failure",
    "network error",
    "must be working online",
    "error resolving",
    "name resolution",
)

# A request that started but did not finish. Says nothing about whether the
# network is down: a large body on a slow link looks exactly like this (#537).
_TIMEOUT_TOKENS = (
    "timed out",
    "timeout",
    "i/o error",
    "connection reset",
    "broken pipe",
)


def is_connectivity_error(exc: BaseException) -> bool:
    """True only for failures that show the server is unreachable."""
    if isinstance(exc, TimeoutError):
        return False
    text = _error_text(exc)
    if _is_localhost_refused(text):
        return False
    lowered = text.lower()
    return any(token in lowered for token in _CONNECTIVITY_TOKENS)


def is_timeout_error(exc: BaseException) -> bool:
    """True when a request was cut off or went silent (not proof of offline)."""
    if isinstance(exc, CamelHelperBusy):
        return False
    if isinstance(exc, TimeoutError):
        return True
    if is_connectivity_error(exc):
        return False
    lowered = _error_text(exc).lower()
    return any(token in lowered for token in _TIMEOUT_TOKENS)


def is_network_unavailable_error(exc: BaseException) -> bool:
    """Return True for DNS/network failures and Camel offline-service errors."""
    if is_queueable_network_error(exc):
        return True
    lowered = _error_text(exc).lower()
    return any(
        token in lowered
        for token in (
            "must be working online",
            "error resolving",
            "name resolution",
        )
    )


def is_sign_in_required_error(exc: BaseException) -> bool:
    """Return True when the account needs interactive re-authentication."""
    if isinstance(exc, (SendDeferred, SendRejected)):
        # These quote the server, e.g. "Relay access denied".
        return False
    lowered = _error_text(exc).lower()
    return any(
        token in lowered
        for token in (
            "access token",
            "refresh token",
            "aadsts",
            "goa-error",
            "authentication",
            "auth failed",
            "invalid credentials",
            "invalid_grant",
            "login failed",
            "password",
            "sign-in",
            "sign in",
            "oauth",
            "unauthorized",
            "access denied",
            "permission denied",
            "insufficient permission",
            "credentials have been revoked",
            "token has been expired or revoked",
            "revoked",
            "goa credentials",
            "ensurecredentials",
            "onlineaccounts",
            "account disabled",
            "account not found",
        )
    )


def _is_token_expired_error(exc: BaseException) -> bool:
    return matches_token_expired_text(_error_text(exc))


def format_message_read_error(
    exc: BaseException,
    *,
    cached: bool = True,
    network_available: bool | None = None,
) -> str:
    """User-facing message-read failure text (never raw GLib/Camel dumps).

    "Offline" is claimed only when the system reports no network or the error
    proves the server is unreachable; a timeout alone is reported as a slow
    server (#537). Message reads never talk about folders.
    """
    user_message = getattr(exc, "user_message", None)
    if callable(user_message):
        try:
            text = user_message()
        except Exception:
            text = None
        if text:
            return str(text)
    if isinstance(exc, CamelHelperBusy):
        return HELPER_BUSY_MESSAGE
    if network_available is False or is_connectivity_error(exc):
        return OFFLINE_MESSAGE_READ_MESSAGE
    if is_timeout_error(exc):
        return MESSAGE_READ_TIMEOUT_MESSAGE
    if is_sign_in_required_error(exc):
        if not cached:
            return MESSAGE_NOT_CACHED_SIGN_IN
        if _is_token_expired_error(exc):
            return TOKEN_EXPIRED_FOLDER_MESSAGE
        return "Sign-in required — reconnect this account to read this message."
    return "Could not read this message."


def format_attachment_error(exc: BaseException) -> str:
    """User-facing attachment failure text (never raw GLib/GOA dumps)."""
    user_message = getattr(exc, "user_message", None)
    if callable(user_message):
        try:
            text = user_message()
        except Exception:
            text = None
        if text:
            return str(text)
    if isinstance(exc, CamelHelperBusy):
        return HELPER_BUSY_MESSAGE
    if is_sign_in_required_error(exc):
        return format_message_read_error(exc, cached=False)
    return f"Attachment error: {exc}"


def format_folder_load_error(
    exc: BaseException, *, network_available: bool | None = None
) -> str:
    """User-facing folder-list failure text (never raw GLib/Camel dumps)."""
    if network_available is False or is_connectivity_error(exc):
        return OFFLINE_FOLDER_MESSAGE
    if is_timeout_error(exc):
        return SERVER_TIMEOUT_FOLDER_MESSAGE
    if _is_token_expired_error(exc):
        return TOKEN_EXPIRED_FOLDER_MESSAGE
    if is_sign_in_required_error(exc):
        return SIGN_IN_FOLDER_MESSAGE
    return "Could not load folders for this account."


SEARCH_FAILED_MESSAGE = "Search failed. The search could not be run."
SEARCH_NEEDS_NEWER_EDS_MESSAGE = (
    "Search failed. Post needs evolution-data-server 3.62 or newer."
)


def format_search_error(exc: BaseException) -> str:
    """User-facing text for a search that could not run (never "No Matches")."""
    lowered = _error_text(exc).lower()
    if (
        "evolution-data-server 3.62" in lowered
        or "search_sync" in lowered
        or "undefined symbol" in lowered
    ):
        return SEARCH_NEEDS_NEWER_EDS_MESSAGE
    return SEARCH_FAILED_MESSAGE


def format_sign_in_required_log(exc: BaseException) -> str:
    """Short log detail for expected auth failures (no AADSTS / GOA dumps)."""
    text = _error_text(exc)
    if matches_token_expired_text(text):
        return "sign-in expired or invalid (re-auth required)"
    lowered = text.lower()
    if "password" in lowered or "credentials" in lowered:
        return "password or credentials required"
    return "sign-in required"


def log_mail_error(logger: logging.Logger, message: str, exc: BaseException) -> None:
    from .camel_runtime import CamelHelperShutdown

    if isinstance(exc, CamelHelperShutdown):
        # Work cut off because Post is quitting (#644).
        logger.debug("%s: %s", message, exc)
    elif is_network_unavailable_error(exc):
        logger.debug("%s: %s", message, exc)
    elif is_sign_in_required_error(exc):
        # Expected until the user re-auths (expired GOA/OAuth token, etc.).
        logger.warning("%s: %s", message, format_sign_in_required_log(exc))
    else:
        logger.exception(message)
