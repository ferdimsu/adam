"""Windows and tabs that a page opens, worked in through the agent's tools, against a real Chrome.

A sign-in window hands its result back to the page that opened it, through
`window.opener`, and then closes itself. So such a window is kept as a tab the
agent works in by name, and the page that opened it is there to carry on in.
The opened pages are on the other of the fixture's two names (127.0.0.1 and
localhost), as a sign-in is on another site than the page that wants it.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from test_chrome_frames import FrameSite
from test_chrome_page import CHROME, browsers_on

from adam.agent_tools import AgentTools
from adam.chrome.launcher import ChromeOptions
from adam.chrome.profiles import Profiles
from adam.handoff import Desk, live
from adam.vault import Account, Vault

_HEARS = (
    "<script>addEventListener('message', (e) => "
    "{ document.getElementById('result').textContent = e.data; });</script>"
)
# What a page saw of the focus, of its visibility and of the pointer, for the tests to read.
_WATCHES = """<script>
window.seen = []; window.pointer = [];
const note = (what) => seen.push(what);
addEventListener('focus', (e) => { if (e.target === window) note('focus'); });
addEventListener('blur', (e) => { if (e.target === window) note('blur'); });
document.addEventListener('visibilitychange', () => note(document.visibilityState));
for (const kind of ['mousemove', 'mousedown'])
  addEventListener(kind, (e) => pointer.push([kind, e.screenX, e.screenY, e.clientX, e.clientY]), true);
</script>"""
_SIGN_IN = (
    """<!doctype html><title>Sign in</title><body style="margin:8px;font:14px sans-serif">
<input id="name" aria-label="Name"> <button id="done">Done</button>
<button id="again">Another window</button> <button id="later">Close soon</button>
<button id="pick">Choose a file</button><input id="file" type="file" hidden>
<button id="ask">Ask</button>
<a id="download" download="report.csv" href="data:text/csv,month%2Crevenue">Report</a>
<p id="size"></p><p id="opener"></p><p id="result">none</p>
<script>
document.getElementById('size').textContent = innerWidth + 'x' + innerHeight;
document.getElementById('opener').textContent = window.opener ? 'has opener' : 'no opener';
document.getElementById('done').onclick = () => {
  if (opener) opener.postMessage('signed in: ' + document.getElementById('name').value, '*');
  window.close();
};
document.getElementById('again').onclick = () => window.open('/second', 'second', 'width=400,height=400');
document.getElementById('later').onclick = () => setTimeout(() => window.close(), 200);
document.getElementById('pick').onclick = () => document.getElementById('file').click();
document.getElementById('ask').onclick = () => {
  document.getElementById('result').textContent = 'answered ' + confirm('Sure?');
};
</script>"""
    + _HEARS
    + _WATCHES
)
PAGES = {
    "/opener": """<!doctype html><title>Opener</title><body style="margin:8px;font:14px sans-serif">
<button id="sign-in">Sign in</button>
<a id="link" href="{other}/signin" target="_blank">In a new tab</a>
<button id="noopener">Without opener</button> <button id="blank-first">Blank first</button>
<button id="app">App</button> <a id="app-link" href="zzadam-app://open" target="_blank">App link</a>
<button id="alerting">Alerting</button> <button id="later">Later</button>
<p id="result">none</p>
<script>
const signIn = '{other}/signin';
document.getElementById('sign-in').onclick = () => window.open(signIn, 'signin', 'width=480,height=560');
document.getElementById('noopener').onclick = () => window.open(signIn, '_blank', 'noopener');
document.getElementById('blank-first').onclick = () => {
  const opened = window.open('', 'later', 'width=480,height=560');
  setTimeout(() => { opened.location = signIn; }, 300);
};
document.getElementById('app').onclick = () => window.open('zzadam-app://open');
document.getElementById('later').onclick = () => setTimeout(() => window.open(signIn, 'signin'), 400);
document.getElementById('alerting').onclick = () => window.open('{other}/alerting', 'alerting');
</script>"""
    + _HEARS
    + _WATCHES,
    "/signin": _SIGN_IN,
    "/second": "<!doctype html><title>Second</title><p id='second'>Second window</p>",
    "/alerting": """<!doctype html><title>Alerting</title><p id="state">before</p>
<script>alert('Welcome'); document.getElementById('state').textContent = 'after the alert';</script>""",
}


@unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
class WindowsCase(unittest.IsolatedAsyncioTestCase):
    """One headless browser for each test, worked only through the agent's tools."""

    max_tabs = 8
    window_size = (1280, 800)

    @classmethod
    def setUpClass(cls) -> None:
        cls.site = FrameSite(PAGES)
        cls.addClassCleanup(cls.site.close)

    async def asyncSetUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-windows-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.addCleanup(self.require_no_browser_left)
        self.vault = Vault(self.folder / "vault.json")
        self.profiles = Profiles(
            self.folder / "profiles",
            lambda folder: ChromeOptions(
                profile_dir=folder, headless=True, window_size=self.window_size
            ),
            human_speed=0,
            max_tabs=self.max_tabs,
        )
        self.tools = AgentTools(
            self.profiles,
            Desk(base_url="http://127.0.0.1:9"),
            self.folder / "workspace",
            vault=self.vault,
        )
        self.addAsyncCleanup(self.tools.close)

    def require_no_browser_left(self) -> None:
        left = browsers_on(self.folder / "profiles" / "default")
        assert not left, f"a browser of this test is still running: {left}"

    @property
    def other(self) -> str:
        return self.site.url.replace("127.0.0.1", "localhost")

    async def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        return (await self.tools.call(name, arguments)).data

    async def run_steps(self, *steps: dict[str, Any], tab: str = "main") -> dict[str, Any]:
        data = await self.call("browser_run", steps=list(steps), tab=tab)
        self.assertNotIn("error", data, data)
        return data

    async def open_the_opener(self, tab: str = "main") -> None:
        await self.run_steps({"do": "goto", "url": self.site.url + "/opener"}, tab=tab)

    async def click(self, selector: str, tab: str = "main") -> dict[str, Any]:
        """The result of the click step, which must succeed."""
        data = await self.run_steps({"do": "click", "selector": selector}, tab=tab)
        step = data["steps"][0]
        self.assertTrue(step["ok"], step)
        return step

    async def text(self, selector: str, tab: str = "main") -> str:
        data = await self.run_steps({"do": "read", "selector": selector, "format": "text"}, tab=tab)
        return data["steps"][0]["content"]

    async def listed(self) -> dict[str, dict[str, Any]]:
        profile = (await self.call("browser_tabs"))["profiles"][0]
        return {tab["name"]: tab for tab in profile["tabs"]}

    async def value(self, tab: str, expression: str) -> Any:
        """What an expression is in a tab's page, asked as the test, not as the agent."""
        page = self.tools.browser.tabs[tab]
        reply = await page.session.send(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
        return reply["result"]["value"]

    async def state(self, tab: str) -> list[Any]:
        """Whether a tab's page says it is shown and has the focus, once that has settled.

        Chrome tells a page it is hidden a moment before it tells it of the blur.
        """
        expression = "[document.visibilityState, document.hasFocus()]"
        state = await self.value(tab, expression)
        for _ in range(20):
            if state in (["visible", True], ["hidden", False]):
                break
            await asyncio.sleep(0.05)
            state = await self.value(tab, expression)
        return state

    async def pages(self) -> list[str]:
        """The address of every page in the browser, tab or window, named or not."""
        page = await self.tools.browser.page()
        targets = (await page.session.connection.send("Target.getTargets"))["targetInfos"]
        return sorted(target["url"] for target in targets if target["type"] == "page")

    async def pages_become(self, expected: list[str]) -> None:
        """Wait for the browser to hold exactly these pages.

        Chrome answers a request to close a window before the window is gone
        from its list, so it may still be listed right after.
        """
        found: list[str] = []
        for _ in range(250):
            found = await self.pages()
            if found == expected:
                return
            await asyncio.sleep(0.02)
        self.assertEqual(found, expected)


class SignInTest(WindowsCase):
    async def test_a_sign_in_window_hands_its_result_back_to_its_page(self) -> None:
        await self.open_the_opener()
        opened = (await self.click("#sign-in"))["new_tab"]
        self.assertEqual(opened["tab"], "main-popup")
        self.assertEqual(opened["url"], self.other + "/signin")
        self.assertIn('"tab": "main-popup"', opened["message"])
        listed = await self.listed()
        self.assertEqual(listed["main-popup"]["opened_by"], "main")
        self.assertEqual(listed["main-popup"]["title"], "Sign in")
        self.assertNotIn("opened_by", listed["main"])

        # The window is worked in by the name the result gave.
        tab = opened["tab"]
        self.assertEqual(await self.text("#opener", tab), "has opener")
        done = await self.run_steps(
            {"do": "type", "selector": "#name", "text": "ada"},
            {"do": "click", "selector": "#done"},
            tab=tab,
        )
        self.assertTrue(done["completed"], done)
        self.assertEqual(done["steps"][1], {"do": "click", "ok": True, "window_closed": True})
        self.assertIn('Carry on in "main"', done["tab_closed"])

        # The page that opened it has the result; the window is gone.
        self.assertEqual(await self.text("#result"), "signed in: ada")
        self.assertEqual(sorted(await self.listed()), ["main"])
        self.assertEqual(await self.pages(), [self.site.url + "/opener"])

    async def test_a_window_that_opens_after_the_click_is_over_is_worked_in_too(self) -> None:
        await self.open_the_opener()
        self.assertNotIn("new_tab", await self.click("#later"))
        await self.pages_become(sorted([self.site.url + "/opener", self.other + "/signin"]))
        looked = await self.run_steps({"do": "snapshot"})
        self.assertEqual(looked["steps"][0]["new_tab"]["tab"], "main-popup")
        await self.run_steps(
            {"do": "type", "selector": "#name", "text": "ada"},
            {"do": "click", "selector": "#done"},
            tab="main-popup",
        )
        self.assertEqual(await self.text("#result"), "signed in: ada")

    async def test_a_window_handed_over_with_its_page_stays_in_front(self) -> None:
        self.enterContext(mock.patch.object(self.tools, "_wait_seconds", 0.2))
        await self.open_the_opener()
        await self.open_late()
        asked = await self.call("human_request", kind="authenticate", instructions="Sign in.")
        self.assertEqual(asked["new_tab"]["tab"], "main-popup")
        self.assertEqual(await self.state("main-popup"), ["visible", True])
        self.assertEqual((await self.state("main"))[0], "hidden")
        # It heard nothing of the page behind it coming to the front in between.
        seen = await self.value("main-popup", "seen.join()")
        self.assertNotIn("hidden", seen)
        self.assertNotIn("blur", seen)
        await self.desk_ends(asked["id"])

        # One that is behind its page by the time a person is asked comes to the front.
        await self.run_steps({"do": "click", "selector": "#link"})
        await self.run_steps({"do": "read"})
        asked = await self.call("human_request", kind="authenticate", instructions="Sign in.")
        self.assertEqual((await self.state("main"))[0], "hidden")
        await self.desk_ends(asked["id"])

    async def open_late(self) -> None:
        """Click in the opener, and wait for the tab that this opens once the click is over."""
        await self.run_steps(
            {
                "do": "evaluate",
                "expression": "document.getElementById('result').onclick = () =>"
                f" setTimeout(() => window.open({json.dumps(self.other + '/signin')}), 300)",
            },
            {"do": "click", "selector": "#result"},
        )
        await self.pages_become(sorted([self.site.url + "/opener", self.other + "/signin"]))

    async def test_the_page_behind_a_window_handed_over_does_not_claim_the_focus(self) -> None:
        self.enterContext(mock.patch.object(self.tools, "_wait_seconds", 0.2))
        await self.open_the_opener()
        await self.open_late()
        # This finds the window, but is no action that would sort out the focus.
        looked = await self.run_steps(
            {"do": "extract", "selector": "body", "fields": {"title": "text"}}
        )
        self.assertEqual(looked["steps"][0]["new_tab"]["tab"], "main-popup")
        asked = await self.call("human_request", kind="authenticate", instructions="Sign in.")
        tabs = self.tools.browser.tabs
        self.assertEqual([page.emulates_focus for page in tabs.values()], [False, False])
        self.assertEqual(await self.state("main-popup"), ["visible", True])
        self.assertEqual(await self.state("main"), ["hidden", False])
        await self.desk_ends(asked["id"])

    async def test_the_page_comes_forward_where_its_window_cannot_be_followed(self) -> None:
        self.enterContext(mock.patch.object(self.tools, "_wait_seconds", 0.2))
        await self.open_the_opener()
        await self.run_steps({"do": "click", "selector": "#link"})
        await self.run_steps({"do": "read"}, tab="main-popup")
        self.assertEqual((await self.state("main"))[0], "hidden")
        start = live._Tab.start  # pyright: ignore[reportPrivateUsage]

        async def only_the_page(tab: Any) -> None:
            if tab.popup:
                raise TimeoutError
            await start(tab)

        with mock.patch.object(live._Tab, "start", only_the_page):  # pyright: ignore[reportPrivateUsage]
            asked = await self.call("human_request", kind="authenticate", instructions="Sign in.")
        self.assertEqual(await self.state("main"), ["visible", True])
        await self.desk_ends(asked["id"])

    async def test_every_window_that_came_in_before_a_request_is_told_of(self) -> None:
        self.enterContext(mock.patch.object(self.tools, "_wait_seconds", 0.2))
        await self.open_the_opener()
        await self.open_late()
        page = self.tools.browser.tabs["main"]
        take_up, looked = page.take_up_late_tabs, 0

        async def and_one_more(**options: Any) -> None:
            nonlocal looked
            looked += 1
            await take_up(**options)
            if looked == 1:
                # Another one opens while the first is taken up.
                await page.session.send(
                    "Runtime.evaluate",
                    {"expression": "void window.open('/second')", "userGesture": True},
                )
                async with asyncio.timeout(10):
                    while len(await page._tabs()) < 2:  # pyright: ignore[reportPrivateUsage]
                        await asyncio.sleep(0.02)

        with mock.patch.object(page, "take_up_late_tabs", and_one_more):
            asked = await self.call("human_request", kind="authenticate", instructions="Sign in.")
        names = [window["tab"] for window in asked["new_tabs"]]
        self.assertEqual(names, ["main-popup", "main-popup-2"])
        await self.desk_ends(asked["id"])

    async def desk_ends(self, reference: str) -> None:
        request = self.tools._requests[reference]  # pyright: ignore[reportPrivateUsage]
        await self.tools.desk.cancel(request.handoff_id)
        async with asyncio.timeout(10):
            while self.tools.desk.holds(request.handoff_id):
                await asyncio.sleep(0.02)

    async def test_a_call_to_a_window_that_has_closed_says_where_to_carry_on(self) -> None:
        await self.open_the_opener()
        tab = (await self.click("#sign-in"))["new_tab"]["tab"]
        # The window closes itself a moment after the step that started it.
        await self.click("#later", tab)
        await asyncio.sleep(0.5)
        for name, arguments in (
            ("browser_run", {"steps": [{"do": "snapshot"}]}),
            ("human_request", {"kind": "other", "instructions": "Look."}),
        ):
            refused = await self.call(name, tab=tab, **arguments)
            self.assertEqual(refused["error"]["code"], "TAB_CLOSED", refused)
            self.assertIn('Carry on in "main"', refused["error"]["message"])
        # Its name was not opened again as an empty tab.
        self.assertEqual(sorted(await self.listed()), ["main"])
        # Closing it frees the name for a tab of the agent's own.
        closed = await self.call("browser_close", tab=tab)
        self.assertFalse(closed["closed"])
        await self.run_steps({"do": "goto", "url": self.site.url + "/second"}, tab=tab)
        self.assertNotIn("opened_by", (await self.listed())[tab])

    async def test_a_window_that_starts_blank_and_is_sent_on_by_its_opener(self) -> None:
        await self.open_the_opener()
        opened = (await self.click("#blank-first"))["new_tab"]
        self.assertEqual(opened["tab"], "main-popup")
        self.assertEqual(opened["url"], "about:blank")
        data = await self.run_steps({"do": "wait", "selector": "#done"}, tab="main-popup")
        self.assertEqual(data["url"], self.other + "/signin")
        await self.run_steps({"do": "click", "selector": "#done"}, tab="main-popup")
        self.assertEqual(await self.text("#result"), "signed in:")


class SizeTest(WindowsCase):
    window_size = (1600, 1000)

    async def inner_size(self, tab: str) -> str:
        page = self.tools.browser.tabs[tab]
        reply = await page.session.send(
            "Runtime.evaluate",
            {"expression": "innerWidth + 'x' + innerHeight", "returnByValue": True},
        )
        return reply["result"]["value"]

    async def test_a_window_has_the_size_its_page_asked_for(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        # The page asks for 480 by 560 inside; without a window, Chrome takes
        # the height for the whole window's.
        size = await self.text("#size", "main-popup")
        self.assertTrue(size.startswith("480x"), size)
        page = await self.tools.browser.page()
        reply = await page.session.send(
            "Runtime.evaluate", {"expression": "[outerWidth, outerHeight]", "returnByValue": True}
        )
        self.assertEqual(reply["result"]["value"], list(self.window_size))

    async def test_each_driver_knows_the_size_of_its_window(self) -> None:
        await self.open_the_opener()
        # Before anything is done in the tab, which would measure it again.
        human = self.tools.browser.tabs["main"]._human  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(await self.inner_size("main"), "{}x{}".format(*human.viewport))
        await self.click("#sign-in")
        human = self.tools.browser.tabs["main-popup"]._human  # pyright: ignore[reportPrivateUsage]
        viewport, start = human.viewport, human.position
        self.assertEqual(await self.inner_size("main-popup"), f"{viewport[0]}x{viewport[1]}")
        self.assertLess(start.x, viewport[0])
        self.assertLess(start.y, viewport[1])


class FocusTest(WindowsCase):
    """Without a window Chrome gives every window the focus, so only tabs show who has it.

    How the focus goes between a page and a window it opened, in a browser
    with a window, is not tested here (see `ChromeBrowser`).
    """

    async def test_a_page_that_opened_a_window_is_not_told_it_has_the_focus(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        tabs = self.tools.browser.tabs
        self.assertFalse(tabs["main"].emulates_focus)
        self.assertFalse(tabs["main-popup"].emulates_focus)

    async def last_visibility(self, tab: str) -> str | None:
        told = [what for what in await self.value(tab, "seen") if what in ("visible", "hidden")]
        return told[-1] if told else None

    async def test_the_tab_worked_in_is_in_front_and_says_so(self) -> None:
        await self.open_the_opener()
        await self.click("#link")
        # The new tab is in front of the page whose link opened it. (Without a
        # window, a page in another process keeps the focus behind it, and gets
        # no blur; with one, it gets the blur a moment after it is hidden.)
        self.assertEqual((await self.state("main"))[0], "hidden")
        self.assertEqual(await self.state("main-popup"), ["visible", True])
        # Working in the page brings it to the front, as a person's click on its tab would.
        await self.text("#result")
        self.assertEqual(await self.state("main"), ["visible", True])
        self.assertEqual(await self.state("main-popup"), ["hidden", False])
        # What each page was last told of its visibility. What it is told of
        # the focus beside that differs: on Linux the page brought to
        # the front gets a focus event after it, on macOS none.
        self.assertEqual(await self.last_visibility("main"), "visible")
        self.assertEqual(await self.last_visibility("main-popup"), "hidden")
        await self.text("#result", "main-popup")
        self.assertEqual(await self.state("main"), ["hidden", False])
        self.assertEqual(await self.state("main-popup"), ["visible", True])

    async def test_a_tab_left_alone_works_beside_others_again(self) -> None:
        await self.open_the_opener()
        await self.click("#link")
        await self.call("browser_close", tab="main-popup")
        await self.text("#result")
        self.assertTrue(self.tools.browser.tabs["main"].emulates_focus)
        # A tab of the agent's own in front of it, as before any window was opened.
        await self.run_steps({"do": "goto", "url": self.site.url + "/second"}, tab="other")
        self.assertEqual(await self.state("main"), ["visible", True])
        self.assertEqual(await self.state("other"), ["visible", True])

    async def test_keys_arrive_in_the_tab_behind_once_it_is_worked_in(self) -> None:
        await self.open_the_opener()
        await self.click("#link")
        await self.run_steps({"do": "type", "selector": "#name", "text": "ada"}, tab="main-popup")
        # The tab is in front; the agent goes back to its opener and presses a key there.
        data = await self.run_steps({"do": "press", "key": "Tab"})
        self.assertTrue(data["completed"], data)
        self.assertEqual(await self.state("main"), ["visible", True])


class SharedPointerTest(WindowsCase):
    """A page and the windows it opened share one pointer, which stays where it was on the screen."""

    async def test_the_pointer_goes_from_window_to_window_on_the_screen(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        await self.run_steps({"do": "type", "selector": "#name", "text": "ada"}, tab="main-popup")
        await self.click("#result")
        opener = await self.value("main", "pointer")
        window = await self.value("main-popup", "pointer")
        # From the opener's button into the window, and back from where it left the window.
        pressed = next(index for index, event in enumerate(opener) if event[0] == "mousedown")
        self.require_came_over(opener[pressed], window[0], await self.size("main-popup"))
        self.require_came_over(window[-1], opener[pressed + 1], await self.size("main"))

    async def test_the_pointer_comes_back_from_a_window_that_closed(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        await self.click("#done", "main-popup")
        # Where the window had the pointer when it closed itself, on the screen.
        pointers = self.tools.browser._pointers  # pyright: ignore[reportPrivateUsage]
        (_, there), = pointers.values()
        await self.click("#result")
        opener = await self.value("main", "pointer")
        pressed = next(index for index, event in enumerate(opener) if event[0] == "mousedown")
        # Not from the opener's button, where it was before it went over to the window.
        self.assertGreater(_apart(opener[pressed + 1], opener[pressed]), 20)
        left = ["mousedown", there.x, there.y]
        self.require_came_over(left, opener[pressed + 1], await self.size("main"))

    async def size(self, tab: str) -> tuple[int, int]:
        width, height = await self.value(tab, "[innerWidth, innerHeight]")
        return width, height

    def require_came_over(
        self, left: list[Any], entered: list[Any], size: tuple[int, int]
    ) -> None:
        """The first event in a window is beside the last one elsewhere, or at its own edge.

        At the edge: as far in as the pointer goes between two of its samples.
        """
        x, y = entered[3], entered[4]
        at_edge = min(x, y, size[0] - 1 - x, size[1] - 1 - y) <= 40
        self.assertTrue(at_edge or _apart(left, entered) <= 10, (left, entered, size))


def _apart(one: list[Any], other: list[Any]) -> float:
    """How far apart on the screen two pointer events were."""
    return ((one[1] - other[1]) ** 2 + (one[2] - other[2]) ** 2) ** 0.5


class OpenedTabsTest(WindowsCase):
    async def test_a_link_that_opens_a_new_tab(self) -> None:
        await self.open_the_opener()
        opened = (await self.click("#link"))["new_tab"]
        self.assertEqual((opened["tab"], opened["url"]), ("main-popup", self.other + "/signin"))
        # Chrome opens target=_blank links without an opener; it is a tab all the same.
        self.assertEqual(await self.text("#opener", "main-popup"), "no opener")
        self.assertEqual((await self.listed())["main-popup"]["opened_by"], "main")

    async def test_a_window_opened_without_an_opener(self) -> None:
        await self.open_the_opener()
        opened = (await self.click("#noopener"))["new_tab"]
        self.assertEqual(opened["tab"], "main-popup")
        self.assertEqual(await self.text("#opener", "main-popup"), "no opener")
        # A second one gets a name of its own.
        self.assertEqual((await self.click("#noopener"))["new_tab"]["tab"], "main-popup-2")

    async def test_a_window_opened_by_an_opened_window(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        opened = (await self.click("#again", "main-popup"))["new_tab"]
        self.assertEqual(opened["tab"], "main-popup-popup")
        self.assertEqual(await self.text("#second", "main-popup-popup"), "Second window")
        self.assertEqual((await self.listed())["main-popup-popup"]["opened_by"], "main-popup")

    async def test_names_that_would_be_too_long_are_cut_to_fit(self) -> None:
        tab = "a-tab-name-thirty-two-chars-long"
        await self.open_the_opener(tab)
        names = [(await self.click("#noopener", tab))["new_tab"]["tab"] for _ in range(2)]
        self.assertEqual(
            names, ["a-tab-name-thirty-two-char-popup", "a-tab-name-thirty-two-ch-popup-2"]
        )
        listed = await self.listed()
        self.assertEqual([listed[name]["opened_by"] for name in names], [tab, tab])

    async def test_two_tabs_that_open_windows_at_the_same_time_each_get_their_own(self) -> None:
        await asyncio.gather(self.open_the_opener("one"), self.open_the_opener("two"))
        first, second = await asyncio.gather(
            self.click("#sign-in", "one"), self.click("#sign-in", "two")
        )
        self.assertEqual(first["new_tab"]["tab"], "one-popup")
        self.assertEqual(second["new_tab"]["tab"], "two-popup")
        for tab, name in (("one", "Ada"), ("two", "Grace")):
            await self.run_steps(
                {"do": "type", "selector": "#name", "text": name},
                {"do": "click", "selector": "#done"},
                tab=f"{tab}-popup",
            )
        self.assertEqual(await self.text("#result", "one"), "signed in: Ada")
        self.assertEqual(await self.text("#result", "two"), "signed in: Grace")

    async def test_an_opened_window_is_driven_like_a_tab_of_the_agents_own(self) -> None:
        self.vault.put(
            Account(name="other", sites=("localhost",), login="ada", secrets={"password": "s3cret"})
        )
        await self.open_the_opener()
        await self.click("#sign-in")
        tab = "main-popup"
        # A secret is typed into the window, which is on the account's site,
        typed = await self.run_steps(
            {"do": "type", "selector": "#name", "secret": "other.password"}, tab=tab
        )
        self.assertTrue(typed["completed"], typed)
        # and not into the page that opened it, which is on another one.
        refused = await self.call(
            "browser_run",
            tab="main",
            steps=[{"do": "type", "selector": "#name", "secret": "other.password"}],
        )
        self.assertFalse(refused["completed"])
        # Its file chooser is caught, and its downloads go to the workspace.
        self.assertIn("file_chooser", await self.click("#pick", tab))
        await self.click("#download", tab)
        report = self.folder / "workspace" / "downloads" / "report.csv"
        for _ in range(100):
            if report.exists():
                break
            await asyncio.sleep(0.05)
        self.assertEqual(report.read_text(), "month,revenue")

    async def test_its_dialogs_are_answered(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        asked = await self.click("#ask", "main-popup")
        self.assertEqual(asked["dialogs"], [{"type": "confirm", "message": "Sure?"}])
        self.assertEqual(await self.text("#result", "main-popup"), "answered true")

    async def test_a_window_that_shows_a_dialog_as_it_opens_is_closed(self) -> None:
        """Such a dialog stops the window answering anything, and cannot itself be answered."""
        await self.open_the_opener()
        opened = (await self.click("#alerting"))["new_tab"]
        self.assertTrue(opened["closed"])
        self.assertIn("did not answer", opened["message"])
        self.assertEqual(await self.pages(), [self.site.url + "/opener"])
        self.assertEqual((await self.click("#sign-in"))["new_tab"]["tab"], "main-popup")

    async def test_a_window_for_a_link_to_another_program_is_closed(self) -> None:
        await self.open_the_opener()
        for selector, address in (
            ("#app", "zzadam-app://open"),
            ("#app-link", "zzadam-app://open"),
        ):
            opened = (await self.click(selector))["new_tab"]
            self.assertEqual(opened["url"], address)
            self.assertTrue(opened["closed"])
            self.assertNotIn("tab", opened)
            self.assertIn("another program", opened["message"])
        self.assertEqual(await self.pages(), [self.site.url + "/opener"])
        self.assertEqual(sorted(await self.listed()), ["main"])


class ClosingTest(WindowsCase):
    async def test_closing_an_opened_window(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        closed = await self.call("browser_close", tab="main-popup")
        self.assertTrue(closed["closed"])
        self.assertTrue(closed["browser_running"])
        await self.pages_become([self.site.url + "/opener"])
        # The name is free again for the next window.
        self.assertEqual((await self.click("#sign-in"))["new_tab"]["tab"], "main-popup")

    async def test_closing_the_opener_leaves_its_window_open(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        closed = await self.call("browser_close", tab="main")
        self.assertTrue(closed["closed"])
        self.assertTrue(closed["browser_running"])
        self.assertEqual(sorted(await self.listed()), ["main-popup"])
        done = await self.run_steps({"do": "click", "selector": "#done"}, tab="main-popup")
        self.assertEqual(done["steps"][0]["window_closed"], True)
        self.assertIn('"main" is closed as well', done["tab_closed"])

    async def test_a_window_is_gone_after_the_browser_restarts(self) -> None:
        await self.open_the_opener()
        await self.click("#sign-in")
        await self.tools.browser.close()
        refused = await self.call("browser_run", tab="main-popup", steps=[{"do": "snapshot"}])
        self.assertEqual(refused["error"]["code"], "TAB_CLOSED")
        self.assertIn("the browser was restarted", refused["error"]["message"])
        data = await self.run_steps({"do": "snapshot"})
        self.assertIn("notice", data)
        self.assertEqual(sorted(await self.listed()), ["main"])


class TabLimitTest(WindowsCase):
    max_tabs = 2

    async def test_a_window_without_room_is_closed_and_says_why(self) -> None:
        await self.open_the_opener()
        self.assertEqual((await self.click("#link"))["new_tab"]["tab"], "main-popup")
        opened = (await self.click("#link"))["new_tab"]
        self.assertEqual(opened["url"], self.other + "/signin")
        self.assertTrue(opened["closed"])
        self.assertIn("as many tabs are open as are allowed", opened["message"])
        self.assertEqual(sorted(await self.listed()), ["main", "main-popup"])
        self.assertEqual(len(await self.pages()), 2)


if __name__ == "__main__":
    unittest.main()
