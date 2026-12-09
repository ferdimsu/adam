"""The record of requests for a person, for programs other than the daemon.

The desk writes every request to `requests.jsonl` in the daemon's state folder,
one line of JSON when it is made and one when it ends, for `adam requests`,
other programs on the same machine and the operator's notify command:

    {"event": "opened", "id": "1a2b3c4d", "at": "2030-01-01T10:15:02+00:00", ...}
    {"event": "ended", "id": "1a2b3c4d", "at": "2030-01-01T10:19:40+00:00",
     "outcome": "done"}

A request's link is the credential for its tab, so the file is its owner's
alone (0600) and holds nothing else of value, not the person's note. Writing
never fails a request.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .desk import Handoff

_log = logging.getLogger(__name__)

OLD_SUFFIX = ".1"
LIMIT_BYTES = 1024 * 1024
INSTRUCTIONS_LIMIT_CHARS = 4000
# How long the notify command may take for one line before it is stopped.
NOTIFY_SECONDS = 30.0
# Lines waiting for the notify command; past this many, new ones are dropped.
NOTIFY_QUEUE = 100
# How long a daemon that stops waits for the notify command to finish its lines.
CLOSE_SECONDS = 5.0
_ERROR_CHARS = 300


class Record:
    """Appends a line for each request as it is made and as it ends, and tells the command."""

    def __init__(
        self,
        path: Path,
        *,
        command: Sequence[str] = (),
        command_seconds: float = NOTIFY_SECONDS,
        limit_bytes: int = LIMIT_BYTES,
    ) -> None:
        self.path = path
        self._limit_bytes = limit_bytes
        # The line of each request that is open, by its id, to carry over into a new file.
        self._open: dict[str, str] = {}
        # The file was moved aside and the new one does not yet hold the open requests.
        self._carry = False
        self._failing = False
        self._notifier = (
            _Notifier(tuple(command), command_seconds, path.parent) if command else None
        )

    def opened(self, handoff: Handoff, link: str) -> None:
        """Record a request that was just made. Never raises."""
        instructions = handoff.instructions
        if len(instructions) > INSTRUCTIONS_LIMIT_CHARS:
            instructions = instructions[: INSTRUCTIONS_LIMIT_CHARS - 1] + "…"
        line = self._add(
            lambda: {
                "event": "opened",
                "id": handoff.reference,
                "at": _time(handoff.created_at),
                "kind": handoff.kind,
                "instructions": instructions,
                "link": link,
                "expires": _time(handoff.expires_at),
                "profile": handoff.profile,
                "tab": handoff.tab,
            }
        )
        if line is not None:
            self._open[handoff.reference] = line

    def ended(self, handoff: Handoff, at: float) -> None:
        """Record how a request ended, `at` this time. Never raises."""
        self._open.pop(handoff.reference, None)
        self._add(
            lambda: {
                "event": "ended",
                "id": handoff.reference,
                "at": _time(at),
                "outcome": handoff.status,
            }
        )

    def close(self, seconds: float = CLOSE_SECONDS) -> None:
        """Give the notify command up to `seconds` to finish the lines it still has."""
        if self._notifier is not None:
            self._notifier.close(seconds)

    def _add(self, fields: Callable[[], dict[str, Any]]) -> str | None:
        """Write the line of these fields and hand it to the command; the line, if it was made."""
        line: str | None = None
        try:
            # ASCII, so no character of the agent's ends a line for a reader that
            # splits on more than "\n" (U+2028), and a lone surrogate is written too.
            line = json.dumps(fields(), ensure_ascii=True) + "\n"
            self._write(line)
        except Exception as error:  # noqa: BLE001 - the record must never fail a request
            if not self._failing:
                _log.warning(
                    "adam: the record of requests for a person, %s, cannot be written (%s); "
                    "further failures are not reported until it can.",
                    self.path,
                    error,
                )
            self._failing = True
        else:
            self._failing = False
        if line is not None and self._notifier is not None:
            try:
                self._notifier.send(line)
            except Exception as error:  # noqa: BLE001 - nor may the command
                _log.warning("adam: the [handoff] notify command was not run: %s", error)
        return line

    def _write(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = line.encode()
        # Made before the file is moved, so that nothing can fail between the two.
        carried = "".join(self._open.values()).encode()
        try:
            size = os.lstat(self.path).st_size
        except FileNotFoundError:
            size = 0
        if size and size + len(data) > self._limit_bytes:
            os.replace(self.path, old_path(self.path))
            self._carry = True
        if self._carry:
            # Until a write gets through, the new file is empty: the next line
            # carries the open requests into it, or they would be lost with
            # the next move.
            data = carried + data
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        descriptor = os.open(self.path, flags, 0o600)
        try:
            # A file made some other way is made the owner's alone before a link goes in.
            os.fchmod(descriptor, 0o600)
            start = os.fstat(descriptor).st_size
            view = memoryview(data)
            try:
                while view:
                    view = view[os.write(descriptor, view) :]
            except BaseException:
                # Part of a line, without its newline, would join the next one
                # into a line no reader can read: take it back.
                with contextlib.suppress(OSError):
                    os.ftruncate(descriptor, start)
                raise
        finally:
            os.close(descriptor)
        self._carry = False


class _Notifier:
    """Runs the operator's command with each line, one at a time, apart from the requests.

    A thread of its own runs the command, so that neither the tool call nor
    the event loop waits for it. It runs in `folder`, the record's own, not
    where the daemon was started: that may be a folder the agent writes, from
    which a command such as `python3 -m notify` would import.
    """

    def __init__(self, command: tuple[str, ...], seconds: float, folder: Path) -> None:
        self._command = command
        self._seconds = seconds
        self._folder = folder
        self._lines: queue.Queue[str | None] = queue.Queue(NOTIFY_QUEUE)
        self._thread: threading.Thread | None = None
        self._running: subprocess.Popen[bytes] | None = None
        self._failing = False
        self._dropping = False

    def send(self, line: str) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, name="adam-notify", daemon=True)
            self._thread.start()
        try:
            self._lines.put_nowait(line)
        except queue.Full:
            if not self._dropping:
                _log.warning(
                    "adam: the [handoff] notify command is %d lines behind; it is not given "
                    "the newest until it catches up.",
                    NOTIFY_QUEUE,
                )
            self._dropping = True
        else:
            self._dropping = False

    def close(self, seconds: float) -> None:
        thread = self._thread
        if thread is None:
            return
        try:
            self._lines.put(None, timeout=seconds)
        except queue.Full:
            pass
        thread.join(seconds)
        running = self._running
        if thread.is_alive() and running is not None and running.returncode is None:
            # Only the signal: the worker thread, waiting for this process,
            # reaps it. A second wait on it from this thread would race that one.
            _kill(running)

    def _work(self) -> None:
        while (line := self._lines.get()) is not None:
            try:
                problem = self._run(line)
            except Exception as error:  # noqa: BLE001 - one line must not end the notifying
                problem = f"failed ({type(error).__name__}: {error})"
            if problem is None:
                self._failing = False
                continue
            if not self._failing:
                _log.warning(
                    "adam: the [handoff] notify command %s %s; further failures are not "
                    "reported until it works again.",
                    shlex.join(self._command),
                    problem,
                )
            self._failing = True

    def _run(self, line: str) -> str | None:
        """Run the command with `line` on its input; what went wrong, or None."""
        # Where the record's folder cannot be had, the root: as neutral, and
        # the line still reaches the person, the one way left that it can.
        folder = self._folder if self._folder.is_dir() else Path("/")
        with tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(
                    self._command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    # A file, not a pipe: a program the command leaves running in
                    # the background would keep a pipe, and the command, open.
                    stderr=errors,
                    cwd=folder,
                    # Its own process group: the daemon's terminal does not signal it,
                    # and stopping it stops whatever it started.
                    start_new_session=True,
                )
            except OSError as error:
                return f"could not be started ({error})"
            self._running = process
            try:
                process.communicate(line.encode(), timeout=self._seconds)
            except subprocess.TimeoutExpired:
                _kill(process)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
                return f"did not finish within {self._seconds:g} seconds and was stopped"
            finally:
                self._running = None
            if process.returncode == 0:
                return None
            errors.seek(max(0, os.fstat(errors.fileno()).st_size - 4 * _ERROR_CHARS))
            said = errors.read().decode(errors="replace").strip().splitlines()
        tail = f": {said[-1][:_ERROR_CHARS]}" if said else ""
        return f"ended with exit status {process.returncode}{tail}"


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Stop the process and whatever it started, its process group."""
    with contextlib.suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)


def _time(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat(timespec="seconds")


def old_path(path: Path) -> Path:
    """Where the record is moved once it is full."""
    return path.with_name(path.name + OLD_SUFFIX)


# Reading the record.


@dataclass(frozen=True)
class Request:
    """A request for a person, as the record has it."""

    id: str
    kind: str
    instructions: str
    link: str
    opened_at: datetime
    expires_at: datetime
    profile: str | None
    tab: str | None
    # The line it was opened with, as it is in the file.
    line: str
    outcome: str | None = None
    ended_at: datetime | None = None

    def is_open(self, now: datetime) -> bool:
        """Whether it is open: not ended, and not past its time.

        A daemon that was killed wrote no end for the requests it had open,
        and a new one has none of them; their time tells that they are over.
        """
        return self.outcome is None and self.expires_at > now


def read_lines(path: Path, *, old: bool = True) -> list[str]:
    """Every whole line of the record, oldest first: the moved-away file's, then the file's.

    A line that is there twice, as the line of an open request is when it is
    carried into a new file, is given once. With `old` false, only `path` is read.
    """
    seen: set[str] = set()
    lines: list[str] = []
    for file in (old_path(path), path) if old else (path,):
        try:
            with file.open("rb") as handle:
                data = handle.read()
        except FileNotFoundError:
            continue
        for line in _whole_lines(data):
            if line not in seen:
                seen.add(line)
                lines.append(line)
    return lines


def parse(line: str) -> dict[str, Any] | None:
    """A line's fields, or None for one that is not an object of JSON."""
    try:
        fields = json.loads(line)
    except json.JSONDecodeError:
        return None
    return cast(dict[str, Any], fields) if isinstance(fields, dict) else None


def requests(lines: Sequence[str]) -> list[Request]:
    """The requests the lines tell of, by when they were made."""
    found: dict[str, Request] = {}
    for line in lines:
        fields = parse(line)
        if fields is None or not isinstance(reference := fields.get("id"), str):
            continue
        if fields.get("event") == "opened" and reference not in found:
            request = _request(reference, fields, line)
            if request is not None:
                found[reference] = request
        elif fields.get("event") == "ended" and (request := found.get(reference)) is not None:
            outcome, at = fields.get("outcome"), _when(fields.get("at"))
            if isinstance(outcome, str) and at is not None:
                found[reference] = replace(request, outcome=outcome, ended_at=at)
    return sorted(found.values(), key=lambda request: request.opened_at)


def _request(reference: str, fields: dict[str, Any], line: str) -> Request | None:
    opened, expires = _when(fields.get("at")), _when(fields.get("expires"))
    texts = [fields.get(key) for key in ("kind", "instructions", "link")]
    places = [fields.get(key) for key in ("profile", "tab")]
    if opened is None or expires is None:
        return None
    kind, instructions, link = (text if isinstance(text, str) else "" for text in texts)
    profile, tab = (place if isinstance(place, str) else None for place in places)
    return Request(reference, kind, instructions, link, opened, expires, profile, tab, line)


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _whole_lines(data: bytes) -> Iterator[str]:
    """The lines that end in a newline: one still being written is left for later.

    Split on "\\n" alone, as the record is written: `splitlines` would also
    split on characters such as U+2028, which a record written before its
    lines were ASCII may hold inside the agent's instructions.
    """
    end = data.rfind(b"\n")
    if end < 0:
        return
    for line in data[:end].split(b"\n"):
        if line.strip():
            yield line.decode(errors="replace") + "\n"


class Follower:
    """Reads the record, then gives the lines appended to it as they come.

    The record may be moved to its old name meanwhile; what was added to it
    before that is read from there. A request's opened line that is carried
    into the new file is not given again.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file: tuple[int, int] | None = None
        self._offset = 0
        # The requests whose opened line was given and whose end was not.
        self._open: set[str] = set()

    def start(self) -> list[str]:
        """Every whole line of the record so far, oldest first, as `read_lines` gives them."""
        # The file is moved aside now and then, and may be while the old one
        # is read. So which file is current is noted first, and the follower
        # begins at its start: should it be moved meanwhile, `new_lines` reads
        # it from where it was moved to, as it does any file moved while
        # followed, and what is read twice is given once (`seen`).
        before = self._identity()
        lines = read_lines(old_path(self._path), old=False)
        self._file, self._offset = before, 0
        seen = set(lines)
        for line in lines:
            self._note(line)
        # What is in the file now; new_lines leaves out what was carried over.
        return lines + [line for line in self.new_lines() if line not in seen]

    def new_lines(self) -> list[str]:
        """The whole lines appended since the last call."""
        found: list[str] = []
        try:
            status = os.stat(self._path)
        except FileNotFoundError:
            return found
        identity = (status.st_dev, status.st_ino)
        if self._file is not None and identity != self._file:
            # Moved away: what was added to it before that is in the old file.
            found += self._read_old()
            self._file, self._offset = None, 0
        if self._file is None:
            self._file, self._offset = identity, 0
        if status.st_size < self._offset:
            self._offset = 0
        found += self._read(self._path)
        return [line for line in found if self._note(line)]

    def _identity(self) -> tuple[int, int] | None:
        """Which file is the record now, or None while there is none."""
        try:
            status = os.stat(self._path)
        except FileNotFoundError:
            return None
        return status.st_dev, status.st_ino

    def lines(self, *, poll_seconds: float = 0.5) -> Iterator[str]:
        """Every line appended from now on, as it comes; it does not end."""
        while True:
            yield from self.new_lines()
            time.sleep(poll_seconds)

    def _note(self, line: str) -> bool:
        """Keep track of the open requests; whether the line is news."""
        fields = parse(line) or {}
        reference = fields.get("id")
        if not isinstance(reference, str):
            return True
        if fields.get("event") == "opened":
            if reference in self._open:
                return False
            self._open.add(reference)
        elif fields.get("event") == "ended":
            self._open.discard(reference)
        return True

    def _read_old(self) -> list[str]:
        old = old_path(self._path)
        try:
            status = os.stat(old)
        except FileNotFoundError:
            return []
        if (status.st_dev, status.st_ino) != self._file:
            return []
        return self._read(old)

    def _read(self, path: Path) -> list[str]:
        try:
            with path.open("rb") as handle:
                handle.seek(self._offset)
                data = handle.read()
        except FileNotFoundError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self._offset += end + 1
        return list(_whole_lines(data[: end + 1]))
