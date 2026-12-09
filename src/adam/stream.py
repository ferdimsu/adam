"""A streamed loop: the agent loop in its streaming mode for programs, with plain files around it.

Adam starts the loop's streaming mode (`AgentLoop.stream_command`) and stays beside it as a
supervisor, so that other processes in the loop's container can talk to the agent without a
terminal. The files lie in Adam's own folder of the loop's user (`OWN_FOLDER`):

- `inbox/`: one JSON file per message (`say`), named so that names sort in the order said. Each
  moves to `inbox/handed/` when handed over and is removed once the loop has taken it, so a
  message is handed over at least once, not exactly once.
- `interrupts/`: requests to stop the turn that runs (`interrupt`), named as inbox files are.
- `events.jsonl`: every line the loop prints, byte for byte, as `{"n": 17, "at": "...", "event":
  <the loop's line>}`, and the supervisor's own lines (`{"n": ..., "adam": "said", ...}`).

The agent runs as the loop's user and can write all of these: no line in them is the person's word.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, cast

from .terminal import shown
from .wakeups import hold, lock_held, lock_path, locked

INBOX = "inbox"
# Where a message waits, in the inbox, from being handed over until the loop
# has taken it.
HANDED = "handed"
EVENTS = "events.jsonl"
OLD_EVENTS = "events.jsonl.1"
# Requests to stop the turn that runs, one file each (`interrupt`).
INTERRUPTS = "interrupts"
# What a message's id is, as `say` makes it: nanoseconds since 1970, and random.
ID = re.compile(r"[0-9]{20}-[0-9a-f]{6}")
# What an inbox file that cannot be read is renamed with.
BROKEN = ".broken"
# The supervisor's lock (`wakeups.lock_path`).
LOCK = "stream"
# The lock two `adam say --id` take turns under, and how long one waits for it.
SAYING = "saying"
SAYING_SECONDS = 10.0
# The events file is started anew past this size; the loop's partial output
# makes it grow by about a hundred kilobytes for a short turn.
EVENTS_BYTES = 20_000_000
# The longest message, in bytes as UTF-8.
MESSAGE_BYTES = 1_000_000
# The longest inbox file read: a message that long as JSON, where an escape
# takes up to six bytes for one, and room for the rest.
FILE_BYTES = 6 * MESSAGE_BYTES + 4096
# How often the supervisor looks into the inbox.
LOOK_SECONDS = 0.2
# How long a stopped loop is given after its input closed, and then after it
# was told to end, before it is killed. Docker gives a container ten seconds.
CLOSE_SECONDS = 4.0
TERMINATE_SECONDS = 4.0
# How often `follow` looks for more.
FOLLOW_SECONDS = 0.2
# Of which each message's uuid is made, from the name of its file.
MESSAGE_NAMESPACE = uuid.UUID("c0e2d33e-6fda-44f1-b152-32b37aaab2b1")


class StreamError(Exception):
    """A message cannot be kept, or a streamed loop cannot run; the message says why."""


def running(folder: Path) -> bool:
    """Whether a supervisor runs for `folder`."""
    return lock_held(folder, LOCK)


def hold_lock(folder: Path) -> IO[str] | None:
    """The supervisor's lock on `folder`, held while the file returned is open; None where taken."""
    return hold(folder, which=LOCK)


# The inbox.


@dataclass(frozen=True)
class Message:
    """One message in the inbox."""

    id: str
    text: str


def say(folder: Path, text: str, now: datetime | None = None, *, id: str | None = None) -> str:
    """Put `text` into the inbox of `folder` as one message, whole; its id.

    With `id` (`ID`), nothing is kept where a message with that id is known
    already (`known`), and the id is given back all the same, so that a caller
    may say a message again without its being handed over twice. The id given
    back means "kept, or known already", not "delivered".
    """
    if id is not None and not ID.fullmatch(id):
        raise StreamError(
            f"a message's id is 20 digits, a hyphen and 6 lower-case hexadecimal digits, "
            f"such as 01796381199317582085-71a874, not {id!r}; nothing was kept."
        )
    if not text.strip():
        raise StreamError("the message is empty; nothing was kept.")
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        # Bytes that are not UTF-8 in the words or the input given come in as
        # halves of characters, which no line for the loop can hold.
        raise StreamError("the message is not UTF-8 text throughout; nothing was kept.") from None
    if size > MESSAGE_BYTES:
        raise StreamError(f"the message is {size} bytes long; keep it to {MESSAGE_BYTES}.")
    record = {"text": text, "at": _stamp(now or datetime.now(UTC))}
    if id is None:
        id = f"{time.time_ns():020d}-{secrets.token_hex(3)}"
        _keep(folder, id, record, link=False)
        return id
    try:
        with locked(folder, SAYING, SAYING_SECONDS):
            if not known(folder, id):
                _keep(folder, id, record, link=True)
    except TimeoutError:
        raise StreamError(
            f"another `adam say --id` held the lock {lock_path(folder, SAYING)} for "
            f"{SAYING_SECONDS:g} seconds; nothing was kept. Say it again."
        ) from None
    except OSError as error:
        raise StreamError(
            f"cannot take the lock {lock_path(folder, SAYING)} ({error.strerror or error}); "
            "nothing was kept."
        ) from None
    return id


def _keep(folder: Path, id: str, record: dict[str, str], *, link: bool) -> None:
    """Write `record` into the inbox as the file of `id`, whole; with `link`, never in place of one."""
    inbox = folder / INBOX
    try:
        inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Written beside it under a name the supervisor passes over, and moved
        # into place, so the supervisor never reads half of it.
        handle, name = tempfile.mkstemp(dir=inbox, prefix=".say-", suffix=".json")
    except OSError as error:
        raise StreamError(f"cannot keep the message in {inbox} ({error.strerror or error}).") from None
    temporary = Path(name)
    target = inbox / f"{id}.json"
    try:
        with os.fdopen(handle, "w") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")
            file.flush()
            os.fsync(file.fileno())
        if link:
            # Not known: whether gVisor's file system takes this hard link.
            os.link(temporary, target)
        else:
            temporary.replace(target)
    except FileExistsError:
        # Under the lock, after `known` found nothing: not a message of `say`'s.
        raise StreamError(f"{target} appeared meanwhile, not made by `adam say`; nothing was kept.") from None
    except OSError as error:
        raise StreamError(f"cannot keep the message in {inbox} ({error.strerror or error}).") from None
    finally:
        temporary.unlink(missing_ok=True)


def known(folder: Path, id: str) -> bool:
    """Whether a message with `id` waits in the inbox or in `handed/`, or was handed over.

    Looked for in the order a message passes through them. Something other
    than a plain file under its name raises `StreamError`: taking it for a
    message would keep the message silently from the agent.
    """
    name = f"{id}.json"
    for path in (folder / INBOX / name, folder / INBOX / HANDED / name):
        try:
            found = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise StreamError(f"cannot look at {path} ({error.strerror or error}); nothing was kept.") from None
        if not stat.S_ISREG(found.st_mode):
            raise StreamError(f"{path} is not a plain file, so not a message; nothing was kept.")
        return True
    for place in (EVENTS, OLD_EVENTS):
        file = _open_events(folder / place)
        if file is None:
            continue
        with file:
            for line in _backwards(file):
                # Only a line that holds the id is read as JSON.
                record = parse(line) if id in line else None
                if record is not None and record.data.get("adam") == "said" and record.data.get("id") == id:
                    return True
    return False


def interrupt(folder: Path, now: datetime | None = None) -> str:
    """Ask the supervisor of `folder` to stop the turn that runs; the request's id.

    A file of its own in `interrupts/`, named as inbox files are, so that
    the supervisor sends it in the order it was asked among the messages.
    """
    record = {"at": _stamp(now or datetime.now(UTC))}
    place = folder / INTERRUPTS
    id = f"{time.time_ns():020d}-{secrets.token_hex(3)}"
    try:
        place.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=place, prefix=".interrupt-", suffix=".json")
    except OSError as error:
        raise StreamError(f"cannot keep the request in {place} ({error.strerror or error}).") from None
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w") as file:
            file.write(json.dumps(record) + "\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(place / f"{id}.json")
    except OSError as error:
        raise StreamError(f"cannot keep the request in {place} ({error.strerror or error}).") from None
    finally:
        temporary.unlink(missing_ok=True)
    return id


def interrupts(folder: Path) -> list[Path]:
    """The requests to stop a turn that the supervisor has not taken yet, oldest first."""
    try:
        found = [
            path
            for path in (folder / INTERRUPTS).glob("*.json")
            if not path.name.startswith(".")
        ]
    except OSError:
        return []
    return sorted(found, key=lambda path: path.name)


def waiting(folder: Path) -> list[Path]:
    """The messages the loop has not taken, in the order they are handed over.

    First those that were handed over before and not taken (`handed/`, left
    by a supervisor that ended before the loop took them), then the inbox's,
    each oldest first.
    """
    found: list[Path] = []
    for place in (folder / INBOX / HANDED, folder / INBOX):
        try:
            here = [path for path in place.glob("*.json") if not path.name.startswith(".")]
        except OSError:
            continue
        found += sorted(here, key=lambda path: path.name)
    return found


def message_uuid(name: str) -> str:
    """The uuid a message is handed over with, the same each time: made of its file's name."""
    return str(uuid.uuid5(MESSAGE_NAMESPACE, name))


def _open_file(path: Path) -> IO[bytes]:
    """`path` opened for reading where it is a plain file; OSError otherwise.

    The inbox and the events file lie in the folder of the loop's user, which
    the agent can write. So nothing there is waited on (a pipe in a file's
    place would keep the reader waiting for good) and no link is followed
    (one to a device could be read without end).
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "not a plain file")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def read_message(path: Path) -> Message:
    """The message in the inbox file at `path`; ValueError says what is wrong with it."""
    try:
        with _open_file(path) as file:
            content = file.read(FILE_BYTES + 1)
    except OSError as error:
        raise ValueError(f"it cannot be read ({error.strerror or error})") from None
    if len(content) > FILE_BYTES:
        raise ValueError("it is too long")
    try:
        found = json.loads(content)
    # JSONDecodeError and UnicodeDecodeError are ValueErrors; RecursionError
    # comes of nesting deeper than Python reads.
    except (ValueError, RecursionError):
        raise ValueError("it is not JSON") from None
    text = cast(dict[str, Any], found).get("text") if isinstance(found, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise ValueError('it holds no "text"')
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        # Half a character, written as an escape (`\\ud800`): no line for the
        # loop can hold it.
        raise ValueError("its text is not UTF-8 text throughout") from None
    if size > MESSAGE_BYTES:
        raise ValueError("it is too long")
    return Message(id=path.stem, text=text)


# The events file.


@dataclass(frozen=True)
class Record:
    """One line of the events file."""

    n: int
    # The line as stored, without its newline.
    line: str
    data: dict[str, Any]

    @property
    def event(self) -> dict[str, Any] | None:
        """The loop's event, where this line holds one."""
        found = self.data.get("event")
        return cast(dict[str, Any], found) if isinstance(found, dict) else None


def parse(line: str) -> Record | None:
    """A line of the events file; None for one that is not complete or not Adam's."""
    try:
        found = json.loads(line)
    # RecursionError: nested deeper than Python reads, as a line the agent
    # wrote may be.
    except (ValueError, RecursionError):
        return None
    if not isinstance(found, dict):
        return None
    data = cast(dict[str, Any], found)
    number = data.get("n")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    return Record(n=number, line=line, data=data)


def _open_events(path: Path) -> IO[bytes] | None:
    """The events file at `path` for reading (`_open_file`); None where there is none to read."""
    try:
        return _open_file(path)
    except OSError:
        return None


def _complete(file: IO[bytes]) -> Iterator[str]:
    """The complete lines of `file` from where it stands, without their newlines."""
    for raw in file:
        if raw.endswith(b"\n"):
            yield raw[:-1].decode("utf-8", "replace")


def _same_file(one: IO[bytes], other: IO[bytes]) -> bool:
    first, second = os.fstat(one.fileno()), os.fstat(other.fileno())
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _after(lines: Iterable[str], since: int) -> Iterator[Record]:
    """The records among `lines` numbered after `since`, in the order they stand.

    Only `since` is compared with the numbers, not the highest one seen: the
    agent can add a line with a number far ahead, which would hide every
    line after it otherwise.
    """
    for line in lines:
        record = parse(line)
        if record is not None and record.n > since:
            yield record


def _old_records(folder: Path, current: IO[bytes] | None, since: int) -> Iterator[Record]:
    """The records of the file moved aside, unless it is `current`, moved aside since it was opened."""
    old = _open_events(folder / OLD_EVENTS)
    if old is None:
        return
    with old:
        if current is None or not _same_file(old, current):
            yield from _after(_complete(old), since)


def records(folder: Path, since: int = 0) -> Iterator[Record]:
    """The lines kept in `folder`, oldest first, after the one numbered `since`."""
    # The current file is opened first: should it be moved aside meanwhile,
    # it is still read whole through this handle, and not twice.
    current = _open_events(folder / EVENTS)
    try:
        yield from _old_records(folder, current, since)
        if current is not None:
            yield from _after(_complete(current), since)
    finally:
        if current is not None:
            current.close()


def last_number(folder: Path) -> int:
    """The highest running number in the events files; 0 where there is none."""
    for name in (EVENTS, OLD_EVENTS):
        file = _open_events(folder / name)
        if file is None:
            continue
        with file:
            numbers = [record.n for line in _complete(file) if (record := parse(line))]
        if numbers:
            return max(numbers)
    return 0


def newest_loop(folder: Path) -> str | None:
    """The loop the newest `started` line in the events files names; None where there is none.

    Read from the end, so that a long file costs no more than its last lines.
    """
    for name in (EVENTS, OLD_EVENTS):
        file = _open_events(folder / name)
        if file is None:
            continue
        with file:
            for line in _backwards(file):
                record = parse(line)
                loop = record.data.get("loop") if record is not None else None
                if record is not None and record.data.get("adam") == "started" and isinstance(loop, str):
                    return loop
    return None


def _backwards(file: IO[bytes], block: int = 65536) -> Iterator[str]:
    """The complete lines of `file`, last first, without their newlines."""
    end = file.seek(0, os.SEEK_END)
    # The start of the line that ends where the block read last begins; None
    # until the last newline is found: what follows it is not complete.
    left: bytes | None = None
    while end > 0:
        start = max(end - block, 0)
        file.seek(start)
        data = file.read(end - start)
        end = start
        if left is None:
            cut = data.rfind(b"\n")
            if cut < 0:
                continue
            data, left = data[:cut], b""
        pieces = (data + left).split(b"\n")
        # The first piece may be the end of a line that began in the block before.
        left = pieces.pop(0) if end > 0 else b""
        for raw in reversed(pieces):
            if raw:
                yield raw.decode("utf-8", "replace")


class _Tail:
    """The complete lines added to a file, across its being moved aside and started anew."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle: IO[bytes] | None = None
        self.buffer = b""
        self._open()

    def _open(self) -> None:
        self.buffer = b""
        self.handle = _open_events(self.path)

    def _drain(self) -> list[bytes]:
        if self.handle is None:
            return []
        self.buffer += self.handle.read()
        *complete, self.buffer = self.buffer.split(b"\n")
        return complete

    def lines(self) -> list[str]:
        if self.handle is None:
            self._open()
        found = self._drain()
        if self.handle is not None:
            try:
                now = os.stat(self.path)
                held = os.fstat(self.handle.fileno())
                replaced = (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino) or (
                    now.st_size < self.handle.tell()
                )
            except OSError:
                replaced = False
            if replaced:
                # Moved aside: what was added to it after the drain above and
                # before it was moved, then the new one.
                found += self._drain()
                self.handle.close()
                self._open()
                found += self._drain()
        return [raw.decode("utf-8", "replace") for raw in found]

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()


def follow(
    folder: Path,
    since: int = 0,
    *,
    sleep: Callable[[float], None] = time.sleep,
    until: Callable[[], bool] = lambda: False,
) -> Iterator[Record]:
    """The lines kept in `folder` after the one numbered `since`, and those that follow, as they come.

    Runs until `until` says so, which it is asked between looks.
    """
    # The current file is opened first: should it be moved aside meanwhile,
    # what it held is still read through this handle, and not twice.
    tail = _Tail(folder / EVENTS)
    try:
        yield from _old_records(folder, tail.handle, since)
        while True:
            yield from _after(tail.lines(), since)
            if until():
                return
            sleep(FOLLOW_SECONDS)
    finally:
        tail.close()


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Events:
    """The events file of `folder`, written by the supervisor alone, from two threads."""

    def __init__(
        self, folder: Path, log: Callable[[str], None], limit: int = EVENTS_BYTES
    ) -> None:
        self.path = folder / EVENTS
        self.old = folder / OLD_EVENTS
        self.log = log
        self.limit = limit
        self.number = last_number(folder)
        self.lock = threading.Lock()
        # What the last failure to write said, so that one that repeats is said once.
        self.failed = ""
        # Whether the last line was cut short, and the next one must start a line.
        self.unended = False

    def loop_line(self, raw: bytes) -> dict[str, Any] | None:
        """Keep one line the loop printed, without its newline, unchanged; the event it holds."""
        try:
            # Decoded first, so that only UTF-8 is taken as JSON: `json.loads`
            # takes UTF-16 bytes as well, which would not read back from a UTF-8 file.
            found = json.loads(raw.decode())
        # RecursionError: nested deeper than Python reads, as a line the agent
        # put on the loop's output may be.
        except (ValueError, RecursionError):
            found = None
        if isinstance(found, dict) and b"\n" not in raw:
            self._append({}, raw)
            return cast(dict[str, Any], found)
        self._append({"text": raw.decode("utf-8", "replace")}, None)
        return None

    def adam(self, kind: str, **fields: object) -> None:
        """Keep a line of the supervisor's own."""
        self._append({"adam": kind, **fields}, None)

    def _append(self, head: dict[str, object], event: bytes | None) -> None:
        with self.lock:
            self.number += 1
            # In ASCII: the name of an inbox file, or a text in it, may hold half
            # a character, which cannot be written as UTF-8 and is escaped so.
            wrapper = json.dumps({"n": self.number, "at": _stamp(datetime.now(UTC)), **head}).encode()
            line = wrapper + b"\n" if event is None else wrapper[:-1] + b',"event":' + event + b"}\n"
            if self.unended:
                line = b"\n" + line
            try:
                self._rotate(len(line))
                # Not waiting on a pipe in the file's place, not following a link (`_open_file`).
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                descriptor = os.open(self.path, flags, 0o600)
                try:
                    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                        raise OSError(errno.EINVAL, "not a plain file")
                    self._write(descriptor, line)
                finally:
                    os.close(descriptor)
                self.failed = ""
            except OSError as error:
                said = f"cannot write {self.path} ({error.strerror or error}); events are lost"
                if said != self.failed:
                    self.log(said)
                    self.failed = said

    def _write(self, descriptor: int, line: bytes) -> None:
        """Write `line` whole; where a full disk cuts it short, the next line starts a line of its own."""
        written = 0
        try:
            while written < len(line):
                count = os.write(descriptor, line[written:])
                if count <= 0:
                    raise OSError(errno.EIO, "nothing was written")
                written += count
        finally:
            if written:
                self.unended = written < len(line)

    def _rotate(self, adding: int) -> None:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size and size + adding > self.limit:
            self.path.replace(self.old)


# The supervisor.


def _say_on_stderr(line: str) -> None:
    try:
        print(f"adam stream {datetime.now(UTC):%H:%M:%S}: {line}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        # Hung up on (`docker stop` ends the tmux server: EIO), or the reader of
        # its output gone (EPIPE): the supervisor still has its loop to stop and
        # its last line to write, so what it says is dropped from here on, also
        # what is left unwritten, which would fail again at exit.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())
        except (OSError, ValueError):
            pass


class Supervisor:
    """Runs one loop in its streaming mode, hands it the inbox and keeps what it prints."""

    def __init__(
        self,
        folder: Path,
        command: list[str],
        cwd: Path,
        encode: Callable[[str, str], str],
        taken: Callable[[Mapping[str, Any]], str | None],
        *,
        interrupt: Callable[[str], str] | None = None,
        loop: str = "",
        log: Callable[[str], None] = _say_on_stderr,
        events_bytes: int = EVENTS_BYTES,
        look_seconds: float = LOOK_SECONDS,
        close_seconds: float = CLOSE_SECONDS,
        terminate_seconds: float = TERMINATE_SECONDS,
    ) -> None:
        """`encode` makes a message and its uuid one line for the loop's input
        (`AgentLoop.stream_message`); `taken` says which message an event
        says the loop has taken (`AgentLoop.stream_taken`); `interrupt` makes
        a request's id the line that stops the loop's turn
        (`AgentLoop.stream_interrupt`), and raises ValueError, saying why,
        where the loop has none. Without it, no request is sent."""
        self.folder = folder
        self.command = command
        self.cwd = cwd
        self.encode = encode
        self.taken = taken
        self.interrupt = interrupt
        self.loop = loop or Path(command[0]).name
        self.log = log
        self.events_bytes = events_bytes
        self.look_seconds = look_seconds
        self.close_seconds = close_seconds
        self.terminate_seconds = terminate_seconds
        self._stopping = threading.Event()
        # Inbox files not to look at again: broken ones that could not be
        # renamed, and those handed over while this runs.
        self._passed: set[str] = set()
        # The messages handed over while this runs that the loop has not taken
        # yet, by uuid: their files, which the reader removes when the loop
        # says it took them.
        self._untaken: dict[str, Path] = {}
        self._untaken_lock = threading.Lock()

    def stop(self) -> None:
        """Have `run` stop the loop and return; safe from a signal handler and any thread."""
        self._stopping.set()

    def run(self) -> int:
        """Start the loop and serve it until it ends or `stop` is called; its exit status."""
        try:
            (self.folder / INBOX / HANDED).mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise StreamError(
                f"cannot make the inbox {self.folder / INBOX} ({error.strerror or error})."
            ) from None
        events = Events(self.folder, self.log, self.events_bytes)
        # What they were to stop ended with the loop before this one.
        for path in interrupts(self.folder):
            self._not_interrupted(path, "it was asked for before this loop started", events)
        try:
            # A session of its own: a Ctrl+C in the tmux session, or its hang-up,
            # reaches the supervisor alone, which then stops the loop (`_end`).
            process = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as error:
            self.log(f"cannot start {self.loop}: {error.strerror or error}")
            events.adam("ended", status=127, stopped=False)
            return 127
        assert process.stdin is not None and process.stdout is not None
        events.adam("started", loop=self.loop, pid=process.pid)
        self.log(
            f"started {self.loop} (pid {process.pid}). Messages go in with `adam say`, "
            "replies come out with `adam replies --follow`."
        )
        reader = threading.Thread(target=self._read, args=(process.stdout, events), daemon=True)
        reader.start()
        while not self._stopping.is_set() and process.poll() is None:
            if not self._hand_over(process.stdin, events):
                break
            self._stopping.wait(self.look_seconds)
        stopped = self._stopping.is_set()
        if process.poll() is None:
            self._end(process)
        else:
            _close(process.stdin)
        status = process.wait()
        # Background commands of the loop's may hold its output open; give the
        # reader a moment for what is left, not more.
        reader.join(timeout=2)
        if not reader.is_alive():
            _close(process.stdout)
        events.adam("ended", status=status, stopped=stopped)
        why = "after it was stopped" if stopped else "by itself"
        self.log(f"{self.loop} ended {why}, with exit status {status}.")
        return status if status >= 0 else 128 - status

    def _read(self, output: IO[bytes], events: Events) -> None:
        for raw in output:
            line = raw.rstrip(b"\r\n")
            if not line:
                continue
            try:
                event = events.loop_line(line)
                if event is not None:
                    self._took(event)
            except Exception as error:  # noqa: BLE001 - the loop stops once its output is not read
                self.log(f"a line of {self.loop}'s was not kept: {type(error).__name__}: {error}")

    def _took(self, event: Mapping[str, Any]) -> None:
        """Remove the file of the message `event` says the loop took, where it was handed over here."""
        id = self.taken(event)
        if id is None:
            return
        with self._untaken_lock:
            path = self._untaken.pop(id, None)
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            self.log(f"cannot remove {path} ({error.strerror or error}); it is handed over "
                     "again at the next start")

    def _hand_over(self, stdin: IO[bytes], events: Events) -> bool:
        """Write the messages not handed over yet to the loop's input, in order; False where it is closed.

        Each is moved to `handed/` first and stays there until the loop says
        it took it (`_took`), so that one the loop never took (it ended, or
        was ended, first) is handed over again at the next start, before the
        inbox's. At least once, then, not exactly once: should the loop take
        one and end before saying so, it gets it twice. A request to stop the
        turn (`interrupt`) is sent among them in the order it was made.
        """
        handed = self.folder / INBOX / HANDED
        for path in _in_order(waiting(self.folder), interrupts(self.folder)):
            if path.name in self._passed:
                continue
            if self._stopping.is_set():
                return True
            if path.parent.name == INTERRUPTS:
                if not self._interrupt(path, stdin, events):
                    return False
                continue
            try:
                message = read_message(path)
            except ValueError as error:
                self._broken(path, str(error), events)
                continue
            again = path.parent.name == HANDED
            id = message_uuid(path.name)
            try:
                line = self.encode(message.text, id).encode()
            except ValueError as error:
                self._broken(path, f"it cannot be written for {self.loop} ({error})", events)
                continue
            kept = path
            if not again:
                try:
                    kept = handed / path.name
                    path.replace(kept)
                except OSError as error:
                    # Left in the inbox: handed over again at the next start.
                    kept = path
                    self.log(f"cannot move {path.name} to {handed} ({error.strerror or error})")
            # Known before it is written: the loop may say it took it at once.
            with self._untaken_lock:
                self._untaken[id] = kept
            self._passed.add(path.name)
            # Noted before it is written, so that the message is always in the
            # inbox, in handed/ or noted, whoever looks for it (`known`).
            events.adam("said", id=message.id, text=message.text, **({"again": True} if again else {}))
            try:
                stdin.write(line)
                stdin.flush()
            except OSError as error:  # BrokenPipeError among them: the loop is gone
                self.log(f"cannot write to {self.loop}'s input ({error.strerror or error}); "
                         f"message {message.id} is handed over again at the next start")
                return False
            self.log(f"handed message {message.id} to {self.loop} ({len(message.text)} characters)"
                     + (", again" if again else ""))
        return True

    def _interrupt(self, path: Path, stdin: IO[bytes], events: Events) -> bool:
        """Have the loop stop its turn, as the request at `path` asks; False where its input is closed.

        The request is taken (its file removed) before the line is written,
        so that it is sent once: should the loop end meanwhile, the turn it
        was meant for has ended with it.
        """
        id = path.stem
        try:
            path.unlink()
        except FileNotFoundError:
            return True
        except OSError as error:
            self._passed.add(path.name)
            why = f"it cannot be removed ({error.strerror or error})"
            events.adam("interrupted", id=id, sent=False, why=why)
            self.log(f"the request {path.name} was not sent: {why}")
            return True
        if self.interrupt is None:
            events.adam("interrupted", id=id, sent=False, why=f"{self.loop} has no way to stop a turn")
            return True
        try:
            line = self.interrupt(id).encode()
        except ValueError as error:
            events.adam("interrupted", id=id, sent=False, why=str(error))
            self.log(f"the request {id} was not sent: {error}")
            return True
        try:
            stdin.write(line)
            stdin.flush()
        except OSError as error:  # BrokenPipeError among them: the loop is gone
            why = f"{self.loop}'s input could not be written ({error.strerror or error})"
            events.adam("interrupted", id=id, sent=False, why=why)
            self.log(f"the request {id} to stop a turn was dropped: {why}")
            return False
        events.adam("interrupted", id=id, sent=True)
        self.log(f"asked {self.loop} to stop its turn (request {id})")
        return True

    def _not_interrupted(self, path: Path, why: str, events: Events) -> None:
        """Drop the request at `path` unsent, and say why."""
        try:
            path.unlink()
        except OSError:
            self._passed.add(path.name)
        events.adam("interrupted", id=path.stem, sent=False, why=why)
        self.log(f"the request {path.stem} to stop a turn was dropped: {why}")

    def _broken(self, path: Path, why: str, events: Events) -> None:
        moved = path.with_name(path.name + BROKEN)
        try:
            path.replace(moved)
            where = f"; it was renamed to {moved.name}"
        except OSError:
            self._passed.add(path.name)
            where = "; it is passed over"
        events.adam("broken", id=path.stem, why=why)
        self.log(f"the inbox file {path.name} was not handed over: {why}{where}")

    def _end(self, process: subprocess.Popen[bytes]) -> None:
        """Close the loop's input, give it a moment, then end its process group."""
        assert process.stdin is not None
        # Claude Code finishes a turn that runs when its input closes, and ends afterwards.
        _close(process.stdin)
        try:
            process.wait(self.close_seconds)
            return
        except subprocess.TimeoutExpired:
            pass
        self.log(f"{self.loop} did not end within {self.close_seconds:g} seconds of its input "
                 "closing; ending it")
        for sent in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(process.pid, sent)
            except OSError:
                if sent == signal.SIGTERM:
                    process.terminate()
                else:
                    process.kill()
            try:
                process.wait(self.terminate_seconds)
                return
            except subprocess.TimeoutExpired:
                continue


def _in_order(messages: list[Path], requests: list[Path]) -> list[Path]:
    """The messages and the requests to stop a turn, in the order they were made.

    Messages handed over at an earlier start come first, as `waiting` has
    them; the rest go by their names, which begin with when they were made.
    """
    again = [path for path in messages if path.parent.name == HANDED]
    rest = [path for path in messages if path.parent.name != HANDED] + requests
    return again + sorted(rest, key=lambda path: path.name)


def _close(stream: IO[bytes]) -> None:
    try:
        stream.close()
    except OSError:
        pass


def supervise(supervisor: Supervisor) -> int:
    """Run `supervisor` with SIGTERM, SIGINT and SIGHUP stopping it; the loop's exit status."""
    handled = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {sent: signal.getsignal(sent) for sent in handled}
    for sent in handled:
        signal.signal(sent, lambda _number, _frame: supervisor.stop())
    try:
        return supervisor.run()
    finally:
        for sent, handler in previous.items():
            signal.signal(sent, handler)


# What `adam replies` prints.


def readable(
    record: Record,
    loop_lines: Callable[[Mapping[str, Any]], list[str]],
) -> list[str]:
    """`record` as lines a person reads: `[N HH:MM:SS] what`, continued lines indented.

    Control characters are written out (`terminal.shown`): the agent's text,
    and anything in a file the agent can write, could otherwise move the
    reader's cursor, redraw the lines above or set the clipboard.
    """
    data = record.data
    said: list[str]
    kind = data.get("adam")
    if kind == "started":
        said = [f"-- {data.get('loop')} started"]
    elif kind == "said":
        said = [f"you{' (again)' if data.get('again') else ''}: {data.get('text')}"]
    elif kind == "interrupted":
        said = (
            ["-- you interrupted the agent"]
            if data.get("sent")
            else [f"-- an interrupt was not sent ({data.get('id')}): {data.get('why')}"]
        )
    elif kind == "broken":
        said = [f"-- an inbox file was not handed over ({data.get('id')}): {data.get('why')}"]
    elif kind == "ended":
        how = "was stopped" if data.get("stopped") else "ended"
        said = [f"-- the loop {how}, exit status {data.get('status')}"]
    elif (event := record.event) is not None:
        said = loop_lines(event)
    elif isinstance(data.get("text"), str):
        said = [f"-- the loop printed: {data['text']}"]
    else:
        said = []
    at = shown(str(data.get("at", ""))[11:19], keep="")
    lines: list[str] = []
    for text in said:
        first, *rest = shown(text).splitlines() or [""]
        lines.append(f"[{record.n} {at}] {first}")
        lines.extend(f"    {line}" for line in rest)
    return lines
