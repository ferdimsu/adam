"""Wake-ups for an agent whose loop cannot wake it by itself (`AgentLoop.wakes_itself`).

The agent sets one in its shell (`adam wake --in 45m "what to look at then"`). It is kept in
`wakeups.json` in Adam's own folder of the loop's user (`OWN_FOLDER`), which is replaced whole
under a lock on every change. A waker, one process per folder, hands each wake-up to the loop
when it comes due (`AgentLoop.wake`) and removes it only once the loop has taken it.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, cast

from .config import own_folder

# What the agent's messages from the waker start with.
TAG = "[wake-up]"
# How the agent sets one, as it is shown to it.
EXAMPLE = 'adam wake --in 45m "what to look at then"'

# In Adam's own folder: the wake-ups, and what the waker says.
FILE = "wakeups.json"
LOG = "waker.log"
# The locks, in the temporary folder (`lock_path`): the one held while the
# wake-ups are changed, and the one the waker holds for as long as it runs.
# Not in the folder they guard: Docker Desktop's bind mounts (virtiofs) on macOS
# grant `flock` to a second process while a first holds it.
CHANGING = "changing"
WAKER = "waker"
# A fixed folder rather than `TMPDIR`, which the loop may set otherwise for
# the agent's commands than for the waker.
LOCK_FOLDER = Path("/tmp")
# The waker's log is started anew past this size; it says little.
LOG_BYTES = 1_000_000

SHORTEST = timedelta(minutes=1)
LONGEST = timedelta(hours=24)
NOTE_CHARS = 500
# Most wake-ups set at once: an agent that sets them in a loop fills no disk
# and no loop's queue (Codex takes 100 per session, read in its source).
MOST = 20

# The waker looks at the file at least this often, so a wake-up set for a
# minute from now comes at most this late.
LOOK_SECONDS = 15.0
# After the loop failed to take a wake-up, the waker waits this long, twice
# as long after each further failure, up to the longest. Where the loop has
# no session yet, it looks again sooner: the agent's first turn may come at
# any moment.
RETRY_SECONDS = 15.0
RETRY_MOST_SECONDS = 300.0
NOT_YET_MOST_SECONDS = 60.0


class WakeupError(Exception):
    """A wake-up cannot be set; the message says why."""


class WakeError(Exception):
    """The loop could not hand the agent a wake-up now; the waker tries again later."""


class NotYet(WakeError):
    """The loop has no session to hand a wake-up to yet, as before its first turn."""


@dataclass(frozen=True)
class Wakeup:
    """One wake-up the agent set."""

    id: str
    due: datetime
    set_at: datetime
    note: str

    def message(self) -> str:
        """What the agent is handed when it comes."""
        return (
            f"{TAG} {self.note} (you set this wake-up at {stamp(self.set_at)} for "
            f"{stamp(self.due)})"
        )

    def described(self, now: datetime) -> str:
        """When it comes and what for, as the agent and the manager read it."""
        left = self.due - now
        when = f"in {span(left)}" if left > timedelta(0) else "due, not handed over yet"
        return f"{stamp(self.due)} ({when}): {self.note}"


def stamp(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def span(length: timedelta) -> str:
    """A length of time in whole minutes, rounded up: "45 minutes", "1 hour 30 minutes"."""
    minutes = max(1, math.ceil(length.total_seconds() / 60))
    hours, minutes = divmod(minutes, 60)
    parts = [f"{hours} hour{'s' if hours != 1 else ''}"] if hours else []
    if minutes or not hours:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return " ".join(parts)


_DURATION = re.compile(r"(?:(\d{1,4})h)?(?:(\d{1,5})m)?")


def duration(text: str) -> timedelta:
    """`--in` read as a length of time: minutes or hours, such as 45m, 2h or 1h30m."""
    found = _DURATION.fullmatch(text.strip().lower())
    if found is None or not any(found.groups()):
        raise WakeupError(
            f"--in takes minutes or hours, such as 45m, 2h or 1h30m, not {text!r}."
        )
    hours, minutes = found.groups()
    length = timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
    if not SHORTEST <= length <= LONGEST:
        raise WakeupError(f"a wake-up comes from 1m to 24h from now, not in {text}.")
    return length


def load(folder: Path) -> list[Wakeup] | None:
    """The wake-ups set and not yet handed over, soonest first; None where the file is not readable.

    No file is no wake-ups. A file that is not JSON, or not what this module
    writes, is None; single entries it cannot read are left out.
    """
    try:
        data = json.loads((folder / FILE).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):  # JSONDecodeError and UnicodeDecodeError among them
        return None
    items = cast(dict[str, Any], data).get("wakeups") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    found: list[Wakeup] = []
    for item in cast(list[Any], items):
        if (wakeup := _read(item)) is not None:
            found.append(wakeup)
    return sorted(found, key=lambda wakeup: wakeup.due)


def pending(folder: Path) -> list[Wakeup]:
    """The wake-ups set and not yet handed over, soonest first. Never raises."""
    try:
        return load(folder) or []
    except Exception:  # noqa: BLE001 - a broken file must stop nothing
        return []


def add(
    folder: Path, after: timedelta, note: str, now: datetime | None = None
) -> tuple[Wakeup, Path | None]:
    """Set a wake-up `after` from now, with `note`; the new one, and where a broken file was moved.

    A file that cannot be read is moved aside, beside it, rather than written
    over, and a new one is started.
    """
    note = " ".join(note.split())
    if not note:
        raise WakeupError(
            "a wake-up needs a note: what to do when it comes, such as: " + EXAMPLE
        )
    if len(note) > NOTE_CHARS:
        raise WakeupError(f"the note is {len(note)} characters long; keep it to {NOTE_CHARS}.")
    now = now or datetime.now(UTC)
    wakeup = Wakeup(id=secrets.token_hex(4), due=now + after, set_at=now, note=note)
    moved: Path | None = None
    with _changing(folder):
        found = load(folder)
        if found is None:
            moved = folder / f"{FILE}.broken-{now:%Y%m%dT%H%M%S}"
            (folder / FILE).replace(moved)
            found = []
        if len(found) >= MOST:
            raise WakeupError(
                f"{MOST} wake-ups are set already, the most there may be; `adam wake --list` "
                "shows them."
            )
        _write(folder, [*found, wakeup])
    return wakeup, moved


def remove(folder: Path, id: str) -> None:
    """Take the wake-up `id` out of the file; a file that cannot be read is left alone."""
    with _changing(folder):
        found = load(folder)
        if found is not None and any(wakeup.id == id for wakeup in found):
            _write(folder, [wakeup for wakeup in found if wakeup.id != id])


def lock_path(folder: Path, which: str) -> Path:
    """The lock `which` (such as `CHANGING` or `WAKER`) of `folder`, in the temporary folder."""
    base = LOCK_FOLDER
    if not base.is_dir():
        base = Path(tempfile.gettempdir())
    named = hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:16]
    return base / f"adam-{os.getuid()}-{named}-{which}.lock"


def waker_running(folder: Path) -> bool:
    """Whether a waker holds `folder`."""
    return lock_held(folder, WAKER)


def lock_held(folder: Path, which: str) -> bool:
    """Whether a process holds the lock `which` of `folder` (see `lock_path`)."""
    try:
        # Without waiting on a pipe the agent may have put in its place (`_open_lock`).
        descriptor = os.open(
            lock_path(folder, which), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        # Closing it also lets go of the lock where it was taken.
        os.close(descriptor)
    return False


def start_waker(loop: str, folder: Path | None = None) -> None:
    """Start `adam waker` for `loop` in the background, unless one holds the folder already.

    It runs in a session of its own, without a terminal, so that it outlives
    the process that starts it and the loop that process becomes, and is not
    hung up on with the loop's terminal. What it says goes to its log.
    """
    folder = folder or own_folder()
    if waker_running(folder):
        return
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / LOG).open("a") as log:
            subprocess.Popen(
                # -P: nothing is imported from the folder it is started in.
                [sys.executable, "-P", "-m", "adam", "waker", "--loop", loop],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                cwd=Path.home(),
                start_new_session=True,
            )
    except OSError as error:
        print(
            f"adam: cannot start the waker ({error.strerror or error}); the agent's "
            "wake-ups are kept and handed over once one runs.",
            file=sys.stderr,
        )


class Waker:
    """Hands over each wake-up in a folder when it comes due, through `deliver`."""

    def __init__(
        self, folder: Path, deliver: Callable[[str], None], log: Callable[[str], None]
    ) -> None:
        self.folder = folder
        self.deliver = deliver
        self.log = log
        self.failures = 0
        self.retry_at: datetime | None = None
        # What the last failure said, so that a failure that repeats is logged once.
        self.said = ""
        self.unreadable = False
        # Handed over but still in the file, because removing them failed
        # (a full disk): they are not handed over a second time.
        self.handed: set[str] = set()
        self.unremoved = ""

    def step(self, now: datetime) -> float:
        """Hand over what is due; the seconds until the next look."""
        found = load(self.folder)
        if found is None:
            if not self.unreadable:
                self.log(f"{self.folder / FILE} cannot be read; `adam wake` moves it aside")
            self.unreadable = True
            return LOOK_SECONDS
        self.unreadable = False
        self.handed &= {wakeup.id for wakeup in found}
        if self.retry_at is None or now >= self.retry_at:
            for wakeup in found:
                if wakeup.id in self.handed:
                    self._forget(wakeup.id)
                    continue
                if wakeup.due > now or not self._hand_over(wakeup, now):
                    break
        wait = LOOK_SECONDS
        coming = [wakeup.due for wakeup in pending(self.folder) if wakeup.due > now]
        if coming:
            wait = min(wait, (coming[0] - now).total_seconds())
        if self.retry_at is not None and self.retry_at > now:
            wait = min(wait, (self.retry_at - now).total_seconds())
        return max(wait, 0.5)

    def _hand_over(self, wakeup: Wakeup, now: datetime) -> bool:
        try:
            self.deliver(wakeup.message())
        except Exception as error:  # noqa: BLE001 - the waker must go on
            self._failed(wakeup, error, now)
            return False
        # Only now: until the loop has taken it, it stays in the file.
        self.handed.add(wakeup.id)
        self._forget(wakeup.id)
        late = (now - wakeup.due).total_seconds()
        self.log(
            f"handed over {wakeup.id} (due {stamp(wakeup.due)}"
            + (f", {span(now - wakeup.due)} late" if late >= 60 else "")
            + ")"
        )
        self.failures, self.retry_at, self.said = 0, None, ""
        return True

    def _forget(self, id: str) -> None:
        """Take a wake-up that was handed over out of the file; try again later if that fails."""
        try:
            remove(self.folder, id)
        except Exception as error:  # noqa: BLE001 - the waker must go on
            said = f"{type(error).__name__}: {error}"
            if said != self.unremoved:
                self.log(f"{id} was handed over but could not be taken out of the file: {said}")
                self.unremoved = said
            return
        self.handed.discard(id)
        self.unremoved = ""

    def _failed(self, wakeup: Wakeup, error: Exception, now: datetime) -> None:
        self.failures += 1
        most = NOT_YET_MOST_SECONDS if isinstance(error, NotYet) else RETRY_MOST_SECONDS
        wait = min(most, RETRY_SECONDS * 2 ** min(self.failures - 1, 10))
        self.retry_at = now + timedelta(seconds=wait)
        said = f"{type(error).__name__}: {error}"
        if said != self.said:
            what = "not yet" if isinstance(error, NotYet) else "failed"
            self.log(f"{wakeup.id} {what}, trying again until it is taken: {said}")
            self.said = said

    def run(self, sleep: Callable[[float], None] = time.sleep) -> None:
        """Look and hand over for as long as the process runs."""
        while True:
            try:
                wait = self.step(datetime.now(UTC))
            except Exception as error:  # noqa: BLE001 - the waker must go on
                self.log(f"could not look at the wake-ups: {type(error).__name__}: {error}")
                wait = LOOK_SECONDS
            sleep(wait)


def hold(folder: Path, tries: int = 5, which: str = WAKER) -> IO[str] | None:
    """The waker's lock on `folder` (or the lock `which`), held while the file returned is open;
    None where taken."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = _open_lock(lock_path(folder, which))
    for attempt in range(tries):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            # `lock_held` takes it for a moment to look; wait that out.
            if attempt < tries - 1:
                time.sleep(0.2)
    lock.close()
    return None


def serve(folder: Path, deliver: Callable[[str], None]) -> bool:
    """Be the waker for `folder` for as long as the process runs; False at once where one runs."""
    lock = hold(folder)
    if lock is None:
        return False
    with lock:
        writer = Logger(folder / LOG)
        writer(f"waker started, pid {os.getpid()}")
        Waker(folder, deliver, writer).run()
    return True


class Logger:
    """Appends one line with the time to the waker's log, started anew when it is long."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(self, line: str) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size > LOG_BYTES:
                self.path.replace(self.path.with_name(self.path.name + ".1"))
            with self.path.open("a") as file:
                file.write(f"{datetime.now(UTC):%Y-%m-%d %H:%M:%S} {line}\n")
        except OSError:
            pass


def _read(item: Any) -> Wakeup | None:
    if not isinstance(item, dict):
        return None
    entry = cast(dict[str, Any], item)
    id, note = entry.get("id"), entry.get("note")
    if not (isinstance(id, str) and id and isinstance(note, str) and note.strip()):
        return None
    try:
        due = datetime.fromisoformat(str(entry.get("due")))
        set_at = datetime.fromisoformat(str(entry.get("set")))
    except ValueError:
        return None
    if due.tzinfo is None or set_at.tzinfo is None:
        return None
    return Wakeup(id=id, due=due, set_at=set_at, note=note)


def _write(folder: Path, wakeups: list[Wakeup]) -> None:
    entries = [
        {
            "id": wakeup.id,
            "due": wakeup.due.isoformat(timespec="seconds"),
            "set": wakeup.set_at.isoformat(timespec="seconds"),
            "note": wakeup.note,
        }
        for wakeup in sorted(wakeups, key=lambda wakeup: wakeup.due)
    ]
    # Written beside it and moved over it, so the file is never half written.
    handle, name = tempfile.mkstemp(dir=folder, prefix=".wakeups-", suffix=".json")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w") as file:
            file.write(json.dumps({"wakeups": entries}, indent=2, ensure_ascii=False) + "\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(folder / FILE)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _changing(folder: Path) -> Generator[None]:
    """The lock under which the file is read and written again, so no change is lost."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _open_lock(lock_path(folder, CHANGING)) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def locked(folder: Path, which: str, seconds: float) -> Generator[None]:
    """Hold the lock `which` of `folder` (`lock_path`) for the block; TimeoutError after `seconds`.

    Waited for a while and no longer: the temporary folder is the agent's
    too, and it can take the lock and keep it.
    """
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    with _open_lock(lock_path(folder, which)) as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"the lock {which} of {folder} is held") from None
                time.sleep(0.02)
        yield


def _open_lock(path: Path) -> IO[str]:
    """The lock file at `path`, made for this user alone where it is new; a link is not followed.

    The temporary folder is the agent's too: where it put something other
    than a file in the lock's place, this raises OSError instead of waiting,
    as opening a pipe nobody reads from would, for good.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError(errno.EINVAL, f"{path} is not a file")
    return os.fdopen(descriptor, "a")
