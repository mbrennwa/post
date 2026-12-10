# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Message search for the current folder."""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass

from post.mail.search_debug import search_debug_enabled, search_trace
from post.mail.message_list_state import is_moved_provisional

SEARCH_FILTER_PROGRESS_INTERVAL = 100
SEARCH_MATCH_BATCH_SIZE = 25

SearchProgressCallback = Callable[["SearchFilterProgress"], None]
SearchMatchCallback = Callable[[list[dict]], None]
SearchCompleteCallback = Callable[[tuple[list[dict], int, int, str]], None]
# A search that could not run (not "no matches"): the UI must show an error (#535).
SearchErrorCallback = Callable[[BaseException], None]
# Some folders failed but others returned hits. Argument: user-facing summary.
SearchPartialFailureCallback = Callable[[str], None]
# A search ran over a local view known to be incomplete (#621).
SearchIncompleteViewCallback = Callable[[str], None]


@dataclass(frozen=True)
class SearchFilterProgress:
    scanned: int
    message_count: int
    matches: int
    account_label: str | None = None
    folder_label: str | None = None
    folders_done: int | None = None
    folders_total: int | None = None


@dataclass
class SearchScanCursor:
    """Resume position for incremental folder filtering."""

    index: int = 0


def make_search_row_key(account_uid: str, folder_name: str, uid: str) -> str:
    return f"{account_uid}\0{folder_name}\0{uid}"


def parse_search_row_key(list_key: str) -> tuple[str, str, str] | None:
    """Return ``(account_uid, folder_name, message_uid)`` for a search row key."""
    if "\0" not in list_key:
        return None
    parts = list_key.split("\0")
    if len(parts) != 3:
        return None
    account_uid, folder_name, message_uid = parts
    if not account_uid or not folder_name or not message_uid:
        return None
    return account_uid, folder_name, message_uid


def annotate_search_match(
    message: dict,
    *,
    account_uid: str,
    folder_name: str,
) -> dict:
    uid = str(message.get("uid") or "")
    annotated = dict(message)
    annotated["_search_account_uid"] = account_uid
    annotated["_search_folder"] = folder_name
    row_key = make_search_row_key(account_uid, folder_name, uid)
    annotated["_search_row_key"] = row_key
    # Same encoding as folder MessageId keys (#509).
    annotated["_message_id"] = row_key
    return annotated


def group_list_keys_by_location(
    list_keys: list[str],
    resolve_location: Callable[[str], tuple[str, str, str] | None],
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """Group message-list keys by ``(account_uid, folder_name)``.

    Each value is a list of ``(list_key, message_uid)`` pairs. List keys that
    cannot be resolved are skipped.
    """
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for list_key in list_keys:
        location = resolve_location(list_key)
        if location is None:
            continue
        account_uid, folder_name, message_uid = location
        if not message_uid:
            continue
        groups.setdefault((account_uid, folder_name), []).append(
            (list_key, message_uid)
        )
    return groups


def filter_search_matches_for_folder(
    messages: list[dict],
    *,
    account_uid: str,
    folder_name: str,
) -> list[dict]:
    """Keep streamed cross-folder matches that belong to one folder."""
    return [
        message
        for message in messages
        if str(message.get("_search_account_uid") or "") == account_uid
        and str(message.get("_search_folder") or "") == folder_name
    ]


def format_search_result_meta(
    account_label: str,
    folder_display: str,
    sender: str,
) -> str:
    parts = [part for part in (account_label, folder_display, sender) if part]
    return " · ".join(parts)


def format_search_target_label(
    *,
    account_label: str | None = None,
    folder_label: str | None = None,
) -> str | None:
    if account_label and folder_label:
        return f"{account_label}/{folder_label}"
    if folder_label:
        return folder_label
    if account_label:
        return account_label
    return None


def format_search_filter_progress(progress: SearchFilterProgress) -> str:
    target = format_search_target_label(
        account_label=progress.account_label,
        folder_label=progress.folder_label,
    )
    if target:
        return f"Searching {target}…"
    return "Searching…"


def search_filter_progress_fraction(progress: SearchFilterProgress) -> float:
    """Return 0.0–1.0 progress for search UI bars."""
    if (
        progress.folders_total is not None
        and progress.folders_total > 0
        and progress.folders_done is not None
    ):
        if progress.message_count > 0:
            within_folder = progress.scanned / progress.message_count
        else:
            within_folder = 1.0
        completed = progress.folders_done - 1 + within_folder
        return min(1.0, completed / progress.folders_total)
    if progress.message_count > 0:
        return progress.scanned / progress.message_count
    return 0.0

# Optional whitespace after ":" so "subject: Auburn" works like "subject:Auburn".
_QUERY_PATTERN = re.compile(
    r"""
    \b(?P<boolean>is|has):\s*(?P<negated>!)?(?P<prop>read|flagged|attachment)\b
    |
    \b(?P<header>from|to|subject|cc|body):\s*
    (?:
        "(?P<quoted>[^"]*)"
        |
        (?P<unquoted>[^\s]+(?:\s+(?!(?:from|to|subject|cc|body|is|has):)[^\s]+)*)
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_HEADER_FIELD_NAMES = {
    "from": "From",
    "to": "To",
    "subject": "Subject",
    "cc": "Cc",
}

_TEXT_HEADER_FIELDS = ("Subject", "From", "To", "Cc")


@dataclass(frozen=True)
class SearchTerm:
    field: str
    value: str | None = None
    negated: bool = False


@dataclass(frozen=True)
class MessageSearchQuery:
    terms: tuple[SearchTerm, ...]


def _tokenize_free_text(text: str) -> list[str]:
    try:
        return [token for token in shlex.split(text, posix=True) if token]
    except ValueError:
        return re.findall(r'"[^"]*"|\S+', text)


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return token[1:-1]
    return token


def parse_search_query(raw: str) -> MessageSearchQuery | None:
    """Parse a search string. Bare words match subject/from/to/cc/body; prefixes narrow fields."""
    text = raw.strip()
    if not text:
        return None

    terms: list[SearchTerm] = []
    spans: list[tuple[int, int]] = []

    for match in _QUERY_PATTERN.finditer(text):
        boolean = match.group("boolean")
        if boolean is not None:
            prop = match.group("prop")
            if prop is None:
                continue
            negated = match.group("negated") is not None
            terms.append(SearchTerm(field=prop.lower(), negated=negated))
            spans.append(match.span())
            continue

        header = match.group("header")
        if header is None:
            continue
        value = match.group("quoted")
        if value is None:
            value = match.group("unquoted")
        value = (value or "").strip()
        if not value:
            continue
        terms.append(SearchTerm(field=header.lower(), value=value))
        spans.append(match.span())

    remainder_parts: list[str] = []
    last = 0
    for start, end in sorted(spans):
        if start > last:
            remainder_parts.append(text[last:start])
        last = max(last, end)
    if last < len(text):
        remainder_parts.append(text[last:])
    remainder = " ".join(part.strip() for part in remainder_parts if part.strip())

    for token in _tokenize_free_text(remainder):
        value = _strip_quotes(token).strip()
        if value:
            terms.append(SearchTerm(field="text", value=value))

    if not terms:
        return None
    return MessageSearchQuery(terms=tuple(terms))


def _sexp_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _boolean_term_to_sexp(term: SearchTerm) -> str:
    flag_name = {
        "read": "seen",
        "flagged": "flagged",
        "attachment": "attachments",
    }[term.field]
    flag_expr = f'(system-flag {_sexp_string(flag_name)})'
    if term.negated:
        return f"(not {flag_expr})"
    return flag_expr


def _header_term_to_sexp(header: str, value: str) -> str:
    return f"(header-contains {_sexp_string(header)} {_sexp_string(value)})"


def _text_term_to_sexp(value: str, *, part: str = "all") -> str:
    clauses = [
        _header_term_to_sexp(header, value) for header in _TEXT_HEADER_FIELDS
    ]
    if part != "header":
        clauses.append(f"(body-contains {_sexp_string(value)})")
    if part == "body":
        clauses = [f"(body-contains {_sexp_string(value)})"]
    if len(clauses) == 1:
        return clauses[0]
    return f'(or {" ".join(clauses)})'


def _body_term_to_sexp(value: str) -> str:
    return f"(body-contains {_sexp_string(value)})"


def _term_to_sexp(term: SearchTerm, *, part: str = "all") -> str | None:
    if term.field in ("read", "flagged", "attachment"):
        return _boolean_term_to_sexp(term)
    if term.field == "text":
        assert term.value is not None
        return _text_term_to_sexp(term.value, part=part)
    if term.field == "body":
        if part == "header":
            return None
        assert term.value is not None
        return _body_term_to_sexp(term.value)
    assert term.value is not None
    header = _HEADER_FIELD_NAMES[term.field]
    return _header_term_to_sexp(header, term.value)


def query_to_sexp(query: MessageSearchQuery) -> str:
    """Compile a Post search query to a Camel folder search S-expression."""
    clauses = [clause for term in query.terms if (clause := _term_to_sexp(term))]
    if not clauses:
        # StoreSearch (EDS ≥ 3.58) requires one arg; #t also works on classic Camel (#277).
        return "(match-all #t)"
    if len(clauses) == 1:
        inner = clauses[0]
    else:
        inner = f'(and {" ".join(clauses)})'
    return f"(match-all {inner})"


def query_to_sexp_part(query: MessageSearchQuery, part: str) -> str | None:
    """Header pass or body pass of ``query``.

    A free-text term is an OR of headers and body. Searching those as one
    Camel expression drops the header hits when the body scan fails or runs
    until the helper times out. Other terms stay in both passes so
    ``is:unread word`` still means unread and the word.
    """
    if part == "all":
        return query_to_sexp(query)
    if part == "body" and not query_requires_body_scan(query):
        return None
    clauses = [
        clause
        for term in query.terms
        if (clause := _term_to_sexp(term, part=part))
    ]
    if not clauses:
        return None
    if len(clauses) == 1:
        inner = clauses[0]
    else:
        inner = f'(and {" ".join(clauses)})'
    return f"(match-all {inner})"


def query_requires_body_scan(query: MessageSearchQuery) -> bool:
    """True when matching needs cached message body text."""
    return any(term.field in ("body", "text") for term in query.terms)


def _header_field(message: dict, field: str) -> str:
    if field == "Subject":
        return str(message.get("subject") or "")
    if field == "From":
        return str(message.get("from") or "")
    if field == "To":
        return str(message.get("to") or "")
    if field == "Cc":
        return str(message.get("cc") or "")
    return ""


def _contains_insensitive(haystack: str, needle: str) -> bool:
    return needle.casefold() in haystack.casefold()


def _message_matches_term(
    message: dict,
    term: SearchTerm,
    *,
    body_text: str | None = None,
) -> bool:
    flags = message.get("flags") or {}
    if term.field == "read":
        seen = bool(flags.get("seen", False))
        return seen if not term.negated else not seen
    if term.field == "flagged":
        flagged = bool(flags.get("flagged", False))
        return flagged if not term.negated else not flagged
    if term.field == "attachment":
        has_attachment = bool(flags.get("attachments", False))
        return has_attachment if not term.negated else not has_attachment

    assert term.value is not None
    if term.field == "body":
        body = body_text or ""
        return _contains_insensitive(body, term.value)
    if term.field == "text":
        if any(
            _contains_insensitive(_header_field(message, header), term.value)
            for header in _TEXT_HEADER_FIELDS
        ):
            return True
        body = body_text or ""
        return _contains_insensitive(body, term.value)
    if term.field in _HEADER_FIELD_NAMES:
        header = _HEADER_FIELD_NAMES[term.field]
        return _contains_insensitive(_header_field(message, header), term.value)
    return False


def filter_messages_by_query(
    messages: list[dict],
    query: MessageSearchQuery,
    *,
    body_text_for_uid: Callable[[str], str | None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    should_yield: Callable[[], bool] | None = None,
    cursor: SearchScanCursor | None = None,
    on_progress: SearchProgressCallback | None = None,
    on_matches: SearchMatchCallback | None = None,
    progress_interval: int = SEARCH_FILTER_PROGRESS_INTERVAL,
    match_batch_size: int = SEARCH_MATCH_BATCH_SIZE,
) -> list[dict]:
    """Filter folder index messages locally, checking cancellation between body loads.

    When ``cursor`` and ``should_yield`` are set, scanning can pause mid-folder and
    resume from ``cursor.index`` on a later call.
    """
    if not query.terms:
        return list(messages)

    needs_body = query_requires_body_scan(query)
    matched: list[dict] = []
    pending_batch: list[dict] = []
    message_count = len(messages)

    def flush_matches() -> None:
        if on_matches is not None and pending_batch:
            on_matches(list(pending_batch))
            pending_batch.clear()
    search_trace(
        "filter_messages_begin",
        message_count=message_count,
        term_count=len(query.terms),
        needs_body=needs_body,
    )
    start_index = cursor.index if cursor is not None else 0
    if on_progress is not None and message_count > 0 and start_index == 0:
        on_progress(SearchFilterProgress(0, message_count, 0))
    for index in range(start_index, message_count):
        message = messages[index]
        if is_moved_provisional(message):
            continue
        if is_cancelled is not None and is_cancelled():
            search_trace(
                "filter_messages_cancelled",
                scanned=index,
                message_count=message_count,
            )
            break
        if should_yield is not None and should_yield():
            if cursor is not None:
                cursor.index = index
            flush_matches()
            search_trace(
                "filter_messages_yield",
                scanned=index,
                message_count=message_count,
                matches=len(matched),
            )
            return matched
        if (
            on_progress is not None
            and index > 0
            and (index == 1 or index % progress_interval == 0)
        ):
            on_progress(
                SearchFilterProgress(index, message_count, len(matched))
            )
        if search_debug_enabled() and index > 0 and index % progress_interval == 0:
            search_trace(
                "filter_messages_progress",
                scanned=index,
                message_count=message_count,
                matches=len(matched),
            )
        uid = message.get("uid")
        body_text: str | None = None
        if needs_body and body_text_for_uid is not None and uid:
            body_text = body_text_for_uid(str(uid))
            if is_cancelled is not None and is_cancelled():
                break
            if should_yield is not None and should_yield():
                if cursor is not None:
                    cursor.index = index
                flush_matches()
                search_trace(
                    "filter_messages_yield",
                    scanned=index,
                    message_count=message_count,
                    matches=len(matched),
                )
                return matched
        if all(
            _message_matches_term(message, term, body_text=body_text)
            for term in query.terms
        ):
            matched.append(message)
            pending_batch.append(message)
            if len(matched) == 1 or len(pending_batch) >= match_batch_size:
                flush_matches()
    flush_matches()
    if cursor is not None:
        cursor.index = message_count
    if on_progress is not None and message_count > 0:
        on_progress(
            SearchFilterProgress(message_count, message_count, len(matched))
        )
    search_trace(
        "filter_messages_done",
        scanned=message_count,
        matches=len(matched),
    )
    return matched
