"""Separate SQLite databases and cache cleanup for independent contexts."""

import fcntl
import logging
import os
import re
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .state import RETENTION_SECONDS


SESSION_DIRECTORY = re.compile(r"[0-9a-f]{64}")
LOGGER = logging.getLogger(__name__)


@contextmanager
def session_database(directory: Path, identity: str) -> Iterator[Path]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / identity
    while True:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            # Cleanup can remove this entry before we open it. Opening the
            # directory handles that race and rejects symlinks and files.
            pass
        with locked_directory(path, fcntl.LOCK_SH) as descriptor:
            if descriptor is not None:
                os.utime(descriptor, None)
                yield path / "evidence.sqlite3"
                return


def prune_idle_databases(directory: Path) -> None:
    cutoff = time.time() - RETENTION_SECONDS
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            if SESSION_DIRECTORY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                prune_if_idle(Path(entry.path), cutoff)


def prune_if_idle(path: Path, cutoff: float) -> None:
    try:
        if path.stat(follow_symlinks=False).st_mtime >= cutoff:
            return
        # Never wait for another session's hook. Recheck age under the lock
        # because a hook may have used this database since the scan.
        with locked_directory(path, fcntl.LOCK_EX | fcntl.LOCK_NB) as descriptor:
            if descriptor is not None and os.fstat(descriptor).st_mtime < cutoff:
                shutil.rmtree(path)
    except (BlockingIOError, FileNotFoundError):
        return
    except OSError as exc:
        LOGGER.warning("ReadGuard could not expire session cache %s: %s", path.name, exc)


@contextmanager
def locked_directory(path: Path, mode: int) -> Iterator[int | None]:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    try:
        # Pin the directory through SQLite close so a pruner cannot remove the
        # database or journal under an open connection. SQLite still orders
        # writers within a session. A waiter on an unlinked directory retries
        # with the new inode before it opens SQLite by path.
        fcntl.flock(descriptor, mode)
        try:
            current = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None and os.path.samestat(os.fstat(descriptor), current):
            yield descriptor
        else:
            yield None
    finally:
        os.close(descriptor)
