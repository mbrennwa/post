# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Parse mailto: URIs (RFC 6068) into compose fields."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

# Query keys that name a file to attach. xdg-email sends ``attach=`` with the
# path percent-encoded; the desktop Email portal (GNOME Files "Send by Email")
# sends ``attachment=`` with the raw path, not encoded (#595).
ATTACH_KEYS = frozenset({"attach", "attachment"})

# A query field that starts a new header: ``name=``. Anything else after an
# attachment's ``&`` is part of the raw file name (``Q&A.pdf``).
_HFIELD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*=")


@dataclass(frozen=True)
class MailtoCompose:
    """Fields for opening a new compose window from a mailto: URI."""

    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    subject: str = ""
    body: str = ""
    # Attachment values as given in the URI (raw); see resolve_attachments.
    attach: tuple[str, ...] = ()


def _split_addresses(value: str) -> list[str]:
    """Split a comma-separated address list, preserving quoted commas."""
    text = value.strip()
    if not text:
        return []
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == "," and not in_quotes:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
    part = "".join(buf).strip()
    if part:
        parts.append(part)
    return parts


def _parse_query(query: str) -> list[tuple[str, str, str]]:
    """Split a mailto: query on ``&`` and ``=``, percent-decoding each part once.

    Returns ``(key, decoded value, raw value)``. RFC 6068 does not use HTML
    form rules: ``+`` is a literal plus, not a space, and the decoded text is
    not decoded a second time (#600). The raw value of an attachment runs on
    over ``&`` until the next ``name=`` field, because the Email portal does
    not encode file names (#595).
    """
    pairs: list[tuple[str, str, str]] = []
    for field in query.split("&"):
        if (
            field
            and pairs
            and pairs[-1][0].strip().lower() in ATTACH_KEYS
            and not _HFIELD_RE.match(field)
        ):
            key, _decoded, raw = pairs[-1]
            raw = f"{raw}&{field}"
            pairs[-1] = (key, unquote(raw), raw)
            continue
        if not field:
            continue
        key, _sep, value = field.partition("=")
        pairs.append((unquote(key), unquote(value), value))
    return pairs


def parse_mailto_uri(uri: str) -> MailtoCompose:
    """Parse a mailto: URI into compose fields.

    Raises ValueError when *uri* is not a mailto URI.
    """
    raw = (uri or "").strip()
    if not raw.lower().startswith("mailto:"):
        raise ValueError("Not a mailto: URI")

    # Split on the first "?" by hand: a raw file name from the Email portal
    # may hold "#", which urlparse would cut off as a fragment (#595).
    # The path holds addr-spec (may be empty): some URIs use mailto:?to=...
    path, _sep, query = raw[len("mailto:"):].partition("?")
    path_addrs = _split_addresses(unquote(path))

    to: list[str] = list(path_addrs)
    cc: list[str] = []
    bcc: list[str] = []
    subject = ""
    body = ""
    attach: list[str] = []

    # A blank body= is kept, so it is distinguished from a missing body.
    for key, decoded, raw_value in _parse_query(query):
        name = key.strip().lower()
        if name == "to":
            to.extend(_split_addresses(decoded))
        elif name == "cc":
            cc.extend(_split_addresses(decoded))
        elif name == "bcc":
            bcc.extend(_split_addresses(decoded))
        elif name == "subject":
            subject = decoded
        elif name == "body":
            body = decoded.replace("\r\n", "\n").replace("\r", "\n")
        elif name in ATTACH_KEYS and raw_value.strip():
            attach.append(raw_value.strip())

    def _dedupe(addrs: list[str]) -> tuple[str, ...]:
        seen: set[str] = set()
        out: list[str] = []
        for addr in addrs:
            key = addr.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(addr)
        return tuple(out)

    return MailtoCompose(
        to=_dedupe(to),
        cc=_dedupe(cc),
        bcc=_dedupe(bcc),
        subject=subject,
        body=body,
        attach=tuple(dict.fromkeys(attach)),
    )


def without_attachments(uri: str) -> str:
    """Return *uri* without its attach=/attachment= fields.

    A mailto: link in a received message must not be able to attach local
    files, so Post drops these fields before passing such a link on (#595).
    """
    raw = (uri or "").strip()
    if not raw.lower().startswith("mailto:"):
        return uri
    head, sep, query = raw.partition("?")
    if not sep:
        return raw
    kept: list[str] = []
    skipping = False
    for field in query.split("&"):
        key = unquote(field.partition("=")[0]).strip().lower()
        if "=" in field and key in ATTACH_KEYS:
            skipping = True
            continue
        if skipping and not _HFIELD_RE.match(field):
            continue
        skipping = False
        if field:
            kept.append(field)
    return f"{head}?{'&'.join(kept)}" if kept else head


@dataclass(frozen=True)
class ResolvedAttachments:
    """Files from a mailto: URI that may be attached, and those that may not."""

    paths: tuple[str, ...] = ()
    # (name shown to the user, reason)
    rejected: tuple[tuple[str, str], ...] = ()


def _attachment_candidates(raw: str) -> list[str]:
    """Paths an attach value may mean, most likely first."""
    candidates: list[str] = []
    decoded = unquote(raw)
    for value in (decoded, raw):
        if value.lower().startswith("file://"):
            parsed = urlparse(value)
            if parsed.netloc not in ("", "localhost"):
                continue
            value = unquote(parsed.path)
        if value and value not in candidates:
            candidates.append(value)
    return candidates


def _hidden_path(path: str) -> bool:
    """True for a dot-file or a file inside a dot-directory (e.g. ~/.ssh)."""
    return any(part.startswith(".") and part not in (".", "..") for part in path.split(os.sep))


def resolve_attachments(values: tuple[str, ...]) -> ResolvedAttachments:
    """Turn attach values into readable regular files.

    Each value may be a plain path (encoded or not) or a ``file://`` URI.
    Relative paths, hidden files, files in hidden folders and anything that
    is not a regular file are refused: a mailto: link from a web page can name
    any path (#595).
    """
    paths: list[str] = []
    rejected: list[tuple[str, str]] = []
    for raw in values:
        candidates = _attachment_candidates(raw)
        shown = os.path.basename(candidates[0]) if candidates else raw
        shown = shown or (candidates[0] if candidates else raw)
        found: str | None = None
        reason = "file not found"
        for candidate in candidates:
            if not os.path.isabs(candidate):
                reason = "not an absolute path"
                continue
            path = os.path.normpath(candidate)
            try:
                mode = os.stat(path).st_mode
            except OSError:
                continue
            if _hidden_path(path) or _hidden_path(os.path.realpath(path)):
                reason = "hidden file"
                break
            if not stat.S_ISREG(mode):
                reason = "not a regular file"
                break
            if not os.access(path, os.R_OK):
                reason = "not readable"
                break
            found = path
            break
        if found is None:
            rejected.append((shown, reason))
        elif found not in paths:
            paths.append(found)
    return ResolvedAttachments(paths=tuple(paths), rejected=tuple(rejected))
