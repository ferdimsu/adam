from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock
from urllib.parse import quote

from fixture_site import FixtureSite

from adam.chrome.browser import page_for
from adam.chrome.cdp import CDPError, Session, TargetClosed
from adam.chrome.human import HumanInput
from adam.chrome.launcher import Chrome, ChromeError, ChromeOptions, find_chrome
from adam.chrome.page import Page, PageError
from adam.chrome.steps import Condition


async def click_as_a_person(page: Page, selector: str) -> None:
    """Press an element with bare input events, as the handoff desk passes a person's on."""
    session = page.session
    # Not with `evaluate`, which is an action of the agent's.
    x, y = await page._evaluate(  # pyright: ignore[reportPrivateUsage]
        f"""(() => {{
          const box = document.querySelector({json.dumps(selector)}).getBoundingClientRect();
          return [box.x + box.width / 2, box.y + box.height / 2];
        }})()"""
    )
    press = {"x": x, "y": y, "button": "left", "clickCount": 1}
    await session.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    await session.send("Input.dispatchMouseEvent", {"type": "mousePressed", "buttons": 1, **press})
    # Not waited for: Chrome answers only once a dialog the click opened is closed.
    release = session.send("Input.dispatchMouseEvent", {"type": "mouseReleased", **press})
    asyncio.ensure_future(release).add_done_callback(
        lambda done: done.cancelled() or done.exception()
    )

TEST_SECONDS = 60.0
CLOSED_TAB = "This opened a new tab, which was closed again."
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# How far one notch of a wheel scrolls in Chrome on this platform, in pixels.
WHEEL_NOTCH = {"darwin": 40, "win32": 100}.get(sys.platform, 120)


def installed_chrome() -> Path | None:
    try:
        return find_chrome()
    except ChromeError:
        return None


CHROME = installed_chrome()


def data_page(html: str) -> str:
    """A page that needs no server: its whole content is in the address."""
    return "data:text/html;charset=utf-8," + quote(html)


def closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def browsers_on(profile: Path) -> list[str]:
    """The processes of a browser that runs on this profile, as `pgrep` lists them."""
    found = subprocess.run(
        ["pgrep", "-fl", f"user-data-dir={profile}"], capture_output=True, text=True
    )
    return found.stdout.splitlines()


def png_size(data: bytes) -> tuple[int, int]:
    return struct.unpack(">II", data[16:24])


def png_pixel(data: bytes, x: int, y: int) -> tuple[int, int, int]:
    """The colour of one pixel of an 8-bit RGB or RGBA picture that is not interlaced."""
    width, _, depth, kind, _, _, interlace = struct.unpack(">IIBBBBB", data[16:29])
    assert depth == 8 and kind in (2, 6) and interlace == 0, "not a plain 8-bit PNG"
    size = 4 if kind == 6 else 3
    packed, position = b"", 8
    while position < len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        if data[position + 4 : position + 8] == b"IDAT":
            packed += data[position + 8 : position + 8 + length]
        position += length + 12
    raw = zlib.decompress(packed)
    stride = width * size
    previous = bytearray(stride)
    for row in range(y + 1):
        start = row * (stride + 1)
        line = bytearray(raw[start + 1 : start + 1 + stride])
        _unfilter(raw[start], line, previous, size)
        previous = line
    return tuple(previous[x * size : x * size + 3])  # type: ignore[return-value]


def _unfilter(kind: int, line: bytearray, above: bytearray, size: int) -> None:
    for index in range(len(line)):
        left = line[index - size] if index >= size else 0
        up = above[index]
        corner = above[index - size] if index >= size else 0
        if kind == 1:
            line[index] = (line[index] + left) & 255
        elif kind == 2:
            line[index] = (line[index] + up) & 255
        elif kind == 3:
            line[index] = (line[index] + (left + up) // 2) & 255
        elif kind == 4:
            estimate = left + up - corner
            nearest = min((left, up, corner), key=lambda value: abs(estimate - value))
            line[index] = (line[index] + nearest) & 255


def _on_class_loop(test: Callable[[Any], Coroutine[Any, Any, None]]) -> Callable[[Any], None]:
    def run(self: BrowserCase) -> None:
        self.loop.run(asyncio.wait_for(test(self), TEST_SECONDS))

    run.__name__ = test.__name__
    run.__doc__ = test.__doc__
    return run


class BrowserCase(unittest.TestCase):
    """One headless browser, on a temporary profile, for all the tests of a class.

    Starting Chrome takes a while, so the tests of a class share one
    and each opens the page it needs. A connection belongs to the event loop
    it was made on, so `async def` tests run on one loop per class.
    """

    loop: ClassVar[asyncio.Runner]
    site: ClassVar[FixtureSite]
    profile: ClassVar[Path]
    chrome: ClassVar[Chrome]
    session: ClassVar[Session]
    page: ClassVar[Page]
    sent: ClassVar[list[tuple[str, dict[str, Any]]]]

    def __init_subclass__(cls, **options: Any) -> None:
        super().__init_subclass__(**options)
        for name, member in list(vars(cls).items()):
            if name.startswith("test") and inspect.iscoroutinefunction(member):
                setattr(cls, name, _on_class_loop(member))

    @classmethod
    def setUpClass(cls) -> None:
        if CHROME is None:
            raise unittest.SkipTest("No Chrome or Chromium is installed.")
        cls.loop = asyncio.Runner()
        cls.addClassCleanup(cls.loop.close)
        cls.site = FixtureSite().__enter__()
        cls.addClassCleanup(cls.site.__exit__)
        folder = Path(tempfile.mkdtemp(prefix="adam-chrome-test-")).resolve()
        cls.addClassCleanup(shutil.rmtree, folder, ignore_errors=True)
        cls.profile = folder / "profile"
        cls.addClassCleanup(cls.require_no_browser_left)
        cls.chrome = cls.loop.run(
            Chrome.launch(ChromeOptions(profile_dir=cls.profile, headless=True))
        )
        cls.addClassCleanup(lambda: cls.loop.run(cls.chrome.close()))
        cls.sent = []
        cls.record_commands()
        cls.session = cls.loop.run(cls.chrome.page())
        cls.page = page_for(cls.session, speed=0)

    @classmethod
    def record_commands(cls) -> None:
        send = cls.chrome.connection.send

        async def recording(
            method: str, params: dict[str, Any] | None = None, **options: Any
        ) -> dict[str, Any]:
            cls.sent.append((method, params or {}))
            return await send(method, params, **options)

        cls.chrome.connection.send = recording  # type: ignore[method-assign]

    @classmethod
    def require_no_browser_left(cls) -> None:
        left = browsers_on(cls.profile)
        assert not left, f"a browser of this test is still running: {left}"

    def tearDown(self) -> None:
        # The rules every action must keep, checked after every test.
        methods = [method for method, _ in self.sent]
        self.assertNotIn("Runtime.enable", methods)
        for method, params in self.sent:
            if method == "Runtime.evaluate":
                self.assertIn("contextId", params, "evaluated in the page's own world")
        self.sent.clear()

    def url(self, name: str) -> str:
        return self.site.page(name)

    async def open(self, name: str) -> None:
        await self.page.goto(self.url(name))

    async def spare_page(self) -> Page:
        """A page in a tab of its own, for a test that closes it."""
        connection = self.chrome.connection
        created = await connection.send("Target.createTarget", {"url": "about:blank"})
        page = page_for(await connection.attach(created["targetId"]), speed=0)
        self.addCleanup(lambda: self.loop.run(self.close_tab(created["targetId"])))
        self.addCleanup(page.close)
        return page

    async def close_tab(self, target_id: str) -> None:
        with contextlib.suppress(CDPError):
            await self.chrome.connection.send("Target.closeTarget", {"targetId": target_id})

    async def page_targets(self) -> list[dict[str, Any]]:
        targets = (await self.chrome.connection.send("Target.getTargets"))["targetInfos"]
        return [target for target in targets if target["type"] == "page"]

    async def close_other_tabs(self) -> None:
        for target in await self.page_targets():
            if target["targetId"] != self.session.target_id:
                await self.close_tab(target["targetId"])

    async def text(self, selector: str) -> str:
        return (await self.page.read(selector=selector, format="text"))["content"]

    async def events(self) -> list[dict[str, Any]]:
        """What `events.html` recorded, read from its mirror in the document."""
        log = (await self.page.read(selector="#log", format="text", max_chars=100_000))["content"]
        return [json.loads(line) for line in log.splitlines() if line.strip()]

    async def failure(self, action: Awaitable[Any], code: str) -> str:
        """The message of the `PageError` an action must raise."""
        with self.assertRaises(PageError) as raised:
            await action
        self.assertEqual(raised.exception.code, code, str(raised.exception))
        return str(raised.exception)


class SlowSite:
    """Pages whose parts arrive late, to tell the ways of waiting for a page apart."""

    PICTURE_SECONDS = 0.7
    NEVER_SECONDS = 4.0
    PAGE = b'<!doctype html><title>Slow</title><h1 id="title">Slow</h1><img src="/picture">'
    STUCK = (
        b'<!doctype html><title>Stuck</title><a id="again" href="/stuck">Again</a>'
        b'<img src="/never">'
    )
    GIF = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"

    def __init__(self) -> None:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/picture":
                    time.sleep(site.PICTURE_SECONDS)
                    self.answer(site.GIF, "image/gif")
                elif self.path == "/never":
                    time.sleep(site.NEVER_SECONDS)
                    self.answer(site.PAGE, "text/html")
                elif self.path == "/stuck":
                    self.answer(site.STUCK, "text/html")
                else:
                    self.answer(site.PAGE, "text/html")

            def answer(self, body: bytes, kind: str) -> None:
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", kind)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class NavigationTests(BrowserCase):
    async def test_goto_reports_status_address_and_title(self) -> None:
        result = await self.page.goto(self.url("index.html"))
        self.assertEqual(
            result,
            {"status": 200, "url": self.url("index.html"), "title": "Fixture: Index"},
        )

    async def test_a_page_that_is_not_there_loads_with_its_status(self) -> None:
        result = await self.page.goto(self.site.url + "/missing.html")
        self.assertEqual(result["status"], 404)
        self.assertEqual(result["title"], "Fixture: Not Found")

    async def test_a_server_that_refuses_is_a_failed_navigation(self) -> None:
        url = f"http://127.0.0.1:{closed_port()}/shop"
        started = time.monotonic()
        message = await self.failure(self.page.goto(url), "NAVIGATION_FAILED")
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn(url, message)
        self.assertIn("ERR_CONNECTION_REFUSED", message)

    async def test_an_address_chrome_cannot_read_is_a_failed_navigation(self) -> None:
        message = await self.failure(self.page.goto("no address at all"), "NAVIGATION_FAILED")
        self.assertIn("no address at all", message)

    async def test_the_page_can_be_used_after_a_failed_navigation(self) -> None:
        await self.failure(
            self.page.goto(f"http://127.0.0.1:{closed_port()}/"), "NAVIGATION_FAILED"
        )
        result = await self.page.goto(self.url("index.html"))
        self.assertEqual(result["title"], "Fixture: Index")
        self.assertEqual(await self.text("#title"), "Fixture site")

    async def test_an_unknown_way_of_waiting_is_refused(self) -> None:
        message = await self.failure(
            self.page.goto(self.url("index.html"), wait_until="forever"), "INVALID"
        )
        self.assertIn("networkidle", message)

    async def test_an_address_within_the_same_document(self) -> None:
        await self.open("long.html")
        result = await self.page.goto(self.url("long.html#target"))
        self.assertIsNone(result["status"])
        self.assertEqual(result["url"], self.url("long.html#target"))
        self.assertGreater(await self.page.evaluate("scrollY"), 3000)

    async def test_about_blank_and_data_addresses(self) -> None:
        blank = await self.page.goto("about:blank")
        self.assertEqual((blank["status"], blank["url"]), (None, "about:blank"))
        data = await self.page.goto(data_page("<title>Inline</title><p id=p>inline text</p>"))
        self.assertEqual(data["title"], "Inline")
        self.assertEqual(await self.text("#p"), "inline text")

    async def test_a_page_that_sends_the_browser_on_is_followed(self) -> None:
        onward = json.dumps(self.url("form.html"))
        for script in (
            f"location.replace({onward})",
            f"addEventListener('load', () => location.href = {onward})",
        ):
            with self.subTest(script=script):
                result = await self.page.goto(
                    data_page(f"<title>Passing through</title><script>{script}</script>")
                )
                self.assertEqual(result["url"], self.url("form.html"))
                self.assertEqual(result["title"], "Fixture: Form")

    async def test_back_returns_to_the_page_before(self) -> None:
        await self.open("index.html")
        await self.open("form.html")
        result = await self.page.back()
        self.assertEqual(result, {"url": self.url("index.html"), "title": "Fixture: Index"})
        self.assertEqual(await self.text("#title"), "Fixture site")

    async def test_back_after_following_a_link(self) -> None:
        await self.open("index.html")
        await self.page.click("#link-list")
        self.assertEqual(await self.text("#count"), "12")
        result = await self.page.back()
        self.assertEqual(result["url"], self.url("index.html"))
        # The document may come back whole from Chrome's cache; it must be readable either way.
        self.assertEqual(
            await self.text("#intro"),
            "Local pages with known content for testing the Chrome driver.",
        )

    async def test_back_within_a_document(self) -> None:
        await self.open("long.html")
        await self.page.goto(self.url("long.html#target"))
        result = await self.page.back()
        self.assertEqual(result["url"], self.url("long.html"))

    async def test_reload_loads_the_page_afresh(self) -> None:
        await self.open("index.html")
        await self.page.click("#change")
        self.assertEqual(await self.text("#message"), "Clicked")
        result = await self.page.reload()
        self.assertEqual(result, {"url": self.url("index.html"), "title": "Fixture: Index"})
        self.assertEqual(await self.text("#message"), "Not clicked yet")

    async def test_location(self) -> None:
        await self.open("list.html")
        self.assertEqual(
            await self.page.location(), {"url": self.url("list.html"), "title": "Fixture: List"}
        )


class WaitUntilTests(BrowserCase):
    """A page whose picture arrives 0.7 seconds after its text."""

    slow: ClassVar[SlowSite]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.slow = SlowSite()
        cls.addClassCleanup(cls.slow.close)

    async def timed_goto(self, **options: Any) -> tuple[float, str]:
        started = time.monotonic()
        await self.page.goto(self.slow.url + "/page", **options)
        elapsed = time.monotonic() - started
        return elapsed, await self.page.evaluate("document.readyState")

    async def test_domcontentloaded_does_not_wait_for_the_picture(self) -> None:
        elapsed, state = await self.timed_goto(wait_until="domcontentloaded")
        self.assertLess(elapsed, SlowSite.PICTURE_SECONDS - 0.2)
        self.assertEqual(state, "interactive")
        self.assertEqual(await self.text("#title"), "Slow")

    async def test_load_waits_for_the_picture(self) -> None:
        elapsed, state = await self.timed_goto()
        self.assertGreaterEqual(elapsed, SlowSite.PICTURE_SECONDS)
        self.assertEqual(state, "complete")

    async def test_networkidle_waits_for_the_network_to_fall_silent(self) -> None:
        elapsed, state = await self.timed_goto(wait_until="networkidle")
        self.assertGreaterEqual(elapsed, SlowSite.PICTURE_SECONDS + 0.4)
        self.assertEqual(state, "complete")

    async def test_a_page_that_loads_too_slowly_times_out(self) -> None:
        url = self.slow.url + "/page"
        started = time.monotonic()
        message = await self.failure(self.page.goto(url, timeout_ms=300), "TIMEOUT")
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertIn(url, message)
        self.assertIn("300 ms", message)

    async def test_a_server_that_does_not_answer_times_out(self) -> None:
        url = self.slow.url + "/never"
        started = time.monotonic()
        message = await self.failure(self.page.goto(url, timeout_ms=300), "TIMEOUT")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn(url, message)
        await self.open("index.html")
        self.assertEqual(await self.text("#title"), "Fixture site")


class StillLoadingTests(BrowserCase):
    """A page that never finishes loading does not hold up what is done in it."""

    async def open_stuck(self) -> SlowSite:
        slow = SlowSite()
        slow.NEVER_SECONDS = 20.0
        self.addCleanup(slow.close)
        await self.page.goto(slow.url + "/stuck", wait_until="domcontentloaded")
        return slow

    async def test_input_does_not_wait_for_a_load_from_before_it(self) -> None:
        await self.open_stuck()
        started = time.monotonic()
        await self.page.evaluate("document.body.append(document.createElement('input'))")
        await self.page.type("input", "words")
        await self.page.press("Tab")
        self.assertLess(time.monotonic() - started, 5)

    async def test_a_new_address_within_the_page_is_no_reason_to_wait(self) -> None:
        await self.open_stuck()
        await self.page.evaluate(
            "document.body.insertAdjacentHTML('beforeend', '<a id=part href=\"#part\">Part</a>"
            "<button id=push>Push</button>'); document.getElementById('push').onclick ="
            " () => history.pushState(null, '', '/pushed')"
        )
        for selector, ending in (("#part", "#part"), ("#push", "/pushed")):
            with self.subTest(selector=selector):
                started = time.monotonic()
                result = await self.page.click(selector)
                self.assertTrue(result["url"].endswith(ending), result)
                self.assertLess(time.monotonic() - started, 5)

    async def test_a_page_the_input_leads_to_is_waited_for(self) -> None:
        slow = await self.open_stuck()
        await self.page.evaluate("document.getElementById('again').href = '/slow'")
        result = await self.page.click("#again")
        self.assertEqual((result["url"], result["title"]), (slow.url + "/slow", "Slow"))
        # Its picture takes a while, and has come by the time the click is over.
        state = await self.page.evaluate("document.readyState")
        self.assertEqual(state, "complete")


class ClosedTabTests(BrowserCase):
    """A tab that goes away ends what waits on it at once, as the page being gone."""

    slow: ClassVar[SlowSite]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.slow = SlowSite()
        cls.addClassCleanup(cls.slow.close)

    @property
    def stuck(self) -> str:
        """A page that takes `SlowSite.NEVER_SECONDS` to finish loading."""
        return self.slow.url + "/stuck"

    async def gone_within(
        self, action: Awaitable[Any], end: Awaitable[Any]
    ) -> None:
        """Start `action`, take the tab away with `end`, and require the action to notice."""
        acting = asyncio.ensure_future(action)
        await asyncio.sleep(0.4)
        self.assertFalse(acting.done(), "the action was over before the tab went")
        started = time.monotonic()
        await end
        with self.assertRaises(TargetClosed):
            await acting
        self.assertLess(time.monotonic() - started, 1.0)

    async def close(self, page: Page) -> None:
        await self.chrome.connection.send(
            "Target.closeTarget", {"targetId": page.session.target_id}
        )

    async def test_a_tab_closed_while_a_page_loads(self) -> None:
        page = await self.spare_page()
        await self.gone_within(page.goto(self.stuck, timeout_ms=3000), self.close(page))

    async def test_a_tab_closed_before_the_server_answers(self) -> None:
        page = await self.spare_page()
        await self.gone_within(
            page.goto(self.slow.url + "/never", timeout_ms=3000), self.close(page)
        )

    async def test_a_tab_closed_during_a_reload(self) -> None:
        page = await self.spare_page()
        await page.goto(self.stuck, wait_until="domcontentloaded")
        await self.gone_within(page.reload(), self.close(page))

    async def test_a_tab_closed_while_a_click_leads_to_another_page(self) -> None:
        page = await self.spare_page()
        await page.goto(self.stuck, wait_until="domcontentloaded")
        await self.gone_within(page.click("#again"), self.close(page))

    async def test_a_session_that_is_detached_while_a_page_loads(self) -> None:
        page = await self.spare_page()
        detach = self.chrome.connection.send(
            "Target.detachFromTarget", {"sessionId": page.session.session_id}
        )
        await self.gone_within(page.goto(self.stuck, timeout_ms=3000), detach)

    async def test_nothing_more_is_asked_of_a_tab_that_is_gone(self) -> None:
        page = await self.spare_page()
        await page.goto(self.url("index.html"))
        await self.close(page)
        await asyncio.sleep(0.2)
        self.assertTrue(page.session.closed)
        for action in (page.read(), page.click("#change"), page.goto(self.url("index.html"))):
            with self.assertRaises(TargetClosed):
                await action
        self.assertFalse(self.session.closed)
        await self.open("index.html")


class ClickTests(BrowserCase):
    async def test_a_click_presses_the_button(self) -> None:
        await self.open("index.html")
        result = await self.page.click("#change")
        self.assertEqual(result, {"selector": "#change"})
        self.assertEqual(await self.text("#message"), "Clicked")
        self.assertEqual(await self.text("#click-count"), "1")

    async def test_a_click_on_a_link_follows_it_and_reports_where_to(self) -> None:
        await self.open("index.html")
        result = await self.page.click("#link-form")
        self.assertEqual(
            result,
            {"selector": "#link-form", "url": self.url("form.html"), "title": "Fixture: Form"},
        )
        self.assertEqual(await self.text("#title"), "Form")

    async def test_a_double_click(self) -> None:
        await self.open("events.html")
        await self.page.click("#target", count=2)
        self.assertEqual(await self.text("#count-dblclick"), "1")
        self.assertEqual(await self.text("#target-clicks"), "2")
        details = [event["detail"] for event in await self.events() if event["type"] == "click"]
        self.assertEqual(details, [1, 2])

    async def test_a_right_click(self) -> None:
        await self.open("events.html")
        await self.page.click("#target", button="right")
        self.assertEqual(await self.text("#count-contextmenu"), "1")
        self.assertEqual(await self.text("#count-click"), "0")
        pressed = [event for event in await self.events() if event["type"] == "mousedown"]
        self.assertEqual(
            [(event["button"], event["target"]) for event in pressed], [(2, "#target")]
        )

    async def test_a_middle_click(self) -> None:
        await self.open("events.html")
        await self.page.click("#target", button="middle")
        pressed = [event for event in await self.events() if event["type"] == "mousedown"]
        self.assertEqual([event["button"] for event in pressed], [1])

    async def test_an_unknown_button_is_refused(self) -> None:
        await self.open("events.html")
        message = await self.failure(self.page.click("#target", button="thumb"), "INVALID")
        self.assertIn("thumb", message)
        self.assertEqual(await self.text("#count-mousedown"), "0")

    async def test_checkboxes_and_radio_buttons(self) -> None:
        await self.open("form.html")
        await self.page.click("#subscribe")
        await self.page.click("#plan-team")
        self.assertEqual(await self.text("#live-subscribe"), "yes")
        self.assertEqual(await self.text("#live-plan"), "team")

    async def test_a_click_lands_inside_the_element_and_off_its_centre(self) -> None:
        await self.open("events.html")
        box = await self.page.evaluate(
            "(({x, y, width, height}) => ({x, y, width, height}))"
            "(document.querySelector('#target').getBoundingClientRect())"
        )
        await self.page.click("#target")
        (click,) = [event for event in await self.events() if event["type"] == "click"]
        self.assertTrue(box["x"] < click["clientX"] < box["x"] + box["width"])
        self.assertTrue(box["y"] < click["clientY"] < box["y"] + box["height"])
        centre = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.assertNotEqual((click["clientX"], click["clientY"]), centre)

    async def test_hover_moves_the_pointer_onto_the_element_without_pressing(self) -> None:
        await self.open("events.html")
        result = await self.page.hover("#target")
        self.assertEqual(result, {"selector": "#target"})
        events = await self.events()
        self.assertEqual({event["type"] for event in events}, {"mousemove"})
        self.assertEqual(events[-1]["target"], "#target")

    async def test_a_disabled_button_is_not_clicked(self) -> None:
        await self.page.goto(data_page('<button id="off" disabled>Order now</button>'))
        message = await self.failure(self.page.click("#off"), "NOT_CLICKABLE")
        self.assertIn('"#off"', message)
        self.assertIn("disabled", message)

    async def test_a_select_and_a_file_field_are_not_pressed(self) -> None:
        await self.open("form.html")
        for action in (self.page.click("#country"), self.page.type("#country", "fr")):
            message = await self.failure(action, "INVALID")
            self.assertIn('"#country"', message)
            self.assertIn("select action", message)
        await self.page.goto(data_page('<input id="upload" type="file">'))
        message = await self.failure(self.page.click("#upload"), "INVALID")
        self.assertIn("upload step", message)

    async def test_the_first_visible_match_is_the_one_acted_on(self) -> None:
        await self.page.goto(
            data_page(
                '<button class="go" hidden>one</button><button class="go" id="two">two</button>'
                "<p id=out></p><script>document.querySelector('#two').onclick = "
                "() => document.querySelector('#out').textContent = 'two clicked'</script>"
            )
        )
        await self.page.click(".go")
        self.assertEqual(await self.text("#out"), "two clicked")

    async def test_a_label_over_its_checkbox_does_not_count_as_a_cover(self) -> None:
        await self.page.goto(
            data_page(
                '<label style="position:relative;display:inline-block;width:120px;height:40px">'
                '<input id="box" type="checkbox" style="width:120px;height:40px;margin:0">'
                '<span style="position:absolute;inset:0;background:#ccc">Agree</span></label>'
            )
        )
        await self.page.click("#box")
        self.assertTrue(await self.page.evaluate("document.querySelector('#box').checked"))


class TypeTests(BrowserCase):
    async def test_typing_fills_the_field(self) -> None:
        await self.open("form.html")
        result = await self.page.type("#name", "Ada Lovelace")
        self.assertEqual(result, {"selector": "#name", "value": "Ada Lovelace"})
        self.assertEqual(await self.text("#live-name"), "Ada Lovelace")

    async def test_clear_replaces_what_the_field_held(self) -> None:
        await self.open("form.html")
        result = await self.page.type("#city", "Paris", clear=True)
        self.assertEqual(result["value"], "Paris")
        self.assertEqual(await self.text("#live-city"), "Paris")

    async def test_without_clear_the_text_is_added_at_the_end(self) -> None:
        await self.open("form.html")
        await self.page.type("#city", " Centro")
        self.assertEqual(await self.text("#live-city"), "Lisbon Centro")

    async def test_clear_with_empty_text_empties_the_field(self) -> None:
        await self.open("form.html")
        result = await self.page.type("#city", "", clear=True)
        self.assertEqual(result["value"], "")
        self.assertEqual(await self.text("#live-city"), "")

    async def test_a_password_is_typed_but_not_echoed(self) -> None:
        await self.open("form.html")
        result = await self.page.type("#password", "s3cret!")
        self.assertEqual(result, {"selector": "#password"})
        self.assertEqual(await self.text("#live-password-length"), "7")

    async def test_symbols_other_scripts_and_new_lines(self) -> None:
        await self.open("form.html")
        text = 'Ünïcode "quotes" & <tags> 日本語 🙂\nsecond line'
        await self.page.type("#message", text)
        self.assertEqual(
            await self.page.evaluate("document.querySelector('#message').value"), text
        )

    async def test_submit_presses_enter_and_reports_the_new_page(self) -> None:
        await self.open("form.html")
        result = await self.page.type("#query", "desk lamp", submit=True)
        self.assertEqual(result["url"], self.site.url + "/echo?q=desk+lamp")
        self.assertEqual(result["title"], "Fixture: Echo")
        self.assertEqual(await self.text("#method"), "GET")
        self.assertEqual(await self.text('tr[data-name="q"] .value'), "desk lamp")

    async def test_a_field_that_goes_with_its_last_character_is_no_failure(self) -> None:
        await self.page.goto(
            data_page(
                '<iframe id="box" srcdoc="<input id=code oninput=&quot;'
                "if (this.value.length === 3) parent.done()&quot;>\"></iframe>"
                "<p id=got>none</p><script>function done() {"
                "document.getElementById('box').remove();"
                "document.getElementById('got').textContent = 'taken'; }"
                "addEventListener('keydown', (e) => {"
                " if (e.key === 'Enter') document.getElementById('got').textContent = 'entered'; });"
                "</script>"
            )
        )
        result = await self.page.type("#box >> #code", "123", submit=True)
        # Enter is not pressed into whatever is there now.
        self.assertIn("Enter was not pressed", result["message"])
        self.assertNotIn("value", result)
        self.assertEqual(await self.text("#got"), "taken")

    async def test_enter_is_not_pressed_into_the_page_a_form_led_to(self) -> None:
        after = "<p id=got>none</p><script>addEventListener('keydown', () => {"
        after += " document.getElementById('got').textContent = 'entered'; });</script>"
        await self.page.goto(
            data_page(
                "<input id=code>"
            )
        )
        typed = self.page._human.type  # pyright: ignore[reportPrivateUsage]

        async def and_move_on(text: str) -> None:
            await typed(text)
            await self.page.session.send("Page.navigate", {"url": data_page(after)})

        with mock.patch.object(self.page._human, "type", and_move_on):  # pyright: ignore[reportPrivateUsage]
            result = await self.page.type("#code", "12", submit=True)
        self.assertIn("Enter was not pressed", result["message"])
        self.assertEqual(await self.text("#got"), "none")

    async def test_enter_needs_the_page_typed_into_whatever_else_is_known(self) -> None:
        page = self.page
        await page.goto(data_page("<input id=code>"))
        watch, count = page._watch, page._input_count  # pyright: ignore[reportPrivateUsage]

        async def nothing_watched(**options: Any) -> Any:
            return dataclasses.replace(await watch(**options), marks=[])

        async def and_gone(mark: Any) -> int | None:
            # The answer is that of the old page, and the next one is there by now.
            found = await count(mark)
            await page.session.send("Page.navigate", {"url": data_page("<p id=got>new</p>")})
            async with asyncio.timeout(5):
                while page._shown == shown:  # pyright: ignore[reportPrivateUsage]
                    await asyncio.sleep(0.01)
            return found

        shown = page._shown  # pyright: ignore[reportPrivateUsage]
        with (
            mock.patch.object(page, "_watch", nothing_watched),
            mock.patch.object(page, "_input_count", and_gone),
        ):
            result = await page.type("#code", "12", submit=True, echo=False)
        self.assertIn("Enter was not pressed", result["message"])

    async def test_a_value_nobody_asked_for_is_not_read(self) -> None:
        await self.open("form.html")
        self.sent.clear()
        result = await self.page.type("#name", "Ada", echo=False)
        self.assertEqual(result, {"selector": "#name"})
        reads = [
            params["expression"]
            for method, params in self.sent
            if method == "Runtime.evaluate" and "__adam.focus(" in params.get("expression", "")
        ]
        # The one that made sure of the focus before the text.
        self.assertEqual(len(reads), 1, reads)

    async def test_something_that_takes_no_text_is_refused(self) -> None:
        await self.open("form.html")
        message = await self.failure(self.page.type("#title", "hello"), "INVALID")
        self.assertIn('"#title"', message)
        self.assertIn("focus", message)

    async def test_a_whole_form_is_filled_in_and_sent(self) -> None:
        await self.open("form.html")
        await self.page.type("#name", "Grace Hopper")
        await self.page.type("#city", "Arlington", clear=True)
        await self.page.type("#password", "cobol-60")
        await self.page.type("#message", "Please call back.")
        await self.page.select("#country", "Japan")
        await self.page.click("#subscribe")
        await self.page.click("#plan-pro")
        result = await self.page.click("#submit")
        self.assertEqual(result["url"], self.site.url + "/echo")
        self.assertEqual(await self.text("#method"), "POST")
        rows = await self.page.extract(
            ".field", {"name": "@data-name", "value": {"selector": ".value", "get": "text"}}
        )
        self.assertEqual(
            {row["name"]: row["value"] for row in rows},
            {
                "name": "Grace Hopper",
                "city": "Arlington",
                "password": "cobol-60",
                "message": "Please call back.",
                "country": "jp",
                "subscribe": "yes",
                "plan": "pro",
            },
        )


class PressTests(BrowserCase):
    async def test_tab_moves_the_focus(self) -> None:
        await self.open("form.html")
        await self.page.type("#name", "x")
        result = await self.page.press("Tab")
        self.assertEqual(result, {"key": "Tab"})
        self.assertEqual(await self.page.evaluate("document.activeElement.id"), "city")

    async def test_a_chord_selects_everything_in_the_field(self) -> None:
        await self.open("form.html")
        await self.page.type("#name", "to be removed")
        await self.page.press("ControlOrMeta+A")
        await self.page.press("Backspace")
        self.assertEqual(await self.text("#live-name"), "")

    async def test_enter_sends_the_form_and_reports_the_new_page(self) -> None:
        await self.open("form.html")
        await self.page.type("#query", "lamp")
        result = await self.page.press("Enter")
        self.assertEqual(result["key"], "Enter")
        self.assertEqual(result["url"], self.site.url + "/echo?q=lamp")

    async def test_the_page_receives_the_key(self) -> None:
        await self.open("events.html")
        await self.page.press("Shift+ArrowDown")
        keys = [
            (event["key"], event["shiftKey"])
            for event in await self.events()
            if event["type"] == "keydown"
        ]
        self.assertEqual(keys, [("Shift", True), ("ArrowDown", True)])

    async def test_an_unknown_key_is_refused(self) -> None:
        await self.open("events.html")
        message = await self.failure(self.page.press("Hyper+Q"), "INVALID")
        self.assertIn("Hyper", message)
        self.assertEqual(await self.text("#count-keydown"), "0")


class InputNotReceivedTests(BrowserCase):
    """Input that Chrome takes for the tab but never hands to the page.

    That happens while the browser shows a dialog of its own over the tab,
    such as the one that asks whether to open another app: every click and key
    is answered as usual, and none arrives. Chrome is told to ignore the tab's
    input to stand in for that, which looks the same from here as that very
    dialog does (Chrome 158).
    """

    async def deaf(self, ignore: bool = True) -> None:
        await self.session.send("Input.setIgnoreInputEvents", {"ignore": ignore})
        if ignore:
            self.addCleanup(lambda: self.loop.run(self.deaf(False)))

    async def not_received(self, action: Awaitable[Any], *names: str) -> None:
        message = await self.failure(action, "INPUT_NOT_RECEIVED")
        for name in names:
            self.assertIn(name, message)
        self.assertIn("new tab", message)
        # A handoff shows a person the same page and sends their input the same way.
        self.assertIn("do not ask for one", message)
        self.assertNotIn("human_request", message)
        self.assertNotIn("script", message)

    async def test_a_click_that_never_arrives_fails(self) -> None:
        await self.open("events.html")
        await self.deaf()
        await self.not_received(self.page.click("#target"), '"#target"')
        await self.not_received(self.page.click("#target", count=2), '"#target"')
        await self.not_received(self.page.click("#target", button="right"), '"#target"')
        await self.deaf(False)
        self.assertEqual(await self.text("#count-total"), "0")
        self.assertEqual(await self.page.click("#target"), {"selector": "#target"})
        self.assertEqual(await self.text("#target-clicks"), "1")

    async def test_typing_that_never_arrives_fails(self) -> None:
        await self.open("form.html")
        await self.deaf()
        # Here the click into the field is lost, so the field never takes the focus.
        await self.not_received(self.page.type("#name", "Ada"), '"#name"')
        await self.deaf(False)
        await self.page.type("#name", "Ada")
        await self.deaf()
        # Here the field has the focus already, and only the keys are lost.
        await self.not_received(self.page.type("#name", "Lovelace"), '"#name"')
        await self.not_received(self.page.type("#city", "", clear=True), '"#city"')
        self.assertEqual(await self.text("#live-name"), "Ada")
        self.assertEqual(await self.text("#live-city"), "Lisbon")

    async def test_a_key_that_never_arrives_fails(self) -> None:
        await self.open("events.html")
        await self.deaf()
        await self.not_received(self.page.press("Escape"), '"Escape"')
        await self.not_received(self.page.press("Control+A"), '"Control+A"')
        await self.deaf(False)
        await self.page.click("#field")
        await self.deaf()
        await self.not_received(self.page.press("x"), '"x"')
        self.assertEqual(await self.text("#count-keydown"), "0")

    async def test_keys_that_suggestions_under_a_field_take_are_not_judged(self) -> None:
        # A list of suggestions the browser shows under a field takes these
        # keys for itself, and the page is not told of them either.
        await self.open("events.html")
        await self.page.click("#field")
        await self.deaf()
        for key in ("ArrowDown", "Escape", "Enter", "Tab", "PageUp"):
            with self.subTest(key=key):
                started = time.monotonic()
                self.assertEqual(await self.page.press(key), {"key": key})
                self.assertLess(time.monotonic() - started, 0.5)

    async def test_a_drag_and_a_press_for_files_that_never_arrive_fail(self) -> None:
        await self.page.goto(
            data_page(
                '<div id="knob" style="width:40px;height:40px;background:#333"></div>'
                '<button id="pick">Pick</button><input id="file" type="file" hidden>'
                "<script>pick.onclick = () => file.click()</script>"
            )
        )
        await self.deaf()
        await self.not_received(self.page.drag("#knob", dx=200, dy=0), '"#knob"')
        await self.not_received(self.page.upload("#pick", ["/no/such/file"]), '"#pick"')

    async def test_a_press_that_leaves_the_document_at_once(self) -> None:
        for leaving in (
            f"location.href = {json.dumps(self.url('index.html'))}",
            "location.reload()",
            "document.open(); document.write('<p id=written>Written</p>'); document.close()",
        ):
            with self.subTest(leaving=leaving):
                await self.page.goto(
                    data_page(
                        '<button id="go" style="width:200px;height:50px">Go</button><script>'
                        f"go.addEventListener('pointerdown', () => {{ {leaving} }})</script>"
                    )
                )
                self.assertEqual((await self.page.click("#go"))["selector"], "#go")

    async def test_an_element_that_goes_or_is_drawn_anew_on_press(self) -> None:
        await self.page.goto(
            data_page(
                '<div id="box"><button id="gone" style="width:200px;height:50px">Gone'
                '</button><button id="anew" style="width:200px;height:50px">Anew</button>'
                "</div><script>"
                "gone.addEventListener('mousedown', () => gone.remove());"
                "box.addEventListener('pointerdown', (e) => {"
                "  if (e.target.id === 'anew') e.target.replaceWith(e.target.cloneNode(true));"
                "});</script>"
            )
        )
        await self.page.click("#gone")
        await self.page.click("#anew")
        await self.page.click("#anew")

    async def test_a_page_that_stops_every_event_before_anyone_else(self) -> None:
        await self.page.goto(
            data_page(
                '<input id="field"><button id="go" style="width:200px;height:50px">Go'
                "</button><script>for (const type of ['pointerdown', 'pointerup', "
                "'mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu', 'auxclick', "
                "'keydown', 'keypress', 'keyup', 'beforeinput', 'input']) {"
                "  addEventListener(type, (e) => {"
                "    e.stopImmediatePropagation();"
                "    if (!/^(pointer|mouse)/.test(type)) e.preventDefault();"
                "  }, true);"
                "}</script>"
            )
        )
        await self.page.click("#go")
        await self.page.click("#go", count=2)
        await self.page.click("#go", button="right")
        self.assertEqual(await self.page.type("#field", "abc"), {"selector": "#field", "value": ""})
        await self.page.press("Enter")

    async def test_a_page_that_is_slow_to_take_input(self) -> None:
        await self.page.goto(
            data_page(
                '<input id="field"><button id="go" style="width:200px;height:50px">Go'
                "</button><script>const busy = () => {"
                "  const end = performance.now() + 1500; while (performance.now() < end) {}"
                "};"
                "go.addEventListener('pointerdown', busy);"
                "field.addEventListener('keydown', busy, { once: true });"
                "</script>"
            )
        )
        await self.page.click("#go")
        self.assertEqual((await self.page.type("#field", "ab"))["value"], "ab")

    async def test_a_key_counted_before_the_count_is_read(self) -> None:
        # The count is read as the key goes down, and a busy page may take the
        # key first; then only the key coming up can tell. Here the read is
        # held back, so that the page always takes the key first.
        watch = self.page._watch  # pyright: ignore[reportPrivateUsage]

        async def late(**kwargs: Any) -> Any:
            await asyncio.sleep(0.3)
            return await watch(**kwargs)

        self.page._watch = late  # pyright: ignore[reportPrivateUsage]
        await self.page.goto(
            data_page(
                '<iframe id="inner" srcdoc="<input id=deep>"></iframe><script>'
                "addEventListener('keydown', (e) => {"
                "  if (e.key === 'c') alert('Pressed');"
                "  if (e.key === 'b') inner.contentDocument.getElementById('deep').focus();"
                "});</script>"
            )
        )
        self.assertEqual(await self.page.press("x"), {"key": "x"})
        self.assertEqual(await self.page.press("Control+A"), {"key": "Control+A"})
        result = await self.page.press("c")
        self.assertEqual(result["dialogs"], [{"type": "alert", "message": "Pressed"}])
        # A key lost on its way is still told apart.
        await self.deaf()
        await self.not_received(self.page.press("y"), '"y"')
        await self.deaf(False)
        # Its key comes up in the frame, where the page's own document does not count it.
        self.assertEqual(await self.page.press("b"), {"key": "b"})

    async def test_keys_that_no_element_or_the_browser_takes(self) -> None:
        await self.page.goto(data_page("<p>Nothing to focus</p>"))
        for key in ("Escape", "Tab", "Shift+Tab", "PageDown", "F2", "Enter", "x"):
            with self.subTest(key=key):
                self.assertEqual(await self.page.press(key), {"key": key})

    async def test_a_press_that_opens_a_dialog(self) -> None:
        await self.page.goto(
            data_page(
                '<button id="ask" style="width:200px;height:50px">Ask</button>'
                "<script>ask.addEventListener('mousedown', () => alert('Pressed'))</script>"
            )
        )
        result = await self.page.click("#ask")
        self.assertEqual(result["dialogs"], [{"type": "alert", "message": "Pressed"}])

    async def test_inside_a_disabled_button(self) -> None:
        await self.page.goto(
            data_page(
                '<button disabled style="width:200px;height:50px">'
                '<span id="inside">Inside</span></button>'
            )
        )
        await self.page.click("#inside")

    async def test_the_page_sees_nothing_of_the_check(self) -> None:
        # The page's own hooks on everything the check could touch stay quiet.
        await self.page.goto(
            data_page(
                '<input id="field"><button id="go" style="width:200px;height:50px">Go'
                "</button><p id=seen></p><script>"
                "const seen = [];"
                "const counts = Object.getOwnPropertyDescriptor(Performance.prototype,"
                "  'eventCounts');"
                "Object.defineProperty(Performance.prototype, 'eventCounts', {"
                "  get() { seen.push('eventCounts'); return counts.get.call(this); } });"
                "const listen = EventTarget.prototype.addEventListener;"
                "EventTarget.prototype.addEventListener = function (type, ...rest) {"
                "  seen.push('listen ' + type); return listen.call(this, type, ...rest); };"
                "setInterval(() => { document.getElementById('seen').textContent ="
                "  seen.join(','); }, 20);"
                "</script>"
            )
        )
        await self.page.click("#go")
        await self.page.type("#field", "abc")
        await self.page.press("Enter")
        await asyncio.sleep(0.1)
        self.assertEqual(await self.text("#seen"), "")


class SelectTests(BrowserCase):
    async def test_by_value(self) -> None:
        await self.open("form.html")
        result = await self.page.select("#country", "fr")
        self.assertEqual(result, {"selector": "#country", "value": "fr", "label": "France"})
        self.assertEqual(await self.text("#live-country"), "fr")

    async def test_by_visible_label(self) -> None:
        await self.open("form.html")
        result = await self.page.select("#country", "Japan")
        self.assertEqual(result["value"], "jp")
        self.assertEqual(await self.text("#live-country"), "jp")

    async def test_the_page_hears_input_then_change_once(self) -> None:
        await self.open("form.html")
        await self.page.select("#country", "de")
        self.assertEqual(await self.text("#country-events"), "input change")
        await self.page.select("#country", "de")
        self.assertEqual(await self.text("#country-events"), "input change")

    async def test_an_option_that_does_not_exist_names_the_ones_that_do(self) -> None:
        await self.open("form.html")
        message = await self.failure(self.page.select("#country", "Spain"), "INVALID")
        for expected in ('"#country"', '"Spain"', "de (Germany)", "jp (Japan)"):
            self.assertIn(expected, message)
        self.assertEqual(await self.text("#country-events"), "")

    async def test_something_that_is_not_a_select_is_refused(self) -> None:
        await self.open("form.html")
        message = await self.failure(self.page.select("#name", "fr"), "INVALID")
        self.assertIn("not a <select>", message)

    async def test_a_missing_select(self) -> None:
        await self.open("form.html")
        message = await self.failure(self.page.select("#region", "fr"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#region"', message)


SELECT_PAGE = """<!doctype html><title>Select</title><body style="margin:0">
<form id="form" action="/echo">
<select id="country" name="country" style="position:absolute;left:300px;top:200px;width:200px">
<option value="">Choose a country</option><option value="ga">Gabon</option>
<option value="ge">Georgia</option><option value="de">Germany</option>
<option value="gh" disabled>Ghana</option><option value="fr">France</option>
<option value="jp">Japan</option><option value="jo">Jordan</option>
<option value="at">Österreich</option><option value="o1">Other</option>
<option value="o2">Other</option><option value="us">United States</option>
<option value="7">7 Seas</option></select>
<select id="several" multiple style="position:absolute;left:300px;top:300px;width:200px">
<option value="a">Alpha</option><option value="b">Beta</option></select>
<select id="list" size="3" style="position:absolute;left:300px;top:400px;width:200px">
<option value="a">Alpha</option><option value="b">Beta</option></select>
<select id="unseen" style="display:none">
<option value="a">Alpha</option><option value="b">Beta</option></select>
</form>
<p id="away" style="position:absolute;left:1000px;top:600px;margin:0">away</p>
<pre id="log" style="margin-top:500px"></pre>
<script>
const log = (text) => { document.getElementById('log').textContent += text + '\\n'; };
for (const select of document.querySelectorAll('select')) {
  for (const type of ['focus', 'keydown', 'input', 'change', 'mousedown', 'click']) {
    select.addEventListener(type, (event) => log(
      [select.id, type, event.isTrusted ? 'trusted' : 'scripted', select.value].join(' ')));
  }
}
addEventListener('mousemove', () => log('move'));
addEventListener('keydown', (event) => { if (event.target === document.body) log('stray key'); });
</script>"""


class SelectLikeAPersonTests(BrowserCase):
    """A choice arrives as real events wherever the keyboard can make it.

    Typing the start of a label into a closed select moves it there (Chrome's
    type-ahead), with the trusted `input` and `change` a person causes. What
    the keyboard cannot reach is still set from script.
    """

    async def open_selects(self) -> None:
        await self.page.goto(data_page(SELECT_PAGE))

    async def log(self, *, moves: bool = False) -> list[str]:
        lines = (await self.text("#log")).splitlines()
        return [line for line in lines if moves or line != "move"]

    async def changes(self, select: str) -> list[str]:
        return [line for line in await self.log() if line.startswith(f"{select} change")]

    async def test_a_choice_is_typed_and_its_events_are_trusted(self) -> None:
        await self.open_selects()
        result = await self.page.select("#country", "France")
        self.assertEqual(result, {"selector": "#country", "value": "fr", "label": "France"})
        self.assertEqual(
            await self.log(),
            [
                "country focus trusted ",
                "country keydown trusted ",
                "country input trusted fr",
                "country change trusted fr",
            ],
        )

    async def test_as_many_letters_are_typed_as_it_takes(self) -> None:
        await self.open_selects()
        await self.page.select("#country", "de")
        log = await self.log()
        self.assertEqual(
            [line for line in log if "change" in line],
            ["country change trusted ga", "country change trusted ge", "country change trusted de"],
        )
        self.assertEqual(len([line for line in log if "keydown" in line]), 3)
        self.assertNotIn("scripted", " ".join(log))

    async def test_a_second_choice_right_after_the_first(self) -> None:
        """Chrome remembers typed letters for a second; a new choice must not add to them."""
        await self.open_selects()
        await self.page.select("#country", "France")
        result = await self.page.select("#country", "Japan")
        self.assertEqual(result["value"], "jp")
        self.assertEqual(
            await self.changes("country"),
            ["country change trusted fr", "country change trusted jp"],
        )

    async def test_the_same_first_letter_again_moves_to_the_next_such_option(self) -> None:
        await self.open_selects()
        await self.page.select("#country", "Japan")
        await self.page.select("#country", "Jordan")
        self.assertEqual(
            await self.changes("country"),
            ["country change trusted jp", "country change trusted jo"],
        )

    async def test_digits_are_typed_too_and_capitals_need_no_shift(self) -> None:
        await self.open_selects()
        await self.page.select("#country", "7 Seas")
        await self.page.select("#country", "United States")
        self.assertEqual(
            await self.changes("country"),
            ["country change trusted 7", "country change trusted us"],
        )
        self.assertNotIn("Shift", [key for _, params in self.sent if (key := params.get("key"))])

    async def test_the_option_already_chosen_is_left_alone(self) -> None:
        await self.open_selects()
        await self.page.select("#country", "fr")
        await self.page.select("#country", "fr")
        self.assertEqual(await self.changes("country"), ["country change trusted fr"])

    async def test_the_choice_comes_after_the_pointer_has_arrived(self) -> None:
        """Chrome hands pointer moves to a page frame by frame, but runs a script at once.
        On a page whose frames are slow, a choice made too early overtakes the pointer."""
        await self.open_selects()
        await self.page.evaluate(
            """(function slowFrame() {
              const end = performance.now() + 40;
              while (performance.now() < end);
              requestAnimationFrame(slowFrame);
            })()"""
        )
        page = page_for(self.session, speed=1.0)
        self.addCleanup(page.close)
        for value in ("France", "o2"):
            with self.subTest(value):
                await page.hover("#away")
                await self.page.evaluate("document.getElementById('log').textContent = ''")
                await page.select("#country", value)
                log = await self.log(moves=True)
                self.assertGreater(log.count("move"), 3)
                last_move = len(log) - 1 - log[::-1].index("move")
                first_event = next(i for i, line in enumerate(log) if line.startswith("country"))
                self.assertLess(last_move, first_event, log)

    async def test_what_the_keyboard_cannot_reach_is_still_chosen(self) -> None:
        for selector, value, chosen, why in (
            ("#country", "o2", "o2", "the same label comes earlier in the list"),
            ("#country", "at", "at", "its first letter is not on the keyboard"),
            ("#several", "Beta", "b", "a list of several choices"),
            ("#list", "Beta", "b", "a list that is always open"),
            ("#unseen", "Beta", "b", "a select that is not shown"),
        ):
            with self.subTest(why):
                await self.open_selects()
                result = await self.page.select(selector, value)
                self.assertEqual(result["value"], chosen)
                name = selector[1:]
                self.assertEqual(
                    [line for line in await self.log() if "focus" not in line],
                    [f"{name} input scripted {chosen}", f"{name} change scripted {chosen}"],
                )
                self.assertEqual(
                    await self.page.evaluate(
                        f"[...document.querySelector('{selector}').selectedOptions]"
                        ".map((option) => option.value)"
                    ),
                    [chosen],
                )

    async def test_no_key_goes_astray_and_the_form_is_not_sent(self) -> None:
        await self.open_selects()
        for value in ("Japan", "o2", "Germany", "at"):
            await self.page.select("#country", value)
        log = await self.log()
        self.assertNotIn("stray key", log)
        self.assertEqual((await self.page.location())["title"], "Select")
        keys = [params["key"] for _, params in self.sent if "key" in params]
        self.assertEqual([key for key in keys if len(key) != 1], [])

    async def test_a_pause_longer_than_chrome_remembers_is_made_up_for(self) -> None:
        class Hesitant(HumanInput):
            """Stops once, before its second key, for longer than a select remembers."""

            keys = 0

            async def type(self, text: str) -> None:
                self.keys += 1
                if self.keys == 2:
                    await asyncio.sleep(1.2)
                await super().type(text)

        await self.open_selects()
        page = Page(self.session, Hesitant(self.session.send, speed=0))
        self.addCleanup(page.close)
        result = await page.select("#country", "Germany")
        self.assertEqual(result["value"], "de")
        log = await self.log()
        self.assertEqual((await self.changes("country"))[-1], "country change trusted de")
        self.assertNotIn("scripted", " ".join(log))
        self.assertNotIn("stray key", log)

    async def test_a_select_that_gives_up_the_focus_gets_no_more_keys(self) -> None:
        await self.open_selects()
        await self.page.evaluate(
            "document.getElementById('country').addEventListener('change', (e) => e.target.blur())"
        )
        result = await self.page.select("#country", "Germany")
        self.assertEqual(result["value"], "de")
        log = await self.log()
        self.assertEqual(
            await self.changes("country"),
            ["country change trusted ga", "country change scripted de"],
        )
        self.assertNotIn("stray key", log)

    async def test_a_disabled_option_is_refused_without_a_key(self) -> None:
        await self.open_selects()
        await self.failure(self.page.select("#country", "Ghana"), "NOT_CLICKABLE")
        self.assertEqual(await self.log(), [])


class HumanInputTests(BrowserCase):
    """Input must arrive as a person's would: real events, in a person's order and rhythm."""

    def paced_page(self, speed: float) -> Page:
        page = page_for(self.session, speed=speed)
        self.addCleanup(page.close)
        return page

    async def test_a_click_is_a_trusted_pointer_path_then_press_and_release(self) -> None:
        await self.open("events.html")
        await self.paced_page(1.0).click("#target")
        events = await self.events()
        kinds = [event["type"] for event in events]
        self.assertTrue(all(event["isTrusted"] for event in events))
        self.assertEqual(await self.text("#count-untrusted"), "0")
        press = kinds.index("mousedown")
        self.assertEqual(kinds[press:], ["mousedown", "mouseup", "click"])
        moves = events[:press]
        self.assertEqual({event["type"] for event in moves}, {"mousemove"})
        self.assertGreaterEqual(len(moves), 8)
        self.assertEqual(events[press]["target"], "#target")
        # The pointer travels to the target and is pressed where it arrived.
        last = moves[-1]
        self.assertEqual(
            (last["clientX"], last["clientY"]),
            (events[press]["clientX"], events[press]["clientY"]),
        )
        points = {(event["clientX"], event["clientY"]) for event in moves}
        self.assertGreaterEqual(len(points), 8)
        # A hand takes time to get there and holds the button for a moment.
        self.assertGreater(events[press]["timeStamp"] - moves[0]["timeStamp"], 80)
        self.assertGreater(events[press + 1]["timeStamp"] - events[press]["timeStamp"], 30)

    async def test_the_pointer_path_is_not_a_straight_line(self) -> None:
        await self.open("events.html")
        page = self.paced_page(1.0)
        await page.hover("#reset")
        await self.page.click("#reset")
        await page.hover("#count-total")
        moves = [event for event in await self.events() if event["type"] == "mousemove"]
        self.assertGreaterEqual(len(moves), 8)
        (x0, y0), (x1, y1) = [(moves[i]["clientX"], moves[i]["clientY"]) for i in (0, -1)]
        length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        off_line = [
            abs((y1 - y0) * move["clientX"] - (x1 - x0) * move["clientY"] + x1 * y0 - y1 * x0)
            / length
            for move in moves
        ]
        self.assertGreater(max(off_line), 2)

    async def test_typing_is_trusted_keys_one_character_at_a_time(self) -> None:
        await self.open("events.html")
        await self.paced_page(0.4).type("#field", "Hi yo")
        self.assertEqual(await self.text("#field-value"), "Hi yo")
        self.assertEqual(await self.text("#count-untrusted"), "0")
        events = [event for event in await self.events() if event["target"] == "#field"]
        self.assertTrue(all(event["isTrusted"] for event in events))
        keys = [event for event in events if event["type"] in ("keydown", "keyup", "input")]
        self.assertEqual(
            [event["key"] for event in keys if event["type"] == "keydown"],
            ["Shift", "H", "i", " ", "y", "o"],
        )
        self.assertEqual(
            [event["code"] for event in keys if event["type"] == "keyup"],
            ["KeyH", "ShiftLeft", "KeyI", "Space", "KeyY", "KeyO"],
        )
        typed = [event for event in keys if event["type"] == "input"]
        self.assertEqual([event["data"] for event in typed], ["H", "i", " ", "y", "o"])
        self.assertEqual({event["inputType"] for event in typed}, {"insertText"})
        self.assertEqual([event["value"] for event in typed], ["H", "Hi", "Hi ", "Hi y", "Hi yo"])
        # Each character is a key going down, the text appearing, the key coming up.
        down_h = next(i for i, event in enumerate(keys) if event.get("key") == "H")
        self.assertEqual(
            [event["type"] for event in keys[down_h : down_h + 3]], ["keydown", "input", "keyup"]
        )
        gaps = [
            later["timeStamp"] - earlier["timeStamp"] for earlier, later in zip(typed, typed[1:])
        ]
        self.assertTrue(all(gap > 5 for gap in gaps), gaps)
        self.assertGreater(len({round(gap) for gap in gaps}), 1, "the rhythm is perfectly even")

    async def test_the_field_is_focused_by_a_real_click(self) -> None:
        await self.open("events.html")
        await self.page.type("#field", "a")
        kinds = [event["type"] for event in await self.events() if event["target"] == "#field"]
        self.assertEqual(
            [kind for kind in kinds if kind != "mousemove"],
            ["mousedown", "mouseup", "click", "keydown", "input", "keyup"],
        )

    async def test_the_wheel_brings_a_far_element_into_view(self) -> None:
        await self.page.goto(data_page(WHEEL_PAGE))
        await self.page.click("#far")
        self.assertEqual(await self.text("#far"), "clicked")
        self.assertGreater(int(await self.text("#wheel")), 0)
        self.assertEqual(await self.text("#untrusted"), "0")

    async def test_wheel_events_are_whole_notches_as_a_real_wheel_sends_them(self) -> None:
        """Chrome reports each wheel event it is given as one notch (`wheelDeltaY` of 120),
        so each must go one notch far, or the two numbers contradict each other. Events
        that arrive faster than the page takes them are merged, notches and distance alike."""
        await self.page.goto(data_page(WHEEL_PAGE))
        down = await self.page.scroll(direction="down", amount=2)
        up = await self.page.scroll(direction="up", amount=0.5)
        kinds = json.loads(await self.text("#kinds"))
        self.assertEqual({(kind["deltaX"], kind["deltaMode"]) for kind in kinds}, {(0, 0)})
        for kind in kinds:
            notches = kind["deltaY"] / WHEEL_NOTCH
            self.assertEqual(notches, int(notches), kind)
            self.assertEqual(kind["wheelDeltaY"], -120 * notches, kind)
        self.assertEqual({kind["deltaY"] > 0 for kind in kinds}, {True, False})
        self.assertEqual(down["scroll_y"] % WHEEL_NOTCH, 0)
        self.assertEqual(up["scroll_y"] % WHEEL_NOTCH, 0)
        self.assertEqual(await self.text("#untrusted"), "0")

    async def test_at_a_persons_pace_each_notch_arrives_on_its_own(self) -> None:
        await self.page.goto(data_page(WHEEL_PAGE))
        down = await self.paced_page(1.0).scroll(direction="down", amount=0.5)
        self.assertEqual(
            json.loads(await self.text("#kinds"))[0],
            {"deltaY": WHEEL_NOTCH, "wheelDeltaY": -120, "deltaX": 0, "deltaMode": 0},
        )
        # A busy machine may still merge two; most must come through one by one.
        notches = down["scroll_y"] // WHEEL_NOTCH
        self.assertGreaterEqual(int(await self.text("#wheel")), notches * 3 // 4)

    async def test_a_plain_human_input_works_too(self) -> None:
        """`HumanInput` on the session itself, without the input stream, waits for every move."""
        page = Page(self.session, HumanInput(self.session.send, speed=0))
        self.addCleanup(page.close)
        await self.open("index.html")
        await page.click("#change")
        self.assertEqual(await self.text("#message"), "Clicked")


WHEEL_PAGE = """<!doctype html><title>Wheel</title>
<body style="margin:0;height:5000px">
<p style="position:fixed;top:0;right:0;margin:0">wheel <span id="wheel">0</span>,
untrusted <span id="untrusted">0</span>, kinds <span id="kinds">[]</span></p>
<button id="far" style="position:absolute;top:3000px;left:40px">far</button>
<script>
let wheel = 0, untrusted = 0;
const kinds = [];
addEventListener('wheel', (event) => {
  if (event.isTrusted) document.getElementById('wheel').textContent = ++wheel;
  else document.getElementById('untrusted').textContent = ++untrusted;
  const kind = JSON.stringify({
    deltaY: event.deltaY, wheelDeltaY: event.wheelDeltaY, deltaX: event.deltaX,
    deltaMode: event.deltaMode,
  });
  if (!kinds.includes(kind)) kinds.push(kind);
  document.getElementById('kinds').textContent = '[' + kinds.join(',') + ']';
}, { passive: true });
document.getElementById('far').onclick = (event) => { event.target.textContent = 'clicked'; };
</script>"""


class ScrollTests(BrowserCase):
    async def scroll_y(self) -> int:
        return int(await self.text("#scroll-y"))

    def notches(self, distance: float) -> int:
        """How far the wheel goes when asked for `distance`: the nearest whole notches."""
        return round(distance / WHEEL_NOTCH) * WHEEL_NOTCH

    async def test_down_and_up_by_screens(self) -> None:
        await self.open("long.html")
        down = await self.page.scroll(direction="down")
        screen = down["viewport_height"]
        self.assertEqual(
            down,
            {"scroll_y": self.notches(screen), "page_height": 6705, "viewport_height": screen},
        )
        self.assertEqual(await self.scroll_y(), down["scroll_y"])
        further = await self.page.scroll(direction="down", amount=2.5)
        self.assertEqual(further["scroll_y"], down["scroll_y"] + self.notches(screen * 2.5))
        up = await self.page.scroll(direction="up", amount=0.5)
        self.assertEqual(up["scroll_y"], further["scroll_y"] - self.notches(screen * 0.5))
        self.assertEqual(await self.scroll_y(), up["scroll_y"])

    async def test_the_smallest_scroll_is_one_notch(self) -> None:
        await self.open("long.html")
        down = await self.page.scroll(direction="down", amount=0.01)
        self.assertEqual(down["scroll_y"], WHEEL_NOTCH)

    async def test_scrolling_by_screens_turns_the_wheel(self) -> None:
        await self.page.goto(data_page(WHEEL_PAGE))
        result = await self.page.scroll(direction="down", amount=2)
        self.assertEqual(result["scroll_y"], self.notches(2 * result["viewport_height"]))
        self.assertGreater(int(await self.text("#wheel")), 0)

    async def test_to_the_bottom_and_back_to_the_top(self) -> None:
        await self.open("long.html")
        bottom = await self.page.scroll(to="bottom")
        self.assertEqual(bottom["scroll_y"], bottom["page_height"] - bottom["viewport_height"])
        self.assertEqual(await self.scroll_y(), bottom["scroll_y"])
        top = await self.page.scroll(to="top")
        self.assertEqual(top["scroll_y"], 0)
        self.assertEqual(await self.scroll_y(), 0)

    async def test_a_very_long_page_is_jumped_not_wheeled(self) -> None:
        await self.page.goto(data_page(WHEEL_PAGE.replace("5000px", "40000px")))
        bottom = await self.page.scroll(to="bottom")
        self.assertEqual(bottom["scroll_y"], 40000 - bottom["viewport_height"])
        self.assertEqual(await self.text("#wheel"), "0")

    async def test_an_element_is_brought_into_view(self) -> None:
        await self.open("long.html")
        result = await self.page.scroll(selector="#target")
        self.assertEqual(result["selector"], "#target")
        self.assertGreater(result["scroll_y"], 5000)
        self.assertTrue(await self.in_view("#target"))
        await self.page.scroll(selector="#top")
        self.assertTrue(await self.in_view("#top"))

    async def test_an_element_inside_a_box_that_scrolls_on_its_own(self) -> None:
        await self.open("long.html")
        self.assertFalse(await self.in_view("#box-button", inside="#scroll-box"))
        await self.page.scroll(selector="#box-button")
        self.assertTrue(await self.in_view("#box-button"))
        self.assertTrue(await self.in_view("#box-button", inside="#scroll-box"))

    async def test_a_click_scrolls_to_its_target_first(self) -> None:
        await self.open("long.html")
        await self.page.click("#bottom-button")
        self.assertEqual(await self.text("#bottom-status"), "Bottom button clicked")
        await self.page.click("#box-button")
        self.assertEqual(await self.text("#box-status"), "Box button clicked")

    async def test_a_pointer_resting_on_a_scrolling_box_does_not_hold_the_page(self) -> None:
        await self.open("long.html")
        await self.page.scroll(selector="#scroll-box")
        await self.page.hover("#scroll-box")
        before = await self.scroll_y()
        down = await self.page.scroll(direction="down")
        self.assertEqual(down["scroll_y"], before + self.notches(down["viewport_height"]))
        self.assertEqual(await self.box_offset(), 0)
        await self.page.scroll(selector="#scroll-box")
        await self.page.hover("#scroll-box")
        await self.page.click("#bottom-button")
        self.assertEqual(await self.text("#bottom-status"), "Bottom button clicked")
        self.assertEqual(await self.box_offset(), 0)

    async def test_where_the_page_cannot_scroll_the_wheel_moves_the_box_under_it(self) -> None:
        await self.page.goto(
            data_page(
                '<body style="margin:0"><div id="pane" style="height:300px;overflow:auto">'
                '<div style="height:3000px">tall</div></div>'
            )
        )
        await self.page.hover("#pane")
        result = await self.page.scroll(direction="down")
        self.assertEqual(result["scroll_y"], 0)
        self.assertEqual(
            await self.page.evaluate("document.querySelector('#pane').scrollTop"),
            self.notches(result["viewport_height"]),
        )

    async def test_the_ways_to_scroll_cannot_be_mixed(self) -> None:
        await self.open("long.html")
        arguments: dict[str, Any]
        for arguments in (
            {},
            {"selector": "#target", "to": "top"},
            {"direction": "down", "to": "bottom"},
            {"direction": "sideways"},
            {"to": "middle"},
        ):
            with self.subTest(arguments=arguments):
                await self.failure(self.page.scroll(**arguments), "INVALID")
        self.assertEqual(await self.scroll_y(), 0)

    async def test_an_element_that_is_not_there(self) -> None:
        await self.open("long.html")
        message = await self.failure(self.page.scroll(selector="#nowhere"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#nowhere"', message)

    async def box_offset(self) -> int:
        return await self.page.evaluate("document.querySelector('#scroll-box').scrollTop")

    async def in_view(self, selector: str, *, inside: str | None = None) -> bool:
        return await self.page.evaluate(
            f"""(() => {{
              const box = document.querySelector({json.dumps(selector)}).getBoundingClientRect();
              const frame = {json.dumps(inside)}
                ? document.querySelector({json.dumps(inside)}).getBoundingClientRect()
                : {{ top: 0, bottom: innerHeight, left: 0, right: innerWidth }};
              return box.top >= frame.top && box.bottom <= frame.bottom &&
                box.left >= frame.left && box.right <= frame.right;
            }})()"""
        )


class WaitTests(BrowserCase):
    """`delayed.html` changes once, 600 ms after it loads."""

    async def waited(self, **arguments: Any) -> tuple[dict[str, Any], float]:
        started = time.monotonic()
        result = await self.page.wait(**arguments)
        return result, time.monotonic() - started

    async def test_for_an_element_to_be_added(self) -> None:
        await self.open("delayed.html")
        result, elapsed = await self.waited(selector="#appears")
        self.assertEqual(result["selector"], "#appears")
        self.assertEqual(result["state"], "visible")
        self.assertTrue(0.3 < elapsed < 1.5, elapsed)
        self.assertAlmostEqual(result["waited_ms"], elapsed * 1000, delta=50)
        self.assertEqual(await self.text("#appears"), "Added after the delay")

    async def test_for_a_hidden_element_to_be_shown(self) -> None:
        await self.open("delayed.html")
        _, attached = await self.waited(selector="#reveals", state="attached")
        self.assertLess(attached, 0.2)
        _, visible = await self.waited(selector="#reveals", state="visible")
        self.assertGreater(visible, 0.2)

    async def test_for_an_element_to_be_removed_or_hidden(self) -> None:
        for selector in ("#disappears", "#hides"):
            with self.subTest(selector=selector):
                await self.open("delayed.html")
                _, elapsed = await self.waited(selector=selector, state="hidden")
                self.assertTrue(0.3 < elapsed < 1.5, elapsed)

    async def test_for_text(self) -> None:
        await self.open("delayed.html")
        result, elapsed = await self.waited(text="Ready")
        self.assertEqual(result["text"], "Ready")
        self.assertGreater(elapsed, 0.3)
        self.assertEqual(await self.text("#status"), "Ready")

    async def test_text_that_is_in_the_page_but_hidden_does_not_count(self) -> None:
        await self.open("article.html")
        await self.failure(
            self.page.wait(text="hidden-style-marker", timeout_ms=200), "TIMEOUT"
        )

    async def test_for_the_address(self) -> None:
        await self.open("index.html")
        await self.page.evaluate("setTimeout(() => { location.href = 'list.html?page=2'; }, 300)")
        result, elapsed = await self.waited(url_contains="page=2")
        self.assertEqual(result["url"], self.url("list.html") + "?page=2")
        self.assertGreater(elapsed, 0.2)

    async def test_for_a_fixed_time(self) -> None:
        await self.open("index.html")
        result, elapsed = await self.waited(ms=250)
        self.assertEqual(result, {"waited_ms": 250})
        self.assertTrue(0.25 <= elapsed < 0.5, elapsed)

    async def test_for_content_a_click_loads(self) -> None:
        await self.open("delayed.html")
        await self.page.click("#load-more")
        await self.page.wait(selector="#loaded")
        self.assertEqual(await self.text("#loaded"), "More content loaded")

    async def test_every_wait_gives_up_after_its_timeout(self) -> None:
        await self.open("delayed.html")
        await self.page.wait(text="Ready")
        cases: list[tuple[dict[str, Any], tuple[str, ...]]] = [
            ({"selector": "#never"}, ('"#never"', "visible", "no element matches")),
            ({"selector": "#hides"}, ('"#hides"', "in the page but hidden")),
            ({"selector": "#never", "state": "attached"}, ('"#never"', "attached")),
            ({"selector": "#title", "state": "hidden"}, ('"#title"', "still visible")),
            ({"text": "Never shown"}, ('"Never shown"',)),
            ({"url_contains": "checkout"}, ('"checkout"', self.url("delayed.html"))),
        ]
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                started = time.monotonic()
                message = await self.failure(
                    self.page.wait(timeout_ms=200, **arguments), "TIMEOUT"
                )
                self.assertTrue(0.2 <= time.monotonic() - started < 0.6)
                for part in ("200 ms", *expected):
                    self.assertIn(part, message)

    async def test_a_wait_that_makes_no_sense_fails_at_once(self) -> None:
        await self.open("delayed.html")
        started = time.monotonic()
        arguments: dict[str, Any]
        for arguments in (
            {},
            {"selector": "#status", "text": "Ready"},
            {"ms": 10, "url_contains": "x"},
            {"selector": "#status", "state": "gone"},
            {"selector": "p["},
        ):
            with self.subTest(arguments=arguments):
                await self.failure(self.page.wait(**arguments), "INVALID")
        self.assertLess(time.monotonic() - started, 1)


ARTICLE_MARKDOWN = """# Keeping a tidy desk

A tidy desk is *mostly* a matter of habit. The [fixture index]({site}/index.html) lists the \
other pages, and this sentence has **strong words** in it.

## Three steps

Do these in order at the end of each day.

1. Clear the surface
2. Sort the papers
3. Wipe the desk

## Things to keep

- A notebook
- One pen
- A lamp

## Time needed

| Task | Minutes |
| --- | --- |
| Clearing | 5 |
| Sorting | 10 |
| Wiping | 2 |

That is the whole routine."""

RICH_PAGE = """<!doctype html><title>Rich</title>
<h3>Heading   three</h3>
<div>Loose text <b>bold</b><i> italic </i>and <code>code()</code>, <del>gone</del>.<br>
Next line.</div>
<ul><li>One<ul><li>Nested <a href="https://example.com/a?b=1">link</a></li><li>Deep</li></ul></li>
<li><p>Two</p><p>Second paragraph</p></li></ul>
<ol start="4"><li>Four</li><li style="display:none">hidden item</li><li>Five</li></ol>
<blockquote><p>Quoted</p><p>words</p></blockquote>
<pre>line 1
  line 2</pre>
<hr>
<table><caption>Prices</caption><tr><td>a|b</td><td>1</td></tr><tr><td>c</td></tr></table>
<p>An <img src="http://127.0.0.1:1/cat.png" alt="A cat"> and <img src="x.png"> picture.</p>
<p><a href="javascript:void(0)">Script link</a> <a href="#">Empty link</a> <a>No link</a></p>
<p style="visibility:hidden">invisible <span style="visibility:visible">but this shows</span></p>
<p><span style="display:block">first block</span>
<span style="display:block">second block</span></p>
<select><option>Red</option><option selected>Green</option></select>
<textarea>typed text</textarea>
<details><summary>More</summary><p>folded away</p></details>
<noscript>no script text</noscript><template><p>template text</p></template>
"""

RICH_MARKDOWN = """### Heading three

Loose text **bold** *italic* and `code()`, ~~gone~~.
Next line.

- One
  - Nested [link](https://example.com/a?b=1)
  - Deep
- Two
  Second paragraph

4. Four
5. Five

> Quoted
>
> words

```
line 1
  line 2
```

---

Prices

| a\\|b | 1 |
| --- | --- |
| c |  |

An ![A cat](http://127.0.0.1:1/cat.png) and picture.

Script link Empty link No link

but this shows

first block

second block

Green typed text

More"""


class ReadTests(BrowserCase):
    async def test_an_article_as_markdown(self) -> None:
        await self.open("article.html")
        result = await self.page.read()
        self.assertEqual(result["content"], ARTICLE_MARKDOWN.format(site=self.site.url))
        self.assertFalse(result["truncated"])

    async def test_scripts_styles_and_hidden_elements_are_left_out(self) -> None:
        await self.open("article.html")
        for format in ("markdown", "text"):
            with self.subTest(format=format):
                content = (await self.page.read(format=format))["content"]
                self.assertIn("That is the whole routine.", content)
                self.assertNotIn("must-not-be-read", content)
                self.assertNotIn("#123456", content)
        # The HTML is the document as it is, hidden parts included.
        html = (await self.page.read(format="html"))["content"]
        self.assertIn("hidden-style-marker-must-not-be-read", html)

    async def test_one_part_of_the_page(self) -> None:
        await self.open("article.html")
        self.assertEqual(
            (await self.page.read(selector="#points"))["content"],
            "- A notebook\n- One pen\n- A lamp",
        )
        self.assertEqual(
            (await self.page.read(selector="#steps-heading"))["content"], "## Three steps"
        )
        self.assertEqual(
            (await self.page.read(selector="#facts", format="text"))["content"],
            "Task\tMinutes\nClearing\t5\nSorting\t10\nWiping\t2",
        )
        self.assertEqual(
            (await self.page.read(selector="#steps", format="html"))["content"],
            '<ol id="steps">\n<li>Clear the surface</li>\n<li>Sort the papers</li>\n'
            "<li>Wipe the desk</li>\n</ol>",
        )

    async def test_the_whole_page_as_text_and_as_html(self) -> None:
        await self.open("index.html")
        text = (await self.page.read(format="text"))["content"]
        self.assertTrue(text.startswith("Fixture site\n\nLocal pages with known content"))
        self.assertIn("Not clicked yet", text)
        html = (await self.page.read(format="html"))["content"]
        self.assertTrue(html.startswith('<html lang="en"><head>'))
        self.assertIn('<a id="link-form" href="form.html">Form</a>', html)
        self.assertTrue(html.endswith("</body></html>"))

    async def test_every_kind_of_content(self) -> None:
        await self.page.goto(data_page(RICH_PAGE))
        self.assertEqual((await self.page.read())["content"], RICH_MARKDOWN)

    async def test_everything_a_list_shows_is_read(self) -> None:
        await self.page.goto(
            data_page(
                "<ul id=beside><li>Fruit</li><ul><li>Apple</li><li>Pear</li></ul><li>Bread</li></ul>"
                "<ol id=wrapped start=3><div><li>Three</li></div>"
                "<li style='display:contents'>Four</li>loose words"
                "<div style='display:none'><li>Hidden</li></div>"
                "<li style='display:none'>Hidden</li>"
                "<b>bold<li style='display:none'>Hidden</li></b>"
                "<div><div><li>Five<ol start=7><li>Seven</li></ol></li></div></div></ol>"
                "<div id=shadowed><li>Fifth</li><li>Sixth</li></div>"
                "<ul id=slotted><x-items><li>One</li><li>Two</li></x-items></ul>"
                "<script>customElements.define('x-items', class extends HTMLElement {"
                " constructor() { super(); this.attachShadow({ mode: 'open' }).innerHTML ="
                " '<b>Items</b><slot></slot>'; } });"
                "const host = document.getElementById('shadowed'); host.attachShadow("
                "{ mode: 'open' }).innerHTML = '<ol start=5><div><slot></slot></div></ol>';"
                "</script>"
            )
        )
        expected = {
            "#beside": "- Fruit\n  - Apple\n  - Pear\n- Bread",
            "#wrapped": "3. Three\n4. Four\n   loose words**bold**\n5. Five\n   7. Seven",
            "#slotted": "**Items**\n- One\n- Two",
            "#shadowed": "5. Fifth\n6. Sixth",
        }
        for selector, content in expected.items():
            with self.subTest(selector=selector):
                self.assertEqual((await self.page.read(selector=selector))["content"], content)

    async def test_long_content_is_cut(self) -> None:
        await self.open("article.html")
        result = await self.page.read(max_chars=40)
        self.assertEqual(result, {"content": ARTICLE_MARKDOWN[:40], "truncated": True})
        exact = await self.page.read(selector="#closing", max_chars=26)
        self.assertEqual(exact, {"content": "That is the whole routine.", "truncated": False})

    async def test_what_cannot_be_read(self) -> None:
        await self.open("article.html")
        message = await self.failure(self.page.read(selector="#appendix"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#appendix"', message)
        await self.failure(self.page.read(format="pdf"), "INVALID")
        await self.failure(self.page.read(selector="##"), "INVALID")


class ExtractTests(BrowserCase):
    async def test_every_form_of_field(self) -> None:
        await self.open("list.html")
        rows = await self.page.extract(
            ".card",
            {
                "sku": "@data-sku",
                "id": "@id",
                "all": "text",
                "title": {"selector": ".title", "get": "text"},
                "link": {"selector": "a.link", "get": "@href"},
                "link_class": {"selector": "a.link", "get": "@class"},
                "price": {"selector": ".price", "get": "text"},
                "price_html": {"selector": ".price", "get": "html"},
                "rating": {"selector": ".rating", "get": "text"},
                "lang": "@lang",
            },
        )
        self.assertEqual(len(rows), 12)
        self.assertEqual(
            rows[0],
            {
                "sku": "SKU-001",
                "id": "card-1",
                "all": "Walnut desk organiser Details for item 1 $24.00 In stock",
                "title": "Walnut desk organiser",
                "link": self.url("article.html") + "?item=1",
                "link_class": "link",
                "price": "$24.00",
                "price_html": '<span class="price">$24.00</span>',
                "rating": None,
                "lang": None,
            },
        )
        self.assertEqual(rows[-1]["title"], "Bamboo phone dock")
        self.assertEqual(rows[-1]["price"], "$15.30")
        self.assertEqual([row["sku"] for row in rows], [f"SKU-{n:03}" for n in range(1, 13)])

    async def test_the_whole_row_as_html(self) -> None:
        await self.open("list.html")
        (row,) = await self.page.extract("#card-4 .stock", {"markup": "html", "words": "text"})
        self.assertEqual(
            row, {"markup": '<span class="stock">Sold out</span>', "words": "Sold out"}
        )

    async def test_limit_and_no_match(self) -> None:
        await self.open("list.html")
        rows = await self.page.extract(
            ".card", {"title": {"selector": "h2", "get": "text"}}, limit=3
        )
        self.assertEqual(
            [row["title"] for row in rows],
            ["Walnut desk organiser", "Brass pen holder", "Linen notebook"],
        )
        self.assertEqual(await self.page.extract(".banner", {"text": "text"}), [])

    async def test_bad_selectors_and_field_specs(self) -> None:
        await self.open("list.html")
        message = await self.failure(self.page.extract(".card[", {"t": "text"}), "INVALID")
        self.assertIn('".card["', message)
        message = await self.failure(
            self.page.extract(".card", {"t": {"selector": "h2 >", "get": "text"}}), "INVALID"
        )
        self.assertIn('"h2 >"', message)
        for spec in ("value", "@", 7, {"selector": "h2"}, {"selector": "h2", "get": "size"}):
            with self.subTest(spec=spec):
                message = await self.failure(
                    self.page.extract(".card", {"field": spec}), "INVALID"
                )
                self.assertIn('"field"', message)


BOXES_PAGE = """<!doctype html><title>Boxes</title>
<body style="margin:0;background:rgb(255,255,255);height:3000px">
<div id="red" style="position:absolute;left:40px;top:60px;width:120px;height:80px;
background:rgb(255,0,0)"></div>
<div id="blue" style="position:absolute;left:300px;top:2000px;width:90px;height:50px;
background:rgb(0,0,255)"></div>
<div id="none" style="display:none"></div>
"""


class ScreenshotTests(BrowserCase):
    async def scale(self) -> float:
        return await self.page.evaluate("devicePixelRatio")

    async def test_the_visible_part_of_the_page(self) -> None:
        await self.page.goto(data_page(BOXES_PAGE))
        picture, whole = await self.page.screenshot()
        self.assertTrue(whole)
        self.assertTrue(picture.startswith(PNG_SIGNATURE))
        width, height = await self.page.evaluate("[innerWidth, innerHeight]")
        scale = await self.scale()
        self.assertEqual(png_size(picture), (round(width * scale), round(height * scale)))
        self.assertEqual(png_pixel(picture, round(100 * scale), round(100 * scale)), (255, 0, 0))
        self.assertEqual(
            png_pixel(picture, round(400 * scale), round(300 * scale)), (255, 255, 255)
        )

    async def test_the_page_is_not_told_of_a_picture(self) -> None:
        """For a picture beyond the window Chrome resizes the view, which the page hears."""
        await self.page.goto(data_page(BOXES_PAGE))
        await self.page.evaluate(
            """(() => {
              const log = document.documentElement.dataset;
              log.heard = '';
              const hear = (event) => { log.heard += event.type + ' '; };
              for (const type of ['resize', 'blur', 'focus']) addEventListener(type, hear);
              visualViewport.addEventListener('resize', hear);
              matchMedia(`(height: ${innerHeight}px)`).addEventListener('change', hear);
            })()"""
        )
        for selector in (None, "#red", "#blue", "body"):
            with self.subTest(selector):
                await self.page.screenshot(selector)
                await asyncio.sleep(0.2)
                heard = await self.page.evaluate("document.documentElement.dataset.heard")
                self.assertEqual(heard, "")

    async def test_an_element_larger_than_the_window_is_cut_to_it(self) -> None:
        await self.page.goto(data_page(BOXES_PAGE))
        picture, whole = await self.page.screenshot("#blue")
        self.assertTrue(whole)
        await self.page.evaluate("void(document.getElementById('blue').style.height = '1800px')")
        picture, whole = await self.page.screenshot("#blue")
        self.assertFalse(whole)
        scale = await self.scale()
        width, height = png_size(picture)
        window = await self.page.evaluate("innerHeight")
        self.assertEqual(width, round(90 * scale))
        self.assertAlmostEqual(height, window * scale, delta=2 * scale)
        for y in (1, height // 2, height - 2):
            self.assertEqual(png_pixel(picture, width // 2, y), (0, 0, 255))

    async def test_one_element(self) -> None:
        await self.page.goto(data_page(BOXES_PAGE))
        scale = await self.scale()
        for selector, size, colour in (
            ("#red", (120, 80), (255, 0, 0)),
            ("#blue", (90, 50), (0, 0, 255)),
        ):
            with self.subTest(selector=selector):
                picture, whole = await self.page.screenshot(selector=selector)
                self.assertTrue(whole)
                self.assertTrue(picture.startswith(PNG_SIGNATURE))
                width, height = png_size(picture)
                self.assertEqual((width, height), (round(size[0] * scale), round(size[1] * scale)))
                for x, y in ((1, 1), (width // 2, height // 2), (width - 2, height - 2)):
                    self.assertEqual(png_pixel(picture, x, y), colour)

    async def test_an_element_of_a_fixture_page(self) -> None:
        await self.open("events.html")
        picture, _ = await self.page.screenshot(selector="#target")
        scale = await self.scale()
        self.assertEqual(png_size(picture), (round(480 * scale), round(200 * scale)))

    async def test_what_cannot_be_pictured(self) -> None:
        await self.page.goto(data_page(BOXES_PAGE))
        message = await self.failure(self.page.screenshot(selector="#green"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#green"', message)
        message = await self.failure(self.page.screenshot(selector="#none"), "NOT_VISIBLE")
        self.assertIn('"#none"', message)


class SnapshotTests(BrowserCase):
    async def test_the_interactive_elements_of_a_form(self) -> None:
        await self.open("form.html")
        snapshot = await self.page.snapshot()
        self.assertEqual(snapshot["url"], self.url("form.html"))
        self.assertEqual(snapshot["title"], "Fixture: Form")
        self.assertEqual(snapshot["total"], 12)
        self.assertFalse(snapshot["truncated"])
        by_selector = {element["selector"]: element for element in snapshot["elements"]}
        self.assertEqual(
            by_selector['input[name="city"]'],
            {
                "selector": 'input[name="city"]',
                "tag": "input",
                "type": "text",
                "label": "city",
                "value": "Lisbon",
            },
        )
        self.assertEqual(by_selector["#plan-free"]["checked"], True)
        self.assertEqual(by_selector["#submit"]["label"], "Send")

    async def test_a_password_is_left_out_however_its_type_is_written(self) -> None:
        await self.page.goto(
            data_page(
                "<input id=a type=Password value=hush-1><input id=b type=PASSWORD value=hush-2>"
                "<input id=c value=hush-3><input id=d value=shown>"
                "<script>document.getElementById('c').type = 'password';</script>"
            )
        )
        snapshot = await self.page.snapshot()
        self.assertNotIn("hush", json.dumps(snapshot["elements"]))
        self.assertEqual(snapshot["elements"][3]["value"], "shown")

    async def test_its_selectors_can_be_acted_on(self) -> None:
        await self.open("form.html")
        snapshot = await self.page.snapshot()
        for element in snapshot["elements"]:
            if element["tag"] == "input" and element.get("type") == "checkbox":
                await self.page.click(element["selector"])
        self.assertEqual(await self.text("#live-subscribe"), "yes")

    async def test_a_long_list_is_cut(self) -> None:
        await self.open("index.html")
        snapshot = await self.page.snapshot(max_elements=3)
        self.assertEqual(len(snapshot["elements"]), 3)
        self.assertEqual(snapshot["total"], 13)
        self.assertTrue(snapshot["truncated"])
        self.assertEqual(snapshot["elements"][0]["href"], self.url("form.html"))


class EvaluateTests(BrowserCase):
    async def test_values_come_back_as_python_values(self) -> None:
        await self.open("list.html")
        for expression, value in (
            ("1 + 1", 2),
            ("document.title", "Fixture: List"),
            ("document.querySelectorAll('.card').length", 12),
            (
                "[...document.querySelectorAll('.price')].slice(0, 2).map((e) => e.textContent)",
                ["$24.00", "$18.50"],
            ),
            (
                "({sku: document.querySelector('.card').dataset.sku, ok: true, none: null})",
                {"sku": "SKU-001", "ok": True, "none": None},
            ),
            ("undefined", None),
            ("null", None),
            ("0.5", 0.5),
        ):
            with self.subTest(expression=expression):
                self.assertEqual(await self.page.evaluate(expression), value)

    async def test_promises_are_awaited(self) -> None:
        await self.open("index.html")
        self.assertEqual(
            await self.page.evaluate("new Promise((done) => setTimeout(() => done({n: 7}), 30))"),
            {"n": 7},
        )
        self.assertEqual(await self.page.evaluate("(async () => 'later')()"), "later")
        self.assertEqual(
            await self.page.evaluate("await new Promise((done) => setTimeout(() => done(3), 30))"),
            3,
        )

    async def test_statements_and_repeated_declarations(self) -> None:
        await self.open("index.html")
        self.assertEqual(
            await self.page.evaluate("const links = document.links.length; links"), 12
        )
        self.assertEqual(await self.page.evaluate("const links = 'again'; links"), "again")

    async def test_a_failing_expression_says_why(self) -> None:
        await self.open("index.html")
        for expression, expected in (
            ("missingName.value", "ReferenceError: missingName is not defined"),
            ("1 +", "SyntaxError"),
            ("document.querySelector('#nope').click()", "TypeError"),
            ("(() => { throw new Error('went wrong') })()", "Error: went wrong"),
            ("Promise.reject(new Error('rejected later'))", "Error: rejected later"),
            ("(() => { throw 'a plain string' })()", "a plain string"),
        ):
            with self.subTest(expression=expression):
                message = await self.failure(self.page.evaluate(expression), "EVALUATION_FAILED")
                self.assertIn(expected, message)
        self.assertEqual(await self.page.evaluate("'still works'"), "still works")

    async def test_our_variables_are_invisible_to_the_page(self) -> None:
        await self.page.goto(data_page(WORLD_PAGE))
        await self.page.evaluate(
            "window.adamProbe = 'set by us'; globalThis.other = 1; var third = 3"
        )
        self.assertEqual(await self.page.evaluate("window.adamProbe"), "set by us")
        # The page's own script reports what it can see, when its button is clicked.
        await self.page.click("#look")
        self.assertEqual(
            await self.text("#seen"),
            "adamProbe:undefined other:undefined third:undefined __adam:undefined",
        )

    async def test_the_pages_variables_are_invisible_to_us(self) -> None:
        await self.page.goto(data_page(WORLD_PAGE))
        self.assertEqual(await self.text("#own"), "pageSecret:string")
        self.assertEqual(await self.page.evaluate("typeof pageSecret"), "undefined")
        self.assertEqual(await self.page.evaluate("typeof window.pageSecret"), "undefined")
        self.assertEqual(await self.page.evaluate("typeof report"), "undefined")
        await self.open("events.html")
        await self.page.click("#target")
        self.assertEqual(await self.page.evaluate("typeof window.__events"), "undefined")
        self.assertGreater(len(await self.events()), 0)

    async def test_the_page_cannot_tamper_with_what_we_read(self) -> None:
        await self.page.goto(data_page(WORLD_PAGE + TAMPER_SCRIPT))
        self.assertEqual(await self.text("#own"), "pageSecret:string")
        await self.page.click("#look")
        self.assertTrue((await self.text("#seen")).startswith("adamProbe:undefined"))
        self.assertEqual((await self.page.read())["content"].splitlines()[0], "look")

    async def test_the_world_is_made_again_after_every_navigation(self) -> None:
        await self.open("index.html")
        await self.page.evaluate("globalThis.kept = 'from the first page'")
        self.assertEqual(await self.page.evaluate("kept"), "from the first page")
        await self.open("form.html")
        self.assertEqual(await self.page.evaluate("typeof kept"), "undefined")
        self.assertEqual(await self.text("#title"), "Form")
        await self.page.click("#search-submit")
        self.assertEqual(await self.text("#title"), "Echo")
        await self.page.back()
        self.assertEqual(await self.text("#title"), "Form")
        await self.page.reload()
        self.assertEqual(await self.text("#title"), "Form")

    async def test_an_expression_that_leaves_the_page(self) -> None:
        await self.open("index.html")
        await self.page.evaluate(f"location.href = {json.dumps(self.url('list.html'))}")
        self.assertEqual((await self.page.location())["title"], "Fixture: List")

    async def test_webdriver_stays_false_while_the_page_is_driven(self) -> None:
        await self.open("info.html")
        await self.page.click("#set-cookie")
        await self.page.evaluate("1")
        await self.page.reload()
        self.assertEqual(await self.text("#webdriver"), "false")
        self.assertEqual(await self.text("#cookie"), "fixture=on")


WORLD_PAGE = """<!doctype html><title>Worlds</title>
<button id="look">look</button><p id="seen">not looked</p><p id="own"></p>
<script>
var pageSecret = 'only the page knows';
function report() {
  document.getElementById('seen').textContent =
    ['adamProbe', 'other', 'third', '__adam']
      .map((name) => name + ':' + typeof window[name]).join(' ');
}
document.getElementById('look').addEventListener('click', report);
document.getElementById('own').textContent = 'pageSecret:' + typeof window.pageSecret;
</script>"""

# A page that replaces the functions our own reading relies on, in its world.
TAMPER_SCRIPT = """<script>
document.querySelector = document.querySelectorAll = () => { throw new Error('tampered'); };
Element.prototype.getBoundingClientRect = () => ({ x: 0, y: 0, width: 0, height: 0 });
JSON.stringify = () => 'tampered';
window.getComputedStyle = () => ({ display: 'none', visibility: 'hidden' });
</script>"""


class ConditionTests(BrowserCase):
    async def test_each_kind_of_condition(self) -> None:
        await self.open("delayed.html")
        cases = (
            (Condition("exists", "#status"), True),
            (Condition("exists", "#reveals"), True),
            (Condition("exists", "#appears"), False),
            (Condition("missing", "#appears"), True),
            (Condition("missing", "#status"), False),
            (Condition("url_contains", "delayed"), True),
            (Condition("url_contains", "checkout"), False),
            (Condition("text", "Loading"), True),
            (Condition("text", "Status:  Loading"), True),
            (Condition("text", "Revealed after the delay"), False),
            (Condition("text", "Ready"), False),
        )
        for condition, holds in cases:
            with self.subTest(condition=condition):
                self.assertIs(await self.page.holds(condition), holds)

    async def test_conditions_follow_the_page(self) -> None:
        await self.open("delayed.html")
        await self.page.wait(text="Ready")
        self.assertTrue(await self.page.holds(Condition("exists", "#appears")))
        self.assertTrue(await self.page.holds(Condition("missing", "#disappears")))
        self.assertTrue(await self.page.holds(Condition("text", "Revealed after the delay")))

    async def test_a_condition_that_cannot_be_checked(self) -> None:
        await self.open("index.html")
        await self.failure(self.page.holds(Condition("exists", "a[")), "INVALID")
        await self.failure(self.page.holds(Condition("sometimes", "x")), "INVALID")


class DialogTests(BrowserCase):
    async def test_dialogs_are_accepted_and_reported(self) -> None:
        await self.open("dialogs.html")
        alert = await self.page.click("#alert-button")
        self.assertEqual(alert["dialogs"], [{"type": "alert", "message": "Fixture alert"}])
        confirm = await self.page.click("#confirm-button")
        self.assertEqual(confirm["dialogs"], [{"type": "confirm", "message": "Fixture confirm?"}])
        prompt = await self.page.click("#prompt-button")
        self.assertEqual(
            prompt["dialogs"],
            [{"type": "prompt", "message": "Fixture prompt", "answer": "default answer"}],
        )
        self.assertEqual(await self.text("#alert-result"), "closed")
        self.assertEqual(await self.text("#confirm-result"), "accepted")
        self.assertEqual(await self.text("#prompt-result"), "answer: default answer")
        self.assertEqual(await self.text("#dialog-count"), "3")

    async def test_a_result_without_dialogs_does_not_mention_them(self) -> None:
        await self.open("dialogs.html")
        await self.page.click("#alert-button")
        self.assertNotIn("dialogs", await self.page.click("#arm-beforeunload"))
        self.assertEqual(self.page.take_dialogs(), [])

    async def test_a_dialog_while_the_page_loads(self) -> None:
        for kind, message in (
            ("alert", "Fixture alert"),
            ("confirm", "Fixture confirm?"),
            ("prompt", "Fixture prompt"),
        ):
            with self.subTest(kind=kind):
                started = time.monotonic()
                result = await self.page.goto(self.url(f"dialogs.html?auto={kind}"))
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual(result["title"], "Fixture: Dialogs")
                self.assertEqual(
                    [(d["type"], d["message"]) for d in result["dialogs"]], [(kind, message)]
                )
                self.assertEqual(await self.text("#dialog-count"), "1")

    async def test_a_page_that_asks_before_it_is_left(self) -> None:
        await self.open("dialogs.html")
        await self.page.click("#arm-beforeunload")
        self.assertEqual(await self.text("#beforeunload-state"), "armed")
        result = await self.page.click("#leave")
        self.assertEqual(result["url"], self.url("index.html"))
        self.assertEqual(result["dialogs"], [{"type": "beforeunload", "message": ""}])

    async def test_leaving_such_a_page_by_address(self) -> None:
        await self.open("dialogs.html")
        await self.page.click("#arm-beforeunload")
        started = time.monotonic()
        result = await self.page.goto(self.url("list.html"))
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(result["title"], "Fixture: List")
        self.assertEqual(result["dialogs"], [{"type": "beforeunload", "message": ""}])

    async def test_a_dialog_opened_by_an_expression(self) -> None:
        await self.open("dialogs.html")
        self.assertIs(await self.page.evaluate("confirm('Really?')"), True)
        self.assertEqual(self.page.take_dialogs(), [{"type": "confirm", "message": "Really?"}])
        self.assertEqual(self.page.take_dialogs(), [])

    async def test_dialogs_are_left_open_while_acceptance_is_paused(self) -> None:
        await self.open("dialogs.html")
        self.page.accept_dialogs = False
        try:
            opened = self.session.expect("Page.javascriptDialogOpening")
            # The click is not over until someone answers the dialog it opens.
            click = asyncio.ensure_future(self.page.click("#confirm-button"))
            self.assertEqual((await opened)["message"], "Fixture confirm?")
            await asyncio.sleep(0.3)
            # Chrome refuses to answer a dialog that is no longer showing.
            await self.session.send("Page.handleJavaScriptDialog", {"accept": False})
            self.assertNotIn("dialogs", await click)
            self.assertEqual(await self.text("#confirm-result"), "dismissed")
        finally:
            self.page.accept_dialogs = True
        await self.page.click("#confirm-button")
        self.assertEqual(await self.text("#confirm-result"), "accepted")


class ErrorTests(BrowserCase):
    """What cannot be done fails at once, with the selector and the reason in the message."""

    async def quick_failure(self, action: Awaitable[Any], code: str) -> str:
        started = time.monotonic()
        message = await self.failure(action, code)
        self.assertLess(time.monotonic() - started, 1.0, "the failure was known but not reported")
        return message

    async def test_a_selector_that_matches_nothing(self) -> None:
        await self.open("covered.html")
        for action in (
            self.page.click("#checkout"),
            self.page.hover("#checkout"),
            self.page.type("#checkout", "text"),
            self.page.select("#checkout", "x"),
            self.page.scroll(selector="#checkout"),
            self.page.read(selector="#checkout"),
            self.page.screenshot(selector="#checkout"),
        ):
            message = await self.quick_failure(action, "SELECTOR_NOT_FOUND")
            self.assertIn('"#checkout"', message)
            self.assertIn("snapshot", message)

    async def test_a_selector_that_is_not_css(self) -> None:
        await self.open("covered.html")
        for action in (
            self.page.click("button:contains('Buy')"),
            self.page.hover("//button"),
            self.page.type("text=Name", "x"),
            self.page.wait(selector="div:has(", timeout_ms=5000),
            self.page.click("] >> #inside"),
        ):
            message = await self.quick_failure(action, "INVALID")
            self.assertIn("not a valid CSS selector", message)

    async def test_an_element_that_is_not_displayed(self) -> None:
        await self.open("covered.html")
        message = await self.quick_failure(self.page.click("#hidden-button"), "NOT_VISIBLE")
        self.assertIn('"#hidden-button"', message)
        self.assertIn("display: none", message)
        message = await self.quick_failure(self.page.hover("#hidden-button"), "NOT_VISIBLE")
        self.assertIn('"#hidden-button"', message)
        self.assertEqual(await self.text("#hidden-status"), "0")

    async def test_an_element_that_is_invisible(self) -> None:
        await self.open("covered.html")
        message = await self.quick_failure(self.page.click("#invisible-button"), "NOT_VISIBLE")
        self.assertIn('"#invisible-button"', message)
        self.assertIn("visibility: hidden", message)
        self.assertEqual(await self.text("#hidden-status"), "0")

    async def test_an_element_under_another(self) -> None:
        await self.open("covered.html")
        for action in (self.page.click("#covered"), self.page.hover("#covered")):
            message = await self.quick_failure(action, "NOT_CLICKABLE")
            self.assertIn('"#covered"', message)
            self.assertIn('<div id="overlay"> "Overlay"', message)
        self.assertEqual(await self.text("#covered-status"), "Not clicked")
        self.assertEqual(await self.text("#overlay-clicks"), "0")

    async def test_the_element_can_be_clicked_once_its_cover_is_gone(self) -> None:
        await self.open("covered.html")
        await self.page.click("#remove-overlay")
        self.assertEqual(await self.text("#overlay-status"), "removed")
        await self.page.click("#covered")
        self.assertEqual(await self.text("#covered-status"), "Clicked")

    async def test_the_cover_itself_can_be_clicked(self) -> None:
        await self.open("covered.html")
        await self.page.click("#overlay")
        self.assertEqual(await self.text("#overlay-clicks"), "1")
        self.assertEqual(await self.text("#covered-status"), "Not clicked")

    async def test_an_element_cut_off_by_what_surrounds_it(self) -> None:
        cut_off = (
            '<div style="width:120px;height:40px;overflow:{overflow}">'
            '<button id="cut" style="position:relative;top:200px" '
            "onclick=\"this.textContent = 'clicked'\">Out of sight</button></div>"
        )
        # A box that hides its overflow can still be scrolled by script, as a last resort.
        await self.page.goto(data_page(cut_off.format(overflow="hidden")))
        await self.page.click("#cut")
        self.assertEqual(await self.text("#cut"), "clicked")
        # One that clips it cannot: no pointer can reach the button.
        await self.page.goto(data_page(cut_off.format(overflow="clip")))
        message = await self.quick_failure(self.page.click("#cut"), "NOT_VISIBLE")
        self.assertIn('"#cut"', message)
        self.assertIn("cut it off", message)


class OtherDocumentsTests(BrowserCase):
    """Frames, shadow roots and new tabs. More on shadow roots in test_chrome_shadow."""

    async def test_a_selector_reaches_into_a_frame_only_when_it_names_the_frame(self) -> None:
        await self.open("iframe.html")
        await self.failure(self.page.click("#inner-button"), "SELECTOR_NOT_FOUND")
        self.assertEqual(await self.text("#outer-text"), "This paragraph is in the outer page.")
        self.assertEqual(await self.text("#frame-message"), "none")
        await self.page.click("#frame >> #inner-button")
        self.assertEqual(await self.text("#frame >> #inner-status"), "Clicked 1")
        await self.page.wait(text="clicked 1", timeout_ms=3_000)
        self.assertEqual(await self.text("#frame-message"), "clicked 1")

    async def test_reading_names_the_frame_so_it_can_be_opened(self) -> None:
        await self.open("iframe.html")
        content = (await self.page.read())["content"]
        self.assertIn(f"[iframe]({self.url('iframe-inner.html')})", content)
        self.assertNotIn("Inner", content)
        await self.page.goto(self.url("iframe-inner.html"))
        await self.page.click("#inner-button")
        self.assertEqual(await self.text("#inner-status"), "Clicked 1")

    async def test_a_selector_reaches_into_a_shadow_root(self) -> None:
        await self.open("shadow.html")
        await self.page.click("#shadow-button")
        self.assertEqual(await self.text("#light-status"), "1")
        self.assertEqual(await self.text("#shadow-status"), "Clicked 1")
        listed = (await self.page.snapshot())["elements"]
        self.assertEqual(
            [element["selector"] for element in listed],
            ["#shadow-button", 'input[aria-label="Field in the shadow root"]'],
        )

    async def test_reading_includes_what_a_shadow_root_shows(self) -> None:
        await self.open("shadow.html")
        for format in ("markdown", "text"):
            content = (await self.page.read(format=format))["content"]
            self.assertIn("This paragraph is inside the shadow root.", content)
            self.assertIn("Button in the shadow root", content)
        html = (await self.page.read(format="html"))["content"]
        self.assertIn('<template shadowrootmode="open">', html)
        self.assertIn('id="shadow-button"', html)

    async def test_a_link_that_opens_a_new_tab(self) -> None:
        await self.open("index.html")
        result = await self.page.click("#link-new-tab")
        closed = {"url": self.url("article.html"), "closed": True, "message": CLOSED_TAB}
        self.assertEqual(result, {"selector": "#link-new-tab", "new_tab": closed})
        # Without anything to take it up the new tab is closed, and the driver
        # stays where it was, in front.
        self.assertEqual((await self.page.location())["url"], self.url("index.html"))
        self.assertEqual(await self.page.evaluate("document.visibilityState"), "visible")
        targets = (await self.chrome.connection.send("Target.getTargets"))["targetInfos"]
        self.assertEqual(
            [t["url"] for t in targets if t["type"] == "page"], [self.url("index.html")]
        )
        await self.page.click("#change")
        self.assertEqual(await self.text("#message"), "Clicked")

    async def test_a_window_opened_by_script(self) -> None:
        await self.page.goto(
            data_page(
                f"<button id=open onclick=\"window.open('{self.url('list.html')}')\">Open</button>"
            )
        )
        result = await self.page.click("#open")
        self.assertEqual(result["new_tab"]["url"], self.url("list.html"))
        targets = (await self.chrome.connection.send("Target.getTargets"))["targetInfos"]
        self.assertEqual(len([t for t in targets if t["type"] == "page"]), 1)


class TabsOfOthersTests(BrowserCase):
    """The page closes the tabs its own actions open, and no others."""

    def setUp(self) -> None:
        self.addCleanup(lambda: self.loop.run(self.close_other_tabs()))

    async def person_opens_a_tab(self) -> None:
        await click_as_a_person(self.page, "#link-new-tab")
        async with asyncio.timeout(5):
            while len(await self.page_targets()) < 2:
                await asyncio.sleep(0.02)

    async def addresses(self) -> list[str]:
        return sorted(target["url"] for target in await self.page_targets())

    async def test_a_tab_that_was_open_before_an_action_stays(self) -> None:
        await self.open("index.html")
        await self.person_opens_a_tab()
        both = [self.url("article.html"), self.url("index.html")]
        for action in (self.page.click("#change"), self.page.read(), self.page.snapshot()):
            self.assertNotIn("new_tab", await action)
            self.assertEqual(await self.addresses(), both)
        self.assertEqual(await self.text("#message"), "Clicked")

    async def test_only_the_tab_an_action_opened_is_closed(self) -> None:
        await self.open("index.html")
        await self.person_opens_a_tab()
        before = {target["targetId"] for target in await self.page_targets()}
        result = await self.page.click("#link-new-tab")
        self.assertEqual(result["new_tab"]["url"], self.url("article.html"))
        self.assertEqual({target["targetId"] for target in await self.page_targets()}, before)

    async def test_a_tab_opened_by_an_expression_is_closed(self) -> None:
        await self.open("index.html")
        await self.person_opens_a_tab()
        before = {target["targetId"] for target in await self.page_targets()}
        await self.page.evaluate(f"void window.open({json.dumps(self.url('list.html'))})")
        self.assertEqual({target["targetId"] for target in await self.page_targets()}, before)
        self.assertNotIn("new_tab", await self.page.read())

    async def opens_later(self, milliseconds: int) -> None:
        await self.page.evaluate(
            "document.getElementById('change').addEventListener('click', () => setTimeout("
            f"() => window.open({json.dumps(self.url('list.html'))}), {milliseconds}))"
        )

    async def until_there_are(self, tabs: int) -> None:
        async with asyncio.timeout(5):
            while len(await self.page_targets()) != tabs:
                await asyncio.sleep(0.02)

    async def test_a_window_that_opens_a_moment_after_the_action_is_still_its_doing(self) -> None:
        await self.open("index.html")
        await self.opens_later(400)
        self.assertNotIn("new_tab", await self.page.click("#change"))
        await self.until_there_are(2)
        result = await self.page.snapshot()
        self.assertEqual(result["new_tab"]["url"], self.url("list.html"))
        await self.until_there_are(1)
        self.assertNotIn("new_tab", await self.page.snapshot())

    async def test_looking_at_the_page_meanwhile_does_not_change_whose_doing_it_is(self) -> None:
        await self.open("index.html")
        await self.opens_later(400)
        await self.page.click("#change")
        self.assertNotIn("new_tab", await self.page.snapshot())
        self.assertEqual(len(await self.page_targets()), 1)
        await self.until_there_are(2)
        self.assertIn("new_tab", await self.page.snapshot())
        await self.until_there_are(1)

    async def test_whatever_is_done_next_deals_with_a_late_window(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        for name, look in (
            ("screenshot", lambda: self.page.screenshot()),
            ("extract", lambda: self.page.extract("h1", {"title": "text"})),
            ("keep", lambda: self.page.held("h1")),
        ):
            with self.subTest(step=name):
                await self.page.click("#change")
                await self.until_there_are(2)
                await look()
                self.assertEqual(self.page.take_new_tabs()["new_tab"]["url"], self.url("list.html"))
                await self.until_there_are(1)

    async def test_a_late_window_is_left_alone_where_somebody_opened_one_too(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        await self.page.click("#change")
        await self.until_there_are(2)
        # Long after the click, somebody presses a link.
        self.page._late_until = 0.0  # pyright: ignore[reportPrivateUsage]
        await click_as_a_person(self.page, "#link-new-tab")
        await self.until_there_are(3)
        self.assertNotIn("new_tab", await self.page.snapshot())
        self.assertEqual(len(await self.page_targets()), 3)

    async def test_a_window_somebody_opens_while_it_is_looked_for_stays_too(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        await self.page.click("#change")
        await self.until_there_are(2)
        listed = self.page._tabs  # pyright: ignore[reportPrivateUsage]

        async def and_one_more() -> list[dict[str, Any]]:
            self.page._late_until = 0.0  # pyright: ignore[reportPrivateUsage]
            with mock.patch.object(self.page, "_tabs", listed):
                await click_as_a_person(self.page, "#link-new-tab")
                await self.until_there_are(3)
            return await listed()

        with mock.patch.object(self.page, "_tabs", and_one_more):
            await self.page.take_up_late_tabs()
        self.assertEqual(self.page.take_new_tabs(), {})
        self.assertEqual(len(await self.page_targets()), 3)

    async def test_what_a_person_sets_off_is_theirs_after_they_gave_the_page_back(self) -> None:
        await self.open("index.html")
        await self.opens_later(400)
        await self.page.click("#title")
        # Within the seconds in which a window would still be the click's doing.
        self.page.close_new_tabs = False
        await click_as_a_person(self.page, "#change")
        self.page.close_new_tabs = True
        await self.until_there_are(2)
        self.assertNotIn("new_tab", await self.page.snapshot())
        self.assertEqual(len(await self.page_targets()), 2)

    async def test_a_click_opens_no_windows_in_the_page_that_comes_after_it(self) -> None:
        await self.open("index.html")
        await self.page.click("#change")
        late = self.page._late_until  # pyright: ignore[reportPrivateUsage]
        self.assertGreater(late, time.monotonic())
        # Not with `goto`: the page can go elsewhere by itself, too.
        arrived = self.page.session.expect("Page.frameStoppedLoading", timeout=10)
        await self.page.session.send("Page.navigate", {"url": self.url("index.html?again")})
        await arrived
        await self.person_opens_a_tab()
        self.assertNotIn("new_tab", await self.page.snapshot())
        self.assertEqual(len(await self.page_targets()), 2)

    async def test_a_window_opened_long_after_the_action_is_not_its_doing(self) -> None:
        await self.open("index.html")
        with mock.patch("adam.chrome.page._LATE_TAB_SECONDS", 0.0):
            await self.page.click("#change")
        await self.person_opens_a_tab()
        self.assertNotIn("new_tab", await self.page.snapshot())
        self.assertEqual(len(await self.page_targets()), 2)

    async def test_a_window_is_reported_closed_once_it_is(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        await self.page.click("#change")
        await self.until_there_are(2)
        closing = asyncio.Event()

        async def never(_: str) -> None:
            closing.set()
            await asyncio.Event().wait()

        with mock.patch.object(self.page, "_close_target", never):
            call = asyncio.ensure_future(self.page.snapshot())
            try:
                async with asyncio.timeout(10):
                    await closing.wait()
            finally:
                call.cancel()
                await asyncio.wait({call})
        self.assertEqual(self.page.take_new_tabs(), {})
        self.assertIs((await self.page.snapshot())["new_tab"]["closed"], True)
        await self.until_there_are(1)

    async def test_two_calls_at_once_take_a_late_window_up_once(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        await self.page.click("#change")
        await self.until_there_are(2)
        adopted: list[str] = []

        async def slowly(target_id: str) -> str:
            adopted.append(target_id)
            await asyncio.sleep(0.2)
            return "popup"

        self.addCleanup(setattr, self.page, "adopt", None)
        self.page.adopt = slowly
        await asyncio.gather(self.page.take_up_late_tabs(), self.page.take_up_late_tabs())
        self.assertEqual(len(adopted), 1)
        self.assertEqual(self.page.take_new_tabs()["new_tab"]["tab"], "popup")

    async def test_an_action_waits_for_a_late_window_to_be_taken_up(self) -> None:
        await self.open("index.html")
        await self.opens_later(300)
        await self.page.click("#change")
        adopted, begun = list[str](), asyncio.Event()

        async def slowly(target_id: str) -> str:
            adopted.append(target_id)
            begun.set()
            await asyncio.sleep(0.3)
            return "popup"

        self.addCleanup(setattr, self.page, "adopt", None)
        self.page.adopt = slowly
        first: list[asyncio.Task[Any]] = []

        @contextlib.asynccontextmanager
        async def late_turn() -> AsyncGenerator[None]:
            # Between looking for late windows and acting, one opens and another call finds it.
            await self.until_there_are(2)
            first.append(asyncio.create_task(self.page.take_up_late_tabs()))
            async with asyncio.timeout(10):
                await begun.wait()
            yield

        with mock.patch.object(self.page, "turn", late_turn):
            await self.page.evaluate("void 0")
        await first[0]
        self.assertEqual(len(adopted), 1)

    async def test_a_window_a_choice_opens_late_is_its_doing(self) -> None:
        await self.open("form.html")
        await self.page.evaluate(
            "document.getElementById('country').addEventListener('change', () => setTimeout("
            f"() => window.open({json.dumps(self.url('list.html'))}), 300))"
        )
        await self.page.select("#country", "fr")
        await self.until_there_are(2)
        self.assertIn("new_tab", await self.page.snapshot())
        await self.until_there_are(1)

    async def test_a_late_window_is_not_lost_with_a_call_that_is_cancelled(self) -> None:
        await self.open("index.html")
        await self.opens_later(100)
        await self.page.click("#change")
        await self.until_there_are(2)
        adopting = asyncio.Event()

        async def never(_: str) -> str:
            adopting.set()
            await asyncio.Event().wait()
            return "popup"

        async def at_once(_: str) -> str:
            return "popup"

        self.addCleanup(setattr, self.page, "adopt", None)
        self.page.adopt = never
        call = asyncio.ensure_future(self.page.snapshot())
        try:
            async with asyncio.timeout(10):
                await adopting.wait()
        finally:
            call.cancel()
            await asyncio.wait({call})
        self.page.adopt = at_once
        self.assertEqual((await self.page.snapshot())["new_tab"]["tab"], "popup")
        self.assertNotIn("new_tab", await self.page.snapshot())

    async def test_no_tab_is_closed_while_closing_is_switched_off(self) -> None:
        await self.open("index.html")
        self.page.close_new_tabs = False
        try:
            result = await self.page.click("#link-new-tab")
            self.assertNotIn("new_tab", result)
            self.assertNotIn("new_tab", await self.page.read())
        finally:
            self.page.close_new_tabs = True
        both = [self.url("article.html"), self.url("index.html")]
        self.assertEqual(await self.addresses(), both)
        # Switched on again, it is a tab that was there before the next action.
        self.assertNotIn("new_tab", await self.page.click("#change"))
        self.assertEqual(await self.addresses(), both)


if __name__ == "__main__":
    unittest.main()
