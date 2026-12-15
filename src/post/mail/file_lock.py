# Copyright (C) 2026 mbrennwa
# SPDX-License-Identifier: GPL-3.0-or-later

"""A lock shared by Post's processes for read-modify-write of small state files (#605).

The window and the account helper processes edit the same queue files. Each
edit reads a file, changes it and writes it back, so two processes doing that
at once can lose a change. ``flock`` on a lock file next to the data
serialises them. The lock is reentrant within a process, because ``flock``
on a second file descriptor from the same process would wait for itself.
"""

from __future__ import annotations

import fcntl
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class InterProcessLock:
    def __init__(self, lock_path: Callable[[], str]) -> None:
        # A callable, so tests that move the data directory move the lock too.
        self._lock_path = lock_path
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd: int | None = None

    @contextmanager
    def held(self) -> Iterator[None]:
        with self._thread_lock:
            if self._depth == 0:
                path = self._lock_path()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0 and self._fd is not None:
                    fd, self._fd = self._fd, None
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
