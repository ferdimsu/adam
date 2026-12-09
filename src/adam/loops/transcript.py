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
from pathlib import Path
from typing import Any, cast

# How much of the end of the session file the gate reads: the file grows by
# megabytes a day.
TRANSCRIPT_TAIL = 2_000_000
WORK_CHARS = 12_000
LINE_CHARS = 300


def tail_entries(path: Path) -> list[dict[str, Any]]:
    """The JSON objects on the last lines of a session file; none where it cannot be read."""
    try:
        with path.open("rb") as file:
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - TRANSCRIPT_TAIL))
            data = file.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > TRANSCRIPT_TAIL:
        lines = lines[1:]  # cut in the middle
    entries: list[dict[str, Any]] = []
    for line in lines:
        try:
            found = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            entries.append(cast(dict[str, Any], found))
    return entries


def keep_last(said: list[str]) -> str:
    """As many of the last lines as fit in `WORK_CHARS`, oldest first."""
    kept: list[str] = []
    used = 0
    for line in reversed(said):
        if used + len(line) > WORK_CHARS:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join(reversed(kept))


def clip(text: str) -> str:
    """One line of at most `LINE_CHARS`."""
    text = " ".join(text.split())
    return text if len(text) <= LINE_CHARS else text[: LINE_CHARS - 1] + "…"
