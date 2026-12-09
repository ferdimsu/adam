"""Workspace files on their way into a page.

The agent names files in its workspace, and Chrome reads a file only when the
page sends it on, which can be much later. In between, the agent could swap
the file, or a folder above it, for a link to something outside the workspace:
its own sandbox keeps it from reading that, but the daemon and Chrome can. So
a page is never pointed at the workspace. It is given a copy, read through a
file handle that was checked to lie inside the workspace after it was opened,
and kept in a folder the sandboxed agent cannot write to.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

from .handoff.uploads import safe_name

# The largest file the agent may give a page.
UPLOAD_LIMIT_BYTES = 100 * 1024 * 1024
# How long a copy is kept for the page to send on.
KEEP_SECONDS = 6 * 60 * 60.0

_CHUNK = 1024 * 1024


class Outbox:
    """Copies of the workspace files that pages were given."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace.resolve()
        self._root: Path | None = None
        self._count = 0

    def take(self, names: list[str]) -> list[str]:
        """Copy the named workspace files and return where the copies are.

        Raises `OSError`, with a message for the agent, for a name that is not
        a file inside the workspace.
        """
        self._forget_old()
        return [str(self._copy(name)) for name in names]

    def close(self) -> None:
        """Delete every copy."""
        if self._root is not None:
            shutil.rmtree(self._root, ignore_errors=True)
            self._root = None

    def _copy(self, name: str) -> Path:
        try:
            real = (self._workspace / name).resolve(strict=True)
        except (OSError, RuntimeError):
            raise OSError(f"{name!r} is not a file in your workspace.") from None
        if not _inside(real, self._workspace):
            raise OSError(
                f"{name!r} is outside your workspace. Only files inside it can be uploaded; "
                "copy the file there first."
            )
        # Not blocking, so that a pipe put there cannot hold the daemon up.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            handle = os.open(real, flags)
        except OSError:
            raise OSError(f"{name!r} could not be opened.") from None
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(f"{name!r} is not a file.")
            if info.st_size > UPLOAD_LIMIT_BYTES:
                raise OSError(
                    f"{name!r} is larger than {UPLOAD_LIMIT_BYTES // (1024 * 1024)} MB."
                )
            # What was opened, not what the name stood for a moment ago.
            if not _inside(_opened(handle, real), self._workspace):
                raise OSError(f"{name!r} is outside your workspace.")
            target = self._new_path(real.name)
            with os.fdopen(handle, "rb", closefd=False) as source, target.open("wb") as copy:
                copied = 0
                while chunk := source.read(_CHUNK):
                    copied += len(chunk)
                    if copied > UPLOAD_LIMIT_BYTES:
                        raise OSError(f"{name!r} grew too large while it was read.")
                    copy.write(chunk)
            return target
        finally:
            os.close(handle)

    def _new_path(self, name: str) -> Path:
        if self._root is None:
            # mkdtemp makes the folder readable and writable by this user only.
            self._root = Path(tempfile.mkdtemp(prefix="adam-upload-")).resolve()
        self._count += 1
        # A folder for each file, so that it keeps the name the site will see.
        folder = self._root / str(self._count)
        folder.mkdir()
        return folder / safe_name(name)

    def _forget_old(self) -> None:
        if self._root is None:
            return
        oldest = time.time() - KEEP_SECONDS
        for folder in self._root.iterdir():
            try:
                if folder.stat().st_mtime < oldest:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass


def _opened(handle: int, asked: Path) -> Path:
    """The real path of an open file, from the system where it can say."""
    try:
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(handle, fcntl.F_GETPATH, b"\0" * 1024)
            return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        if sys.platform.startswith("linux"):
            return Path(os.readlink(f"/proc/self/fd/{handle}"))
    except OSError:
        pass
    # Elsewhere, the next best thing: the name still leads to the file that was opened.
    again = asked.resolve(strict=True)
    if not os.path.samestat(os.fstat(handle), os.stat(again)):
        raise OSError("The file changed while it was being read.")
    return again


def _inside(path: Path, root: Path) -> bool:
    return root in path.parents
