# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""Cross-process lock for one Outbox item (#604).

Flush, retry, send-now, the delay timer, the composer, Delete and Move to
Drafts all work on the same ``outbox/<id>.json``, from the window and from the
account helpers. Whoever works on an item holds its lock. The kernel releases
a ``flock`` when the process ends, so a crash leaves no stale claim.

Locks are never waited for: a caller that finds an item busy skips it or
refuses, so a send in progress cannot stall the window.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
from types import TracebackType

from . import send_queue

log = logging.getLogger(__name__)

OUTBOX_ITEM_BUSY = "This message is being sent or edited."

_ATTEMPTS = 5


def _lock_path(queue_id: str) -> str:
    return os.path.join(send_queue.outbox_dir(), f"{queue_id}.lock")


def _item_path(queue_id: str) -> str:
    return os.path.join(send_queue.outbox_dir(), f"{queue_id}.json")


class OutboxLock:
    """An exclusive hold on one Outbox item. Use :meth:`try_acquire`."""

    def __init__(self, queue_id: str, fd: int) -> None:
        self.queue_id = queue_id
        self._fd: int | None = fd

    @classmethod
    def try_acquire(cls, queue_id: str) -> OutboxLock | None:
        """Return the lock, or None when another holder has the item."""
        os.makedirs(send_queue.outbox_dir(), exist_ok=True)
        path = _lock_path(queue_id)
        for _ in range(_ATTEMPTS):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    return None
                raise
            try:
                same_file = os.stat(path).st_ino == os.fstat(fd).st_ino
            except FileNotFoundError:
                same_file = False
            if same_file:
                return cls(queue_id, fd)
            # The previous holder removed the file after we opened it, so
            # this lock is on a file nobody else will look at. Try again.
            os.close(fd)
        return None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        """Release the lock; remove the lock file if the item is gone."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if not os.path.exists(_item_path(self.queue_id)):
                try:
                    os.unlink(_lock_path(self.queue_id))
                except FileNotFoundError:
                    pass
        finally:
            os.close(fd)

    def __enter__(self) -> OutboxLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        fd = getattr(self, "_fd", None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
