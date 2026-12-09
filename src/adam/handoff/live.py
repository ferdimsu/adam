"""The live link between one person's browser and the page they have taken over.

`Takeover` is the browser side: it shows the page as a stream of JPEG frames
(`Page.startScreencast`), dispatches the person's input, and catches the three
things a stream of pictures cannot carry: file choosers, JavaScript dialogs
and drop-down lists, which the browser draws outside the page. It follows the
page into the tabs and windows it opens, because a sign-in often happens in
one. `Viewer` is the person's side: one WebSocket that must never fall behind,
because a view that lags by seconds cannot be operated.

A `Viewer` serves whatever it is shown (`Shown`), and hands on what the
person's browser sends only where it is given somewhere to hand it (`act`):
the view-only watch (`adam.handoff.watch`) uses it without, so that nothing
from its sockets reaches the browser.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import json
import logging
import sys
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from starlette.websockets import WebSocket

from ..chrome.cdp import CDPError, Connection, Session
from . import inputs
from .inputs import BadInput

_log = logging.getLogger(__name__)

# Quality 60 keeps text sharp at roughly a tenth of a megabyte per full frame.
SCREENCAST_QUALITY = 60
# Frames are scaled down to fit this box: a 1280 wide window passes unscaled,
# a high-density or very large one is reduced to what a laptop screen can show.
SCREENCAST_MAX_WIDTH = 1440
SCREENCAST_MAX_HEIGHT = 1440
# How long a frame may go unacknowledged by the person's browser before the
# next one is sent anyway, in case an acknowledgement never comes.
FRAME_ACK_TIMEOUT_SECONDS = 5.0
# A viewer that has been silent this long is taken for gone, so the person can
# get back in from a new tab without waiting for the old connection to time out.
# The page sends a heartbeat every HEARTBEAT_SECONDS.
HEARTBEAT_SECONDS = 5
VIEWER_STALE_SECONDS = 15.0
# Pointer moves are dropped while this many input commands await Chrome's
# answer: a page that has stopped responding must not pile them up.
INPUT_BACKLOG_LIMIT = 32
# The address bar is re-read at least this often; titles change without events.
LOCATION_POLL_SECONDS = 2.0

# Close codes the page understands.
CLOSE_REPLACED = 4000
CLOSE_BUSY = 4409
CLOSE_ENDED = 4410

_INPUT_TIMEOUT_SECONDS = 10.0
_SETUP_TIMEOUT_SECONDS = 10.0
_LOOKUP_TIMEOUT_SECONDS = 1.0
_CLEANUP_TIMEOUT_SECONDS = 5.0
_RELEASE_TIMEOUT_SECONDS = 2.0
# After this long without the page going away, the watch is simply set again.
_DETACH_WATCH_SECONDS = 24 * 3600.0
_MESSAGE_LIMIT_CHARS = 4 * inputs.TEXT_LIMIT_CHARS
_SELECT_LIMIT_OPTIONS = 500
_WORLD_NAME = "adam-handoff"
_KEY_UP_FIELDS = frozenset(
    {"key", "code", "windowsVirtualKeyCode", "nativeVirtualKeyCode", "location", "isKeypad"}
)
# Notices of which only the newest matters to someone who is behind.
_LATEST_ONLY = frozenset({"page", "visible", "watch"})
_NAVIGATION_EVENTS = frozenset(
    {
        "Page.frameNavigated",
        "Page.navigatedWithinDocument",
        "Page.domContentEventFired",
        "Page.loadEventFired",
    }
)
# Besides listing the options, this keeps the press that follows from opening
# the list in the browser: the press reaches the page like any other, but its
# default action is cancelled from the desk's own world, once.
_SELECT_OPTIONS = """function () {
  if (this.disabled || this.multiple || this.size > 1) return null;
  if (!this.adamHandoffPress) {
    this.adamHandoffPress = true;
    this.addEventListener('mousedown', (event) => {
      this.adamHandoffPress = false;
      event.preventDefault();
    }, { once: true });
  }
  const group = (option) => option.parentElement instanceof HTMLOptGroupElement
    ? option.parentElement : null;
  return {
    selected: this.selectedIndex,
    options: Array.from(this.options).slice(0, %d).map((option) => ({
      label: option.label || option.text,
      group: group(option) ? group(option).label : '',
      disabled: option.disabled || Boolean(group(option) && group(option).disabled),
    })),
  };
}""" % _SELECT_LIMIT_OPTIONS
_SELECT_CHOOSE = """function (index) {
  const option = this.options[index];
  if (!option || option.disabled || this.selectedIndex === index) return;
  this.selectedIndex = index;
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
}"""


# The loop only keeps weak references to tasks; these must finish even when
# the request handler that started them has been cancelled.
_CLEANUPS: set[asyncio.Task[None]] = set()
# How many takeovers follow new tabs on each connection. Target discovery is
# one switch for the whole browser, so it is turned off with the last of them.
_DISCOVERING: weakref.WeakKeyDictionary[Connection, int] = weakref.WeakKeyDictionary()


async def completed(work: Coroutine[Any, Any, None]) -> None:
    """Run cleanup to its end, even if whoever waits for it here is cancelled meanwhile."""
    task = asyncio.get_running_loop().create_task(work)
    _CLEANUPS.add(task)
    task.add_done_callback(_CLEANUPS.discard)
    await asyncio.shield(task)


@dataclass(frozen=True)
class Frame:
    """One picture of the page: a JPEG as Chrome sent it, and the page size it shows."""

    seq: int
    width: int
    height: int
    data: str


class Sink(Protocol):
    """Where a takeover sends what the person should see."""

    def frame(self, frame: Frame) -> None: ...

    def notice(self, message: dict[str, Any]) -> None: ...


class Shown(Protocol):
    """What a `Viewer` shows: started for it when it arrives, stopped when it leaves."""

    async def show(self, sink: Sink) -> None: ...

    async def hide(self, sink: Sink | None = None) -> None: ...


@dataclass(frozen=True)
class _Chooser:
    backend_node_id: int
    frame_id: str
    multiple: bool
    # Where the file field lives: the tab's session, or that of a frame of another site.
    session: Session


# A frame of another site runs in a process of its own, which Chrome shows as a
# target of its own. Its file choosers are reported there and nowhere else.
_FOLLOW_FRAMES = {
    "autoAttach": True,
    "waitForDebuggerOnStart": False,
    "flatten": True,
    "filter": [{"type": "iframe"}],
}
_FOLLOW_NOTHING = {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True}


@dataclass(frozen=True)
class _Select:
    backend_node_id: int
    object_id: str


class DocumentWatch:
    """Notices when a document has gone: its frame moved on, its tab closed, the browser quit.

    It listens through a session of its own, so it works for as long as it is
    needed, whatever the takeover and the agent do with theirs.
    """

    def __init__(self, session: Session, frame_id: str) -> None:
        self._session = session
        self._frame_id = frame_id
        self._gone = asyncio.Event()
        self._detached = False
        self._unsubscribe = session.connection.subscribe(self._on_event)

    @classmethod
    async def start(cls, connection: Connection, target_id: str, frame_id: str) -> DocumentWatch:
        """Watch the document now in a frame of a tab; raises if the tab cannot be reached."""
        async with asyncio.timeout(_SETUP_TIMEOUT_SECONDS):
            session = await connection.attach(target_id)
        watch = cls(session, frame_id)
        try:
            # Navigations are only reported while the Page domain is on.
            await session.send("Page.enable", timeout=_SETUP_TIMEOUT_SECONDS)
        except BaseException:
            await watch.stop()
            raise
        return watch

    @property
    def gone(self) -> bool:
        return self._gone.is_set() or self._session.connection.closed

    async def wait(self, seconds: float) -> None:
        """Wait until the document has gone, but no longer than `seconds`."""
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._gone.wait()

    async def stop(self) -> None:
        self._unsubscribe()
        connection = self._session.connection
        if self._detached or connection.closed:
            return
        self._detached = True
        await detach(self._session)

    def _on_event(self, method: str, params: dict[str, Any], session_id: str | None) -> None:
        own = self._session.session_id
        if session_id is None:
            if method == "Target.detachedFromTarget" and params.get("sessionId") == own:
                self._detached = True
                self._gone.set()
        elif session_id == own and self._ends_document(method, params):
            self._gone.set()

    def _ends_document(self, method: str, params: dict[str, Any]) -> bool:
        if method == "Page.frameNavigated":
            frame = params.get("frame", {})
            # A new document in the frame itself, or in the page around it.
            return frame.get("id") == self._frame_id or "parentId" not in frame
        if method == "Page.frameDetached":
            return params.get("frameId") == self._frame_id
        return method == "Inspector.targetCrashed"


@dataclass(frozen=True)
class Attached:
    """Files a page was given, and the watch on the document that holds them."""

    files: tuple[Path, ...]
    document: DocumentWatch


class Takeover:
    """One browser page, and the tabs it opens, for as long as a person may operate them.

    The person is always in the newest tab that is still open: a sign-in
    window while there is one, the page that opened it once it has closed.
    """

    def __init__(self, session: Session, *, mac: bool = sys.platform == "darwin") -> None:
        self.session = session
        self.gone: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.mac = mac
        self._sink: Sink | None = None
        self._first = _Tab(session, self, popup=False)
        # Every tab that is followed, by target id; None while it is being attached.
        self._following: dict[str, _Tab | None] = {session.target_id: self._first}
        # The tabs being taken up right now.
        self._adopting: set[asyncio.Task[None]] = set()
        # The tabs that can be shown, oldest first.
        self._tabs = [self._first]
        self._showing: _Tab | None = None
        self._arranging = asyncio.Lock()
        self._work: set[asyncio.Task[None]] = set()
        self._unsubscribe = lambda: None
        self._detached: asyncio.Future[dict[str, Any]] | None = None
        self._discovering = False
        self._seq = 0
        self._stopped = False

    @property
    def person_in(self) -> str:
        """The target id of the tab the person is in: the newest of those followed that is open."""
        return self._tabs[-1].session.target_id

    @property
    def wants_file(self) -> bool:
        """Whether the tab the person is in has asked for a file and is still waiting for it."""
        return self._tabs[-1].wants_file

    @property
    def files_waiting(self) -> int:
        """How many files of an unfinished choice have been received."""
        return self._tabs[-1].files_waiting

    async def start(self) -> None:
        """Begin watching the page; raises what Chrome raises when the page cannot be reached."""
        self._unsubscribe = self.session.connection.subscribe(self._on_browser_event)
        self._watch_for_detach()
        await self._first.start()
        await self._discover()

    async def stop(self) -> None:
        """Give the page back: nothing of the handoff stays switched on in it or in its tabs.

        Tabs the page opened stay open; only the desk's hold on them ends.
        """
        if self._stopped:
            return
        self._stopped = True
        # Whatever listens goes first and at once, so that even a stop that is
        # cut short leaves nothing behind that reacts to the browser.
        self._unsubscribe()
        if self._detached is not None:
            self._detached.cancel()
        tabs = [tab for tab in self._following.values() if tab is not None]
        for tab in tabs:
            tab.release()
        work = tuple(self._work)
        for task in work:
            task.cancel()
        await asyncio.gather(*work, return_exceptions=True)
        for tab in tabs:
            # Nobody answered; an open dialog would block whoever uses the tab next.
            await tab.dismiss_dialog()
        await self.hide()
        for tab in tabs:
            await tab.stop()
        await self._stop_discovering()

    async def show(self, sink: Sink) -> None:
        """Start sending the page to `sink`, beginning with whatever is waiting for the person."""
        async with self._arranging:
            await self._put_away()
            self._sink = sink
            await self._bring_up()

    async def hide(self, sink: Sink | None = None) -> None:
        """Stop sending the page anywhere and let go of every key and button held down.

        With `sink`, only where the page is still sent there.
        """
        async with self._arranging:
            if sink is not None and sink is not self._sink:
                return
            self._sink = None
            await self._put_away()

    async def input(self, message: dict[str, Any]) -> None:
        """Carry out one message from the person's browser; raises `BadInput` if it is malformed."""
        await self._tabs[-1].input(message)

    async def add_file(self, path: Path, *, more: bool) -> Attached | None:
        """Take one received file for the waiting file chooser.

        With `more`, further files of the same choice follow. With the last
        one the chooser gets them all, as if the person had picked them in the
        browser itself. Returns what the page was given, or None: not yet.
        """
        return await self._tabs[-1].add_file(path, more=more)

    def tab_notice(self, tab: _Tab, message: dict[str, Any]) -> None:
        """Pass on what a tab has to say, if it is the one the person sees."""
        if tab is self._showing and self._sink is not None:
            self._sink.notice(message)

    def tab_frame(self, tab: _Tab, width: int, height: int, data: str) -> None:
        if tab is self._showing and self._sink is not None:
            self._seq += 1
            self._sink.frame(Frame(self._seq, width, height, data))

    def tab_crashed(self, tab: _Tab) -> None:
        if tab is self._first:
            self._lose("The browser page crashed.")
        else:
            self._on_target_gone(tab.session.target_id)

    async def _put_away(self) -> None:
        shown, self._showing = self._showing, None
        if shown is not None:
            await shown.hide()

    async def _bring_up(self) -> None:
        """Show the tab the person is in, if anyone is watching."""
        if self._sink is None or self._stopped:
            return
        tab = self._showing = self._tabs[-1]
        # First, so the person's page puts away what the tab before had asked for.
        self._sink.notice({"t": "tab", "popup": tab.popup})
        await tab.show()

    async def _rearrange(self) -> None:
        """After a tab came or went: show the newest one to whoever is watching."""
        async with self._arranging:
            wanted = self._tabs[-1] if self._sink is not None and not self._stopped else None
            if self._showing is wanted:
                return
            await self._put_away()
            try:
                await self._bring_up()
            except (CDPError, TimeoutError) as error:
                _log.info("A tab could not be shown: %s", error)

    async def _discover(self) -> None:
        """Have the browser announce new tabs, and take up those the page has open already."""
        connection = self.session.connection
        self._discovering = True
        _DISCOVERING[connection] = _DISCOVERING.get(connection, 0) + 1
        await connection.send(
            "Target.setDiscoverTargets", {"discover": True}, timeout=_SETUP_TIMEOUT_SECONDS
        )
        found = await connection.send("Target.getTargets", timeout=_SETUP_TIMEOUT_SECONDS)
        listed = found.get("targetInfos", [])
        # A tab can be listed before the one that opened it, so the list is
        # gone through until a pass finds no more of ours.
        while [task for info in listed if (task := self._on_target(info))]:
            pass
        # Whoever opens the link first is put straight into the tab that is in
        # front. The browser also announces every open tab by itself when asked
        # to discover them, and a tab taken up from that announcement counts too.
        while adopting := tuple(self._adopting):
            await asyncio.gather(*adopting, return_exceptions=True)

    async def _stop_discovering(self) -> None:
        if not self._discovering:
            return
        self._discovering = False
        connection = self.session.connection
        others = _DISCOVERING.get(connection, 1) - 1
        if others > 0:
            _DISCOVERING[connection] = others
            return
        _DISCOVERING.pop(connection, None)
        if not connection.closed:
            await _tell_browser(connection, "Target.setDiscoverTargets", {"discover": False})

    def _on_browser_event(
        self, method: str, params: dict[str, Any], session_id: str | None
    ) -> None:
        if session_id is not None or self._stopped:
            return
        if method == "Target.targetCreated":
            self._on_target(params.get("targetInfo", {}))
        elif method in ("Target.targetDestroyed", "Target.targetCrashed"):
            self._on_target_gone(params.get("targetId"))
        elif method == "Target.detachedFromTarget":
            ended = params.get("sessionId")
            for target_id, tab in self._following.items():
                if tab is not None and tab.session.session_id == ended:
                    self._on_target_gone(target_id)
                    break

    def _on_target(self, info: dict[str, Any]) -> asyncio.Task[None] | None:
        """Follow a tab if one of ours opened it; the work of taking it up, if so."""
        target_id = info.get("targetId")
        if not isinstance(target_id, str):
            return None
        ours = (
            info.get("type") == "page"
            and target_id not in self._following
            and info.get("openerId") in self._following
        )
        if not ours or self._stopped or self.gone.done():
            return None
        self._following[target_id] = None
        task = self._spawn(self._adopt(target_id))
        self._adopting.add(task)
        task.add_done_callback(self._adopting.discard)
        return task

    async def _adopt(self, target_id: str) -> None:
        """Attach to a new tab and put the person in it."""
        try:
            async with asyncio.timeout(_SETUP_TIMEOUT_SECONDS):
                session = await self.session.connection.attach(target_id)
        except (CDPError, TimeoutError) as error:
            _log.debug("A new tab could not be followed: %s", error)
            self._following.pop(target_id, None)
            return
        tab = _Tab(session, self, popup=True)
        if target_id not in self._following:
            # It closed while the desk was attaching.
            return
        self._following[target_id] = tab
        try:
            await tab.start()
        except (CDPError, TimeoutError) as error:
            _log.debug("A new tab could not be followed: %s", error)
            if self._following.get(target_id) is tab:
                del self._following[target_id]
                await tab.stop()
            return
        if self._following.get(target_id) is tab and not self._stopped:
            self._tabs.append(tab)
            await self._rearrange()

    def _on_target_gone(self, target_id: object) -> None:
        # The first page going away ends the handoff; that is watched for separately.
        if not isinstance(target_id, str) or target_id == self.session.target_id:
            return
        tab = self._following.pop(target_id, None)
        if tab is None:
            return
        tab.closed = True
        tab.release()
        if tab in self._tabs:
            self._tabs.remove(tab)
            self._spawn(self._rearrange())

    def _watch_for_detach(self) -> None:
        own = self.session.session_id
        self._detached = self.session.connection.expect(
            "Target.detachedFromTarget",
            predicate=lambda params: params.get("sessionId") == own,
            timeout=_DETACH_WATCH_SECONDS,
        )
        self._detached.add_done_callback(self._on_detach_watch_done)

    def _on_detach_watch_done(self, watch: asyncio.Future[dict[str, Any]]) -> None:
        if watch.cancelled() or self._stopped:
            return
        error = watch.exception()
        if error is None:
            self._lose("The browser page was closed.")
        elif isinstance(error, TimeoutError):
            self._watch_for_detach()
        else:
            self._lose("The browser was closed.")

    def _lose(self, reason: str) -> None:
        if not self.gone.done():
            self._first.closed = True
            self.gone.set_result(reason)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)
        return task


class _Tab:
    """One tab of a takeover: its picture, the person's input to it, and what it asks them for."""

    def __init__(self, session: Session, takeover: Takeover, *, popup: bool) -> None:
        self.session = session
        self.popup = popup
        # Set once the tab has closed or crashed: nothing more is sent to it.
        self.closed = False
        self._takeover = takeover
        self._unsubscribe = lambda: None
        self._tasks: set[asyncio.Task[None]] = set()
        self._location_task: asyncio.Task[None] | None = None
        self._location_changed = asyncio.Event()
        self._location: tuple[str, str] | None = None
        self._viewport = (1280, 720)
        self._position: tuple[float, float] | None = None
        self._held = 0
        self._keys_down: dict[str, dict[str, Any]] = {}
        self._chooser: _Chooser | None = None
        self._dialog: dict[str, Any] | None = None
        self._select: _Select | None = None
        self._files: list[Path] = []
        # The frames of other sites in this tab, by session, and how to stop listening to each.
        self._frames: dict[str, tuple[Session, Callable[[], None]]] = {}

    @property
    def wants_file(self) -> bool:
        return self._chooser is not None

    @property
    def files_waiting(self) -> int:
        return len(self._files)

    async def start(self) -> None:
        """Begin watching the tab; raises what Chrome raises when it cannot be reached."""
        self._unsubscribe = self.session.subscribe(self._on_event)
        # File chooser and dialog events are only sent while the Page domain is on.
        await self.session.send("Page.enable", timeout=_SETUP_TIMEOUT_SECONDS)
        await self.session.send(
            "Page.setInterceptFileChooserDialog",
            {"enabled": True},
            timeout=_SETUP_TIMEOUT_SECONDS,
        )
        await self.session.send(
            "Target.setAutoAttach", _FOLLOW_FRAMES, timeout=_SETUP_TIMEOUT_SECONDS
        )

    def release(self) -> None:
        """Stop listening to the tab."""
        self._unsubscribe()
        self._unsubscribe = lambda: None
        for frame, unsubscribe in self._frames.values():
            unsubscribe()
            self._frames[frame.session_id] = (frame, lambda: None)

    async def dismiss_dialog(self) -> None:
        if self._dialog is not None and not self.closed:
            await self._quietly("Page.handleJavaScriptDialog", {"accept": False})

    async def stop(self) -> None:
        """Switch off what `start` switched on."""
        self.release()
        self._chooser = self._dialog = self._select = None
        self._files.clear()
        frames, self._frames = list(self._frames), {}
        if self.closed:
            return
        if self.popup:
            # The session is ours alone: ending it switches off all it switched
            # on, and ends the sessions of the frames with it.
            self.closed = True
            await detach(self.session)
        else:
            # The Page domain stays on, and so does the interception of file
            # choosers. The agent's driver uses this same session and wants
            # both, and Chrome keeps no count of who switched them on:
            # switching them off here would take them from the driver too.
            await self._quietly("Target.setAutoAttach", _FOLLOW_NOTHING)
            for session_id in frames:
                await self._quietly("Target.detachFromTarget", {"sessionId": session_id})

    async def show(self) -> None:
        """Start sending the tab's picture, beginning with whatever is waiting for the person."""
        self._location = None
        if self._dialog is not None:
            self._notice(self._dialog)
        if self._chooser is not None:
            self._notice({"t": "file", "multiple": self._chooser.multiple})
        self._location_task = asyncio.get_running_loop().create_task(self._report_location())
        await self.session.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": SCREENCAST_QUALITY,
                "maxWidth": SCREENCAST_MAX_WIDTH,
                "maxHeight": SCREENCAST_MAX_HEIGHT,
                "everyNthFrame": 1,
            },
            timeout=_SETUP_TIMEOUT_SECONDS,
        )

    async def hide(self) -> None:
        """Stop sending the picture and let go of every key and button held down."""
        self._select = None
        if self._location_task is not None:
            self._location_task.cancel()
            await asyncio.gather(self._location_task, return_exceptions=True)
            self._location_task = None
        self._release_input()
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=_RELEASE_TIMEOUT_SECONDS)
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if not self.closed:
            await self._quietly("Page.stopScreencast")

    async def input(self, message: dict[str, Any]) -> None:
        match message.get("t"):
            case "mouse":
                await self._mouse(message)
            case "wheel":
                at = inputs.point(message, self._viewport)
                self._fire("Input.dispatchMouseEvent", inputs.wheel_event(message, at, self._held))
            case "key":
                self._key(message)
            case "text":
                self._fire("Input.insertText", {"text": inputs.inserted_text(message)})
            case "dialog":
                self._answer_dialog(message)
            case "select":
                await self._choose(message.get("index"))
            case "select_cancel":
                await self._choose(None)
            case "file_cancel":
                self._chooser = None
                self._files.clear()
            case other:
                raise BadInput(f"Unknown message type {other!r}.")

    async def add_file(self, path: Path, *, more: bool) -> Attached | None:
        chooser = self._chooser
        if chooser is None:
            raise CDPError("The page is not asking for a file.")
        if not chooser.multiple:
            self._files.clear()
        self._files.append(path)
        if more and chooser.multiple:
            return None
        files, self._files = tuple(self._files), []
        # Watched from before the page has the files, so its leaving cannot be missed.
        document = await DocumentWatch.start(
            self.session.connection, chooser.session.target_id, chooser.frame_id
        )
        try:
            await chooser.session.send(
                "DOM.setFileInputFiles",
                {"files": [str(file) for file in files], "backendNodeId": chooser.backend_node_id},
                timeout=_SETUP_TIMEOUT_SECONDS,
            )
        except BaseException:
            await document.stop()
            raise
        self._chooser = None
        self._notice({"t": "file_done", "count": len(files)})
        return Attached(files, document)

    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Page.screencastFrame":
            self._on_frame(params)
        elif method == "Page.fileChooserOpened":
            self._on_file_chooser(params, self.session)
        elif method == "Target.attachedToTarget":
            self._on_frame_attached(params)
        elif method == "Target.detachedFromTarget":
            self._on_frame_detached(params)
        elif method == "Page.javascriptDialogOpening":
            self._dialog = {
                "t": "dialog",
                "kind": str(params.get("type", "alert")),
                "message": str(params.get("message", "")),
                "default": str(params.get("defaultPrompt", "")),
            }
            self._notice(self._dialog)
        elif method == "Page.javascriptDialogClosed":
            self._dialog = None
            self._notice({"t": "dialog_closed"})
        elif method == "Page.screencastVisibilityChanged":
            self._notice({"t": "visible", "visible": params.get("visible") is not False})
        elif method == "Inspector.targetCrashed":
            self._takeover.tab_crashed(self)
        elif method in _NAVIGATION_EVENTS:
            self._location_changed.set()

    def _on_frame(self, params: dict[str, Any]) -> None:
        # Acknowledged at once, whatever the person's connection does: Chrome
        # stops capturing after a few unacknowledged frames and does not resend
        # what it skipped, which would leave the person looking at an old page.
        self._fire("Page.screencastFrameAck", {"sessionId": params.get("sessionId", 0)})
        metadata = params.get("metadata", {})
        width, height = metadata.get("deviceWidth"), metadata.get("deviceHeight")
        data = params.get("data")
        if not (isinstance(width, int | float) and isinstance(height, int | float) and data):
            return
        self._viewport = (max(int(width), 1), max(int(height), 1))
        self._takeover.tab_frame(self, *self._viewport, data)

    def _on_file_chooser(self, params: dict[str, Any], session: Session) -> None:
        node = params.get("backendNodeId")
        if not isinstance(node, int):
            # Opened by script without a file input: there is nothing to set files on.
            self._notice({"t": "file_unsupported"})
            return
        self._files.clear()
        multiple = params.get("mode") == "selectMultiple"
        self._chooser = _Chooser(node, str(params.get("frameId", "")), multiple, session)
        self._notice({"t": "file", "multiple": multiple})

    def _on_frame_attached(self, params: dict[str, Any]) -> None:
        """Take up a frame of another site, to hear of the file choosers it opens."""
        info = params.get("targetInfo", {})
        session_id = params.get("sessionId")
        if info.get("type") != "iframe" or not isinstance(session_id, str) or self.closed:
            return
        frame = Session(self.session.connection, session_id, str(info.get("targetId", "")))
        listener = frame.subscribe(functools.partial(self._on_frame_event, frame))
        self._frames[session_id] = (frame, listener)
        # File choosers are only reported while the Page domain is on.
        self._fire("Page.enable", {}, session=frame)
        self._fire("Page.setInterceptFileChooserDialog", {"enabled": True}, session=frame)
        # And the frames of yet another site inside this one.
        self._fire("Target.setAutoAttach", _FOLLOW_FRAMES, session=frame)

    def _on_frame_detached(self, params: dict[str, Any]) -> None:
        frame, unsubscribe = self._frames.pop(str(params.get("sessionId")), (None, None))
        if frame is None or unsubscribe is None:
            return
        unsubscribe()
        if self._chooser is not None and self._chooser.session is frame:
            # The frame that asked for a file has gone, and its question with it.
            self._chooser = None
            self._files.clear()

    def _on_frame_event(self, frame: Session, method: str, params: dict[str, Any]) -> None:
        if method == "Page.fileChooserOpened":
            self._on_file_chooser(params, frame)
        elif method == "Target.attachedToTarget":
            self._on_frame_attached(params)
        elif method == "Target.detachedFromTarget":
            self._on_frame_detached(params)

    async def _mouse(self, message: dict[str, Any]) -> None:
        at = inputs.point(message, self._viewport)
        held = inputs.modifiers(message)
        action = message.get("a")
        if action == "move":
            self._move(at, held)
            return
        name = inputs.button(message)
        count = inputs.click_count(message)
        bit = inputs.BUTTON_BITS[name]
        if action == "down":
            if self._held & bit:
                return
            on_list = name == "left" and await self._open_select(at)
            if at != self._position:
                self._move(at, held, droppable=False)
            self._held |= bit
            self._press("mousePressed", at, name, count, held)
            if on_list and self._select is not None:
                # The press was kept from opening the list, and with that from
                # moving the focus there as a press on a list does.
                self._fire("DOM.focus", {"backendNodeId": self._select.backend_node_id})
        elif action == "up":
            if self._held & bit:
                self._held &= ~bit
                self._press("mouseReleased", at, name, count, held)
        else:
            raise BadInput(f"Unknown mouse action {action!r}.")

    def _move(self, at: tuple[float, float], modifiers: int, *, droppable: bool = True) -> None:
        self._position = at
        event = inputs.mouse_event(
            "mouseMoved",
            at,
            button=inputs.held_button(self._held),
            held=self._held,
            count=0,
            modifiers=modifiers,
        )
        self._fire("Input.dispatchMouseEvent", event, droppable=droppable)

    def _press(
        self, kind: str, at: tuple[float, float], name: str, count: int, modifiers: int
    ) -> None:
        self._position = at
        event = inputs.mouse_event(
            kind, at, button=name, held=self._held, count=count, modifiers=modifiers
        )
        self._fire("Input.dispatchMouseEvent", event)

    def _key(self, message: dict[str, Any]) -> None:
        action = message.get("a")
        if action not in ("down", "up"):
            raise BadInput(f"Unknown key action {action!r}.")
        event = inputs.key_event(message, down=action == "down", mac=self._takeover.mac)
        name = event["code"] or event["key"]
        if action == "down":
            self._keys_down[name] = event
        elif self._keys_down.pop(name, None) is None:
            return
        self._fire("Input.dispatchKeyEvent", event)

    def _release_input(self) -> None:
        """Lift what the person left pressed, so the page is not stuck mid-drag or mid-shortcut."""
        if self.closed:
            return
        at = self._position or (0.0, 0.0)
        for name, bit in inputs.BUTTON_BITS.items():
            if self._held & bit:
                self._held &= ~bit
                self._press("mouseReleased", at, name, 1, 0)
        for event in self._keys_down.values():
            released = {key: value for key, value in event.items() if key in _KEY_UP_FIELDS}
            self._fire("Input.dispatchKeyEvent", {**released, "type": "keyUp", "modifiers": 0})
        self._keys_down.clear()

    def _answer_dialog(self, message: dict[str, Any]) -> None:
        if self._dialog is None:
            return
        answer: dict[str, Any] = {"accept": message.get("accept") is True}
        text = message.get("text")
        if isinstance(text, str) and self._dialog["kind"] == "prompt":
            answer["promptText"] = text[: inputs.TEXT_LIMIT_CHARS]
        self._fire("Page.handleJavaScriptDialog", answer)

    async def _open_select(self, at: tuple[float, float]) -> bool:
        """If a drop-down list is at this point, offer its options to the person instead.

        Chrome draws an open list in a window of its own, which the screencast
        does not show (on macOS a system menu that holds the browser up until
        it is closed), so a press that opened one would leave the person
        looking at nothing while the page waits for a choice. The press itself
        still goes to the page; only the opening is prevented.
        """
        if self._dialog is not None:
            return False
        try:
            async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                found = await self.session.send(
                    "DOM.getNodeForLocation", {"x": int(at[0]), "y": int(at[1])}
                )
                node = found["backendNodeId"]
                described = await self.session.send("DOM.describeNode", {"backendNodeId": node})
                if described["node"].get("nodeName") != "SELECT":
                    return False
                # A world of the desk's own, so the page's scripts do not see its script run.
                world = await self.session.send(
                    "Page.createIsolatedWorld",
                    {"frameId": found["frameId"], "worldName": _WORLD_NAME},
                )
                resolved = await self.session.send(
                    "DOM.resolveNode",
                    {"backendNodeId": node, "executionContextId": world["executionContextId"]},
                )
                object_id = resolved["object"]["objectId"]
                listed = await self.session.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": object_id,
                        "functionDeclaration": _SELECT_OPTIONS,
                        "returnByValue": True,
                    },
                )
        except (CDPError, TimeoutError, KeyError):
            return False
        options = listed.get("result", {}).get("value")
        if not isinstance(options, dict):
            return False
        self._select = _Select(node, object_id)
        self._notice({"t": "select", **options})
        return True

    async def _choose(self, index: object) -> None:
        """Apply the person's choice from the offered list; None closes it without one."""
        select, self._select = self._select, None
        if select is None:
            return
        try:
            if index is None:
                return
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                raise BadInput(f"An option is chosen by its position, not {index!r}.")
            # The person may have clicked elsewhere since the list was offered.
            await self._quietly("DOM.focus", {"backendNodeId": select.backend_node_id})
            await self._quietly(
                "Runtime.callFunctionOn",
                {
                    "objectId": select.object_id,
                    "functionDeclaration": _SELECT_CHOOSE,
                    "arguments": [{"value": index}],
                },
            )
        finally:
            await self._quietly("Runtime.releaseObject", {"objectId": select.object_id})

    async def _report_location(self) -> None:
        """Tell the person where they are, whenever the address or the title changes."""
        while True:
            self._location_changed.clear()
            with suppress(CDPError, TimeoutError, KeyError, IndexError):
                history = await self.session.send(
                    "Page.getNavigationHistory", timeout=_SETUP_TIMEOUT_SECONDS
                )
                entry = history["entries"][history["currentIndex"]]
                location = (str(entry.get("url", "")), str(entry.get("title", "")))
                if location != self._location:
                    self._location = location
                    self._notice({"t": "page", "url": location[0], "title": location[1]})
            with suppress(TimeoutError):
                async with asyncio.timeout(LOCATION_POLL_SECONDS):
                    await self._location_changed.wait()

    def _notice(self, message: dict[str, Any]) -> None:
        self._takeover.tab_notice(self, message)

    def _fire(
        self,
        method: str,
        params: dict[str, Any],
        *,
        droppable: bool = False,
        session: Session | None = None,
    ) -> None:
        """Send a command without waiting for its answer, in the order of the calls.

        Waiting would make every event queue behind the one before it, and a
        click that opens a dialog is not answered until the dialog is closed.
        `session` is that of a frame, where the command is not for the tab itself.
        """
        if self.closed or (droppable and len(self._tasks) >= INPUT_BACKLOG_LIMIT):
            return
        task = asyncio.get_running_loop().create_task(self._quietly(method, params, session))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _quietly(
        self, method: str, params: dict[str, Any] | None = None, session: Session | None = None
    ) -> None:
        try:
            await (session or self.session).send(method, params, timeout=_INPUT_TIMEOUT_SECONDS)
        except (CDPError, TimeoutError) as error:
            _log.debug("%s was not carried out: %s", method, error)


async def detach(session: Session) -> None:
    """End a session the desk attached itself; the tab it was on is not touched."""
    await _tell_browser(
        session.connection, "Target.detachFromTarget", {"sessionId": session.session_id}
    )


async def _tell_browser(connection: Connection, method: str, params: dict[str, Any]) -> None:
    """Send the browser itself a command whose failure changes nothing."""
    try:
        await connection.send(method, params, timeout=_CLEANUP_TIMEOUT_SECONDS)
    except (CDPError, TimeoutError) as error:
        _log.debug("%s was not carried out: %s", method, error)


class Viewer:
    """One person looking at a page over one WebSocket: the one working a handoff, or one watching.

    It shows what `shown` sends it, and hands what the person's browser
    sends to `act`; without `act`, nothing the browser sends goes anywhere
    but to the viewer's own acknowledgements and heartbeats.
    """

    def __init__(
        self,
        websocket: WebSocket,
        client: str,
        *,
        shown: Shown | None,
        greeting: dict[str, Any],
        on_closed: Callable[[Viewer], None],
        act: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_looking: Callable[[Viewer], None] | None = None,
    ) -> None:
        """`on_looking` is told when the person's page says it was hidden or shown (`looking`)."""
        self.client = client
        # Whether the person's page can be seen, as it says: a page in a tab
        # behind another cannot. Trusted for nothing but whether to film.
        self.looking = True
        self._on_looking = on_looking
        self._on_closed = on_closed
        self.closed = asyncio.Event()
        self.frames_sent = 0
        self.frames_dropped = 0
        self._websocket = websocket
        self._shown = shown
        self._act = act
        self._loop = asyncio.get_running_loop()
        self._last_heard = self._loop.time()
        self._notices: deque[dict[str, Any]] = deque([greeting])
        self._frame: Frame | None = None
        self._unacked: int | None = None
        self._ack_deadline = 0.0
        self._wake = asyncio.Event()
        self._wake.set()
        self._leave = asyncio.Event()
        self._farewell: dict[str, Any] | None = None
        self._close_code = 1000

    @property
    def stale(self) -> bool:
        """Whether the person's browser has been silent for too long to still be there."""
        return self._loop.time() - self._last_heard > VIEWER_STALE_SECONDS

    def frame(self, frame: Frame) -> None:
        # Only the newest picture is worth sending: one that waited is dropped.
        if self._frame is not None:
            self.frames_dropped += 1
        self._frame = frame
        self._wake.set()

    def notice(self, message: dict[str, Any]) -> None:
        if message.get("t") in _LATEST_ONLY:
            self._notices = deque(
                waiting for waiting in self._notices if waiting.get("t") != message["t"]
            )
        self._notices.append(message)
        self._wake.set()

    async def run(self) -> None:
        """Serve the person until they leave or are asked to; always cleans up after itself."""
        work = [
            self._loop.create_task(self._receive()),
            self._loop.create_task(self._send()),
            self._loop.create_task(self._leave.wait()),
        ]
        try:
            if self._shown is not None:
                await self._shown.show(self)
            await asyncio.wait(work, return_when=asyncio.FIRST_COMPLETED)
        except (CDPError, TimeoutError) as error:
            _log.info("The live view could not be started: %s", error)
            self._farewell = {"t": "trouble"}
        finally:
            # The server may cancel this handler, and the page must still be
            # released and the socket closed.
            await completed(self._clean_up(work))

    async def leave(self, farewell: dict[str, Any] | None, code: int) -> None:
        """Ask the viewer to go, with a last message, and wait until it has."""
        if not self._leave.is_set():
            self._farewell = farewell
            self._close_code = code
            self._leave.set()
        with suppress(TimeoutError):
            async with asyncio.timeout(2 * _CLEANUP_TIMEOUT_SECONDS):
                await self.closed.wait()

    async def _clean_up(self, work: list[asyncio.Task[Any]]) -> None:
        try:
            for task in work:
                task.cancel()
            await asyncio.gather(*work, return_exceptions=True)
            if self._shown is not None:
                await self._shown.hide(self)
            with suppress(Exception):
                async with asyncio.timeout(_CLEANUP_TIMEOUT_SECONDS):
                    if self._farewell is not None:
                        await self._websocket.send_text(json.dumps(self._farewell))
                    await self._websocket.close(self._close_code)
        finally:
            self.closed.set()
            self._on_closed(self)

    async def _receive(self) -> None:
        while True:
            message = await self._websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            self._last_heard = self._loop.time()
            text = message.get("text")
            if not isinstance(text, str) or len(text) > _MESSAGE_LIMIT_CHARS:
                continue
            try:
                # What JSON can hold; float stands for every number.
                data: dict[str, Any] | list[Any] | str | float | None = json.loads(text)
            except ValueError:
                continue
            if isinstance(data, dict):
                await self._handle(data)

    async def _handle(self, data: dict[str, Any]) -> None:
        kind = data.get("t")
        if kind == "ack":
            if data.get("seq") == self._unacked:
                self._unacked = None
                self._wake.set()
        elif kind == "seen":
            self.looking = data.get("visible") is not False
            if self._on_looking is not None:
                self._on_looking(self)
        elif kind != "hb" and self._act is not None:
            try:
                await self._act(data)
            except BadInput as error:
                _log.debug("Ignored a message from the person's browser: %s", error)

    async def _send(self) -> None:
        """Write notices as they come and frames one at a time, each after the last was drawn."""
        while True:
            waiting_for_ack = self._frame is not None and self._unacked is not None
            patience = max(self._ack_deadline - self._loop.time(), 0) if waiting_for_ack else None
            try:
                async with asyncio.timeout(patience):
                    await self._wake.wait()
            except TimeoutError:
                self._unacked = None
            self._wake.clear()
            while self._notices:
                await self._websocket.send_text(json.dumps(self._notices.popleft()))
            if self._frame is not None and self._unacked is None:
                await self._send_frame()

    async def _send_frame(self) -> None:
        frame, self._frame = self._frame, None
        assert frame is not None
        try:
            picture = base64.b64decode(frame.data, validate=True)
        except binascii.Error:
            return
        header = {"t": "frame", "seq": frame.seq, "w": frame.width, "h": frame.height}
        self._unacked = frame.seq
        self._ack_deadline = self._loop.time() + FRAME_ACK_TIMEOUT_SECONDS
        await self._websocket.send_text(json.dumps(header))
        await self._websocket.send_bytes(picture)
        self.frames_sent += 1


async def dismiss(websocket: WebSocket, message: dict[str, Any], code: int) -> None:
    """Send a refused viewer a last message and close its socket, quietly if it has gone."""
    try:
        await websocket.send_text(json.dumps(message))
        await websocket.close(code)
    except Exception:  # noqa: BLE001 - however a socket fails, the viewer was refused
        _log.debug("A refused viewer had already gone.", exc_info=True)
