# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later AND LicenseRef-MIT-EvolutionMCP
#
# Folder-tree walking derived from EvolutionMCP (MIT) — see LICENSES/LicenseRef-MIT-EvolutionMCP.txt

"""CamelFolderInfo tree walking and message helpers."""

from __future__ import annotations

import bisect
import ctypes
import html
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

_FORWARD_MARKER = "---------- Forwarded message ---------"
_BLOCKQUOTE_RE = re.compile(r"<blockquote\b", re.IGNORECASE)


class _CamelFolderInfoC(ctypes.Structure):
    """C layout of CamelFolderInfo (PyGObject exposes child/next as raw pointers).

    Checked against the typelib at startup and in tests by
    ``camel_compat.folder_info_layout_problems`` (#535).
    """

    pass


_CamelFolderInfoC._fields_ = [
    ("next", ctypes.c_void_p),
    ("parent", ctypes.c_void_p),
    ("child", ctypes.c_void_p),
    ("full_name", ctypes.c_char_p),
    ("display_name", ctypes.c_char_p),
    ("flags", ctypes.c_uint32),
    ("unread", ctypes.c_int32),
    ("total", ctypes.c_int32),
]


def _folder_field(fi: Any, getter: str, attr: str) -> str | None:
    if hasattr(fi, getter):
        value = getattr(fi, getter)()
        if value is not None and value != "":
            return str(value)
    if hasattr(fi, attr):
        value = getattr(fi, attr)
        if value is not None and value != "":
            return str(value)
    return None


def folder_info_to_dict(fi: Any) -> dict[str, Any]:
    flags = fi.get_flags() if hasattr(fi, "get_flags") else 0
    return {
        "full_name": _folder_field(fi, "get_full_name", "full_name"),
        "display_name": _folder_field(fi, "get_display_name", "display_name"),
        "unread": fi.get_unread() if hasattr(fi, "get_unread") else -1,
        "total": fi.get_total() if hasattr(fi, "get_total") else -1,
        "flags": int(flags),
    }


def _cfi_to_dict(struct: _CamelFolderInfoC) -> dict[str, Any]:
    return {
        "full_name": (
            struct.full_name.decode("utf-8", errors="replace")
            if struct.full_name
            else None
        ),
        "display_name": (
            struct.display_name.decode("utf-8", errors="replace")
            if struct.display_name
            else None
        ),
        "unread": struct.unread,
        "total": struct.total,
        "flags": int(struct.flags),
    }


def walk_folder_info(fi: Any, results: list[dict[str, Any]]) -> None:
    if fi is None:
        return
    results.append(folder_info_to_dict(fi))
    if fi.child:
        _walk_folder_ptr(int(fi.child), results)
    if fi.next:
        _walk_folder_ptr(int(fi.next), results)


def _walk_folder_ptr(ptr: int, results: list[dict[str, Any]]) -> None:
    while ptr:
        node = ctypes.cast(ptr, ctypes.POINTER(_CamelFolderInfoC)).contents
        results.append(_cfi_to_dict(node))
        if node.child:
            _walk_folder_ptr(node.child, results)
        ptr = node.next


def _decode_header_value(value: Any) -> str | None:
    """Decode inbound header metadata (RFC 2047 encoded-words, legacy charsets)."""
    from email.header import decode_header, make_header

    if value is None:
        return None
    if isinstance(value, str):
        try:
            return str(make_header(decode_header(value)))
        except (TypeError, ValueError, UnicodeError):
            return value
    if isinstance(value, bytes):
        try:
            return str(make_header(decode_header(value.decode("ascii"))))
        except UnicodeDecodeError:
            return _decode_text_bytes(value, None)
        except (TypeError, ValueError, UnicodeError):
            return _decode_text_bytes(value, None)
    return str(value)


_RFC2231_FILENAME_RE = re.compile(r"^[\w-]+''", re.ASCII)


def _looks_like_rfc2231_filename(value: str) -> bool:
    """True when *value* looks like an RFC 2231/5987 filename parameter."""
    if _RFC2231_FILENAME_RE.match(value):
        return True
    if value.startswith("=?"):
        return False
    return "%" in value


def _decode_attachment_filename(value: Any) -> str | None:
    """Decode inbound attachment filenames (RFC 2047 and RFC 2231 filename*)."""
    from email.utils import decode_rfc2231
    from urllib.parse import unquote

    decoded = _decode_header_value(value)
    if not decoded:
        return None
    if not _looks_like_rfc2231_filename(decoded):
        return decoded
    try:
        charset, _language, encoded = decode_rfc2231(decoded)
    except (TypeError, ValueError):
        return decoded
    if charset:
        return unquote(encoded, encoding=charset, errors="replace")
    return unquote(encoded, errors="replace")


def format_recipient_header(value: Any) -> str:
    """Return a formatted To/Cc/From header string from Camel metadata."""
    if value is None:
        return ""
    if isinstance(value, str):
        return (_decode_header_value(value) or "").strip()
    formatter = getattr(value, "format", None)
    if callable(formatter):
        try:
            formatted = formatter()
            if formatted:
                return str(formatted).strip()
        except (TypeError, ValueError):
            pass
        return ""
    return (_decode_header_value(value) or "").strip()


def _recipient_field_from_mime(mime: Any, field: str) -> str:
    """Return a formatted To/Cc/Bcc value from a Camel MIME message."""
    if hasattr(mime, "get_recipients"):
        formatted = format_recipient_header(mime.get_recipients(field))
        if formatted:
            return formatted
    if hasattr(mime, "get_header"):
        header_name = {"to": "To", "cc": "Cc", "bcc": "Bcc"}[field]
        header = mime.get_header(header_name)
        if header:
            formatted = format_recipient_header(header)
            if formatted:
                return formatted
    return ""


_LIST_UNSUBSCRIBE_ANGLE_RE = re.compile(r"<([^>]+)>")
_ONE_CLICK_POST_TOKEN = "list-unsubscribe=one-click"


def parse_list_unsubscribe_uris(header: str | None) -> list[str]:
    """Extract http(s)/mailto URIs from a List-Unsubscribe header value."""
    if not header:
        return []
    raw = header.strip()
    if not raw:
        return []
    candidates: list[str] = []
    for match in _LIST_UNSUBSCRIBE_ANGLE_RE.finditer(raw):
        uri = match.group(1).strip()
        if uri:
            candidates.append(uri)
    if not candidates:
        for part in raw.split(","):
            uri = part.strip().strip("<>").strip()
            if uri:
                candidates.append(uri)
    return [uri for uri in candidates if _is_allowed_unsubscribe_uri(uri)]


def _is_allowed_unsubscribe_uri(uri: str) -> bool:
    lower = uri.lower()
    return lower.startswith(("https://", "http://", "mailto:"))


def has_one_click_unsubscribe_post(header: str | None) -> bool:
    """True when List-Unsubscribe-Post advertises RFC 8058 one-click."""
    if not header:
        return False
    normalized = " ".join(str(header).split()).lower()
    return _ONE_CLICK_POST_TOKEN in normalized


def unsubscribe_action_from_headers(
    list_unsubscribe: str | None,
    list_unsubscribe_post: str | None = None,
) -> dict[str, str] | None:
    """Resolve a usable unsubscribe action from list headers.

    Returns ``{"kind": "post"|"open", "url": "..."}`` or ``None``.
    One-click POST is only offered for https URLs when List-Unsubscribe-Post
    indicates One-Click.
    """
    uris = parse_list_unsubscribe_uris(list_unsubscribe)
    if not uris:
        return None
    https = [uri for uri in uris if uri.lower().startswith("https://")]
    http = [uri for uri in uris if uri.lower().startswith("http://")]
    mailto = [uri for uri in uris if uri.lower().startswith("mailto:")]
    if has_one_click_unsubscribe_post(list_unsubscribe_post) and https:
        return {"kind": "post", "url": https[0]}
    if https:
        return {"kind": "open", "url": https[0]}
    if http:
        return {"kind": "open", "url": http[0]}
    if mailto:
        return {"kind": "open", "url": mailto[0]}
    return None


def perform_one_click_unsubscribe(url: str, *, timeout: float = 30.0) -> None:
    """POST List-Unsubscribe=One-Click to an https unsubscribe URL (RFC 8058)."""
    import urllib.error
    import urllib.request

    if not url.lower().startswith("https://"):
        raise ValueError("One-click unsubscribe requires an https URL")
    request = urllib.request.Request(
        url,
        data=b"List-Unsubscribe=One-Click",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is not None and int(status) >= 400:
                raise OSError(f"Unsubscribe failed with HTTP {status}")
    except urllib.error.HTTPError as exc:
        raise OSError(f"Unsubscribe failed with HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise OSError(f"Unsubscribe request failed: {exc.reason}") from exc


_PLACEHOLDER_SUBJECT = "(no subject)"


def _envelope_text_missing(value: Any, *, placeholder: str | None = None) -> bool:
    """True when a reader envelope string is absent, blank, or a placeholder."""
    if not isinstance(value, str):
        return True
    text = value.strip()
    if not text:
        return True
    return placeholder is not None and text == placeholder


def _address_text_from_mime_value(value: Any) -> str:
    """Format a Camel address object or header string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return (_decode_header_value(value) or "").strip()
    formatter = getattr(value, "format", None)
    if callable(formatter):
        try:
            formatted = formatter()
        except (TypeError, ValueError):
            formatted = None
        if isinstance(formatted, str) and formatted.strip():
            return formatted.strip()
    return ""


def _from_field_from_mime(mime: Any) -> str:
    """Return From from Camel MIME ``get_from`` or the From header."""
    getter = getattr(mime, "get_from", None)
    if callable(getter):
        try:
            text = _address_text_from_mime_value(getter())
        except (TypeError, ValueError):
            text = ""
        if text:
            return text
    if hasattr(mime, "get_header"):
        return _address_text_from_mime_value(mime.get_header("From"))
    return ""


def _subject_field_from_mime(mime: Any) -> str:
    """Return a real Subject from MIME, skipping the ``(no subject)`` placeholder."""
    getter = getattr(mime, "get_subject", None)
    if callable(getter):
        try:
            raw = getter()
        except (TypeError, ValueError):
            raw = None
        if isinstance(raw, (str, bytes)):
            text = (_decode_header_value(raw) or "").strip()
            if text and text != _PLACEHOLDER_SUBJECT:
                return text
    if hasattr(mime, "get_header"):
        header = mime.get_header("Subject")
        if isinstance(header, (str, bytes)):
            text = (_decode_header_value(header) or "").strip()
            if text and text != _PLACEHOLDER_SUBJECT:
                return text
    return ""


def _unix_from_mime_date(mime: Any) -> float | None:
    """Unix seconds from Camel ``get_date`` or the Date header."""
    getter = getattr(mime, "get_date", None)
    if callable(getter):
        try:
            raw = getter()
        except (TypeError, ValueError):
            raw = None
        ts = None
        if isinstance(raw, (int, float)):
            ts = raw
        elif isinstance(raw, tuple) and raw and isinstance(raw[0], (int, float)):
            ts = raw[0]
        value = _valid_unix_timestamp(ts)
        if value is not None:
            return value
    if not hasattr(mime, "get_header"):
        return None
    header = mime.get_header("Date")
    if not isinstance(header, (str, bytes)):
        return None
    text = (_decode_header_value(header) or "").strip()
    if not text:
        return None
    import email.utils

    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return _valid_unix_timestamp(parsed.timestamp())
    except (OSError, OverflowError, ValueError):
        return None


def envelope_dict_from_mime(mime: Any) -> dict[str, Any]:
    """Build envelope fields from MIME for folder-index repair (#375).

    Unlike ``enrich_message_dict_from_mime``, this always prefers MIME subject
    and from when present so a stale folder-index subject can be overwritten.
    """
    envelope: dict[str, Any] = {}
    subject = _subject_field_from_mime(mime)
    if subject:
        envelope["subject"] = subject
    from_value = _from_field_from_mime(mime)
    if from_value:
        envelope["from"] = from_value
    for field in ("to", "cc", "bcc"):
        value = _recipient_field_from_mime(mime, field)
        if value:
            envelope[field] = value
    unix = _unix_from_mime_date(mime)
    if unix is not None:
        formatted = format_message_datetime(unix)
        if formatted:
            envelope["date_sent"] = formatted
            envelope["date_received"] = formatted
        envelope["sort_date"] = unix
    if hasattr(mime, "get_message_id"):
        try:
            mid = mime.get_message_id()
        except (TypeError, ValueError):
            mid = None
        if isinstance(mid, str) and mid.strip():
            envelope["message_id"] = mid.strip()
    return envelope


def enrich_message_dict_from_mime(result: dict[str, Any], mime: Any) -> None:
    """Prefer MIME recipients; fill empty From/Subject/Date (#393).

    To/Cc/Bcc are overwritten when MIME has a value (Camel summaries truncate
    recipient lists). From, Subject, and Date are copied only when the result
    is missing them, so a real MessageInfo From is not replaced.
    """
    for field in ("to", "cc", "bcc"):
        value = _recipient_field_from_mime(mime, field)
        if value:
            result[field] = value
    from_value = _from_field_from_mime(mime)
    if from_value and _envelope_text_missing(result.get("from")):
        result["from"] = from_value
    subject = _subject_field_from_mime(mime)
    if subject and _envelope_text_missing(
        result.get("subject"), placeholder=_PLACEHOLDER_SUBJECT
    ):
        result["subject"] = subject
    unix = _unix_from_mime_date(mime)
    if unix is not None:
        formatted = format_message_datetime(unix)
        if formatted:
            if not result.get("date_sent"):
                result["date_sent"] = formatted
            if not result.get("date_received"):
                result["date_received"] = formatted
            if not result.get("sort_date"):
                result["sort_date"] = unix
    if hasattr(mime, "get_header"):
        reply_to_header = mime.get_header("Reply-To")
        if reply_to_header:
            stripped = format_recipient_header(reply_to_header)
            if stripped:
                result["reply_to"] = stripped
        list_unsubscribe = _decode_header_value(mime.get_header("List-Unsubscribe"))
        list_unsubscribe_post = _decode_header_value(
            mime.get_header("List-Unsubscribe-Post")
        )
        action = unsubscribe_action_from_headers(
            list_unsubscribe, list_unsubscribe_post
        )
        if action is not None:
            result["unsubscribe"] = action


def _valid_unix_timestamp(unix_time: float | int | None) -> float | None:
    """Return unix seconds when in a sane range, otherwise None."""
    if unix_time is None:
        return None
    try:
        value = float(unix_time)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    # Reject values outside roughly 1970–2100; Camel can return garbage.
    if value > 4102444800:
        return None
    return value


def _format_unix_timestamp_local(unix_time: float, fmt: str) -> str:
    return datetime.fromtimestamp(unix_time, tz=timezone.utc).astimezone().strftime(
        fmt
    )


def format_message_datetime(unix_time: float | int | None) -> str | None:
    value = _valid_unix_timestamp(unix_time)
    if value is None:
        return None
    try:
        return _format_unix_timestamp_local(value, "%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return None


def _rfc_message_id_from_message_info(info: Any) -> str | None:
    """Return the RFC 5322 Message-ID header from Camel summary metadata.

    ``MessageInfo.get_message_id()`` is Camel's uint summary hash, not the
    header string — callers must not treat that hash as a Message-ID (#267).
    """
    headers = None
    getter = getattr(info, "get_headers", None)
    if callable(getter):
        try:
            headers = getter()
        except (TypeError, ValueError, AttributeError):
            headers = None
    if headers is not None:
        get_length = getattr(headers, "get_length", None)
        get_name = getattr(headers, "get_name", None)
        get_value = getattr(headers, "get_value", None)
        if (
            callable(get_length)
            and callable(get_name)
            and callable(get_value)
        ):
            try:
                length = get_length()
            except (TypeError, ValueError):
                length = None
            if isinstance(length, int) and length > 0:
                for index in range(length):
                    try:
                        name = get_name(index)
                    except (TypeError, ValueError, IndexError):
                        continue
                    if not isinstance(name, str) or name.lower() != "message-id":
                        continue
                    try:
                        return _decode_header_value(get_value(index))
                    except (TypeError, ValueError, IndexError):
                        return None
    user_header = getattr(info, "get_user_header", None)
    if callable(user_header):
        for name in ("Message-ID", "Message-Id", "message-id"):
            try:
                value = user_header(name)
            except (TypeError, ValueError):
                continue
            if value:
                return _decode_header_value(value)
    return None


def _content_type_from_message_info(info: Any) -> str | None:
    """Return the Content-Type header from Camel summary metadata, if present."""
    headers = None
    getter = getattr(info, "get_headers", None)
    if callable(getter):
        try:
            headers = getter()
        except (TypeError, ValueError, AttributeError):
            headers = None
    if headers is not None:
        get_length = getattr(headers, "get_length", None)
        get_name = getattr(headers, "get_name", None)
        get_value = getattr(headers, "get_value", None)
        if (
            callable(get_length)
            and callable(get_name)
            and callable(get_value)
        ):
            try:
                length = get_length()
            except (TypeError, ValueError):
                length = None
            if isinstance(length, int) and length > 0:
                for index in range(length):
                    try:
                        name = get_name(index)
                    except (TypeError, ValueError, IndexError):
                        continue
                    if not isinstance(name, str) or name.lower() != "content-type":
                        continue
                    try:
                        return _decode_header_value(get_value(index))
                    except (TypeError, ValueError, IndexError):
                        return None
    user_header = getattr(info, "get_user_header", None)
    if callable(user_header):
        for name in ("Content-Type", "Content-type", "content-type"):
            try:
                value = user_header(name)
            except (TypeError, ValueError):
                continue
            if value:
                return _decode_header_value(value)
    return None


def _message_id_hash_from_message_info(info: Any) -> int | None:
    """Return Camel's non-zero summary Message-ID hash, if available."""
    getter = getattr(info, "get_message_id", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except (TypeError, ValueError):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value == 0:
        return None
    return value


def message_info_to_dict(
    info: Any, *, uid: str | None = None, backend: str | None = None
) -> dict[str, Any]:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    from post.mail.message_flags import message_info_is_flagged

    date_sent = info.get_date_sent()
    date_recv = info.get_date_received()
    flags = info.get_flags()
    sort_date = (
        _valid_unix_timestamp(date_recv)
        or _valid_unix_timestamp(date_sent)
        or 0
    )
    if uid is None:
        try:
            uid = _decode_header_value(info.get_uid())
        except UnicodeDecodeError:
            uid = None
    secure_bit = getattr(Camel.MessageFlags, "SECURE", 0)
    content_type = _simple_mime_type(_content_type_from_message_info(info))
    result: dict[str, Any] = {
        "uid": uid,
        "subject": _decode_header_value(info.get_subject()) or "(no subject)",
        "from": format_recipient_header(info.get_from()),
        "to": format_recipient_header(info.get_to()),
        "cc": format_recipient_header(info.get_cc()),
        "bcc": format_recipient_header(
            info.get_bcc() if getattr(type(info), "get_bcc", None) else None
        ),
        # RFC Message-ID header string (not Camel's uint hash — see #267).
        "message_id": _rfc_message_id_from_message_info(info),
        "message_id_hash": _message_id_hash_from_message_info(info),
        "sort_date": sort_date,
        "date_sent": format_message_datetime(date_sent),
        "date_received": format_message_datetime(date_recv),
        "size": info.get_size(),
        "flags": {
            "seen": bool(flags & Camel.MessageFlags.SEEN),
            "flagged": message_info_is_flagged(info, backend=backend),
            "deleted": bool(flags & Camel.MessageFlags.DELETED),
            "attachments": bool(flags & Camel.MessageFlags.ATTACHMENTS),
            "secure": bool(secure_bit and flags & secure_bit),
        },
    }
    if content_type:
        result["content_type"] = content_type
    return result


def message_is_unread(msg: dict[str, Any]) -> bool:
    flags = msg.get("flags") or {}
    return not flags.get("seen", True)


def message_menu_count_suffix(count: int) -> str:
    return f" ({count})" if count > 1 else ""


def uniform_bool_state(states: list[bool]) -> bool | None:
    """Return the shared value when all *states* match; otherwise ``None``.

    Empty or mixed lists return ``None``. Used by header toggles and by
    ``read_menu_items`` / ``flag_menu_items`` for context-menu actions.
    """
    if not states:
        return None
    first = states[0]
    if any(state != first for state in states[1:]):
        return None
    return first


def read_menu_items(seen_states: list[bool]) -> list[str]:
    """Return read-menu actions to show: ``read``, ``unread``, or both."""
    uniform = uniform_bool_state(seen_states)
    if uniform is True:
        return ["unread"]
    if uniform is False:
        return ["read"]
    if not seen_states:
        return []
    return ["read", "unread"]


def flag_menu_items(flagged_states: list[bool]) -> list[str]:
    """Return flag-menu actions to show: ``flag``, ``unflag``, or both."""
    uniform = uniform_bool_state(flagged_states)
    if uniform is True:
        return ["unflag"]
    if uniform is False:
        return ["flag"]
    if not flagged_states:
        return []
    return ["flag", "unflag"]


def should_offer_send_again(*, selection_count: int, source_is_sent: bool) -> bool:
    """Return True when the message context menu should offer Send Again."""
    return selection_count == 1 and source_is_sent


def reader_toggle_button_state(flags: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return reader toolbar read/flag toggle presentation for *flags*.

    Buttons show the action that will run on click, not the current state.
    """
    seen = flags.get("seen", True)
    flagged = flags.get("flagged", False)
    return {
        "read": {
            "icon": "mail-unread-symbolic" if seen else "mail-mark-read-symbolic",
            "tooltip": "Mark as Unread" if seen else "Mark as Read",
            "action_class": "message-read-action",
            "styled_action": not seen,
        },
        "flag": {
            "icon": "mail-flag-symbolic",
            "tooltip": "Unflag" if flagged else "Flag",
            "action_class": "message-flagged",
            "styled_action": not flagged,
        },
    }


def read_menu_label(action: str, count: int) -> str:
    suffix = message_menu_count_suffix(count)
    if action == "read":
        return f"Mark as Read{suffix}"
    return f"Mark as Unread{suffix}"


def flag_menu_label(action: str, count: int) -> str:
    suffix = message_menu_count_suffix(count)
    if action == "flag":
        return f"Flag{suffix}"
    return f"Unflag{suffix}"


def message_is_flagged(msg: dict[str, Any]) -> bool:
    flags = msg.get("flags") or {}
    return bool(flags.get("flagged"))


def message_is_read_unflagged(msg: dict[str, Any]) -> bool:
    flags = msg.get("flags") or {}
    return bool(flags.get("seen", True)) and not bool(flags.get("flagged"))


def message_matches_bulk_archive_scope(msg: dict[str, Any], scope: str) -> bool:
    """Return True when *msg* should be archived for sidebar bulk-archive *scope*.

    Scopes: ``all``, ``read``, ``read_unflagged``.
    """
    if scope == "all":
        return True
    if scope == "read":
        return not message_is_unread(msg)
    if scope == "read_unflagged":
        return message_is_read_unflagged(msg)
    return False


def message_has_attachments(msg: dict[str, Any]) -> bool:
    flags = msg.get("flags") or {}
    return bool(flags.get("attachments"))


_CRYPTO_SIGNATURE_SUBTYPES = frozenset(
    {
        "pkcs7-signature",
        "x-pkcs7-signature",
        "xpkcs7-signature",
        "xpkcs7signature",
        "pgp-signature",
    }
)
_CRYPTO_SIGNATURE_FILENAMES = frozenset({"smime.p7s", "signature.asc"})
_SIGNED_OR_ENCRYPTED_ROOT = frozenset(
    {"multipart/signed", "multipart/encrypted"}
)


def _simple_mime_type(value: str | None) -> str:
    if not value:
        return ""
    return value.split(";", 1)[0].strip().lower()


def looks_like_crypto_signature_part(
    mime_type: str | None, filename: str | None = None
) -> bool:
    """True for S/MIME or OpenPGP protocol signature parts (#417)."""
    simple = _simple_mime_type(mime_type)
    if simple.startswith("application/"):
        subtype = simple.split("/", 1)[1]
        if subtype in _CRYPTO_SIGNATURE_SUBTYPES:
            return True
    name = (filename or "").strip().lower()
    if name in _CRYPTO_SIGNATURE_FILENAMES:
        return True
    return name.endswith(".p7s")


def skip_multipart_signed_signature(
    mime_type: str | None,
    filename: str | None,
    parent_mime_type: str | None,
) -> bool:
    """Skip protocol signatures only when the parent is ``multipart/signed``.

    A leftover ``smime.p7s`` under ``multipart/mixed`` stays a real file.
    """
    if not looks_like_crypto_signature_part(mime_type, filename):
        return False
    return _simple_mime_type(parent_mime_type) == "multipart/signed"


def has_visible_attachments(attachments: list[Any] | None) -> bool:
    """True when the filtered extract list has at least one real file."""
    return bool(attachments)


def message_row_is_signature_suspect(msg: dict[str, Any]) -> bool:
    """True when the paperclip may be a protocol signature, not a file (#417)."""
    flags = msg.get("flags") or {}
    if not flags.get("attachments"):
        return False
    if flags.get("secure"):
        return True
    content_type = msg.get("content_type")
    if not isinstance(content_type, str):
        return False
    return _simple_mime_type(content_type) in _SIGNED_OR_ENCRYPTED_ROOT


def format_message_list_date(msg: dict[str, Any]) -> str:
    raw = msg.get("date_received") or msg.get("date_sent")
    if raw:
        return raw[:16] if len(raw) >= 16 else raw
    sort_date = msg.get("sort_date")
    valid_sort = _valid_unix_timestamp(sort_date)
    if valid_sort is not None:
        try:
            return _format_unix_timestamp_local(valid_sort, "%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return ""
    return ""


def _reply_to_differs_from_from(from_header: str, reply_to_header: str) -> bool:
    """True when Reply-To addresses are not the same set as From."""
    from .compose import normalize_email, parse_address_header

    from_addrs = {
        normalize_email(address)
        for address in parse_address_header(from_header)
    }
    reply_addrs = {
        normalize_email(address)
        for address in parse_address_header(reply_to_header)
    }
    from_addrs.discard("")
    reply_addrs.discard("")
    if not reply_addrs:
        return False
    return reply_addrs != from_addrs


def _format_header_lines(msg: dict[str, Any], *, include_bcc: bool) -> list[str]:
    lines = [
        f"From: {msg.get('from', '')}",
    ]
    reply_to = (msg.get("reply_to") or "").strip()
    if reply_to and _reply_to_differs_from_from(msg.get("from", ""), reply_to):
        lines.append(f"Reply-To: {reply_to}")
    lines.append(f"To: {msg.get('to', '')}")
    cc = (msg.get("cc") or "").strip()
    if cc:
        lines.append(f"Cc: {cc}")
    if include_bcc:
        bcc = (msg.get("bcc") or "").strip()
        if bcc:
            lines.append(f"Bcc: {bcc}")
    date = msg.get("date_received") or msg.get("date_sent") or ""
    lines.append(f"Date: {date}")
    subject = (msg.get("subject") or "").strip()
    if subject:
        lines.append(f"Subject: {subject}")
    return lines


def format_reader_header(msg: dict[str, Any]) -> str:
    """Reader meta line; includes Bcc when present (Sent/Drafts)."""
    return "\n".join(_format_header_lines(msg, include_bcc=True))


def format_forward_quote_header(msg: dict[str, Any]) -> str:
    """Forwarded-message preamble; never includes Bcc."""
    return "\n".join(_format_header_lines(msg, include_bcc=False))


def format_from_search_query(email: str) -> str:
    """Build a ``from: `` search string for *email* (quote when needed)."""
    value = (email or "").strip()
    if not value:
        return ""
    if any(ch.isspace() for ch in value) or '"' in value or "\\" in value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'from: "{escaped}"'
    return f"from: {value}"


def bare_email_from_address(display_or_email: str) -> str:
    """Return a lowercase bare email, or empty string when none can be parsed."""
    from .compose import normalize_email

    return normalize_email(display_or_email)


def mailto_primary_email(uri: str) -> str:
    """Return the first bare To address from a mailto URI, or empty string."""
    from .compose import normalize_email
    from .mailto import parse_mailto_uri

    try:
        mailto = parse_mailto_uri(uri)
    except ValueError:
        return ""
    if not mailto.to:
        return ""
    return normalize_email(mailto.to[0])


@dataclass(frozen=True)
class ReaderHeaderRow:
    """One reader meta row: address field or plain text (Date)."""

    label: str
    addresses: tuple[str, ...] = ()
    plain: str | None = None


def reader_header_rows(msg: dict[str, Any]) -> list[ReaderHeaderRow]:
    """Structured reader header rows for interactive address widgets."""
    from .compose import parse_address_header

    rows: list[ReaderHeaderRow] = []

    def add_address_field(label: str, raw: str) -> None:
        displays = tuple(parse_address_header(raw))
        if displays:
            rows.append(ReaderHeaderRow(label=label, addresses=displays))
        elif (raw or "").strip():
            rows.append(ReaderHeaderRow(label=label, plain=raw.strip()))

    add_address_field("From", msg.get("from") or "")
    reply_to = (msg.get("reply_to") or "").strip()
    if reply_to and _reply_to_differs_from_from(msg.get("from", ""), reply_to):
        add_address_field("Reply-To", reply_to)
    add_address_field("To", msg.get("to") or "")
    cc = (msg.get("cc") or "").strip()
    if cc:
        add_address_field("Cc", cc)
    bcc = (msg.get("bcc") or "").strip()
    if bcc:
        add_address_field("Bcc", bcc)
    date = msg.get("date_received") or msg.get("date_sent") or ""
    if date:
        rows.append(ReaderHeaderRow(label="Date", plain=str(date)))
    return rows


def sort_messages_newest_first(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(messages, key=lambda message: message.get("sort_date") or 0, reverse=True)


def insert_messages_newest_first(
    existing: list[dict[str, Any]],
    batch: list[dict[str, Any]],
) -> None:
    """Insert ``batch`` into ``existing``, keeping newest-first by ``sort_date``.

    Mutates ``existing``. Equal dates are placed after existing equals so
    streaming order among ties stays stable.
    """
    for message in batch:
        bisect.insort(
            existing,
            message,
            key=lambda item: -(item.get("sort_date") or 0),
        )


def paginate_messages(
    messages: list[dict[str, Any]], offset: int, limit: int
) -> tuple[list[dict[str, Any]], bool]:
    page = messages[offset : offset + limit]
    has_more = offset + len(page) < len(messages)
    return page, has_more


def plain_body_looks_truncated(plain: str, html: str | None) -> bool:
    """True when text/plain likely omits quoted history present in HTML."""
    if not html:
        return False
    plain = plain.strip()
    if not plain:
        return True
    if _FORWARD_MARKER in plain or " wrote:" in plain or re.search(r"^>", plain, re.MULTILINE):
        return False
    return _BLOCKQUOTE_RE.search(html) is not None


_NON_VISIBLE_HTML_CONTAINER_TAGS = frozenset(
    {"head", "noscript", "script", "style", "title"}
)
_STRIP_NON_VISIBLE_HTML_BLOCKS = re.compile(
    r"<(style|script)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)


class _QuotableHtmlParser(HTMLParser):
    """Convert HTML message bodies into plain text with blockquote depth markers."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._blockquote_depth = 0
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _NON_VISIBLE_HTML_CONTAINER_TAGS:
            self._skip_depth += 1
            return
        if tag == "blockquote":
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
            self._blockquote_depth += 1
        elif tag == "br":
            self._parts.append("\n")
        elif tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _NON_VISIBLE_HTML_CONTAINER_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "blockquote":
            self._blockquote_depth = max(0, self._blockquote_depth - 1)
            self._parts.append("\n")
        elif tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not data or self._skip_depth > 0:
            return
        if self._blockquote_depth <= 0:
            self._parts.append(data)
            return
        prefix = ">" * self._blockquote_depth + " "
        lines = data.splitlines()
        if len(lines) == 1:
            self._parts.append(f"{prefix}{lines[0]}")
            return
        prefixed = [f"{prefix}{line}" if line else ">" * self._blockquote_depth for line in lines]
        self._parts.append("\n".join(prefixed))


def html_to_quotable_plain(body_html: str) -> str:
    """Best-effort HTML → plain text, preserving nested blockquotes as ``>`` lines."""
    parser = _QuotableHtmlParser()
    try:
        parser.feed(body_html)
        parser.close()
    except Exception:
        cleaned = _STRIP_NON_VISIBLE_HTML_BLOCKS.sub("", body_html)
        text = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", "", text)
        return html.unescape(text).strip()
    text = "".join(parser._parts)
    text = html.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_DATA_URI_BASE64 = re.compile(
    r"data:[^;]+;base64,[A-Za-z0-9+/=]+",
    re.IGNORECASE,
)
_DATA_URI_CSS_URL = re.compile(
    r"url\(\s*['\"]?data:[^)'\"]+['\"]?\s*\)",
    re.IGNORECASE,
)
_SEARCH_URL_PATTERN = re.compile(
    r"https?://[^\s<>'\"\)]+|mailto:[^\s<>'\"\)]+|www\.[^\s<>'\"\)]+",
    re.IGNORECASE,
)


def _strip_search_body_noise(text: str) -> str:
    text = _DATA_URI_BASE64.sub(" ", text)
    text = _DATA_URI_CSS_URL.sub(" ", text)
    text = _SEARCH_URL_PATTERN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _plain_body_looks_like_html(text: str) -> bool:
    return "<" in text and ">" in text and re.search(r"<\s*[a-zA-Z]", text) is not None


def searchable_body_text(
    *,
    plain: str | None = None,
    html: str | None = None,
) -> str:
    """Return human-readable body text for folder search."""
    if html and html.strip():
        cleaned = _DATA_URI_BASE64.sub("", html)
        cleaned = _DATA_URI_CSS_URL.sub("", cleaned)
        return _strip_search_body_noise(html_to_quotable_plain(cleaned))
    if plain and plain.strip():
        body = plain.strip()
        if _plain_body_looks_like_html(body):
            cleaned = _DATA_URI_BASE64.sub("", body)
            cleaned = _DATA_URI_CSS_URL.sub("", cleaned)
            return _strip_search_body_noise(html_to_quotable_plain(cleaned))
        return _strip_search_body_noise(body)
    return ""


def _usable_plain_body(text: str | None) -> bool:
    return bool(text and text.strip())


def _usable_html_body(text: str | None) -> bool:
    """True when inline HTML has visible text or an image (#370 vs #344)."""
    if not text or not text.strip():
        return False
    lowered = text.lower()
    if "<img" in lowered or "cid:" in lowered:
        return True
    return bool(html_to_quotable_plain(text).strip())


def _promote_attached_html_if_needed(
    bodies: dict[str, str | None], attached_html: list[str]
) -> None:
    """Use attached HTML only when no usable inline body remains (#344, #370)."""
    if not _usable_html_body(bodies["html"]):
        bodies["html"] = None
    if not _usable_plain_body(bodies["plain"]):
        bodies["plain"] = None
    if bodies["html"] is None and bodies["plain"] is None and attached_html:
        bodies["html"] = attached_html[0]


@dataclass(frozen=True)
class _LooseInlinePiece:
    """One text block or inline image in a multipart/mixed body with no HTML."""

    text: str | None = None
    mime_type: str | None = None
    data: bytes | None = None
    content_id: str | None = None


def _loose_disposition(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value).strip().lower().split(";", 1)[0].strip()
    if token in ("inline", "attachment"):
        return token
    return None


def _render_loose_inline_pieces(
    pieces: list[_LooseInlinePiece],
) -> tuple[str | None, str, dict[str, tuple[str, bytes]]] | None:
    """Plain text, HTML, and cid map for inline images that have no HTML body.

    iPad Mail places a photo between text parts and marks it inline, with no
    Content-ID (#527). Images that already have a Content-ID keep that id.
    """
    if not any(piece.data for piece in pieces):
        return None
    plain_parts: list[str] = []
    html_parts: list[str] = []
    images: dict[str, tuple[str, bytes]] = {}
    synthetic = 0
    for piece in pieces:
        if piece.text is not None:
            text = piece.text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            if not text.strip():
                continue
            plain_parts.append(text)
            html_parts.append(f"<pre>{html.escape(text)}</pre>")
            continue
        if not piece.data or not piece.mime_type:
            continue
        cid = piece.content_id or ""
        if not cid:
            cid = f"post-inline-{synthetic}@post"
            synthetic += 1
        images[cid] = (piece.mime_type, piece.data)
        html_parts.append(f'<img src="cid:{html.escape(cid, quote=True)}">')
    if not images:
        return None
    plain = "\n".join(plain_parts) if plain_parts else None
    return plain, "\n".join(html_parts), images


def _apply_loose_inline_body(
    bodies: dict[str, str | None],
    rendered: tuple[str | None, str, dict[str, tuple[str, bytes]]] | None,
) -> None:
    if rendered is None or _usable_html_body(bodies.get("html")):
        return
    plain, html_body, _images = rendered
    bodies["plain"] = plain
    bodies["html"] = html_body


def _email_real_html_part(part: Any) -> bool:
    if part.get_content_type() != "text/html":
        return False
    return _loose_disposition(part.get_content_disposition()) != "attachment"


def _email_first_plain_text(part: Any) -> str | None:
    ctype = part.get_content_type()
    if is_rfc822_mime(ctype):
        return None
    if ctype.startswith("multipart/"):
        payload = part.get_payload()
        if isinstance(payload, list):
            for child in payload:
                found = _email_first_plain_text(child)
                if found:
                    return found
        return None
    if ctype != "text/plain":
        return None
    if _loose_disposition(part.get_content_disposition()) == "attachment":
        return None
    return _email_part_text(part)


def _email_subtree_has_real_html(part: Any) -> bool:
    ctype = part.get_content_type()
    if is_rfc822_mime(ctype):
        return False
    if _email_real_html_part(part):
        return True
    if ctype.startswith("multipart/"):
        payload = part.get_payload()
        if isinstance(payload, list):
            return any(_email_subtree_has_real_html(child) for child in payload)
    return False


def _collect_email_loose_pieces(
    part: Any,
    pieces: list[_LooseInlinePiece],
    *,
    is_root: bool = True,
) -> bool:
    """Append mixed-body pieces. Return True when a real HTML body exists."""
    ctype = part.get_content_type()
    if is_rfc822_mime(ctype) and not is_root:
        return False
    if ctype == "multipart/alternative":
        if _email_subtree_has_real_html(part):
            return True
        text = _email_first_plain_text(part)
        if text:
            pieces.append(_LooseInlinePiece(text=text))
        return False
    if ctype.startswith("multipart/"):
        payload = part.get_payload()
        if isinstance(payload, list):
            for child in payload:
                child_type = child.get_content_type()
                filename = child.get_filename() if hasattr(child, "get_filename") else None
                if skip_multipart_signed_signature(child_type, filename, ctype):
                    continue
                if _collect_email_loose_pieces(child, pieces, is_root=False):
                    return True
        return False
    if _email_real_html_part(part):
        return True
    if ctype == "text/plain":
        if _loose_disposition(part.get_content_disposition()) == "attachment":
            return False
        text = _email_part_text(part)
        if text:
            pieces.append(_LooseInlinePiece(text=text))
        return False
    if ctype.startswith("image/") and _loose_disposition(
        part.get_content_disposition()
    ) == "inline":
        payload = part.get_payload(decode=True) or b""
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            return False
        content_id = part.get("Content-ID")
        cid = _normalize_content_id(str(content_id)) if content_id else None
        pieces.append(
            _LooseInlinePiece(
                mime_type=ctype,
                data=bytes(payload),
                content_id=cid or None,
            )
        )
    return False


def _loose_inline_render_from_email_message(
    msg: Any,
) -> tuple[str | None, str, dict[str, tuple[str, bytes]]] | None:
    pieces: list[_LooseInlinePiece] = []
    if _collect_email_loose_pieces(msg, pieces):
        return None
    return _render_loose_inline_pieces(pieces)


def _loose_inline_render_from_bytes(
    raw: bytes,
) -> tuple[str | None, str, dict[str, tuple[str, bytes]]] | None:
    import email
    import email.policy

    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:
        return None
    return _loose_inline_render_from_email_message(msg)


def _camel_content_type_simple(part: Any) -> str | None:
    if not hasattr(part, "get_content_type"):
        return None
    content_type = part.get_content_type()
    if content_type is None:
        return None
    try:
        return content_type.simple()
    except Exception:
        return None


def _camel_child_parts(part: Any) -> list[Any]:
    mime_type = _camel_content_type_simple(part)
    if not mime_type or not mime_type.startswith("multipart/"):
        return []
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    if isinstance(part, Camel.Multipart):
        children: list[Any] = []
        for index in range(part.get_number()):
            child = part.get_part(index)
            if child is not None:
                children.append(child)
        return children
    wrapper = part.get_content() if hasattr(part, "get_content") else None
    if wrapper is not None and hasattr(wrapper, "get_number") and hasattr(
        wrapper, "get_part"
    ):
        children = []
        for index in range(wrapper.get_number()):
            child = wrapper.get_part(index)
            if child is not None:
                children.append(child)
        return children
    return []


def _camel_part_filename(part: Any) -> str | None:
    if not hasattr(part, "get_filename"):
        return None
    try:
        return part.get_filename()
    except Exception:
        return None


def _camel_part_disposition(part: Any) -> str | None:
    if not hasattr(part, "get_disposition"):
        return None
    try:
        return _loose_disposition(part.get_disposition())
    except Exception:
        return None


def _camel_real_html_part(part: Any) -> bool:
    if _camel_content_type_simple(part) != "text/html":
        return False
    return _camel_part_disposition(part) != "attachment"


def _camel_subtree_has_real_html(part: Any) -> bool:
    mime_type = _camel_content_type_simple(part)
    if mime_type is None or is_rfc822_mime(mime_type):
        return False
    if _camel_real_html_part(part):
        return True
    if mime_type.startswith("multipart/"):
        return any(_camel_subtree_has_real_html(child) for child in _camel_child_parts(part))
    return False


def _camel_first_plain_text(part: Any) -> str | None:
    mime_type = _camel_content_type_simple(part)
    if mime_type is None or is_rfc822_mime(mime_type):
        return None
    if mime_type.startswith("multipart/"):
        for child in _camel_child_parts(part):
            found = _camel_first_plain_text(child)
            if found:
                return found
        return None
    if mime_type != "text/plain":
        return None
    if _camel_part_disposition(part) == "attachment":
        return None
    return _decode_text_part(part)


def _camel_loose_content_id(part: Any) -> str | None:
    content_id = part.get_content_id() if hasattr(part, "get_content_id") else None
    if not content_id and hasattr(part, "get_header"):
        try:
            content_id = part.get_header("Content-ID")
        except Exception:
            content_id = None
    if not content_id:
        return None
    cid = _normalize_content_id(str(content_id))
    return cid or None


def _collect_camel_loose_pieces(
    part: Any,
    pieces: list[_LooseInlinePiece],
    *,
    is_root: bool = True,
) -> bool:
    """Append mixed-body pieces. Return True when a real HTML body exists."""
    mime_type = _camel_content_type_simple(part)
    if mime_type is None:
        return False
    if is_rfc822_mime(mime_type) and not is_root:
        return False
    if mime_type == "multipart/alternative":
        if _camel_subtree_has_real_html(part):
            return True
        text = _camel_first_plain_text(part)
        if text:
            pieces.append(_LooseInlinePiece(text=text))
        return False
    if mime_type.startswith("multipart/"):
        for child in _camel_child_parts(part):
            child_type = _camel_content_type_simple(child)
            if skip_multipart_signed_signature(
                child_type, _camel_part_filename(child), mime_type
            ):
                continue
            if _collect_camel_loose_pieces(child, pieces, is_root=False):
                return True
        return False
    if _camel_real_html_part(part):
        return True
    if mime_type == "text/plain":
        if _camel_part_disposition(part) == "attachment":
            return False
        text = _decode_text_part(part)
        if text:
            pieces.append(_LooseInlinePiece(text=text))
        return False
    if mime_type.startswith("image/") and _camel_part_disposition(part) == "inline":
        data = _decode_attachment_part(part)
        if not data:
            return False
        pieces.append(
            _LooseInlinePiece(
                mime_type=mime_type,
                data=data,
                content_id=_camel_loose_content_id(part),
            )
        )
    return False


def _loose_inline_render_from_camel(
    mime_msg: Any,
) -> tuple[str | None, str, dict[str, tuple[str, bytes]]] | None:
    if _camel_content_type_simple(mime_msg) is None:
        raw = _mime_message_raw_bytes(mime_msg)
        if not raw:
            return None
        return _loose_inline_render_from_bytes(raw)
    pieces: list[_LooseInlinePiece] = []
    if _collect_camel_loose_pieces(mime_msg, pieces):
        return None
    return _render_loose_inline_pieces(pieces)


def extract_message_bodies(mime_msg: Any) -> dict[str, str | None]:
    """Return plain-text and HTML bodies from a Camel.MimeMessage.

    ``text/html`` parts with ``Content-Disposition: attachment`` (e.g.
    ``ATT00001.htm``) are not used as the HTML body when a usable inline
    body exists (#344). Empty or tag-only stubs do not count (#370).
    Attached HTML is a last resort only when nothing else remains.

    A ``multipart/mixed`` message with no real HTML body is reassembled in
    part order when it contains ``Content-Disposition: inline`` images
    (#527). Those images are referenced from the synthetic HTML by ``cid:``.
    """
    bodies: dict[str, str | None] = {"plain": None, "html": None}
    attached_html: list[str] = []
    _walk_mime_parts(mime_msg, bodies, attached_html)
    if bodies["plain"] is None and bodies["html"] is None:
        _email_module_fallback(mime_msg, bodies, attached_html)
    _promote_attached_html_if_needed(bodies, attached_html)
    _apply_loose_inline_body(bodies, _loose_inline_render_from_camel(mime_msg))
    return bodies


def extract_message_bodies_from_bytes(raw: bytes) -> dict[str, str | None]:
    """Return plain-text and HTML bodies from raw RFC822 bytes."""
    bodies: dict[str, str | None] = {"plain": None, "html": None}
    attached_html: list[str] = []
    _email_bodies_from_bytes(raw, bodies, attached_html)
    _promote_attached_html_if_needed(bodies, attached_html)
    _apply_loose_inline_body(bodies, _loose_inline_render_from_bytes(raw))
    return bodies


_RFC822_MIME_TYPES = frozenset({"message/rfc822", "message/global"})
_OLE_COMPOUND_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_RFC822_HEADER_LINE = re.compile(rb"^[A-Za-z][A-Za-z0-9-]*\s*:")
_UNSAFE_FILENAME_CHARS = re.compile(r"[/\\\x00-\x1f]")


def is_rfc822_mime(mime_type: str | None) -> bool:
    """True when *mime_type* is an encapsulated email payload."""
    if not mime_type:
        return False
    base = str(mime_type).split(";", 1)[0].strip().lower()
    return base in _RFC822_MIME_TYPES


def looks_like_rfc822_attachment(
    mime_type: str | None = None,
    filename: str | None = None,
    data: bytes | None = None,
) -> bool:
    """True when MIME, filename, or bytes look like an attached email.

    Outlook ``.msg`` (OLE) is not RFC 822 and returns False.
    """
    if is_rfc822_mime(mime_type):
        return True
    name = (filename or "").strip().lower()
    if name.endswith(".eml"):
        return True
    if data:
        return _sniff_rfc822_bytes(data)
    return False


def _sniff_rfc822_bytes(data: bytes) -> bool:
    if not data or data.startswith(b"%PDF") or data.startswith(_OLE_COMPOUND_MAGIC):
        return False
    if b"\x00" in data[:2048]:
        return False
    head = data.lstrip()
    if head.startswith(b"From "):
        newline = head.find(b"\n")
        if newline < 0:
            return False
        head = head[newline + 1 :]
    first = head.split(b"\n", 1)[0].rstrip(b"\r")
    return bool(_RFC822_HEADER_LINE.match(first))


def rfc822_attachment_filename(subject: str | None) -> str:
    """Filesystem name for a nameless ``message/rfc822`` part."""
    raw = (subject or "").strip() or "Forwarded message"
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", raw).strip(" .")
    if not cleaned:
        cleaned = "Forwarded message"
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip(" .") or "Forwarded message"
    if not cleaned.lower().endswith(".eml"):
        cleaned += ".eml"
    return cleaned


def subject_from_rfc822_bytes(data: bytes | None) -> str | None:
    """Return the Subject header from RFC 822 bytes, or ``None``."""
    if not data:
        return None
    import email.parser
    import email.policy

    try:
        msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(
            data, headersonly=True
        )
    except Exception:
        return None
    return _decode_header_value(msg.get("Subject"))


def attachment_payload_bytes(part: Any) -> bytes:
    """Raw bytes for an ``email.message`` part, including ``message/rfc822``."""
    if is_rfc822_mime(part.get_content_type()):
        payload = part.get_payload()
        if isinstance(payload, list):
            chunks: list[bytes] = []
            for item in payload:
                if hasattr(item, "as_bytes"):
                    try:
                        chunks.append(item.as_bytes())
                    except Exception:
                        continue
                elif isinstance(item, (bytes, bytearray)):
                    chunks.append(bytes(item))
            return b"".join(chunks)
        if hasattr(payload, "as_bytes"):
            try:
                return payload.as_bytes()
            except Exception:
                return b""
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload)
    raw = part.get_payload(decode=True)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return b""


def message_dict_from_rfc822_bytes(raw: bytes) -> dict[str, Any]:
    """Build a reader message dict from encapsulated RFC 822 bytes."""
    import email
    import email.policy
    import email.utils

    msg = email.message_from_bytes(raw, policy=email.policy.default)
    subject = _decode_header_value(msg.get("Subject")) or "(no subject)"
    date_sent = None
    sort_date = 0.0
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            parsed = email.utils.parsedate_to_datetime(str(date_hdr))
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                sort_date = parsed.timestamp()
                date_sent = format_message_datetime(sort_date)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    bodies = extract_message_bodies_from_bytes(raw)
    attachments = extract_attachments_from_email_message(msg)
    result: dict[str, Any] = {
        "uid": None,
        "subject": subject,
        "from": format_recipient_header(msg.get("From")),
        "to": format_recipient_header(msg.get("To")),
        "cc": format_recipient_header(msg.get("Cc")),
        "bcc": format_recipient_header(msg.get("Bcc")),
        "date_sent": date_sent,
        "date_received": date_sent,
        "sort_date": sort_date,
        "body_plain": bodies["plain"],
        "body_html": bodies["html"],
        "attachments": attachments,
        "inline_images": extract_inline_images_from_email_message(msg),
        "flags": {"attachments": has_visible_attachments(attachments)},
    }
    reply_to = format_recipient_header(msg.get("Reply-To"))
    if reply_to:
        result["reply_to"] = reply_to
    return result


def get_attachment_data_from_rfc822_bytes(raw: bytes, index: int) -> tuple[str, bytes]:
    """Return ``(filename, bytes)`` for a leaf attachment of an RFC 822 payload."""
    import email
    import email.policy

    msg = email.message_from_bytes(raw, policy=email.policy.default)
    attachments = extract_attachments_from_email_message(msg)
    parts = list(_iter_email_attachment_parts(msg))
    if index < 0 or index >= len(parts) or index >= len(attachments):
        raise ValueError(f"Attachment not found: {index}")
    data = attachment_payload_bytes(parts[index])
    if not data:
        raise ValueError(f"Could not decode attachment: {attachments[index].get('filename')}")
    return attachments[index].get("filename") or "attachment", data


def extract_attachments(mime_msg: Any) -> list[dict[str, Any]]:
    """Return attachment metadata from a Camel.MimeMessage."""
    attachments, _parts = _collect_attachments(mime_msg)
    return attachments


def extract_attachments_from_email_message(msg: Any) -> list[dict[str, Any]]:
    """Return attachment metadata from a Python ``email.message``.

    ``message/rfc822`` parts are leaves: inner PDFs stay on the nested
    message, not the parent list.
    """
    attachments: list[dict[str, Any]] = []
    for part in _iter_email_attachment_parts(msg):
        attachments.append(_email_attachment_meta(part, len(attachments)))
    return attachments


def extract_inline_images_from_email_message(
    msg: Any,
) -> dict[str, tuple[str, bytes]]:
    """CID images from *msg*, excluding parts nested inside attached emails.

    Inline images with no Content-ID are included when the message has no
    real HTML body, under the same ids the synthetic body uses (#527).
    """
    images: dict[str, tuple[str, bytes]] = {}
    for part in _iter_email_parts_excluding_nested_messages(msg):
        content_id = part.get("Content-ID")
        if not content_id:
            continue
        mime_type = part.get_content_type()
        if not mime_type.startswith("image/"):
            continue
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        images[_normalize_content_id(str(content_id))] = (mime_type, payload)
    rendered = _loose_inline_render_from_email_message(msg)
    if rendered is not None:
        images.update(rendered[2])
    return images


def _iter_email_attachment_parts(
    part: Any, *, is_root: bool = True, parent_ctype: str | None = None
) -> Any:
    """Yield attachment parts; do not walk into encapsulated messages."""
    from post.mail.calendar_invite import email_part_counts_as_attachment

    ctype = part.get_content_type()
    if ctype.startswith("multipart/"):
        payload = part.get_payload()
        if isinstance(payload, list):
            for child in payload:
                yield from _iter_email_attachment_parts(
                    child, is_root=False, parent_ctype=ctype
                )
        return
    if is_rfc822_mime(ctype):
        if not is_root:
            yield part
        return
    if email_part_counts_as_attachment(part, parent_ctype=parent_ctype):
        yield part


def _iter_email_parts_excluding_nested_messages(
    part: Any, *, is_root: bool = True
) -> Any:
    """Yield MIME parts, skipping contents of nested ``message/rfc822``."""
    ctype = part.get_content_type()
    if is_rfc822_mime(ctype) and not is_root:
        return
    yield part
    if ctype.startswith("multipart/"):
        payload = part.get_payload()
        if isinstance(payload, list):
            for child in payload:
                yield from _iter_email_parts_excluding_nested_messages(
                    child, is_root=False
                )


def _email_attachment_meta(part: Any, index: int) -> dict[str, Any]:
    from post.mail.calendar_invite import default_calendar_filename, is_calendar_mime

    mime_type = part.get_content_type()
    filename = part.get_filename()
    display_name = _decode_attachment_filename(filename)
    if not display_name and is_calendar_mime(mime_type):
        display_name = default_calendar_filename(mime_type)
    payload = attachment_payload_bytes(part)
    if not display_name and is_rfc822_mime(mime_type):
        display_name = rfc822_attachment_filename(
            _rfc822_subject_from_email_part(part) or subject_from_rfc822_bytes(payload)
        )
    return {
        "filename": display_name or "attachment",
        "mime_type": mime_type,
        "size": len(payload),
        "source": "email",
        "index": index,
    }


def _rfc822_subject_from_email_part(part: Any) -> str | None:
    payload = part.get_payload()
    nested = None
    if isinstance(payload, list) and payload:
        nested = payload[0]
    elif payload is not None and not isinstance(payload, (bytes, bytearray, str)):
        nested = payload
    if nested is not None and hasattr(nested, "get"):
        return _decode_header_value(nested.get("Subject"))
    return None


def _normalize_content_id(content_id: str) -> str:
    cid = content_id.strip()
    if cid.startswith("<") and cid.endswith(">"):
        cid = cid[1:-1]
    return cid


def extract_inline_images(mime_msg: Any) -> dict[str, tuple[str, bytes]]:
    """Return Content-ID -> (mime_type, raw bytes) for inline image parts.

    Includes inline images that have no Content-ID when they are placed in
    a synthetic body (#527). Those ids match ``extract_message_bodies``.
    """
    images: dict[str, tuple[str, bytes]] = {}
    _walk_inline_image_parts(mime_msg, images)
    if not images:
        _email_collect_inline_images(mime_msg, images)
    rendered = _loose_inline_render_from_camel(mime_msg)
    if rendered is not None:
        images.update(rendered[2])
    return images


def get_attachment_data(mime_msg: Any, index: int) -> tuple[str, bytes]:
    """Return (filename, raw bytes) for an attachment by index."""
    attachments, parts = _collect_attachments(mime_msg)
    if index < 0 or index >= len(attachments):
        raise ValueError(f"Attachment not found: {index}")

    meta = attachments[index]
    if meta.get("source") == "email":
        data = _email_attachment_data_by_index(mime_msg, index)
    else:
        data = _decode_attachment_part(parts[index])
    if not data:
        raise ValueError(f"Could not decode attachment: {meta.get('filename')}")
    return meta.get("filename") or "attachment", data


def _collect_attachments(mime_msg: Any) -> tuple[list[dict[str, Any]], list[Any]]:
    attachments: list[dict[str, Any]] = []
    parts: list[Any] = []
    _walk_attachment_parts(mime_msg, attachments, parts)
    if attachments:
        for index, attachment in enumerate(attachments):
            attachment["index"] = index
        return attachments, parts

    _email_collect_attachments(mime_msg, attachments)
    return attachments, [None] * len(attachments)


def extract_plain_body(mime_msg: Any) -> str | None:
    """Best-effort plain text from a Camel.MimeMessage."""
    return extract_message_bodies(mime_msg)["plain"]


def _walk_mime_parts(
    part: Any, bodies: dict[str, str | None], attached_html: list[str]
) -> None:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    if not hasattr(part, "get_content_type"):
        return

    content_type = part.get_content_type()
    if content_type is None:
        return

    mime_type = content_type.simple()
    if mime_type.startswith("multipart/"):
        if isinstance(part, Camel.Multipart):
            for i in range(part.get_number()):
                child = part.get_part(i)
                if child is not None:
                    _walk_mime_parts(child, bodies, attached_html)
            return
        wrapper = part.get_content()
        if wrapper is not None and hasattr(wrapper, "get_number"):
            for i in range(wrapper.get_number()):
                child = wrapper.get_part(i)
                if child is not None:
                    _walk_mime_parts(child, bodies, attached_html)
        return

    if mime_type == "text/plain" and bodies["plain"] is None:
        bodies["plain"] = _decode_text_part(part)
        return
    if mime_type != "text/html":
        return
    decoded = _decode_text_part(part)
    if decoded is None:
        return
    if _mime_part_is_attachment(part, mime_type):
        if not attached_html:
            attached_html.append(decoded)
        return
    if bodies["html"] is None:
        bodies["html"] = decoded


def _mime_message_raw_bytes(mime_msg: Any) -> bytes | None:
    """Serialize a MIME message to raw bytes when Camel allows it."""
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    if not hasattr(mime_msg, "write_to_stream_sync"):
        return None

    if isinstance(mime_msg, Camel.MimeMessage) and not _mime_message_can_serialize(
        mime_msg
    ):
        return None

    try:
        stream = Camel.StreamMem.new()
        if not mime_msg.write_to_stream_sync(stream, None):
            return None
        stream.seek(0, 0)
        raw = stream.get_byte_array()
        if raw is None:
            return None
        raw_bytes = bytes(raw) if not isinstance(raw, bytes) else raw
        return raw_bytes or None
    except Exception:
        return None


def _mime_message_can_serialize(mime_msg: Any) -> bool:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    content_type = mime_msg.get_content_type()
    if content_type is None:
        return False

    mime_type = content_type.simple()
    if mime_type.startswith("multipart/"):
        if isinstance(mime_msg, Camel.Multipart):
            return mime_msg.get_number() > 0
        wrapper = mime_msg.get_content()
        if wrapper is None or not hasattr(wrapper, "get_number"):
            return False
        return wrapper.get_number() > 0

    return mime_msg.get_content() is not None


def _walk_inline_image_parts(
    part: Any, images: dict[str, tuple[str, bytes]]
) -> None:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    if not hasattr(part, "get_content_type"):
        return

    content_type = part.get_content_type()
    if content_type is None:
        return

    mime_type = content_type.simple()
    if mime_type.startswith("multipart/"):
        if isinstance(part, Camel.Multipart):
            for i in range(part.get_number()):
                child = part.get_part(i)
                if child is not None:
                    _walk_inline_image_parts(child, images)
            return
        wrapper = part.get_content()
        if wrapper is not None and hasattr(wrapper, "get_number"):
            for i in range(wrapper.get_number()):
                child = wrapper.get_part(i)
                if child is not None:
                    _walk_inline_image_parts(child, images)
        return

    if not mime_type.startswith("image/"):
        return

    content_id = part.get_content_id() if hasattr(part, "get_content_id") else None
    if not content_id and hasattr(part, "get_header"):
        content_id = part.get_header("Content-ID")
    if not content_id:
        return

    data = _decode_attachment_part(part)
    if not data:
        return

    images[_normalize_content_id(str(content_id))] = (mime_type, data)


def _charset_from_camel_part(part: Any) -> str | None:
    content_type = part.get_content_type() if hasattr(part, "get_content_type") else None
    if content_type is None:
        return None
    try:
        charset = content_type.param("charset")
    except (TypeError, ValueError, AttributeError):
        return None
    if charset is None or charset == "":
        return None
    return str(charset)


def _decode_text_bytes(raw: bytes, charset: str | None = None) -> str:
    encodings: list[str] = []
    if charset:
        normalized = charset.strip().strip('"').strip("'")
        if normalized:
            encodings.append(normalized)
    for fallback in ("utf-8", "latin-1"):
        if fallback not in encodings:
            encodings.append(fallback)
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except LookupError:
            continue
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _email_part_text(part: Any) -> str | None:
    try:
        payload = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return None
        charset = part.get_content_charset()
        return _decode_text_bytes(payload, charset)

    if isinstance(payload, str):
        return payload
    if isinstance(payload, bytes):
        charset = part.get_content_charset()
        return _decode_text_bytes(payload, charset)
    return None


def _email_bodies_from_bytes(
    raw_bytes: bytes,
    bodies: dict[str, str | None],
    attached_html: list[str],
) -> None:
    import email
    import email.policy

    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    except Exception:
        return

    for part in _iter_email_parts_excluding_nested_messages(msg):
        ct = part.get_content_type()
        if ct.startswith("multipart/") or is_rfc822_mime(ct):
            continue
        try:
            text = _email_part_text(part)
        except Exception:
            continue
        if text is None:
            continue
        if ct == "text/plain" and bodies["plain"] is None:
            bodies["plain"] = text
            continue
        if ct != "text/html":
            continue
        if part.get_content_disposition() == "attachment":
            if not attached_html:
                attached_html.append(text)
            continue
        if bodies["html"] is None:
            bodies["html"] = text


def _email_module_fallback(
    mime_msg: Any, bodies: dict[str, str | None], attached_html: list[str]
) -> None:
    """Parse raw MIME with Python's email module when Camel walking finds nothing."""
    raw_bytes = _mime_message_raw_bytes(mime_msg)
    if raw_bytes is None:
        return
    _email_bodies_from_bytes(raw_bytes, bodies, attached_html)


def _walk_attachment_parts(
    part: Any,
    attachments: list[dict[str, Any]],
    parts: list[Any] | None = None,
    parent_content_type: Any | None = None,
) -> None:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    if not hasattr(part, "get_content_type"):
        return

    content_type = part.get_content_type()
    if content_type is None:
        return

    mime_type = content_type.simple()
    if mime_type.startswith("multipart/"):
        if isinstance(part, Camel.Multipart):
            for i in range(part.get_number()):
                child = part.get_part(i)
                if child is not None:
                    _walk_attachment_parts(
                        child, attachments, parts, parent_content_type=content_type
                    )
            return
        wrapper = part.get_content()
        if wrapper is not None and hasattr(wrapper, "get_number"):
            for i in range(wrapper.get_number()):
                child = wrapper.get_part(i)
                if child is not None:
                    _walk_attachment_parts(
                        child, attachments, parts, parent_content_type=content_type
                    )
        return

    if not _mime_part_is_attachment(
        part, mime_type, parent_content_type=parent_content_type
    ):
        return

    from post.mail.calendar_invite import default_calendar_filename, is_calendar_mime

    filename = part.get_filename() if hasattr(part, "get_filename") else None
    display_name = _decode_attachment_filename(filename)
    if not display_name and is_calendar_mime(mime_type):
        display_name = default_calendar_filename(mime_type)
    if not display_name and is_rfc822_mime(mime_type):
        display_name = rfc822_attachment_filename(
            _rfc822_subject_from_camel_part(part)
        )
    calendar_method = None
    if is_calendar_mime(mime_type) and content_type is not None:
        try:
            calendar_method = content_type.param("method")
        except (TypeError, ValueError, AttributeError):
            calendar_method = None
    size = part.get_size() if hasattr(part, "get_size") else None
    meta: dict[str, Any] = {
        "filename": display_name or "attachment",
        "mime_type": mime_type,
        "size": size if isinstance(size, int) else None,
    }
    if calendar_method:
        meta["calendar_method"] = str(calendar_method)
    attachments.append(meta)
    if parts is not None:
        parts.append(part)


def _mime_part_is_attachment(
    part: Any, mime_type: str, parent_content_type: Any | None = None
) -> bool:
    from post.mail.calendar_invite import is_calendar_mime

    filename = part.get_filename() if hasattr(part, "get_filename") else None
    parent_simple = None
    if parent_content_type is not None:
        simple = getattr(parent_content_type, "simple", None)
        if callable(simple):
            try:
                parent_simple = simple()
            except Exception:
                parent_simple = None
    if skip_multipart_signed_signature(mime_type, filename, parent_simple):
        return False

    if is_calendar_mime(mime_type):
        return True

    disposition_name = part.get_disposition() if hasattr(part, "get_disposition") else None
    disposition_lower = str(disposition_name).lower() if disposition_name else None
    if mime_type.startswith("image/") and disposition_lower != "attachment":
        content_id = part.get_content_id() if hasattr(part, "get_content_id") else None
        if content_id or disposition_lower == "inline":
            # CID / inline images are shown in the body, not the attachment list (#258).
            return False

    content_type = part.get_content_type() if hasattr(part, "get_content_type") else None
    if hasattr(part, "get_content_disposition"):
        disposition = part.get_content_disposition()
        if disposition is not None and content_type is not None:
            checker = getattr(disposition, "is_attachment_ex", None)
            if callable(checker):
                try:
                    if checker(content_type, parent_content_type):
                        return True
                except TypeError:
                    if disposition.is_attachment(content_type):
                        return True
            elif disposition.is_attachment(content_type):
                return True

    if disposition_lower == "attachment":
        return True

    if filename and mime_type not in ("text/plain", "text/html"):
        return True

    return False


def _email_collect_inline_images(
    mime_msg: Any, images: dict[str, tuple[str, bytes]]
) -> None:
    import email
    import email.policy

    raw_bytes = _mime_message_raw_bytes(mime_msg)
    if raw_bytes is None:
        return

    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        images.update(extract_inline_images_from_email_message(msg))
    except Exception:
        pass


def _email_collect_attachments(mime_msg: Any, attachments: list[dict[str, Any]]) -> None:
    import email
    import email.policy

    raw_bytes = _mime_message_raw_bytes(mime_msg)
    if raw_bytes is None:
        return

    try:
        msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        attachments.extend(extract_attachments_from_email_message(msg))
    except Exception:
        pass


def _email_attachment_data_by_index(mime_msg: Any, index: int) -> bytes | None:
    raw_bytes = _mime_message_raw_bytes(mime_msg)
    if raw_bytes is None:
        return None
    try:
        _name, data = get_attachment_data_from_rfc822_bytes(raw_bytes, index)
        return data
    except Exception:
        return None


def _rfc822_subject_from_camel_part(part: Any) -> str | None:
    content = part.get_content() if hasattr(part, "get_content") else None
    if content is not None:
        getter = getattr(content, "get_subject", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:
                value = None
            decoded = _decode_header_value(value) if value else None
            if decoded:
                return decoded
        header_get = getattr(content, "get_header", None)
        if callable(header_get):
            try:
                value = header_get("Subject")
            except Exception:
                value = None
            decoded = _decode_header_value(value) if value else None
            if decoded:
                return decoded
    data = _decode_attachment_part(part)
    return subject_from_rfc822_bytes(data) if data else None


def _decode_attachment_part(part: Any) -> bytes | None:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    try:
        stream = Camel.StreamMem.new()
        wrapper = part.get_content()
        if wrapper is not None:
            wrapper.decode_to_stream_sync(stream, None)
        elif hasattr(part, "decode_to_stream_sync"):
            part.decode_to_stream_sync(stream, None)
        else:
            return None
        stream.seek(0, 0)
        data = stream.get_byte_array()
        if data:
            return bytes(data) if not isinstance(data, bytes) else data
    except Exception:
        pass
    return None


def format_attachment_size(size: int | None) -> str:
    if size is None or size < 0:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def write_temp_attachment(filename: str, data: bytes) -> str:
    """Write attachment bytes to a private temp file and return its path."""
    import gi

    gi.require_version("GLib", "2.0")
    from gi.repository import GLib

    # Per user: a shared /tmp directory belongs to whoever creates it first (#596).
    directory = os.path.join(GLib.get_user_runtime_dir(), "post", "attachments")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    basename = os.path.basename(filename.replace("/", "_").replace("\\", "_")) or "attachment"
    stem, ext = os.path.splitext(basename)
    path = os.path.join(directory, basename)
    counter = 1
    while True:
        try:
            # O_EXCL never overwrites a file or writes through a symlink.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            path = os.path.join(directory, f"{stem}-{counter}{ext}")
            counter += 1
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return path


def _decode_text_part(part: Any) -> str | None:
    import gi

    gi.require_version("Camel", "1.2")
    from gi.repository import Camel

    try:
        wrapper = part.get_content()
        if wrapper is not None:
            stream = Camel.StreamMem.new()
            wrapper.decode_to_stream_sync(stream, None)
            stream.seek(0, 0)
            data = stream.get_byte_array()
            if data:
                raw = bytes(data) if not isinstance(data, bytes) else data
                if raw:
                    return _decode_text_bytes(raw, _charset_from_camel_part(part))
    except Exception:
        pass
    return None
