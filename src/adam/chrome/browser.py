"""The browser as the rest of Adam uses it: there when needed, back after a crash.

Chrome is started on first use, with the profile of one identity, and started
again when it has gone away (closed by hand, crashed, killed). Cookies and
logins live in the profile, so they survive a restart; the open page does not.
`generation` tells the two apart.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
from collections.abc import AsyncGenerator, Callable
from typing import Any

from .cdp import CDPError, ConnectionClosed, Session
from .human import HumanInput, Point
from .launcher import Chrome, ChromeOptions
from .page import Page

# Chrome answers these only when it draws the next frame, about 16 ms later.
_ANSWERED_PER_FRAME = ("mouseMoved", "mouseWheel")


class InputStream:
    """Sends input to a page without waiting for the answer to each pointer move.

    Waiting a frame for each sample of a pointer path would stretch a move
    beyond its planned length. Any other event waits for the moves before it,
    which keeps the order and brings their failures to light.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self._unanswered: set[asyncio.Future[dict[str, Any]]] = set()
        self._failure: BaseException | None = None

    async def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Input.dispatchMouseEvent" and params.get("type") in _ANSWERED_PER_FRAME:
            self._raise_failure()
            answer = asyncio.ensure_future(self._session.send(method, params))
            self._unanswered.add(answer)
            answer.add_done_callback(self._answered)
            # Lets the event go out before the next one is made.
            await asyncio.sleep(0)
            return {}
        await self.drain()
        return await self._session.send(method, params)

    async def drain(self) -> None:
        """Wait until Chrome has taken every event sent so far."""
        if self._unanswered:
            await asyncio.wait(self._unanswered)
        self._raise_failure()

    def _answered(self, answer: asyncio.Future[dict[str, Any]]) -> None:
        self._unanswered.discard(answer)
        if not answer.cancelled() and (failure := answer.exception()):
            self._failure = self._failure or failure

    def _raise_failure(self) -> None:
        if failure := self._failure:
            self._failure = None
            raise failure


def page_for(
    session: Session, *, speed: float = 1.0, viewport: tuple[int, int] = (1280, 800)
) -> Page:
    """A page driven by human-like input that is timed as designed (see `InputStream`)."""
    stream = InputStream(session)
    human = HumanInput(stream, speed=speed, viewport=viewport)
    return Page(session, human, drain=stream.drain)


MAIN_TAB = "main"
# What the name of a tab a page opened ends in, after the name of that page's tab.
_OPENED = "popup"
# The longest a tab's name may be (see `profiles.NAME`).
_NAME_LENGTH = 32
# For a tab a page opened to answer when it is taken up; it does in milliseconds.
_ADOPT_SECONDS = 5.0


class TabLimit(Exception):
    """The browser has as many tabs open as it may."""


class TabClosed(Exception):
    """A tab that a page opened is gone: it closed itself, or the browser was restarted.

    Its name is not opened again as a new, empty tab, which would leave the
    caller on a blank page where it expects the window it was working in.
    """

    def __init__(self, tab: str, opener: str, *, restarted: bool) -> None:
        super().__init__(f"The tab {tab!r}, opened from {opener!r}, is closed.")
        self.tab = tab
        self.opener = opener
        self.restarted = restarted


class ChromeBrowser:
    """Starts Chrome on first use and restarts it if it has gone away.

    The browser has any number of named tabs, each told it has the focus, so
    that tabs are worked in parallel. A window a page opens becomes a named tab
    too (`main-popup`, `main-popup-2`) and counts toward `max_tabs`. While a page
    and the windows it opened number two or more, they are worked in one at a
    time instead, each brought to the front first.
    """

    def __init__(
        self,
        options: ChromeOptions,
        *,
        human_speed: float = 1.0,
        max_tabs: int | None = None,
        on_opened: Callable[[str], None] | None = None,
    ) -> None:
        """`on_opened` is told the name of each tab a page opened once it is taken up."""
        self.options = options
        self._on_opened = on_opened
        self.generation = 0
        self._human_speed = human_speed
        self._max_tabs = max_tabs
        self._chrome: Chrome | None = None
        self._pages: dict[str, Page] = {}
        # For each tab a page opened: the tab it was opened from, and the start
        # of the browser it was opened in. Kept after it closes, to say so.
        self._openers: dict[str, tuple[str, int]] = {}
        # The page each opened page came from, and one turn for each page that
        # opened others, followed back to the first (see the class).
        self._opened_from: dict[Page, Page] = {}
        self._turns: dict[Page, asyncio.Lock] = {}
        # For each such first page: the page the pointer was last used in, and
        # where on the screen it was left.
        self._pointers: dict[Page, tuple[Page, Point]] = {}
        # Two callers must not start two browsers on one profile.
        self._lock = asyncio.Lock()

    @property
    def is_open(self) -> bool:
        return self._chrome is not None and self._chrome.running

    @property
    def tabs(self) -> dict[str, Page]:
        """The open tabs by name, without those that were closed by hand or closed themselves."""
        if not self.is_open:
            return {}
        return {name: page for name, page in self._pages.items() if not page.session.closed}

    def opened_by(self, tab: str) -> str | None:
        """The tab whose page opened this one; None for a tab opened by name."""
        opener = self._openers.get(tab)
        return opener[0] if opener is not None else None

    def openers(self, page: Page) -> list[Page]:
        """The page itself, the one that opened it, the one that opened that, and so on."""
        found = [page]
        while (opener := self._opened_from.get(found[-1])) is not None:
            found.append(opener)
        return found

    def family(self, page: Page) -> dict[str, Page]:
        """The open tabs worked in one at a time with this page, itself included.

        Those are the ones that opened one another, back to the first.
        """
        root = self._root(page)
        return {name: other for name, other in self.tabs.items() if self._root(other) is root}

    @property
    def process_group(self) -> int | None:
        """The browser's process group, another one after each start; None while it is closed."""
        return self._chrome.process_group if self._chrome is not None and self.is_open else None

    async def addresses(self) -> dict[Page, dict[str, str]]:
        """The address and title of each open tab, blank where the browser does not say.

        The browser's own process answers, so nothing runs in a page for it and
        a page that hangs has an answer too (Chromium 156).
        """
        pages = list(self.tabs.values())
        return dict(zip(pages, await asyncio.gather(*map(_address, pages))))

    async def page(self, tab: str = MAIN_TAB) -> Page:
        """The page of a tab, opening the tab, and the browser, when needed.

        Raises `TabClosed` for a tab a page opened that is gone since.
        """
        async with self._lock:
            try:
                return await self._page(tab)
            except ConnectionClosed:
                # It went away in this very moment; `running` had not caught up yet.
                await self._discard()
                return await self._page(tab)

    async def _page(self, tab: str) -> Page:
        if self._chrome is not None and not self._chrome.running:
            await self._discard()
        if self._chrome is None:
            self._chrome = await Chrome.launch(self.options)
            self.generation += 1
        for name, page in tuple(self._pages.items()):
            if page.session.crashed:
                self._forget(name)
        page = self._pages.get(tab)
        if page is not None and not page.session.closed:
            await self._chrome.close_crashed()
            return page
        # Never opened, crashed, or closed by hand since.
        self._forget(tab)
        if (opener := self._openers.get(tab)) is not None:
            await self._chrome.close_crashed()
            raise TabClosed(tab, opener[0], restarted=opener[1] != self.generation)
        self._require_room()
        # The first tab takes the page the browser started with.
        first = not self._pages
        session = await (self._chrome.page() if first else self._chrome.new_page())
        viewport = await _viewport(session) or self.options.window_size
        self._pages[tab] = self._driver(tab, session, viewport)
        await self._chrome.close_crashed()
        return self._pages[tab]

    def _forget(self, tab: str) -> None:
        """Let go of a tab that is gone; one that crashed is still to be closed."""
        page = self._pages.pop(tab, None)
        if page is None:
            return
        page.close()
        if page.session.crashed and self._chrome is not None:
            self._chrome.give_up(page.session)

    def _require_room(self) -> None:
        open_tabs = self.tabs
        if self._max_tabs is not None and len(open_tabs) >= self._max_tabs:
            raise TabLimit(
                f"{len(open_tabs)} tabs are open, which is the most allowed: "
                + ", ".join(sorted(open_tabs))
            )

    def _driver(self, tab: str, session: Session, viewport: tuple[int, int]) -> Page:
        """The page of a named tab, which takes up the tabs it opens under names after its own."""
        page = page_for(session, speed=self._human_speed, viewport=viewport)
        page.adopt = functools.partial(self._adopt, tab)
        page.turn = functools.partial(self._turn, page)
        return page

    def _root(self, page: Page) -> Page:
        """The page that opened this one, or the one that opened that, back to the first."""
        while (opener := self._opened_from.get(page)) is not None:
            page = opener
        return page

    def _together(self, root: Page) -> list[Page]:
        """The open pages that `root` opened, and those they opened, and `root` itself."""
        return list(self.family(root).values())

    @contextlib.asynccontextmanager
    async def _turn(self, page: Page) -> AsyncGenerator[None]:
        """Where an action in `page` begins and ends (see the class)."""
        root = self._root(page)
        async with self._turns.setdefault(root, asyncio.Lock()):
            together = self._together(root)
            # Pages that opened one another can reach each other and see which one
            # has the focus, so none is told it has it while there are several.
            if len(together) > 1:
                for other in together:
                    if other is not page:
                        # One that closes meanwhile tells nobody anything any more.
                        with contextlib.suppress(CDPError):
                            await other.emulate_focus(False)
                await page.emulate_focus(False)
                await page.bring_to_front()
            elif not page.emulates_focus:
                # The others are gone: this one is in front, as a person's would be
                # once the window above it closed, and has the focus from now on.
                await page.bring_to_front()
                await page.emulate_focus(True)
            origin = await self._pointer_in(page, root, len(together) > 1)
            try:
                yield
            finally:
                if origin is None and len(self._together(root)) > 1:
                    # This action opened a window: the pointer is followed from now on.
                    origin = await page.screen_origin()
                if origin is not None:
                    at = page.pointer
                    self._pointers[root] = (page, Point(origin.x + at.x, origin.y + at.y))

    async def _pointer_in(self, page: Page, root: Page, shared: bool) -> Point | None:
        """Bring the pointer over from the window it was last in; where `page`'s viewport is.

        A page and the windows it opened share one pointer, on the screen. None:
        the page's place on the screen does not matter (yet).
        """
        last = self._pointers.get(root)
        if not shared and (last is None or last[0] is page):
            return None
        origin = await page.screen_origin()
        if origin is not None and last is not None and last[0] is not page:
            page.put_pointer(Point(last[1].x - origin.x, last[1].y - origin.y))
        return origin

    async def bring_forward(self, tab: str) -> None:
        """Bring a tab to the front of those it was opened with, as an action in it does.

        For a person who is to work in it: a tab behind another one shows nothing.
        """
        page = self.tabs.get(tab)
        if page is not None:
            async with self._turn(page):
                pass

    async def _adopt(self, opener: str, target_id: str) -> str | None:
        """Take up a tab the page of `opener` opened; its name, or None without room for it."""
        async with self._lock:
            if self._chrome is None or not self._chrome.running:
                raise ConnectionClosed("The browser went away while a tab was opened.")
            try:
                self._require_room()
            except TabLimit:
                return None
            session = await self._chrome.connection.attach(target_id)
            name = self._unused_name(opener)
            opened_from = self._pages.get(opener)
            try:
                page = await self._taken_up(name, session)
            except BaseException:
                if session.crashed:
                    self._chrome.give_up(session)
                elif not session.closed:
                    # The window may stay open for a person, without what was begun here.
                    with contextlib.suppress(CDPError, TimeoutError):
                        await session.connection.send(
                            "Target.detachFromTarget",
                            {"sessionId": session.session_id},
                            timeout=2.0,
                        )
                raise
            self._forget(name)
            self._pages[name] = page
            self._openers[name] = (opener, self.generation)
            if opened_from is not None:
                self._opened_from[page] = opened_from
                # An action since the window opened may have told that page once
                # more that it has the focus, before the window counted.
                with contextlib.suppress(CDPError, TimeoutError):
                    await opened_from.emulate_focus(False)
        if self._on_opened is not None:
            self._on_opened(name)
        return name

    async def _taken_up(self, name: str, session: Session) -> Page:
        """The page of a window that was opened from another, ready to be acted in."""
        # A window that showed a JavaScript dialog before it was attached to
        # answers nothing until the dialog is gone, and no command can
        # answer that dialog (Chrome 158): it would hang every
        # call. Then the TimeoutError goes to the page, which closes it.
        async with asyncio.timeout(_ADOPT_SECONDS):
            viewport = await _viewport(session) or self.options.window_size
            page = self._driver(name, session, viewport)
            # It shares the focus with the page that opened it from the start.
            await page.emulate_focus(False)
            try:
                # Its dialogs and file choosers are answered before anyone acts in it.
                await page.start()
            except BaseException:
                page.close()
                raise
        return page

    def _unused_name(self, opener: str) -> str:
        """`opener-popup`, numbered when that is taken, cut to the length a name may have."""
        taken = self.tabs
        for number in itertools.count(1):
            ending = f"-{_OPENED}" if number == 1 else f"-{_OPENED}-{number}"
            name = opener[: _NAME_LENGTH - len(ending)].rstrip("-") + ending
            if name not in taken:
                return name
        raise AssertionError("A count runs out of numbers only at the end.")

    async def close_tab(self, tab: str) -> bool:
        """Close one tab; whether it was open. Closing the last one quits the browser.

        Tabs its page opened stay open: they are tabs of their own.
        """
        async with self._lock:
            # Its name is free from now on, for a tab of any kind.
            self._openers.pop(tab, None)
            page = self._pages.get(tab)
            if page is None or self._chrome is None:
                return False
            was_open = self.is_open and not page.session.closed
            self._forget(tab)
            try:
                if not self.tabs:
                    await self._discard()
                elif was_open:
                    await self._chrome.connection.send(
                        "Target.closeTarget", {"targetId": page.session.target_id}
                    )
                else:
                    await self._chrome.close_crashed()
            except ConnectionClosed:
                await self._discard()
            return was_open

    async def close(self) -> None:
        """Quit the browser. The next `page()` starts it again."""
        async with self._lock:
            await self._discard()

    async def _discard(self) -> None:
        chrome, self._chrome = self._chrome, None
        pages, self._pages = self._pages, {}
        self._opened_from.clear()
        self._turns.clear()
        self._pointers.clear()
        for page in pages.values():
            page.close()
        if chrome is not None:
            await chrome.close()


async def _address(page: Page) -> dict[str, str]:
    session = page.session
    try:
        answer = await session.connection.send(
            "Target.getTargetInfo", {"targetId": session.target_id}, timeout=3.0
        )
    except (CDPError, TimeoutError):
        return {"url": "", "title": ""}
    # The browser calls a page without a title by its address.
    return {"url": answer["targetInfo"]["url"], "title": answer["targetInfo"]["title"]}


async def _viewport(session: Session) -> tuple[int, int] | None:
    """The size of a page's window inside, as the page lays out; None if it does not say.

    It is asked, not assumed: the configured size is that of the whole window,
    and a window a page opens has the size it asked for (Chrome 158).
    """
    try:
        metrics = await session.send("Page.getLayoutMetrics", timeout=2.0)
    except (CDPError, TimeoutError):
        return None
    viewport = metrics.get("cssLayoutViewport", {})
    width, height = int(viewport.get("clientWidth", 0)), int(viewport.get("clientHeight", 0))
    return (width, height) if width > 0 and height > 0 else None
