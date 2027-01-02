"""Reading the end of a loop's session file for the manager, whichever loop wrote it.

Each loop writes its session as JSON lines in a format of its own. What the
gate needs from it is the same for every loop: the last few thousand
characters of who said what, which tools were used and what came back, one
short line each. The launchers turn their entries into those lines; the
reading and the cutting to size happen here.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

# How far back from the end of the session file the gate looks at most: the file
# grows by megabytes a day, and a single screenshot in it can take one.
TRANSCRIPT_TAIL = 16_000_000
WORK_CHARS = 12_000
LINE_CHARS = 300
_CHUNK = 1_000_000


def last_lines(path: Path, said_in: Callable[[dict[str, Any]], list[str]]) -> str:
    """The last lines a session file has to say, as many as fit in `WORK_CHARS`, oldest first.

    `said_in` gives the lines of one entry of the file. The file is read from
    its end, and no further back than it takes; nothing where it cannot be read.
    """
    kept: list[str] = []
    used = 0
    try:
        with path.open("rb") as file:
            for entry in _entries_from_the_end(file):
                for line in reversed(said_in(entry)):
                    if used + len(line) > WORK_CHARS:
                        return "\n".join(reversed(kept))
                    kept.append(line)
                    used += len(line) + 1
    except OSError:
        pass
    return "\n".join(reversed(kept))


def _entries_from_the_end(file: BinaryIO) -> Iterator[dict[str, Any]]:
    """The JSON objects on the lines of a file, the last one first."""
    for line in _lines_from_the_end(file):
        try:
            found = json.loads(line.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            yield cast(dict[str, Any], found)


def _lines_from_the_end(file: BinaryIO) -> Iterator[bytes]:
    end = file.seek(0, os.SEEK_END)
    limit = max(0, end - TRANSCRIPT_TAIL)
    # What was read of the line whose beginning is still to come, the end of it first.
    rest: list[bytes] = []
    while end > limit:
        start = max(limit, end - _CHUNK)
        file.seek(start)
        begun, *lines = file.read(end - start).split(b"\n")
        end = start
        if lines:
            yield lines.pop() + b"".join(reversed(rest))
            yield from reversed(lines)
            rest = []
        rest.append(begun)
    if limit:
        file.seek(limit - 1)
        if file.read(1) != b"\n":
            return  # cut in the middle
    yield b"".join(reversed(rest))


def clip(text: str) -> str:
    """One line of at most `LINE_CHARS`."""
    text = " ".join(text.split())
    return text if len(text) <= LINE_CHARS else text[: LINE_CHARS - 1] + "…"
