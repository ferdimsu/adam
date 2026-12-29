"""The pages a person sees: the handoff page, the watch's, and the short ones for a dead link.

Everything is one self-contained document. It loads nothing from any other
host, and a Content-Security-Policy makes the browser enforce that, so the
link, which is the only credential, is never sent anywhere else.
"""

from __future__ import annotations

import html
import re
import secrets
from dataclasses import dataclass
from importlib import resources
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Wording:
    """What a kind of request is called and how its two answers read."""

    heading: str
    done: str
    failed: str
    note: str
    note_required: bool = False


WORDING: dict[str, Wording] = {
    "authenticate": Wording("Sign in needed", "Done", "I couldn't do it", "Note (optional)"),
    "captcha": Wording("A check to pass", "Done", "I couldn't do it", "Note (optional)"),
    "identify": Wording(
        "Proof of identity needed", "Done", "I couldn't do it", "Note (optional)"
    ),
    "approve": Wording("Approval needed", "Approve", "Decline", "Note (optional)"),
    "decide": Wording("A question for you", "Send answer", "I can't answer", "Your answer", True),
    "other": Wording("Help needed", "Done", "I couldn't do it", "Note (optional)"),
}

_ENDINGS: dict[str, tuple[str, str]] = {
    "done": ("Thank you", "This request is finished. You can close this page."),
    "failed": ("This request is closed", "It was closed without being completed."),
    "expired": ("This request has expired", "It waited too long for someone to finish it."),
    "cancelled": ("This request was withdrawn", "It is no longer needed."),
}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_PLACEHOLDER = re.compile(r"\[\[([A-Z_]+)\]\]")
_SIMPLE_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<link rel="icon" href="data:,">
</head>
<body>
<h1>{title}</h1>
<p>{text}</p>
</body>
</html>
"""


def new_nonce() -> str:
    return secrets.token_urlsafe(16)


def handoff_page(
    *,
    kind: str,
    instructions: str,
    live: bool,
    expires_in: float,
    upload_limit: int,
    upload_files: int,
    note_limit: int,
    nonce: str,
    watched: bool = False,
) -> str:
    """The handoff page; `watched` says that the view-only watch is on, and the page tells the person."""
    wording = WORDING[kind]
    values = {
        "NONCE": nonce,
        "HEADING": wording.heading,
        "INSTRUCTIONS": instructions,
        "DONE": wording.done,
        "FAILED": wording.failed,
        "NOTE_LABEL": wording.note,
        "NOTE_REQUIRED": "1" if wording.note_required else "0",
        "NOTE_LIMIT": str(note_limit),
        "LIVE": "1" if live else "0",
        "EXPIRES_IN": str(max(int(expires_in), 0)),
        "UPLOAD_LIMIT": str(upload_limit),
        "UPLOAD_FILES": str(upload_files),
        "UPLOAD_LIMIT_MB": str(upload_limit // (1024 * 1024)),
        "WATCHED": "1" if watched else "0",
    }
    # One pass, so text the agent wrote can never be taken for a placeholder.
    return _PLACEHOLDER.sub(lambda found: html.escape(values[found[1]], quote=True), _template())


def watch_page(*, nonce: str) -> str:
    """The view-only watch's page (`adam.handoff.watch`)."""
    return _PLACEHOLDER.sub(
        lambda found: html.escape({"NONCE": nonce}[found[1]], quote=True), _template("watch.html")
    )


def ended_page(status: str) -> str:
    title, text = _ENDINGS.get(status, _ENDINGS["failed"])
    return _SIMPLE_PAGE.format(title=title, text=text)


def missing_page() -> str:
    return _SIMPLE_PAGE.format(
        title="Nothing here",
        text="This link does not lead to an open request. It may be mistyped or too old.",
    )


def security_headers(*, nonce: str | None, websocket_origin: str) -> dict[str, str]:
    """Headers for every page: no caching, no referrer, no framing, nothing from elsewhere."""
    sources = ["default-src 'none'", "base-uri 'none'", "form-action 'none'"]
    # The empty icon that stops the browser from asking the server for one.
    sources += ["frame-ancestors 'none'", "img-src blob: data:"]
    if nonce is not None:
        sources += [
            f"script-src 'nonce-{nonce}'",
            f"style-src 'nonce-{nonce}'",
            # Older browsers do not count a WebSocket to the same host as 'self'.
            f"connect-src 'self' {websocket_origin}",
        ]
    return {
        "Content-Security-Policy": "; ".join(sources),
        "Cache-Control": "no-store",
        # The address of this page is the credential; it must not travel in a Referer.
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def origin(url: str) -> str | None:
    """`scheme://host[:port]` of an address, in the form browsers send as Origin."""
    try:
        parts = urlsplit(url)
        scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port in (None, _DEFAULT_PORTS[scheme]):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _template(name: str = "handoff.html") -> str:
    return resources.files("adam.handoff").joinpath("static", name).read_text("utf-8")
