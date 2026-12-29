"""The handoff desk: where the agent asks for a person and waits for them.

When a page needs something only a person can do, the agent opens a handoff
here and gets a link. Whoever opens the link sees the live page, works it with
their own mouse and keyboard, and says when they are done. The same server may
carry the view-only watch (`adam.handoff.watch`).

The id in the link is the only credential: anyone who has it can operate the
browser for as long as the request is open, so the desk belongs on a private
network or behind an authenticated tunnel. Each request has a second id, its
`reference`, which grants nothing: the agent is given that one.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.websockets import WebSocket

from ..chrome.cdp import CDPError, Session
from . import page
from .live import (
    CLOSE_BUSY,
    CLOSE_ENDED,
    CLOSE_REPLACED,
    HEARTBEAT_SECONDS,
    Attached,
    Takeover,
    Viewer,
    completed,
    dismiss,
)
from .logs import short
from .record import Record
from .uploads import (
    UPLOAD_KEEP_SECONDS,
    UPLOAD_LIMIT_BYTES,
    UPLOAD_LIMIT_FILES,
    UploadError,
    Uploads,
    too_large,
)
from .watch import Watch, Watched, Watching, WatchKey

_log = logging.getLogger(__name__)

KINDS = ("authenticate", "captcha", "identify", "approve", "decide", "other")
OPEN_STATUSES = ("waiting", "active")
OUTCOMES = ("done", "failed")
NOTE_LIMIT_CHARS = 4000
# How long a finished request is remembered, so its link says what became of it.
RETENTION_SECONDS = 3600.0

_EXPIRY_CHECK_SECONDS = 0.5
_FINISH_BODY_LIMIT_BYTES = 64 * 1024
_CLIENT_ID_LIMIT = 64


class HandoffError(Exception):
    """A handoff that could not be opened; the message says why."""


@dataclass
class Handoff:
    id: str
    kind: str
    instructions: str
    status: str
    created_at: float
    expires_at: float
    note: str = ""
    # What the request is known by where `id` must not be seen.
    reference: str = ""
    # The browser profile and tab handed over, if the caller named them.
    profile: str | None = None
    tab: str | None = None


Notify = Callable[[Handoff, str], Awaitable[None]]


@dataclass(eq=False)
class _Entry:
    """A handoff and what is held open for it."""

    handoff: Handoff
    takeover: Takeover | None
    uploads: Uploads = field(default_factory=Uploads)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    viewer: Viewer | None = None
    watcher: asyncio.Task[None] | None = None
    ending: bool = False
    ended_at: float | None = None

    @property
    def open(self) -> bool:
        return self.handoff.status in OPEN_STATUSES and not self.ending


class Desk:
    """Holds handoff requests and serves the live view for each."""

    def __init__(
        self,
        *,
        base_url: str,
        notify: Notify | None = None,
        record: Record | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`notify` tells a person of each request; `record` is told when each is made and ends."""
        self._base_url = base_url.rstrip("/")
        origin = page.origin(self._base_url)
        if origin is None:
            raise ValueError(f"base_url must be an http or https address, not {base_url!r}.")
        self._origin = origin
        self._websocket_origin = origin.replace("http", "ws", 1)
        self._notify = notify
        self._record = record
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        # Told of each request the moment it ends, however it ends.
        self.on_ended: Callable[[Handoff], None] | None = None
        # Pages being taken over right now, so two requests cannot both get one.
        self._starting: set[str] = set()
        # One task for each lot of files a page was given, until they are deleted.
        self._keeping: set[asyncio.Task[None]] = set()
        self.watching: Watching | None = None

    async def open(
        self,
        session: Session | None,
        *,
        kind: str,
        instructions: str,
        timeout_s: float = 900,
        profile: str | None = None,
        tab: str | None = None,
    ) -> Handoff:
        """Register a request for a person, tell them, and return at once.

        `session` is the page to hand over, or None when the person only has
        to read and answer; `profile` and `tab` name it for the record. For
        `approve`, "done" means approved and "failed" declined; for `decide`,
        the answer is in `note`.
        """
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}, not {kind!r}.")
        if not timeout_s > 0:
            raise ValueError("timeout_s must be greater than zero.")
        self._forget_old()
        takeover = await self._take_over(session) if session is not None else None
        now = self._clock()
        handoff = Handoff(
            id=secrets.token_urlsafe(32),
            kind=kind,
            instructions=instructions,
            status="waiting",
            created_at=now,
            expires_at=now + timeout_s,
            reference=secrets.token_hex(4),
            profile=profile,
            tab=tab,
        )
        entry = _Entry(handoff, takeover)
        self._entries[handoff.id] = entry
        entry.watcher = asyncio.get_running_loop().create_task(self._watch(entry))
        _log.info("Handoff %s opened (%s).", short(handoff.id), kind)
        if self._record is not None:
            self._record.opened(handoff, self.link(handoff))
        if self._notify is not None:
            try:
                await self._notify(handoff, self.link(handoff))
            except BaseException:
                # Nobody was told, so nobody will come.
                try:
                    await completed(self._end(entry, "cancelled"))
                finally:
                    del self._entries[handoff.id]
                raise
        return handoff

    async def wait(self, handoff_id: str) -> Handoff:
        """Wait until the request is done, failed, expired or cancelled."""
        entry = self._entry(handoff_id)
        await entry.finished.wait()
        return entry.handoff

    async def cancel(self, handoff_id: str) -> None:
        """Withdraw a request; one that has already ended is left as it is."""
        await self._end(self._entry(handoff_id), "cancelled")

    def get(self, handoff_id: str) -> Handoff | None:
        entry = self._find(handoff_id)
        return entry.handoff if entry is not None else None

    def holds(self, handoff_id: str) -> bool:
        """Whether a request still has its browser page: open, or not yet done giving it back."""
        entry = self._find(handoff_id)
        return entry is not None and not entry.finished.is_set()

    def link(self, handoff: Handoff) -> str:
        return f"{self._base_url}/handoff/{handoff.id}"

    def add_watch(self, key: WatchKey, where: Callable[[], Watched | None]) -> Watching:
        """Serve the view-only watch beside the requests, on the page `where` names (`adam.handoff.watch`)."""
        self.watching = Watching(
            key,
            Watch(where, self),
            origin=self._origin,
            websocket_origin=self._websocket_origin,
        )
        return self.watching

    @property
    def busy(self) -> bool:
        """Whether a request for a person is open."""
        return any(entry.open for entry in self._entries.values())

    def person_at(self, target_id: str) -> str | None:
        """Where the tab `target_id` is handed over: the tab the person is in; None otherwise."""
        for entry in self._entries.values():
            takeover = entry.takeover
            if entry.open and takeover is not None and takeover.session.target_id == target_id:
                return takeover.person_in
        return None

    def routes(self) -> list[BaseRoute]:
        """The routes to mount at the root that `base_url` points to."""
        return [
            Route("/handoff/{handoff_id}", self._serve_page, methods=["GET"]),
            Route("/handoff/{handoff_id}/finish", self._serve_finish, methods=["POST"]),
            Route("/handoff/{handoff_id}/upload", self._serve_upload, methods=["POST"]),
            WebSocketRoute("/handoff/{handoff_id}/live", self._serve_live),
            *(self.watching.routes() if self.watching is not None else []),
        ]

    async def close(self) -> None:
        """Send the watchers away, withdraw every open request and delete every file, for when
        the server shuts down."""
        if self.watching is not None:
            await self.watching.close()
        for entry in tuple(self._entries.values()):
            await self._end(entry, "cancelled")
        keeping = tuple(self._keeping)
        for task in keeping:
            task.cancel()
        await asyncio.gather(*keeping, return_exceptions=True)
        for entry in self._entries.values():
            entry.uploads.close()
        if self._record is not None:
            # The notify command is told of the withdrawn requests before the daemon goes.
            await asyncio.to_thread(self._record.close)

    async def _take_over(self, session: Session) -> Takeover:
        for entry in self._entries.values():
            if entry.takeover is not None and entry.open:
                if entry.takeover.session.session_id == session.session_id:
                    raise HandoffError("This browser page is already handed over to a person.")
        if session.session_id in self._starting:
            raise HandoffError("This browser page is already handed over to a person.")
        self._starting.add(session.session_id)
        takeover = Takeover(session)
        try:
            await takeover.start()
        except BaseException as error:
            # However the start ended, a cancelled caller included, nothing of
            # it may stay behind: the page would be taken for good.
            await completed(takeover.stop())
            if isinstance(error, CDPError | TimeoutError):
                raise HandoffError(f"The browser page cannot be handed over: {error}") from error
            raise
        finally:
            self._starting.discard(session.session_id)
        return takeover

    async def _watch(self, entry: _Entry) -> None:
        """End the request when its time is up or its browser page is gone."""
        takeover = entry.takeover
        while not entry.ending:
            remaining = entry.handoff.expires_at - self._clock()
            if remaining <= 0:
                await self._end(entry, "expired")
                return
            pause = min(remaining, _EXPIRY_CHECK_SECONDS)
            if takeover is None:
                await asyncio.sleep(pause)
                continue
            await asyncio.wait({takeover.gone}, timeout=pause)
            if takeover.gone.done():
                await self._end(entry, "failed", takeover.gone.result())
                return

    async def _end(self, entry: _Entry, status: str, note: str = "") -> None:
        """Close a request for good and release everything held for it."""
        if entry.ending:
            await entry.finished.wait()
            return
        entry.ending = True
        handoff = entry.handoff
        handoff.status = status
        handoff.note = note.strip()[:NOTE_LIMIT_CHARS]
        # To its end, even if whoever asked is gone: until then the page is not the agent's.
        await completed(self._give_back(entry, status))

    async def _give_back(self, entry: _Entry, status: str) -> None:
        handoff = entry.handoff
        try:
            if self.on_ended is not None:
                self.on_ended(handoff)
            if entry.viewer is not None:
                await entry.viewer.leave({"t": "end", "status": status}, CLOSE_ENDED)
            if entry.takeover is not None:
                await entry.takeover.stop()
        finally:
            # What a page was given stays until that page has gone; see `_keep`.
            entry.uploads.end()
            watcher = entry.watcher
            if watcher is not None:
                # It may be what ends the request; the rest is done without it.
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            entry.takeover = entry.watcher = None
            entry.ended_at = self._clock()
            if self._record is not None:
                self._record.ended(handoff, entry.ended_at)
            entry.finished.set()
            _log.info("Handoff %s ended: %s.", short(handoff.id), status)

    def _forget_old(self) -> None:
        now = self._clock()
        for handoff_id, entry in tuple(self._entries.items()):
            if entry.ended_at is not None and now - entry.ended_at > RETENTION_SECONDS:
                del self._entries[handoff_id]

    def _entry(self, handoff_id: str) -> _Entry:
        entry = self._find(handoff_id)
        if entry is None:
            raise LookupError("There is no handoff with this id.")
        return entry

    def _find(self, handoff_id: str) -> _Entry | None:
        """Look an id up by comparing it with every known one in constant time.

        A dictionary lookup stops at the first differing character, which
        would let response times say how much of a guessed id is right.
        """
        candidate = handoff_id.encode()
        found = None
        for known, entry in self._entries.items():
            if hmac.compare_digest(known.encode(), candidate):
                found = entry
        return found

    def _lookup(self, request: Request | WebSocket) -> _Entry | None:
        entry = self._find(request.path_params["handoff_id"])
        if entry is not None and entry.open and self._clock() >= entry.handoff.expires_at:
            # The watcher is about to say the same; a late visitor must not get in first.
            entry.handoff.status = "expired"
        return entry

    def _same_origin(self, origin: str | None, *, required: bool) -> bool:
        if origin is None:
            return not required
        return page.origin(origin) == self._origin

    def _headers(self, nonce: str | None = None) -> dict[str, str]:
        return page.security_headers(nonce=nonce, websocket_origin=self._websocket_origin)

    def _refusal(self, entry: _Entry | None) -> Response | None:
        """The plain page for a link that leads nowhere, or None if the request is open."""
        if entry is None:
            return HTMLResponse(page.missing_page(), 404, self._headers())
        if not entry.open:
            return HTMLResponse(page.ended_page(entry.handoff.status), 410, self._headers())
        return None

    def _json_refusal(self, request: Request, entry: _Entry | None) -> Response | None:
        if entry is None:
            return _problem(404, "There is no such request.")
        if not entry.open:
            return _problem(410, "This request has ended.")
        # A browser names the page a request comes from; another site's page is refused.
        if not self._same_origin(request.headers.get("origin"), required=False):
            return _problem(403, "This request came from another site.")
        return None

    async def _serve_page(self, request: Request) -> Response:
        entry = self._lookup(request)
        if (refusal := self._refusal(entry)) is not None:
            return refusal
        assert entry is not None
        handoff = entry.handoff
        nonce = page.new_nonce()
        document = page.handoff_page(
            kind=handoff.kind,
            instructions=handoff.instructions,
            live=entry.takeover is not None,
            expires_in=handoff.expires_at - self._clock(),
            upload_limit=UPLOAD_LIMIT_BYTES,
            upload_files=UPLOAD_LIMIT_FILES,
            note_limit=NOTE_LIMIT_CHARS,
            nonce=nonce,
            watched=self.watching is not None,
        )
        return HTMLResponse(document, 200, self._headers(nonce))

    async def _serve_finish(self, request: Request) -> Response:
        entry = self._lookup(request)
        if (refusal := self._json_refusal(request, entry)) is not None:
            return refusal
        assert entry is not None
        try:
            # What JSON can hold; float stands for every number.
            answer: dict[str, Any] | list[Any] | str | float | None = json.loads(
                await _body(request, _FINISH_BODY_LIMIT_BYTES)
            )
        except (ValueError, UploadError, ClientDisconnect):
            return _problem(400, "The answer could not be read.")
        outcome = answer.get("outcome") if isinstance(answer, dict) else None
        note = answer.get("note", "") if isinstance(answer, dict) else ""
        if outcome not in OUTCOMES or not isinstance(note, str):
            return _problem(400, "The answer must be done or failed, with a note in text.")
        wording = page.WORDING[entry.handoff.kind]
        if outcome == "done" and wording.note_required and not note.strip():
            return _problem(400, "Please write your answer first.")
        await self._end(entry, outcome, note)
        return JSONResponse({"status": entry.handoff.status}, headers=self._headers())

    async def _serve_upload(self, request: Request) -> Response:
        entry = self._lookup(request)
        if (refusal := self._json_refusal(request, entry)) is not None:
            return refusal
        assert entry is not None
        takeover = entry.takeover
        if takeover is None or not takeover.wants_file:
            return _problem(409, "The page is not asking for a file.")
        choice = request.query_params.get("choice", "")
        if "first" in request.query_params:
            # Chosen again after a failure, or instead: what came before is not wanted twice.
            try:
                entry.uploads.drop(takeover.begin_files(choice))
            except CDPError:
                pass  # Refused below: made for a file field the page no longer asks for.
        if not takeover.expects(choice):
            return _problem(409, "The page is asking for another file now. Choose again.")
        if takeover.files_waiting >= UPLOAD_LIMIT_FILES:
            return _problem(413, f"At most {UPLOAD_LIMIT_FILES} files can be sent at once.")
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > UPLOAD_LIMIT_BYTES:
            return _problem(413, too_large())
        try:
            path: Path = await entry.uploads.receive(
                request.query_params.get("name", ""), request.stream()
            )
        except UploadError as error:
            return _problem(error.status, str(error))
        except ClientDisconnect:
            return _problem(400, "The upload was interrupted.")
        try:
            attached = await takeover.add_file(
                path, choice=choice, more="more" in request.query_params
            )
        except (CDPError, TimeoutError) as error:
            _log.info("Handoff %s: a file was not attached: %s", short(entry.handoff.id), error)
            return _problem(409, "The page did not take the file. Try choosing it again.")
        if attached is None:
            return JSONResponse({"attached": 0}, headers=self._headers())
        if not entry.uploads.keep(attached.files):
            await attached.document.stop()
            return _problem(410, "This request has ended.")
        task = asyncio.get_running_loop().create_task(self._keep(entry, attached))
        self._keeping.add(task)
        task.add_done_callback(self._keeping.discard)
        return JSONResponse({"attached": len(attached.files)}, headers=self._headers())

    async def _keep(self, entry: _Entry, attached: Attached) -> None:
        """Keep the files a page was given until that page cannot send them any more.

        Chrome reads a file when the page sends it, which is often after the
        handoff: the person picks a document and presses Done, the agent
        submits the form. So the copy stays until the document that holds it
        is gone, and in any case no longer than the limit after the handoff.
        """
        document = attached.document
        try:
            while not (document.gone or self._kept_long_enough(entry)):
                await document.wait(_EXPIRY_CHECK_SECONDS)
        finally:
            entry.uploads.drop(attached.files)
            await document.stop()

    def _kept_long_enough(self, entry: _Entry) -> bool:
        ended = entry.ended_at
        return ended is not None and self._clock() - ended >= UPLOAD_KEEP_SECONDS

    async def _serve_live(self, websocket: WebSocket) -> None:
        # Refused before the handshake: a page on another site must learn nothing.
        if not self._same_origin(websocket.headers.get("origin"), required=True):
            await websocket.close(1008)
            return
        entry = self._lookup(websocket)
        if entry is None:
            await websocket.close(1008)
            return
        await websocket.accept()
        client = websocket.query_params.get("client", "")[:_CLIENT_ID_LIMIT]
        if not await self._make_room(entry, client):
            await dismiss(websocket, {"t": "busy"}, CLOSE_BUSY)
            return
        if not entry.open:
            await dismiss(websocket, {"t": "end", "status": entry.handoff.status}, CLOSE_ENDED)
            return
        takeover = entry.takeover
        viewer = Viewer(
            websocket,
            client,
            shown=takeover,
            greeting=self._greeting(entry),
            on_closed=lambda closed: self._viewer_left(entry, closed),
            act=takeover.input if takeover is not None else None,
        )
        entry.viewer = viewer
        entry.handoff.status = "active"
        await viewer.run()

    async def _make_room(self, entry: _Entry, client: str) -> bool:
        """Whether this person may watch: one at a time, and the first one keeps the seat.

        The same tab reconnecting replaces its own old connection, and so does
        anyone once the seated viewer has fallen silent.
        """
        seated = entry.viewer
        if seated is None:
            return True
        if not (seated.stale or (client and seated.client == client)):
            return False
        await seated.leave(None, CLOSE_REPLACED)
        return entry.viewer is None

    def _viewer_left(self, entry: _Entry, viewer: Viewer) -> None:
        if entry.viewer is viewer:
            entry.viewer = None
            if entry.open:
                entry.handoff.status = "waiting"

    def _greeting(self, entry: _Entry) -> dict[str, Any]:
        return {
            "t": "hello",
            "live": entry.takeover is not None,
            "expires_in": max(int(entry.handoff.expires_at - self._clock()), 0),
            "heartbeat": HEARTBEAT_SECONDS,
        }


async def _body(request: Request, limit: int) -> bytes:
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > limit:
            raise UploadError(413, "The request is too large.")
    return bytes(received)


def _problem(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status, {"Cache-Control": "no-store"})
