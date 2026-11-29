# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Remember the special folders each account's server reported (#564).

Camel reports the server's markers only while connected; offline it guesses by
folder name. Post saves the connected answer here and reuses it offline.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

_CACHE_VERSION = 1
_CACHE_ROOT = Path.home() / ".cache" / "post" / "folder-roles"


def _cache_path(account_uid: str) -> Path:
    return _CACHE_ROOT / account_uid / "roles.json"


def load(account_uid: str) -> dict[int, str]:
    """Return the saved folder type to folder name map, or an empty one."""
    path = _cache_path(account_uid)
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload["version"] != _CACHE_VERSION:
            return {}
        return {
            int(folder_type): str(name)
            for folder_type, name in payload["roles"].items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        log.debug("Could not read folder roles for %s", account_uid, exc_info=True)
        return {}


def save(account_uid: str, roles: dict[int, str]) -> None:
    path = _cache_path(account_uid)
    payload = {"version": _CACHE_VERSION, "roles": roles}
    # The window and the account helper may both write.
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        log.warning(
            "Could not save folder roles for %s", account_uid, exc_info=True
        )


def cached_account_uids() -> list[str]:
    """Return account uids that have a folder-roles directory on disk."""
    if not _CACHE_ROOT.is_dir():
        return []
    try:
        return [path.name for path in _CACHE_ROOT.iterdir() if path.is_dir()]
    except OSError:
        return []


def invalidate_account(account_uid: str) -> None:
    account_dir = _CACHE_ROOT / account_uid
    if not account_dir.is_dir():
        return
    try:
        shutil.rmtree(account_dir)
    except OSError:
        log.debug(
            "Could not remove folder roles for %s", account_uid, exc_info=True
        )
