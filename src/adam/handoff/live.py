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
import random
import secrets
import sys
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, cast

from starlette.websockets import WebSocket

from ..chrome.cdp import CDPError, Connection, Session
from . import inputs
from .inputs import BadInput
from .lists import LIST_KEYS, LIST_OFFERS, press_in_list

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
# Besides listing the options, this can keep the press that follows from
# opening the list in the browser, as is needed on macOS: the press reaches the
# page like any other, but its default action is cancelled from the desk's own
# world, once. The same goes for a Chromium that cannot tell whether a list is
# open (`:open` came with version 133).
_SELECT_OPTIONS = """function (keepShut) {
  const scripted = keepShut || !CSS.supports('selector(:open)');
  if (!this.isConnected || this.disabled || this.multiple || this.size > 1) return null;
  if (scripted && !this.adamHandoffPress) {
    this.adamHandoffPress = true;
    this.addEventListener('mousedown', (event) => {
      this.adamHandoffPress = false;
      event.preventDefault();
    }, { once: true });
  }
  const group = (option) => option.parentElement instanceof HTMLOptGroupElement
    ? option.parentElement : null;
  // The options themselves, since the page may move them before the choice.
  this.adamHandoffOffer = Array.from(this.options).map((option) =>
    ({ option, value: option.value, label: option.label, group: (group(option) || {}).label }));
  return {
    scripted,
    selected: this.selectedIndex,
    options: Array.from(this.options).slice(0, %d).map((option) => ({
      label: option.label || option.text,
      group: group(option) ? group(option).label : '',
      disabled: option.disabled || Boolean(group(option) && group(option).disabled),
      hidden: getComputedStyle(option).display === 'none' ||
        Boolean(group(option) && getComputedStyle(group(option)).display === 'none'),
    })),
  };
}""" % _SELECT_LIMIT_OPTIONS
# The option offered at a position, if the page still has it as it was offered,
# or has put a single other one like it in its place.
_OFFERED = """(select, index) => {
  const offered = index === null ? null : select.adamHandoffOffer[index];
  if (!offered || !select.isConnected) return null;
  const alike = Array.from(select.options).filter((option) => {
    const group = option.parentElement;
    return option.value === offered.value && option.label === offered.label &&
      (group instanceof HTMLOptGroupElement ? group.label : undefined) === offered.group;
  });
  if (alike.includes(offered.option)) return offered.option;
  return alike.length === 1 ? alike[0] : null;
}"""
_SELECT_STILL_OFFERS = """function (index) {
  const option = (%s)(this, index);
  return Boolean(option && !this.disabled && (%s)(option));
}""" % (_OFFERED, LIST_OFFERS)
# The keys that make the person's choice in the open list, or without an index
# those that close it; null when no list is open. Asked `again`, it answers
# with something else when the list no longer lets the same options be chosen.
_SELECT_KEYS = """function (index, again) {
  const options = Array.from(this.options).filter(%s), before = this.adamHandoffList;
  if (again && (options.length !== before.length || options.some((o, i) => o !== before[i]))) {
    return ['changed'];
  }
  this.adamHandoffList = options;
  return (%s)(this, (%s)(this, index));
}""" % (LIST_OFFERS, LIST_KEYS, _OFFERED)
# How long the page may take over the press that opens a list, but for the time
# it shows a dialog, and how long the list may take to open after that.
_LIST_PRESS_SECONDS = 60.0
_LIST_DIALOG_SECONDS = 86_400.0
_LIST_OPEN_SECONDS = 0.5
# How long the button and the last key are held, and how long the list is looked at.
_LIST_HOLD_SECONDS = (0.05, 0.12)
_LIST_LOOK_SECONDS = (0.3, 0.7)
# How often to start over when a page is busy, or changes a list, while it is
# closed, and how many of the last tries no longer take the highlight back first.
_LIST_CLOSE_TRIES = 10
_LIST_CLOSE_ANYHOW = 3
_LIST_CLOSE_PAUSE_SECONDS = 0.1
# How long the end of a handoff waits for a choice under way, and then, twice,
# for its list to be closed.
_LIST_END_SECONDS = 10.0
_LIST_SHUT_SECONDS = 4.0
_LIST_KEY_CODES = {
    "Enter": 13,
    "Escape": 27,
    "End": 35,
    "Home": 36,
    "ArrowUp": 38,
    "ArrowDown": 40,
}
# For a list that cannot be opened: the page can tell these events from a person's.
_SELECT_CHOOSE = """function (index) {
  const option = (%s)(this, index);
  if (!option || !(%s)(option) || this.disabled) return false;
  if (this.selectedIndex === option.index) return true;
  this.selectedIndex = option.index;
  this.dispatchEvent(new Event('input', { bubbles: true }));
  this.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}""" % (_OFFERED, LIST_OFFERS)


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


# Another chooser has opened since, the person has chosen again, or left it.
_NOT_ASKED = "The page is not asking for this file any more."


@dataclass(frozen=True)
class _Chooser:
    backend_node_id: int
    frame_id: str
    multiple: bool
    # Where the file field lives: the tab's session, or that of a frame of another site.
    session: Session
    # Told to the person's page, whose files name the chooser they were picked for.
    id: str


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
    """A drop-down list whose options the person is being offered."""

    backend_node_id: int
    object_id: str
    frame_id: str
    # Where the person pressed it.
    at: tuple[float, float]
    # Whether its list is kept shut, and the choice made by a script.
    scripted: bool = False


def _has_a_choice(offer: dict[str, Any]) -> bool:
    """Whether an offered list has anything to choose but what is chosen already."""
    return any(
        index != offer["selected"] and not (option["disabled"] or option["hidden"])
        for index, option in enumerate(offer["options"])
    )


def _ends_document(method: str, params: dict[str, Any], frame_id: str) -> bool:
    """Whether an event of a tab means that the document in one of its frames has gone."""
    if method == "Page.frameNavigated":
        frame = params.get("frame", {})
        # A new document in the frame itself, or in the page around it.
        return frame.get("id") == frame_id or "parentId" not in frame
    if method == "Page.frameDetached":
        return params.get("frameId") == frame_id
    return method == "Inspector.targetCrashed"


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
        elif session_id == own and _ends_document(method, params, self._frame_id):
            self._gone.set()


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
        if await self._discover():
            # A window that was open already can be behind the page it came
            # from, or before it where the window could not be followed.
            await self._tabs[-1].bring_to_front()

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
        await asyncio.gather(*(tab.finish_choice() for tab in tabs))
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

    def begin_files(self, choice: str) -> list[Path]:
        """Expect the files of a choice the person made.

        `choice` names it: the id of the chooser it was made for, a dot, and
        anything that tells it from the person's other choices there. Raises
        CDPError unless that chooser still waits. Returns the files of a choice
        before it that were not all received, which nobody needs any more.
        """
        return self._tabs[-1].begin_files(choice)

    def expects(self, choice: str) -> bool:
        """Whether further files of this choice are still wanted."""
        return self._tabs[-1].expects(choice)

    async def add_file(self, path: Path, *, choice: str, more: bool) -> Attached | None:
        """Take one received file for the file chooser that `choice` was begun for.

        With `more`, further files of the same choice follow. With the last
        one the chooser gets them all, as if the person had picked them in the
        browser itself. Returns what the page was given, or None: not yet.
        """
        return await self._tabs[-1].add_file(path, choice=choice, more=more)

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

    async def _discover(self) -> bool:
        """Have the browser announce new tabs, and take up those the page has open already.

        Whether there were any, followed or not.
        """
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
        found_any = len(self._following) > 1
        while adopting := tuple(self._adopting):
            await asyncio.gather(*adopting, return_exceptions=True)
        return found_any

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
        self._tasks: set[asyncio.Task[bool]] = set()
        self._location_task: asyncio.Task[None] | None = None
        self._location_changed = asyncio.Event()
        self._location: tuple[str, str] | None = None
        self._viewport = (1280, 720)
        self._position: tuple[float, float] | None = None
        self._held = 0
        # Which click in a row the last press was, of those the page was sent.
        self._clicks = 0
        self._keys_down: dict[str, dict[str, Any]] = {}
        self._chooser: _Chooser | None = None
        self._dialog: dict[str, Any] | None = None
        self._select: _Select | None = None
        # Whether the person sees this tab.
        self._shown = False
        # The browser being made to open a list or to choose from it.
        self._choosing: asyncio.Task[None] | None = None
        # The files received of the choice under way, and the name of that choice.
        self._files: list[Path] = []
        self._choice: str | None = None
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

    async def bring_to_front(self) -> None:
        try:
            await self.session.send("Page.bringToFront", timeout=_SETUP_TIMEOUT_SECONDS)
        except (CDPError, TimeoutError) as error:
            _log.info("A tab could not be brought to the front: %s", error)

    def release(self) -> None:
        """Stop listening to the tab, but for dialogs still to come of what the person did."""
        self._unsubscribe()
        self._unsubscribe = (
            (lambda: None) if self.closed else self.session.subscribe(self._on_late_dialog)
        )
        for frame, unsubscribe in self._frames.values():
            unsubscribe()
            self._frames[frame.session_id] = (frame, lambda: None)

    async def dismiss_dialog(self) -> None:
        if self._dialog is not None and not self.closed:
            await self._quietly("Page.handleJavaScriptDialog", {"accept": False})

    def _on_late_dialog(self, method: str, _: dict[str, Any]) -> None:
        if method == "Page.javascriptDialogOpening":
            self._fire("Page.handleJavaScriptDialog", {"accept": False})

    async def finish_choice(self) -> None:
        """Wait for a choice under way: a list left open would take the next one's input."""
        choosing = self._choosing
        if choosing is not None:
            await asyncio.wait({choosing}, timeout=_LIST_END_SECONDS)
            choosing.cancel()
            await asyncio.gather(choosing, return_exceptions=True)

    async def stop(self) -> None:
        """Switch off what `start` switched on."""
        self.release()
        await self.finish_choice()
        self._drop_select()
        try:
            await self._switch_off()
        finally:
            self._unsubscribe()
            self._unsubscribe = lambda: None

    async def _switch_off(self) -> None:
        self._dialog = None
        self._drop_chooser()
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
        self._shown = True
        self._location = None
        if self._dialog is not None:
            self._notice(self._dialog)
        if self._chooser is not None:
            self._ask_for_file(self._chooser)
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
        self._shown = False
        self._drop_select()
        if self._choosing is not None:
            await asyncio.wait({self._choosing}, timeout=_RELEASE_TIMEOUT_SECONDS)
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
        if (
            self._choosing is not None
            and message.get("t") in ("mouse", "wheel", "key", "text")
            and message.get("a") != "up"
        ):
            # For the moment it takes, the browser is busy making the person's choice.
            self._clicks = 0
            return
        if (
            self._select is not None
            and not self._select.scripted
            and (message.get("t") in ("key", "text", "wheel") or message.get("a") == "move")
            and message.get("a") != "up"
        ):
            # Meant for the list, but the page has not been pressed there yet:
            # the keys would go to whatever has its focus. And the pointer, with
            # its wheel, stays on the list for the page while the person goes to
            # the options.
            if message.get("key") == "Escape":
                self._drop_select()
                self._notice({"t": "select_closed"})
            return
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
                self._choose(message.get("index"))
            case "select_cancel":
                self._drop_select()
            case "file_cancel":
                self._drop_chooser()
            case other:
                raise BadInput(f"Unknown message type {other!r}.")

    def begin_files(self, choice: str) -> list[Path]:
        if self._chooser is None or choice.partition(".")[0] != self._chooser.id:
            raise CDPError(_NOT_ASKED)
        left, self._files = self._files, []
        self._choice = choice
        return left

    def expects(self, choice: str) -> bool:
        return self._chooser is not None and choice == self._choice

    def _ask_for_file(self, chooser: _Chooser) -> None:
        self._notice({"t": "file", "multiple": chooser.multiple, "id": chooser.id})

    def _drop_chooser(self) -> None:
        self._chooser = self._choice = None
        self._files.clear()

    async def add_file(self, path: Path, *, choice: str, more: bool) -> Attached | None:
        chooser = self._chooser
        if chooser is None or not self.expects(choice):
            raise CDPError(_NOT_ASKED)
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
            if self._chooser is not chooser or not self.expects(choice):
                raise CDPError(_NOT_ASKED)
            await chooser.session.send(
                "DOM.setFileInputFiles",
                {"files": [str(file) for file in files], "backendNodeId": chooser.backend_node_id},
                timeout=_SETUP_TIMEOUT_SECONDS,
            )
        except BaseException:
            await document.stop()
            raise
        if self._chooser is chooser and self.expects(choice):
            self._drop_chooser()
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
        if self._select is not None and _ends_document(method, params, self._select.frame_id):
            # The list went with its page, and keys are for what is there now.
            self._drop_select()
            self._notice({"t": "select_closed"})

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
        self._drop_chooser()
        multiple = params.get("mode") == "selectMultiple"
        self._chooser = _Chooser(
            node, str(params.get("frameId", "")), multiple, session, secrets.token_hex(4)
        )
        self._ask_for_file(self._chooser)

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
            self._drop_chooser()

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
            if self._select is not None:
                self._drop_select()
                self._notice({"t": "select_closed"})
            on_list = name == "left" and await self._open_select(at)
            if on_list and not (self._select is not None and self._select.scripted):
                # The press goes to the page once the person has chosen.
                self._clicks = 0
                return
            # The person's page counts presses that never got to this one.
            count = self._clicks = min(count, self._clicks + 1)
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
                self._press("mouseReleased", at, name, min(count, self._clicks), held)
        else:
            raise BadInput(f"Unknown mouse action {action!r}.")

    def _move(
        self, at: tuple[float, float], modifiers: int, *, droppable: bool = True
    ) -> asyncio.Task[bool] | None:
        self._position = at
        event = inputs.mouse_event(
            "mouseMoved",
            at,
            button=inputs.held_button(self._held),
            held=self._held,
            count=0,
            modifiers=modifiers,
        )
        return self._fire("Input.dispatchMouseEvent", event, droppable=droppable)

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
            if event.get("autoRepeat") and name not in self._keys_down:
                # Held since before the page was sent keys again: it never went down there.
                return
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
        does not show, and which would take all input while the person makes up
        their mind. So the press waits until they have chosen, and the list is
        only open while the choice is made in it (see `_make_choice`); of an
        offer they leave, the page hears nothing. On macOS the list is a system
        menu that holds the browser up until it is closed: there the press goes
        to the page at once, and only the opening is prevented.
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
                select = _Select(node, resolved["object"]["objectId"], found["frameId"], at)
                offer = await self._options_of(select)
        except (CDPError, TimeoutError, KeyError):
            return False
        if offer is None:
            return False
        scripted = offer["scripted"] is True
        if scripted or _has_a_choice(offer):
            self._offer(replace(select, scripted=scripted), offer)
        else:
            self._choosing = asyncio.get_running_loop().create_task(self._fill_list(select))
        return True

    def _offer(self, select: _Select, offer: dict[str, Any]) -> None:
        self._select = select
        self._notice({"t": "select", "selected": offer["selected"], "options": offer["options"]})

    async def _options_of(self, select: _Select) -> dict[str, Any] | None:
        listed = await self._ask_select(select, _SELECT_OPTIONS, self._takeover.mac)
        return cast(dict[str, Any], listed) if isinstance(listed, dict) else None

    async def _fill_list(self, select: _Select) -> None:
        """Open a list with nothing to choose, and offer what is in it then.

        Many a page fills a list only when it is pressed. A person would press
        it, see what there is and close it again, as is done here.
        """
        offer = None
        try:
            offer = await self._at_list(select, self._look_into(select))
        finally:
            self._choosing = None
        if offer is not None and self._shown:
            self._offer(select, offer)
        else:
            # The person has left, or the press took the page elsewhere.
            self._release_select(select)

    async def _look_into(self, select: _Select) -> dict[str, Any] | None:
        if await self._press_list(select) is not False:
            await asyncio.sleep(random.uniform(*_LIST_LOOK_SECONDS))
            await self._close_list(select)
        return await self._options_of(select)

    async def _at_list[T](self, select: _Select, work: Awaitable[T]) -> T | None:
        """Do something that may open a list, and leave none open however it ends."""
        try:
            try:
                return await work
            except (CDPError, TimeoutError) as error:
                _log.debug("A drop-down list could not be worked: %s", error)
                await self._close_list(select)
                return None
        except asyncio.CancelledError:
            await self._shut_list(select)
            raise

    def _drop_select(self) -> None:
        """Take back the offer of a list's options."""
        select, self._select = self._select, None
        if select is not None:
            self._release_select(select)

    def _release_select(self, select: _Select) -> None:
        self._fire("Runtime.releaseObject", {"objectId": select.object_id})

    def _choose(self, index: object) -> None:
        """Begin to make the person's choice from the offered list."""
        if index is None:
            self._drop_select()
            return
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise BadInput(f"An option is chosen by its position, not {index!r}.")
        select, self._select = self._select, None
        if select is None:
            return
        # On its own, so that a dialog the choice opens can be answered meanwhile,
        # and so that it is finished when the person leaves in the middle of it.
        self._choosing = asyncio.get_running_loop().create_task(self._make_choice(select, index))

    async def _make_choice(self, select: _Select, index: int) -> None:
        """Choose in the browser as a person does: press the list, look, pick by keyboard.

        The page sees the press, then the choice, both trusted. Only where a
        press opens no list is the choice made by a script, which it can tell.
        """
        made = None
        try:
            made = await self._at_list(select, self._choose_from(select, index))
        finally:
            self._release_select(select)
            self._choosing = None
        if not made:
            self._notice({"t": "select_failed"})

    async def _choose_from(self, select: _Select, index: int) -> bool:
        if select.scripted:
            return await self._choose_by_script(select, index)
        opened = await self._press_list(select, index)
        if opened is False:
            return await self._choose_by_script(select, index)
        if opened and await self._choose_in_list(select, index):
            return True
        await self._close_list(select)
        return False

    async def _still_there(self, select: _Select, index: int | None) -> bool:
        """Whether the list is still where it was pressed, with the option to choose, if any."""
        x, y = select.at
        found = await self.session.send(
            "DOM.getNodeForLocation", {"x": int(x), "y": int(y)}, timeout=_LOOKUP_TIMEOUT_SECONDS
        )
        return found.get("backendNodeId") == select.backend_node_id and (
            index is None
            or await self._ask_select(select, _SELECT_STILL_OFFERS, index) is True
        )

    async def _press_list(self, select: _Select, index: int | None = None) -> bool | None:
        """Press the select, if it is still there with the option to choose.

        Returns whether its list opened, None when that cannot be told; raises
        `CDPError` when it was not pressed.
        """
        if select.at != self._position:
            # As with a finger, which comes from nowhere. The press follows once
            # the pointer is there, as it would with a hand on the mouse.
            moved = self._move(select.at, 0, droppable=False)
            if not await _arrived(moved):
                raise CDPError("The pointer could not be moved to the list.")
            await asyncio.sleep(random.uniform(*_LIST_HOLD_SECONDS))
        # Looked at last: the pointer coming back may have opened a menu above it.
        if not await self._still_there(select, index):
            raise CDPError("The list is no longer there as it was offered.")
        pressed, handled, opened = True, False, False
        try:
            # Not answered before the page has handled it, and any dialog it shows is closed.
            await self._press_and_wait(select.at)
            handled = True
            # Seen at once, since a list the page soon closes did open.
            opened = await self._list_keys(select, None, False) is not None
            await asyncio.sleep(random.uniform(*_LIST_HOLD_SECONDS))
        except CDPError:
            pressed = handled
            raise
        except TimeoutError as error:
            _log.debug("The press on a drop-down list was not handled: %s", error)
        finally:
            if pressed:
                self._press("mouseReleased", select.at, "left", 1, 0)
        deadline = asyncio.get_running_loop().time() + _LIST_OPEN_SECONDS
        try:
            while not opened and await self._list_keys(select, None, False) is None:
                if asyncio.get_running_loop().time() >= deadline:
                    return False if handled else None
                await asyncio.sleep(0.02)
        except (CDPError, TimeoutError):
            return None
        return True

    async def _press_and_wait(self, at: tuple[float, float]) -> None:
        """Press the left button, and wait until the page has handled it.

        For as long as a dialog of the page's is showing, since the list opens
        when the person has answered it, however late that is.
        """
        event = inputs.mouse_event(
            "mousePressed", at, button="left", held=inputs.BUTTON_BITS["left"], count=1, modifiers=0
        )
        pressing = asyncio.get_running_loop().create_task(
            self.session.send("Input.dispatchMouseEvent", event, timeout=_LIST_DIALOG_SECONDS)
        )
        try:
            while not (await asyncio.wait({pressing}, timeout=_LIST_PRESS_SECONDS))[0]:
                if self._dialog is None:
                    raise TimeoutError
            pressing.result()
        finally:
            pressing.cancel()

    async def _choose_in_list(self, select: _Select, index: int) -> bool:
        await asyncio.sleep(random.uniform(*_LIST_LOOK_SECONDS))
        look = functools.partial(self._list_keys, select, index)
        try:
            return await press_in_list(look, self._press_in_list) == "Enter"
        except (CDPError, TimeoutError) as error:
            _log.debug("A drop-down list could not be worked: %s", error)
            return False

    async def _shut_list(self, select: _Select) -> None:
        """Close the list of a choice that is cut short, in the little time there is."""
        for anyhow in (False, True):
            with suppress(TimeoutError):
                async with asyncio.timeout(_LIST_SHUT_SECONDS):
                    await self._close_list(select, anyhow=anyhow)
                    return

    async def _close_list(self, select: _Select, *, anyhow: bool = False) -> None:
        """Close the select's list if it is open, however busy the page is just now.

        With `anyhow`, without first taking the highlight back to the choice as it was.
        """
        look = functools.partial(self._list_keys, select, None)
        for left in reversed(range(_LIST_CLOSE_TRIES)):
            try:
                if left >= _LIST_CLOSE_ANYHOW and not anyhow:
                    await press_in_list(look, self._press_in_list)
                elif await look(False) is not None:
                    # Better a choice nobody made than a list that takes all input unseen.
                    await self._press_in_list("Escape")
                if await look(False) is None:
                    return
            except (CDPError, TimeoutError) as error:
                # A page still at work on the press may yet open the list.
                _log.debug("A drop-down list was not closed: %s", error)
            if self.closed:
                return
            await asyncio.sleep(_LIST_CLOSE_PAUSE_SECONDS)
        _log.info("A drop-down list may still be open, unless its page has gone.")

    async def _choose_by_script(self, select: _Select, index: int) -> bool:
        await self._quietly("DOM.focus", {"backendNodeId": select.backend_node_id})
        try:
            chosen = await self._ask_select(
                select, _SELECT_CHOOSE, index, seconds=_INPUT_TIMEOUT_SECONDS
            )
        except TimeoutError:
            # Not answered while a dialog that the choice opened is showing.
            return self._dialog is not None
        return chosen is True

    async def _list_keys(
        self, select: _Select, index: int | None, again: bool
    ) -> list[str] | None:
        """The keys that make a choice in the select's list; None when it is not open."""
        return await self._ask_select(select, _SELECT_KEYS, index, again)

    async def _ask_select(
        self,
        select: _Select,
        function: str,
        *arguments: object,
        seconds: float = _LOOKUP_TIMEOUT_SECONDS,
    ) -> Any:
        """What a function answers about the select, in the desk's own world."""
        answer = await self.session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": select.object_id,
                "functionDeclaration": function,
                "arguments": [{"value": argument} for argument in arguments],
                "returnByValue": True,
            },
            timeout=seconds,
        )
        if "exceptionDetails" in answer:
            raise CDPError("The list could not be looked at.")
        return answer.get("result", {}).get("value")

    async def _press_in_list(self, key: str) -> None:
        message = {"key": key, "code": key, "keyCode": _LIST_KEY_CODES[key]}
        down, up = (
            inputs.key_event(message, down=down, mac=self._takeover.mac) for down in (True, False)
        )
        # The key goes up again whatever happens: nothing else would lift it.
        if key in ("Enter", "Escape"):
            # Not answered while a dialog that the choice opened is showing.
            pressed = self._fire("Input.dispatchKeyEvent", down)
            try:
                await asyncio.sleep(random.uniform(*_LIST_HOLD_SECONDS))
            finally:
                self._fire("Input.dispatchKeyEvent", up)
            arrived = await _arrived(pressed, _LIST_OPEN_SECONDS)
        else:
            arrived = False
            try:
                arrived = await self._quietly("Input.dispatchKeyEvent", down)
            finally:
                lifted = self._fire("Input.dispatchKeyEvent", up)
            arrived = await _arrived(lifted) and arrived
        if not arrived:
            raise CDPError(f"The key {key} did not reach the list.")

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
    ) -> asyncio.Task[bool] | None:
        """Send a command without waiting for its answer, in the order of the calls.

        Waiting would make every event queue behind the one before it, and a
        click that opens a dialog is not answered until the dialog is closed.
        `session` is that of a frame, where the command is not for the tab itself.
        """
        if self.closed or (droppable and len(self._tasks) >= INPUT_BACKLOG_LIMIT):
            return None
        task = asyncio.get_running_loop().create_task(self._quietly(method, params, session))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _quietly(
        self, method: str, params: dict[str, Any] | None = None, session: Session | None = None
    ) -> bool:
        """Send a command whose failure changes nothing here; False if it failed."""
        try:
            await (session or self.session).send(method, params, timeout=_INPUT_TIMEOUT_SECONDS)
        except (CDPError, TimeoutError) as error:
            _log.debug("%s was not carried out: %s", method, error)
            return False
        return True


async def _arrived(sent: asyncio.Task[bool] | None, seconds: float | None = None) -> bool:
    """Whether the browser took a command, or has not said otherwise within some seconds."""
    if sent is None:
        return False
    done, _ = await asyncio.wait({sent}, timeout=seconds)
    return not done or (not sent.cancelled() and sent.result())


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
