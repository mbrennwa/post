# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Find and move Microsoft 365 messages through Graph for move Undo (#592).

Camel's Microsoft 365 UIDs are Graph message ids, and Graph gives a message a
new id when it moves. After a queued Archive has reached the server, Post often
does not know the new ids: Graph does not report them and Post does not refresh
a large Archive to learn them. Undo then finds the messages again by their
received time (plus subject and sender), or by Message-ID when known, and moves
them back with Graph.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
from typing import Any, Callable
from urllib.parse import quote

import gi

gi.require_version("Soup", "3.0")
from gi.repository import GLib, Soup

from post.mail.graph_folder_counts import graph_well_known_folder_id

log = logging.getLogger(__name__)

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_TIMEOUT_SECONDS = 30
_SELECT = "id,subject,from,receivedDateTime,internetMessageId"


class GraphRequestError(RuntimeError):
    """A Graph call failed (HTTP status or transport error)."""


# (method, url, json_body) -> parsed JSON payload. Replaced in tests.
GraphSender = Callable[[str, str, "dict[str, Any] | None"], "dict[str, Any]"]


def make_graph_sender(access_token: str) -> GraphSender:
    """Return a blocking JSON sender bound to ``access_token``."""
    session = Soup.Session()
    session.set_timeout(_TIMEOUT_SECONDS)

    def send(method: str, url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        if not url.startswith("http"):
            url = _GRAPH_BASE + url
        message = Soup.Message.new(method, url)
        if message is None:
            raise GraphRequestError(f"Invalid Graph URL: {url}")
        headers = message.get_request_headers()
        headers.append("Authorization", f"Bearer {access_token}")
        headers.append("Accept", "application/json")
        if body is not None:
            data = GLib.Bytes.new(json.dumps(body).encode("utf-8"))
            message.set_request_body_from_bytes("application/json", data)
        try:
            raw = session.send_and_read(message, None)
        except GLib.Error as exc:
            raise GraphRequestError(f"Graph request failed: {exc.message}") from exc
        status = int(message.get_status())
        payload: dict[str, Any] = {}
        data_bytes = bytes(raw.get_data() or b"")
        if data_bytes:
            try:
                decoded = json.loads(data_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = {}
            if isinstance(decoded, dict):
                payload = decoded
        if status < 200 or status >= 300:
            error = payload.get("error") if isinstance(payload, dict) else None
            detail = ""
            if isinstance(error, dict):
                detail = str(error.get("code") or error.get("message") or "")
            raise GraphRequestError(f"Graph HTTP {status} {detail}".strip())
        return payload

    return send


def _odata_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def resolve_folder_id(send: GraphSender, folder_path: str) -> str:
    """Return the Graph mailFolder id for a Camel M365 folder path.

    Camel names Microsoft 365 folders by display name, ``/``-separated.
    Top-level well-known folders (Inbox, Archive, …) resolve directly.
    """
    parts = [part for part in folder_path.split("/") if part]
    if not parts:
        raise GraphRequestError("Empty folder path")
    if len(parts) == 1:
        well_known = graph_well_known_folder_id(parts[0])
        if well_known is not None:
            payload = send("GET", f"/me/mailFolders/{well_known}?$select=id", None)
            folder_id = payload.get("id")
            if isinstance(folder_id, str) and folder_id:
                return folder_id
    parent_url = "/me/mailFolders"
    folder_id = ""
    for part in parts:
        url = (
            f"{parent_url}?$select=id,displayName&$top=100&$filter="
            + quote(f"displayName eq {_odata_string(part)}", safe="")
        )
        payload = send("GET", url, None)
        match = next(
            (
                item
                for item in payload.get("value") or []
                if isinstance(item, dict)
                and str(item.get("displayName") or "").casefold() == part.casefold()
                and item.get("id")
            ),
            None,
        )
        if match is None:
            raise GraphRequestError(f"Folder not found on server: {folder_path}")
        folder_id = str(match["id"])
        parent_url = f"/me/mailFolders/{quote(folder_id, safe='')}/childFolders"
    return folder_id


def _graph_time(unix: float) -> str:
    stamp = _dt.datetime.fromtimestamp(int(unix), _dt.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _address_of(text: str) -> str:
    """Return the lower-case address from ``Name <addr>`` or a bare address."""
    value = (text or "").strip()
    if "<" in value and ">" in value:
        value = value[value.rfind("<") + 1 : value.rfind(">")]
    return value.strip().lower()


def _candidate_matches(row: dict[str, Any], item: dict[str, Any]) -> bool:
    subject = str(row.get("subject") or "")
    item_subject = str(item.get("subject") or "")
    # Rows show "(no subject)" for an empty subject.
    if subject and subject != "(no subject)" and subject != item_subject:
        return False
    sender = _address_of(str(row.get("from") or ""))
    item_sender = str(
        ((item.get("from") or {}).get("emailAddress") or {}).get("address") or ""
    ).lower()
    if sender and item_sender and sender != item_sender:
        return False
    return True


def find_messages(
    send: GraphSender,
    folder_id: str,
    rows: list[dict[str, Any]],
) -> dict[int, str]:
    """Map row index → Graph message id of that message in ``folder_id``.

    Each Graph id is used at most once, so duplicates (same time, subject and
    sender) map to distinct messages. Rows that are not found are left out.
    """
    found: dict[int, str] = {}
    used: set[str] = set()
    base = f"/me/mailFolders/{quote(folder_id, safe='')}/messages"
    for offset, row in enumerate(rows):
        message_id = str(row.get("message_id") or "").strip()
        sort_date = row.get("sort_date") or 0
        if message_id:
            expression = f"internetMessageId eq {_odata_string(message_id)}"
        elif isinstance(sort_date, (int, float)) and sort_date > 0:
            # Graph keeps sub-second precision; ``eq`` on whole seconds never
            # matches, so match the one-second window Camel's time falls in.
            expression = (
                f"receivedDateTime ge {_graph_time(sort_date)} "
                f"and receivedDateTime lt {_graph_time(int(sort_date) + 1)}"
            )
        else:
            continue
        url = (
            f"{base}?$select={_SELECT}&$top=50&$filter="
            + quote(expression, safe="")
        )
        try:
            payload = send("GET", url, None)
        except GraphRequestError:
            log.warning("Graph lookup failed for a moved message", exc_info=True)
            continue
        for item in payload.get("value") or []:
            if not isinstance(item, dict):
                continue
            graph_id = str(item.get("id") or "")
            if not graph_id or graph_id in used:
                continue
            if not message_id and not _candidate_matches(row, item):
                continue
            found[offset] = graph_id
            used.add(graph_id)
            break
    return found


def move_message(send: GraphSender, message_id: str, destination_id: str) -> str:
    """Move one message; return its new Graph id."""
    payload = send(
        "POST",
        f"/me/messages/{quote(message_id, safe='')}/move",
        {"destinationId": destination_id},
    )
    new_id = payload.get("id")
    if not isinstance(new_id, str) or not new_id:
        raise GraphRequestError("Graph move returned no message id")
    return new_id
