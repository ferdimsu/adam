"""Keep handoff links, and the watch's, out of logs.

The id in a handoff link is the only thing that protects the request, and a
web server's access log would record it with every page view; so would it
the key in the watch's link (`adam.handoff.watch`). `HideHandoffIds` is a
logging filter that shortens both there; `short` is how this package names
a handoff in its own log lines.
"""

from __future__ import annotations

import logging
import re

_SHOWN_CHARS = 6
_ID_IN_PATH = re.compile(r"(/(?:handoff|watch)/[A-Za-z0-9_-]{%d})[A-Za-z0-9_-]+" % _SHOWN_CHARS)


def short(handoff_id: str) -> str:
    """The start of an id: enough to tell requests apart, useless as a credential."""
    return f"{handoff_id[:_SHOWN_CHARS]}…"


def hide_ids(text: str) -> str:
    return _ID_IN_PATH.sub(r"\1…", text)


class HideHandoffIds(logging.Filter):
    """Shortens handoff ids, and the watch's key, in every record that passes.

    Add it to the loggers of the server that mounts the handoff routes. For
    uvicorn those are `uvicorn.access` (page views and uploads) and
    `uvicorn.error` (WebSocket connections); `protect_uvicorn_logs` does that.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = hide_ids(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                hide_ids(value) if isinstance(value, str) else value for value in record.args
            )
        return True


def protect_uvicorn_logs() -> None:
    """Keep handoff ids out of what uvicorn logs; safe to call more than once."""
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(existing, HideHandoffIds) for existing in logger.filters):
            logger.addFilter(HideHandoffIds())
