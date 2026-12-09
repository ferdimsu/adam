"""Files the person sends for the handed-over page, kept only while a page can use them.

A site that asks for a document gets it from the person's own device: the file
travels to this machine, is written to a private temporary folder, and Chrome
is pointed at it. Chrome reads it from there when the page sends it on, which
is often after the person has finished: they pick the document, press Done,
and the agent submits the form. So a file a page was given is kept until the
desk says that page has gone, and every other file is deleted the moment the
handoff ends.
"""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

# The largest file a person may send, and how many one file chooser may take.
UPLOAD_LIMIT_BYTES = 25 * 1024 * 1024
UPLOAD_LIMIT_FILES = 10
# The longest a file a page still holds is kept once the handoff has ended.
UPLOAD_KEEP_SECONDS = 30 * 60.0

_NAME_LIMIT = 120
_UNSAFE = re.compile(r"[\x00-\x1f\x7f/\\:]")


class UploadError(Exception):
    """A file that was not accepted; `status` is the HTTP status that says why."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


class Uploads:
    """The temporary files of one handoff."""

    def __init__(self) -> None:
        self._root: Path | None = None
        self._count = 0
        self._closed = False
        # The folders of the files a page was given.
        self._held: set[Path] = set()

    async def receive(self, name: str, chunks: AsyncIterator[bytes]) -> Path:
        """Write one incoming file to disk and return where it is."""
        path = self._new_path(name)
        size = 0
        try:
            with path.open("wb") as file:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > UPLOAD_LIMIT_BYTES:
                        raise UploadError(413, too_large())
                    if self._closed:
                        raise UploadError(410, "This request has ended.")
                    file.write(chunk)
        except BaseException:
            _remove(path.parent)
            raise
        if self._closed:
            # The folder went away while the last bytes arrived; leave nothing new behind.
            _remove(path.parent)
            raise UploadError(410, "This request has ended.")
        return path

    def keep(self, files: Iterable[Path]) -> bool:
        """Note that a page was given these files, so they outlive the handoff until dropped.

        False if they are no longer there to keep: the handoff ended first.
        """
        folders = {file.parent for file in files if file.is_file()}
        self._held |= folders
        return bool(folders)

    def drop(self, files: Iterable[Path]) -> None:
        """Delete files whose page has gone."""
        for file in files:
            self._held.discard(file.parent)
            _remove(file.parent)
        self._tidy()

    def end(self) -> None:
        """Take no more files, and delete those no page was given."""
        self._closed = True
        if self._root is not None:
            for folder in self._root.iterdir():
                if folder not in self._held:
                    _remove(folder)
        self._tidy()

    def close(self) -> None:
        """Delete every file received; nothing can be received afterwards."""
        self._closed = True
        self._held.clear()
        self._tidy()

    def _tidy(self) -> None:
        if self._closed and not self._held and self._root is not None:
            _remove(self._root)
            self._root = None

    def _new_path(self, name: str) -> Path:
        if self._closed:
            raise UploadError(410, "This request has ended.")
        if self._root is None:
            # mkdtemp makes the folder readable by this user only.
            self._root = Path(tempfile.mkdtemp(prefix="adam-handoff-"))
        self._count += 1
        # Each file gets a folder of its own, so it keeps the name the site will see.
        folder = self._root / str(self._count)
        folder.mkdir()
        return folder / safe_name(name)


def safe_name(name: str) -> str:
    """A file name with no way out of its folder, close to what the person chose."""
    cleaned = _UNSAFE.sub("_", name).strip().lstrip(".")
    if len(cleaned) > _NAME_LIMIT:
        stem, dot, extension = cleaned.rpartition(".")
        keep = extension[:16] if dot else ""
        cleaned = (stem or cleaned)[: _NAME_LIMIT - len(keep) - 1] + (f".{keep}" if keep else "")
    return cleaned or "file"


def too_large() -> str:
    return f"The file is larger than {UPLOAD_LIMIT_BYTES // (1024 * 1024)} MB."


def _remove(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
