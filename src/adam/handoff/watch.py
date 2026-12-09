"""The view-only watch: whoever has its link sees what the agent's browser shows, live.

The watch films the tab the agent is working in (`AgentTools.watched`), or the
one a person has during a handoff, for an operator who only wants to look. Its
link, `/watch/<key>` on the desk's server, carries a random key kept in the
daemon's state folder (`WatchKey`), never in the agent home or a tool's answer.

Nothing reaches the browser from a watcher: its `Viewer` is given no `act`. The
watch films through a session of its own on the tab, sends there only what
filming needs, and detaches afterwards, so the agent's session is not touched.
It films at most five pictures a second, and not at all while no watcher's
page is in sight.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.websockets import WebSocket

from ..chrome.cdp import CDPError, Connection, Session
from . import page
from .live import (
    CLOSE_BUSY,
    CLOSE_ENDED,
    HEARTBEAT_SECONDS,
    LOCATION_POLL_SECONDS,
    SCREENCAST_MAX_HEIGHT,
    SCREENCAST_MAX_WIDTH,
    SCREENCAST_QUALITY,
    Frame,
    Sink,
    Viewer,
    completed,
    detach,
    dismiss,
)
from .logs import short

_log = logging.getLogger(__name__)

# Where the watch is on the desk's server: `/watch/<key>`.
PATH = "/watch"
# Most people watching at once; each costs a socket and the frames sent on it.
MAX_WATCHERS = 4
# How often the watch asks which page the agent is working on.
FOLLOW_SECONDS = 0.5
# The least time between two pictures of the watch: at most five a second.
# Enough to follow a page as it loads, scrolls and is typed into, which is
# what looking needs; operating a page (the handoff) needs every frame. Chrome
# films a frame only while fewer than a few wait for their acknowledgement,
# so acknowledging no faster than this keeps it from filming, and encoding,
# every frame of a page that animates.
FRAME_SECONDS = 0.2
# After how long without a picture the tab is filmed afresh once, where
# pictures were held back: Chrome does not film again what it skipped.
SETTLE_SECONDS = 1.0
# How often the key is read again while anyone watches, so that a key that
# was replaced cuts off those who came with the old one.
KEY_LOOK_SECONDS = 1.0
# The close code that tells the page its link no longer works.
CLOSE_REPLACED_LINK = 4403
# A key as `secrets.token_urlsafe(32)` makes it, as a handoff id is made.
_KEY = re.compile(r"[A-Za-z0-9_-]{43,128}")
_KEY_FILE_BYTES = 1024
_SETUP_SECONDS = 10.0
_CLIENT_ID_LIMIT = 64


class WatchError(Exception):
    """The watch's key cannot be read or kept; the message says why."""


class WatchKey:
    """The secret in the watch's link, in a file only its user may read."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> str | None:
        """The key; None where there is none yet. Raises `WatchError` for a file that is not one."""
        try:
            # Not following a link, not waiting on a pipe in the file's place.
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise WatchError(f"cannot read {self.path} ({error.strerror or error}).") from None
        with os.fdopen(descriptor, "rb") as file:
            found = os.fstat(file.fileno())
            if not stat.S_ISREG(found.st_mode):
                raise WatchError(f"{self.path} is not a plain file.")
            if found.st_mode & 0o077:
                raise WatchError(
                    f"{self.path} may be read by others, and it lets whoever reads it watch "
                    f"the browser. Run: chmod 600 {self.path}, or replace the key with "
                    "`adam watch --new`."
                )
            content = file.read(_KEY_FILE_BYTES).decode("ascii", "replace").strip()
        if not _KEY.fullmatch(content):
            raise WatchError(f"{self.path} holds no key. Make a new one with `adam watch --new`.")
        return content

    def make(self) -> str:
        """A new key in place of the old one, if any; the new key."""
        key = secrets.token_urlsafe(32)
        folder = self.path.parent
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle, name = tempfile.mkstemp(dir=folder, prefix=".watch-", suffix=".key")
        except OSError as error:
            raise WatchError(f"cannot write {self.path} ({error.strerror or error}).") from None
        written = Path(name)
        try:
            with os.fdopen(handle, "w") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(key + "\n")
                file.flush()
                os.fsync(file.fileno())
            # Moved into place whole, so a reader never finds half a key.
            written.replace(self.path)
        except OSError as error:
            raise WatchError(f"cannot write {self.path} ({error.strerror or error}).") from None
        finally:
            written.unlink(missing_ok=True)
        return key

    def ensure(self) -> str:
        """The key, made first where there is none."""
        return self.read() or self.make()


@dataclass(frozen=True)
class Watched:
    """The page the agent is working on: where the browser has it, and what the agent calls it."""

    connection: Connection
    target_id: str
    profile: str
    tab: str


class Handoffs(Protocol):
    """What the watch asks the desk about the requests for a person."""

    @property
    def busy(self) -> bool:
        """Whether a request for a person is open."""
        ...

    def person_at(self, target_id: str) -> str | None:
        """Where the tab `target_id` is handed over: the tab the person is in; None otherwise."""
        ...


class _Nobody:
    busy = False

    def person_at(self, target_id: str) -> str | None:
        return None


class _Screen:
    """One tab, filmed through a session of the watch's own."""

    def __init__(
        self,
        session: Session,
        watch: Watch,
        *,
        frame_seconds: float = FRAME_SECONDS,
        settle_seconds: float = SETTLE_SECONDS,
    ) -> None:
        self.session = session
        self._watch = watch
        self._frame_seconds = frame_seconds
        self._settle_seconds = settle_seconds
        self._unsubscribe = lambda: None
        self._location: tuple[str, str] | None = None
        self._reporting: asyncio.Task[None] | None = None
        self._settling: asyncio.Task[None] | None = None
        self._acks: set[asyncio.Task[None]] = set()
        # When the next acknowledgement may go, by the event loop's clock.
        self._next_ack = 0.0
        # Whether an acknowledgement was held back since the last picture.
        self._held_back = False

    async def start(self) -> None:
        """Start filming; raises what Chrome raises when the tab cannot be reached."""
        self._unsubscribe = self.session.subscribe(self._on_event)
        await self._start_screencast()
        loop = asyncio.get_running_loop()
        self._reporting = loop.create_task(self._report_location())
        self._settling = loop.create_task(self._settle())

    async def _start_screencast(self) -> None:
        # Chrome films one tab for two sessions at once, a handoff's and the
        # watch's (Chromium 158).
        await self.session.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": SCREENCAST_QUALITY,
                "maxWidth": SCREENCAST_MAX_WIDTH,
                "maxHeight": SCREENCAST_MAX_HEIGHT,
                "everyNthFrame": 1,
            },
            timeout=_SETUP_SECONDS,
        )

    async def stop(self) -> None:
        """Stop filming and let go of the tab: nothing of the watch stays switched on in it."""
        self._unsubscribe()
        work = [*self._acks, *(task for task in (self._reporting, self._settling) if task is not None)]
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        if not self.session.closed:
            with suppress(CDPError, TimeoutError):
                await self.session.send("Page.stopScreencast", timeout=_SETUP_SECONDS)
            await detach(self.session)

    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.screencastFrame":
            # Acknowledged whoever watches, but no faster than `FRAME_SECONDS`:
            # Chrome films no more while a few wait (see `live._Tab._on_frame`).
            loop = asyncio.get_running_loop()
            now = loop.time()
            delay = max(self._next_ack - now, 0.0)
            self._held_back = self._held_back or delay > 0
            self._next_ack = now + delay + self._frame_seconds
            task = loop.create_task(
                self._acknowledge(params.get("sessionId", 0), delay)
            )
            self._acks.add(task)
            task.add_done_callback(self._acks.discard)
            metadata = params.get("metadata", {})
            width, height = metadata.get("deviceWidth"), metadata.get("deviceHeight")
            data = params.get("data")
            if isinstance(width, int | float) and isinstance(height, int | float) and data:
                self._watch.frame(max(int(width), 1), max(int(height), 1), str(data))
        elif method == "Page.screencastVisibilityChanged":
            self._watch.notice({"t": "visible", "visible": params.get("visible") is not False})

    async def _report_location(self) -> None:
        """Say where the tab is, whenever its address or title changes."""
        while True:
            with suppress(CDPError, TimeoutError, KeyError, IndexError, TypeError):
                history = await self.session.send(
                    "Page.getNavigationHistory", timeout=_SETUP_SECONDS
                )
                entry = history["entries"][history["currentIndex"]]
                location = (str(entry.get("url", "")), str(entry.get("title", "")))
                if location != self._location:
                    self._location = location
                    self._watch.notice({"t": "page", "url": location[0], "title": location[1]})
            await asyncio.sleep(LOCATION_POLL_SECONDS)

    async def _acknowledge(self, frame: object, delay: float) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        await self._quietly("Page.screencastFrameAck", {"sessionId": frame})

    async def _settle(self) -> None:
        """Film the tab afresh once it has gone quiet after pictures were held back.

        A change that came while Chrome waited for acknowledgements is not
        filmed later by itself, and a page that stops changing then would
        stay shown as it was a moment before.
        """
        while True:
            await asyncio.sleep(self._settle_seconds / 2)
            quiet = asyncio.get_running_loop().time() - self._next_ack
            if self._held_back and quiet >= self._settle_seconds - self._frame_seconds:
                self._held_back = False
                with suppress(CDPError, TimeoutError):
                    await self.session.send("Page.stopScreencast", timeout=_SETUP_SECONDS)
                    await self._start_screencast()

    async def _quietly(self, method: str, params: dict[str, Any]) -> None:
        with suppress(CDPError, TimeoutError):
            await self.session.send(method, params, timeout=_SETUP_SECONDS)


# What the watch says before it has looked.
_NOTHING_YET: dict[str, Any] = {"t": "watch", "showing": False, "busy": False}


class Watch:
    """The picture of the page the agent is working on, for everyone who watches.

    It films only while someone watches, one tab at a time, and moves to
    the tab `where` names as it changes.
    """

    def __init__(
        self,
        where: Callable[[], Watched | None],
        handoffs: Handoffs | None = None,
        *,
        follow_seconds: float = FOLLOW_SECONDS,
        frame_seconds: float = FRAME_SECONDS,
        settle_seconds: float = SETTLE_SECONDS,
    ) -> None:
        """`where` says which page the agent is working on; None while there is none to show."""
        self._where = where
        self._handoffs: Handoffs = handoffs if handoffs is not None else _Nobody()
        self._follow_seconds = follow_seconds
        self._frame_seconds = frame_seconds
        self._settle_seconds = settle_seconds
        self._sinks: list[Sink] = []
        self._screen: _Screen | None = None
        # What is shown: the connection and the target; None while nothing is.
        self._showing: tuple[Connection, str] | None = None
        self._following: asyncio.Task[None] | None = None
        self._arranging = asyncio.Lock()
        # Held while the tab shown changes.
        self._filming = asyncio.Lock()
        self._seq = 0
        # What a newcomer is given first: the state, the page's address and
        # whether it is visible, and the last picture.
        self._state: dict[str, Any] = dict(_NOTHING_YET)
        self._notices: dict[str, dict[str, Any]] = {}
        self._frame: Frame | None = None
        # Screens being stopped: each stop runs to its end, whoever waited for it.
        self._stopping: set[asyncio.Task[None]] = set()
        # Set when a watcher's page is hidden or shown again, to look at once.
        self._looked = asyncio.Event()

    @property
    def watchers(self) -> int:
        return len(self._sinks)

    async def show(self, sink: Sink) -> None:
        """Send the picture to `sink` too, beginning with what is shown now."""
        async with self._arranging:
            self._sinks.append(sink)
            sink.notice(self._state)
            for notice in self._notices.values():
                sink.notice(notice)
            if self._frame is not None:
                sink.frame(self._frame)
            if self._following is None:
                self._following = asyncio.get_running_loop().create_task(self._follow())

    async def hide(self, sink: Sink | None = None) -> None:
        """Stop sending the picture to `sink`, or to everyone; stop filming once nobody watches."""
        async with self._arranging:
            if sink is None:
                self._sinks.clear()
            elif sink in self._sinks:
                self._sinks.remove(sink)
            if self._sinks:
                return
            following, self._following = self._following, None
        if following is not None:
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
        await completed(self._stop_filming())

    def looked(self) -> None:
        """A watcher's page was hidden or shown again: film only while one is in sight."""
        self._looked.set()

    def _in_sight(self) -> bool:
        """Whether a watcher's page can be seen; one that never said counts as seen."""
        return any(getattr(sink, "looking", True) is not False for sink in self._sinks)

    def frame(self, width: int, height: int, data: str) -> None:
        """A picture of the tab shown, for everyone who watches."""
        self._seq += 1
        self._frame = Frame(self._seq, width, height, data)
        for sink in tuple(self._sinks):
            sink.frame(self._frame)

    def notice(self, message: dict[str, Any]) -> None:
        """Something about the tab shown, for everyone who watches."""
        self._notices[str(message["t"])] = message
        for sink in tuple(self._sinks):
            sink.notice(message)

    async def _follow(self) -> None:
        while True:
            async with self._filming:
                try:
                    await self._look()
                except (CDPError, TimeoutError) as error:
                    _log.info("The watch could not show the agent's page: %s", error)
                    await self._show_nothing()
                    self._tell({"t": "watch", "showing": False, "trouble": True})
            self._looked.clear()
            with suppress(TimeoutError):
                async with asyncio.timeout(self._follow_seconds):
                    await self._looked.wait()

    async def _look(self) -> None:
        """Show the page the agent is working on, or the one a person has of it."""
        if not self._in_sight():
            # Nobody can see a picture now, as when every watch page is in a
            # tab behind another: the tab is not filmed for nobody.
            await self._show_nothing()
            self._tell({"t": "watch", "showing": False, "unseen": True})
            return
        watched = self._where()
        if watched is None:
            await self._show_nothing()
            self._tell({"t": "watch", "showing": False, "busy": self._handoffs.busy})
            return
        person = self._handoffs.person_at(watched.target_id)
        target = person or watched.target_id
        screen = self._screen
        if screen is None or screen.session.closed or self._showing != (watched.connection, target):
            await self._show_nothing()
            session = await _attach(watched.connection, target)
            screen = _Screen(
                session,
                self,
                frame_seconds=self._frame_seconds,
                settle_seconds=self._settle_seconds,
            )
            self._screen, self._showing = screen, (watched.connection, target)
            await screen.start()
        self._tell(
            {
                "t": "watch",
                "showing": True,
                "profile": watched.profile,
                "tab": watched.tab,
                # Whether a person works this page now, or another one.
                "handoff": "here" if person else "elsewhere" if self._handoffs.busy else None,
            }
        )

    def _tell(self, state: dict[str, Any]) -> None:
        if state != self._state:
            self._state = state
            for sink in tuple(self._sinks):
                sink.notice(state)

    async def _stop_filming(self) -> None:
        async with self._filming:
            await self._show_nothing()
            # Nobody watches: the next to come is told what is shown then.
            self._state = dict(_NOTHING_YET)
        # Also the stops of looks that were cancelled half way, and the
        # sessions that came after their look was.
        await asyncio.gather(*self._stopping, *_LEFT, return_exceptions=True)

    async def _show_nothing(self) -> None:
        """Stop filming. The stop runs to its end even where the caller is cancelled
        meanwhile, as the look is when the last watcher leaves: the session must
        not stay attached to the agent's tab, filming."""
        screen, self._screen, self._showing = self._screen, None, None
        self._frame = None
        self._notices.clear()
        if screen is not None:
            stopping = asyncio.get_running_loop().create_task(screen.stop())
            self._stopping.add(stopping)
            stopping.add_done_callback(self._stopping.discard)
            await asyncio.shield(stopping)


# Sessions attached for a look that was cancelled meanwhile, being detached.
_LEFT: set[asyncio.Task[None]] = set()


async def _attach(connection: Connection, target_id: str) -> Session:
    """A session of the watch's own on a tab; one that comes after its caller was cancelled is let go."""
    attaching = asyncio.ensure_future(
        asyncio.wait_for(connection.attach(target_id), _SETUP_SECONDS)
    )

    def let_go(done: asyncio.Future[Session]) -> None:
        if not done.cancelled() and done.exception() is None:
            task = asyncio.get_running_loop().create_task(detach(done.result()))
            _LEFT.add(task)
            task.add_done_callback(_LEFT.discard)

    try:
        return await asyncio.shield(attaching)
    except asyncio.CancelledError:
        attaching.add_done_callback(let_go)
        raise


class Watching:
    """The watch's routes on the desk's server, and who may use them."""

    def __init__(
        self,
        key: WatchKey,
        watch: Watch,
        *,
        origin: str,
        websocket_origin: str,
        most: int = MAX_WATCHERS,
    ) -> None:
        """`origin` is the desk's own, as browsers send it; `most` the bound on watchers."""
        self.key = key
        self.watch = watch
        self._origin = origin
        self._websocket_origin = websocket_origin
        self._most = most
        # Each watcher, and the key it came with.
        self._viewers: dict[Viewer, str] = {}
        self._guarding: asyncio.Task[None] | None = None
        self._closed = False

    def routes(self) -> list[BaseRoute]:
        """The page and its live view, and nothing else: no route takes anything from a watcher."""
        return [
            Route(PATH + "/{key}", self._serve_page, methods=["GET"]),
            WebSocketRoute(PATH + "/{key}/live", self._serve_live),
        ]

    async def close(self) -> None:
        """Send every watcher away and stop filming, for when the server shuts down."""
        self._closed = True
        for viewer in tuple(self._viewers):
            await viewer.leave({"t": "end"}, CLOSE_ENDED)
        guarding, self._guarding = self._guarding, None
        if guarding is not None:
            guarding.cancel()
            await asyncio.gather(guarding, return_exceptions=True)
        await self.watch.hide()

    def _current(self) -> str | None:
        try:
            return self.key.read()
        except WatchError as error:
            _log.warning("The watch is closed: %s", error)
            return None

    def _admits(self, given: str) -> str | None:
        """The key, where `given` is it; compared in constant time (see `Desk._find`)."""
        key = self._current()
        if key is not None and hmac.compare_digest(key.encode(), given.encode()):
            return key
        return None

    def _headers(self, nonce: str | None = None) -> dict[str, str]:
        return page.security_headers(nonce=nonce, websocket_origin=self._websocket_origin)

    async def _serve_page(self, request: Request) -> Response:
        if self._closed or self._admits(request.path_params["key"]) is None:
            return HTMLResponse(page.missing_page(), 404, self._headers())
        nonce = page.new_nonce()
        return HTMLResponse(page.watch_page(nonce=nonce), 200, self._headers(nonce))

    async def _serve_live(self, websocket: WebSocket) -> None:
        # Refused before the handshake: a page on another site must learn nothing.
        origin = websocket.headers.get("origin")
        key = self._admits(websocket.path_params["key"])
        if self._closed or origin is None or page.origin(origin) != self._origin or key is None:
            await websocket.close(1008)
            return
        await websocket.accept()
        if not await self._make_room():
            await dismiss(websocket, {"t": "busy"}, CLOSE_BUSY)
            return
        viewer = Viewer(
            websocket,
            websocket.query_params.get("client", "")[:_CLIENT_ID_LIMIT],
            shown=self.watch,
            greeting={"t": "hello", "heartbeat": HEARTBEAT_SECONDS, "view_only": True},
            on_closed=self._left,
            # No `act`: nothing a watcher sends goes anywhere. What its page
            # says of being in sight only decides whether the tab is filmed.
            on_looking=lambda _viewer: self.watch.looked(),
        )
        self._viewers[viewer] = key
        _log.info("Someone watches the browser (%s, %d now).", short(key), len(self._viewers))
        if self._guarding is None:
            self._guarding = asyncio.get_running_loop().create_task(self._guard())
        await viewer.run()

    async def _make_room(self) -> bool:
        """Whether one more may watch; one who has fallen silent makes room."""
        if len(self._viewers) < self._most:
            return True
        stale = next((viewer for viewer in self._viewers if viewer.stale), None)
        if stale is None:
            return False
        await stale.leave(None, CLOSE_ENDED)
        return len(self._viewers) < self._most

    def _left(self, viewer: Viewer) -> None:
        self._viewers.pop(viewer, None)

    async def _guard(self) -> None:
        """Send away whoever came with a key that has been replaced since."""
        try:
            while self._viewers:
                await asyncio.sleep(KEY_LOOK_SECONDS)
                key = self._current()
                for viewer, came_with in tuple(self._viewers.items()):
                    if key is None or not hmac.compare_digest(key.encode(), came_with.encode()):
                        await viewer.leave({"t": "replaced"}, CLOSE_REPLACED_LINK)
        finally:
            if self._guarding is asyncio.current_task():
                self._guarding = None
