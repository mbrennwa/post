# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Known special-folder roles in this process, so name-only checks can use them (#568).

Many checks receive only a folder name (``is_heavy_folder_name`` and others)
and used to match English names only. A translated folder such as
``Papierkorb`` was then an ordinary folder there, even when the server marks it
as Trash. This registry keeps the role of each folder Post has seen:

- from each folder tree ``MailService.list_folders`` returns (roles already
  resolved from the account settings, Camel's flags and the server, #564), and
- from the server roles saved on disk (``folder_role_cache``), which covers a
  process (e.g. an account helper) that has not listed folders yet.

Lookups are by account when the caller knows it. Without an account, a role
counts unless known accounts give that folder name different roles.

Name checks stay as they were: a known role adds to them, it does not take a
name match away (#568).
"""

from __future__ import annotations

import threading

from . import folder_role_cache

TYPE_MASK = 64512  # Camel.FOLDER_TYPE_MASK
TYPE_INBOX = 1024
TYPE_TRASH = 3072
TYPE_JUNK = 4096
TYPE_SENT = 5120
TYPE_ARCHIVE = 11264
TYPE_DRAFTS = 12288

_ROLE_TYPES = frozenset(
    {TYPE_INBOX, TYPE_TRASH, TYPE_JUNK, TYPE_SENT, TYPE_ARCHIVE, TYPE_DRAFTS}
)

# Camel.FolderInfoFlags (avoid importing Camel here).
_FOLDER_NOSELECT = 1
_FOLDER_VIRTUAL = 32

_lock = threading.Lock()
# account uid -> folder full name -> role, from the last folder tree seen.
_tree_roles: dict[str, dict[str, int]] = {}
# account uid -> folder full name -> role, from the server (disk cache).
_server_roles: dict[str, dict[str, int]] = {}


def _selectable(folder: dict) -> bool:
    name = folder.get("full_name") or ""
    if not name or name.startswith(".#evolution/") or name.startswith(".post/"):
        return False
    flags = int(folder.get("flags") or 0)
    return not flags & (_FOLDER_NOSELECT | _FOLDER_VIRTUAL)


def note_folder_tree(account_uid: str, folders: list[dict]) -> None:
    """Remember the roles in an account's resolved folder tree."""
    if not account_uid or not isinstance(folders, list):
        return
    roles: dict[str, int] = {}
    for folder in folders:
        if not isinstance(folder, dict) or not _selectable(folder):
            continue
        role = int(folder.get("flags") or 0) & TYPE_MASK
        if role in _ROLE_TYPES:
            roles[str(folder["full_name"])] = role
    with _lock:
        _tree_roles[account_uid] = roles


def note_server_roles(account_uid: str, roles: dict[int, str]) -> None:
    """Remember the server's special folders (folder type -> folder name)."""
    if not account_uid:
        return
    by_name = {
        str(name): int(folder_type)
        for folder_type, name in (roles or {}).items()
        if name and int(folder_type) in _ROLE_TYPES
    }
    with _lock:
        _server_roles[account_uid] = by_name


def load_saved_server_roles(account_uid: str) -> None:
    """Load the account's saved server roles unless already known."""
    if not account_uid:
        return
    with _lock:
        if account_uid in _server_roles:
            return
    note_server_roles(account_uid, folder_role_cache.load(account_uid))


def _role_in_account(account_uid: str, folder_name: str) -> int | None:
    """Role for one account; None when this account does not know the folder."""
    tree = _tree_roles.get(account_uid)
    if tree is not None and folder_name in tree:
        return tree[folder_name]
    server = _server_roles.get(account_uid)
    if server is not None and folder_name in server:
        return server[folder_name]
    return None


def role_of(folder_name: str | None, account_uid: str | None = None) -> int:
    """Return the known role of *folder_name* (a Camel TYPE_* value), else 0."""
    if not folder_name:
        return 0
    with _lock:
        if account_uid:
            return _role_in_account(account_uid, folder_name) or 0
        found: set[int] = set()
        for uid in set(_tree_roles) | set(_server_roles):
            role = _role_in_account(uid, folder_name)
            if role:
                found.add(role)
        # Accounts that disagree about a name: do not guess.
        return found.pop() if len(found) == 1 else 0


def has_role(
    folder_name: str | None, roles: frozenset[int] | set[int], account_uid: str | None = None
) -> bool:
    return role_of(folder_name, account_uid) in roles


def forget_account(account_uid: str) -> None:
    with _lock:
        _tree_roles.pop(account_uid, None)
        _server_roles.pop(account_uid, None)


def reset_for_tests() -> None:
    with _lock:
        _tree_roles.clear()
        _server_roles.clear()
