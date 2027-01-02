from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fixture_site import FixtureSite
from test_chrome_page import CHROME, browsers_on

from adam.chrome.browser import ChromeBrowser, InputStream, TabLimit
from adam.chrome.cdp import CDPError, ConnectionClosed, TargetClosed
from adam.chrome.human import HumanInput, Point
from adam.chrome.launcher import ChromeOptions
from adam.chrome.page import Page, PageError
from adam.chrome.runner import Runner
from adam.chrome.steps import parse_steps


class FakeSession:
    """Answers each command after a delay, or never, and remembers the order they came in."""

    def __init__(self, *, answer_after: float = 0.0, fail: str | None = None) -> None:
        self.received: list[tuple[str, str]] = []
        self.answered: list[str] = []
        self._answer_after = answer_after
        self._fail = fail

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        kind = (params or {}).get("type", "")
        self.received.append((method, kind))
        await asyncio.sleep(self._answer_after)
        if kind == self._fail:
            raise CDPError("Chrome refused the event.", -32000)
        self.answered.append(kind)
        return {}


def mouse(kind: str) -> tuple[str, dict[str, Any]]:
    return "Input.dispatchMouseEvent", {"type": kind, "x": 1, "y": 1}


class InputStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_pointer_moves_do_not_wait_for_their_answers(self) -> None:
        session = FakeSession(answer_after=0.05)
        stream = InputStream(session)  # type: ignore[arg-type]
        started = asyncio.get_running_loop().time()
        for _ in range(20):
            await stream(*mouse("mouseMoved"))
            await stream(*mouse("mouseWheel"))
        self.assertLess(asyncio.get_running_loop().time() - started, 0.04)
        self.assertEqual(len(session.received), 40)
        self.assertEqual(session.answered, [])
        await stream.drain()
        self.assertEqual(len(session.answered), 40)

    async def test_a_press_waits_for_the_moves_before_it(self) -> None:
        session = FakeSession(answer_after=0.02)
        stream = InputStream(session)  # type: ignore[arg-type]
        for _ in range(3):
            await stream(*mouse("mouseMoved"))
        await stream(*mouse("mousePressed"))
        self.assertEqual(
            [kind for _, kind in session.received],
            ["mouseMoved", "mouseMoved", "mouseMoved", "mousePressed"],
        )
        self.assertEqual(session.answered, ["mouseMoved"] * 3 + ["mousePressed"])

    async def test_keys_are_answered_one_by_one(self) -> None:
        session = FakeSession(answer_after=0.01)
        stream = InputStream(session)  # type: ignore[arg-type]
        await stream("Input.dispatchKeyEvent", {"type": "keyDown"})
        self.assertEqual(session.answered, ["keyDown"])
        self.assertEqual(await stream("Input.insertText", {"text": "é"}), {})

    async def test_a_move_chrome_refused_fails_the_next_event(self) -> None:
        session = FakeSession(fail="mouseMoved")
        stream = InputStream(session)  # type: ignore[arg-type]
        await stream(*mouse("mouseMoved"))
        with self.assertRaises(CDPError):
            await stream(*mouse("mousePressed"))
        self.assertEqual([kind for _, kind in session.received], ["mouseMoved"])
        # The failure is reported once, not for ever.
        session._fail = None
        await stream(*mouse("mousePressed"))

    async def test_human_input_built_on_it_keeps_the_order_of_a_click(self) -> None:
        session = FakeSession(answer_after=0.005)
        stream = InputStream(session)  # type: ignore[arg-type]
        human = HumanInput(stream, speed=0)
        await human.click(Point(640, 400))
        kinds = [kind for _, kind in session.received]
        self.assertEqual(kinds[-2:], ["mousePressed", "mouseReleased"])
        self.assertEqual(set(kinds[:-2]), {"mouseMoved"})
        self.assertEqual(len(session.answered), len(kinds))

    async def test_drain_waits_for_a_move_that_ends_an_action(self) -> None:
        session = FakeSession(answer_after=0.02)
        stream = InputStream(session)  # type: ignore[arg-type]
        human = HumanInput(stream, speed=0)
        await human.move(Point(300, 300))
        self.assertLess(len(session.answered), len(session.received))
        await stream.drain()
        self.assertEqual(len(session.answered), len(session.received))


@unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
class ChromeBrowserCase(unittest.IsolatedAsyncioTestCase):
    """Each test starts and stops its own browser: starting and stopping is what is tested."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-chrome-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.profile = folder / "profile"
        self.addCleanup(self.require_no_browser_left)
        self.site = FixtureSite().__enter__()
        self.addCleanup(self.site.__exit__)

    def require_no_browser_left(self) -> None:
        self.assertEqual(browsers_on(self.profile), [], "a browser of this test is still running")

    def browser(self, **options: Any) -> ChromeBrowser:
        browser = ChromeBrowser(
            ChromeOptions(profile_dir=self.profile, headless=True, **options), human_speed=0
        )
        self.addAsyncCleanup(browser.close)
        return browser

    def browser_pid(self) -> int:
        """The browser's own process: the one of its processes that is our child."""
        found = subprocess.run(
            ["pgrep", "-P", str(os.getpid()), "-f", f"user-data-dir={self.profile}"],
            capture_output=True,
            text=True,
        )
        (pid,) = found.stdout.split()
        return int(pid)

    async def until_closed(self, browser: ChromeBrowser) -> None:
        async with asyncio.timeout(10):
            while browser.is_open:
                await asyncio.sleep(0.02)

    async def text(self, page: Page, selector: str) -> str:
        return (await page.read(selector=selector, format="text"))["content"]


class StartTests(ChromeBrowserCase):
    async def test_chrome_starts_on_first_use_and_only_once(self) -> None:
        browser = self.browser()
        self.assertFalse(browser.is_open)
        self.assertEqual(browser.generation, 0)
        self.assertEqual(browsers_on(self.profile), [])
        page = await browser.page()
        self.assertTrue(browser.is_open)
        self.assertEqual(browser.generation, 1)
        self.assertIsInstance(page, Page)
        result = await page.goto(self.site.page("index.html"))
        self.assertEqual(result["title"], "Fixture: Index")
        self.assertIs(await browser.page(), page)
        self.assertEqual(browser.generation, 1)
        self.assertEqual(await self.text(page, "#title"), "Fixture site")

    async def test_two_callers_at_once_share_one_browser(self) -> None:
        browser = self.browser()
        first, second = await asyncio.gather(browser.page(), browser.page())
        self.assertIs(first, second)
        self.assertEqual(browser.generation, 1)

    async def test_the_page_is_driven_with_human_input(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("events.html"))
        await page.click("#target")
        await page.type("#field", "ok")
        self.assertEqual(await self.text(page, "#target-clicks"), "1")
        self.assertEqual(await self.text(page, "#field-value"), "ok")
        self.assertEqual(await self.text(page, "#count-untrusted"), "0")
        self.assertGreater(int(await self.text(page, "#count-mousemove")), 0)

    async def test_the_options_reach_chrome(self) -> None:
        browser = self.browser(window_size=(1000, 700), locale="pt-PT", timezone="Asia/Tokyo")
        page = await browser.page()
        await page.goto(self.site.page("info.html"))
        self.assertEqual(await self.text(page, "#language"), "pt-PT")
        self.assertEqual(await self.text(page, "#timezone"), "Asia/Tokyo")
        self.assertEqual(await self.text(page, "#webdriver"), "false")
        self.assertTrue((await self.text(page, "#viewport")).startswith("1000x"))
        # Clicking works in a window of another size than the default.
        await page.click("#set-cookie")
        self.assertEqual(await self.text(page, "#cookie"), "fixture=on")

    async def test_a_new_browser_has_no_page_to_go_back_to(self) -> None:
        page = await self.browser().page()
        with self.assertRaises(PageError) as raised:
            await page.back()
        self.assertEqual(raised.exception.code, "NAVIGATION_FAILED")
        self.assertIn("no earlier page", str(raised.exception))


class CloseTests(ChromeBrowserCase):
    async def test_close_stops_chrome_and_leaves_nothing_behind(self) -> None:
        browser = self.browser()
        await browser.page()
        self.assertNotEqual(browsers_on(self.profile), [])
        await browser.close()
        self.assertFalse(browser.is_open)
        self.assertEqual(browsers_on(self.profile), [])
        await browser.close()
        self.assertEqual(browser.generation, 1)

    async def test_close_before_any_use_does_nothing(self) -> None:
        browser = self.browser()
        await browser.close()
        self.assertFalse(browser.is_open)
        self.assertEqual(browser.generation, 0)

    async def test_the_browser_starts_again_after_close(self) -> None:
        browser = self.browser()
        first = await browser.page()
        await browser.close()
        second = await browser.page()
        self.assertIsNot(second, first)
        self.assertEqual(browser.generation, 2)
        await second.goto(self.site.page("index.html"))
        self.assertEqual(await self.text(second, "#title"), "Fixture site")

    async def test_cookies_persist_through_restarts_of_the_same_profile(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("info.html"))
        self.assertEqual(await self.text(page, "#cookie"), "(none)")
        await page.click("#set-cookie")
        self.assertEqual(await self.text(page, "#cookie"), "fixture=on")
        await browser.close()

        page = await browser.page()
        await page.goto(self.site.page("info.html"))
        self.assertEqual(await self.text(page, "#cookie"), "fixture=on")
        self.assertEqual(browser.generation, 2)
        await browser.close()

        # Another ChromeBrowser on the same profile is the same identity.
        other = self.browser()
        page = await other.page()
        await page.goto(self.site.page("info.html"))
        self.assertEqual(await self.text(page, "#cookie"), "fixture=on")
        self.assertEqual(other.generation, 1)

    async def test_a_stale_page_fails_with_a_closed_connection(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("index.html"))
        await browser.close()
        with self.assertRaises(ConnectionClosed):
            await page.click("#change")


class RestartTests(ChromeBrowserCase):
    async def test_a_killed_browser_is_started_again(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("info.html"))
        os.kill(self.browser_pid(), signal.SIGKILL)
        await self.until_closed(browser)
        self.assertFalse(browser.is_open)
        self.assertEqual(browser.generation, 1)

        again = await browser.page()
        self.assertIsNot(again, page)
        self.assertTrue(browser.is_open)
        self.assertEqual(browser.generation, 2)
        result = await again.goto(self.site.page("index.html"))
        self.assertEqual(result["status"], 200)
        await again.click("#change")
        self.assertEqual(await self.text(again, "#message"), "Clicked")

    async def test_a_run_on_a_browser_that_dies_reports_it_and_stops(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("index.html"))
        os.kill(self.browser_pid(), signal.SIGKILL)
        await self.until_closed(browser)

        steps = parse_steps(
            [
                {"do": "click", "selector": "#change", "optional": True},
                {"do": "read"},
            ]
        )
        result = await Runner(page).run(steps)
        (failed,) = result.data["steps"]
        self.assertEqual(failed["error"]["code"], "BROWSER_CLOSED")
        self.assertIs(result.data["completed"], False)
        self.assertEqual((result.data["url"], result.data["title"]), ("", ""))

        fresh = await browser.page()
        result = await Runner(fresh).run(
            parse_steps([{"do": "goto", "url": self.site.page("index.html")}])
        )
        self.assertIs(result.data["completed"], True)
        self.assertEqual(browser.generation, 2)

    async def test_a_tab_closed_by_hand_is_replaced(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("index.html"))
        connection = page.session.connection
        # A second tab keeps the window open when the first one goes.
        await connection.send("Target.createTarget", {"url": "about:blank"})
        await connection.send("Target.closeTarget", {"targetId": page.session.target_id})
        with self.assertRaises(CDPError):
            await page.goto(self.site.page("index.html"))

        replacement = await browser.page()
        self.assertIsNot(replacement, page)
        self.assertEqual(browser.generation, 1)
        await replacement.goto(self.site.page("index.html"))
        await replacement.click("#change")
        self.assertEqual(await self.text(replacement, "#message"), "Clicked")

    async def crash(self, page: Page) -> None:
        with self.assertRaises(TargetClosed):
            async with asyncio.timeout(10):
                await page.session.send("Page.crash")

    async def targets(self, page: Page) -> list[str]:
        found = (await page.session.connection.send("Target.getTargets"))["targetInfos"]
        return sorted(target["targetId"] for target in found if target["type"] == "page")

    async def test_a_crashed_page_is_noticed_at_once_and_replaced(self) -> None:
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("index.html"))
        await self.crash(page)
        self.assertEqual(browser.tabs, {})
        started = time.monotonic()
        with self.assertRaises(TargetClosed):
            await page.click("#change")
        self.assertLess(time.monotonic() - started, 5)

        # In the same browser, and nothing is left of the crashed tab.
        replacement = await browser.page()
        self.assertEqual(browser.generation, 1)
        await replacement.goto(self.site.page("index.html"))
        await replacement.click("#change")
        self.assertEqual(await self.text(replacement, "#message"), "Clicked")
        self.assertEqual(await self.targets(replacement), [replacement.session.target_id])

    async def test_a_crash_leaves_the_other_tabs_alone(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        await main.goto(self.site.page("index.html"))
        await self.crash(second)
        # The next use of any tab closes the crashed one.
        self.assertIs(await browser.page(), main)
        await main.click("#change")
        self.assertEqual(await self.text(main, "#message"), "Clicked")
        await self.become(main, [main.session.target_id])
        self.assertIsNot(await browser.page("second"), second)

    async def test_a_crashed_tab_is_closed_by_name_too(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        await self.crash(second)
        self.assertIs(await browser.close_tab("second"), False)
        await self.become(main, [main.session.target_id])
        self.assertTrue(browser.is_open)

    async def test_a_crashed_tab_that_would_not_close_is_tried_again(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        await self.crash(second)
        connection, asked = main.session.connection, 0
        send = connection.send

        async def not_at_first(method: str, *arguments: Any, **options: Any) -> dict[str, Any]:
            nonlocal asked
            if method == "Target.closeTarget":
                asked += 1
                if asked == 1:
                    raise TimeoutError
            return await send(method, *arguments, **options)

        with mock.patch.object(connection, "send", not_at_first):
            self.assertIs(await browser.page(), main)
            self.assertEqual(len(await self.targets(main)), 2)
            self.assertIs(await browser.page(), main)
        await self.become(main, [main.session.target_id])

    async def test_a_browser_that_does_not_list_its_tabs_fails_no_other_tab(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        await self.crash(second)
        connection = main.session.connection
        send = connection.send

        async def lists_nothing(method: str, *arguments: Any, **options: Any) -> dict[str, Any]:
            if method == "Target.getTargets":
                raise TimeoutError
            return await send(method, *arguments, **options)

        with mock.patch.object(connection, "send", lists_nothing):
            self.assertIs(await browser.page(), main)
        self.assertIs(await browser.page(), main)
        await self.become(main, [main.session.target_id])

    async def test_a_window_that_crashes_while_it_is_taken_up_is_closed(self) -> None:
        browser = self.browser()
        main = await browser.page()
        await main.goto(self.site.page("index.html"))

        async def crash(page: Page) -> None:
            await page.session.send("Page.crash")

        with mock.patch.object(Page, "start", crash):
            await main.click("#link-new-tab")
        self.assertIs(await browser.page(), main)
        await self.become(main, [main.session.target_id])

    async def test_a_window_that_was_not_taken_up_is_let_go_of(self) -> None:
        browser = self.browser()
        main = await browser.page()
        await main.goto(self.site.page("index.html"))
        connection, sessions = main.session.connection, list[Any]()
        attach = connection.attach

        async def remembered(target_id: str) -> Any:
            sessions.append(await attach(target_id))
            return sessions[-1]

        async def hangs(page: Page) -> None:
            await page.session.send("Page.enable")
            raise TimeoutError

        with (
            mock.patch.object(connection, "attach", remembered),
            mock.patch.object(Page, "start", hangs),
            mock.patch.object(Page, "_close_target", mock.AsyncMock()),
        ):
            await main.click("#link-new-tab")
        self.assertEqual(len(await self.targets(main)), 2)
        with self.assertRaises(CDPError):
            await sessions[0].send("Page.enable")

    async def test_closing_a_tab_that_is_not_there_closes_nothing(self) -> None:
        browser = self.browser()
        page = await browser.page()
        connection = page.session.connection
        await connection.send("Target.createTarget", {"url": self.site.page("list.html")})
        await self.crash(page)
        self.assertIs(await browser.close_tab("nobody"), False)
        self.assertTrue(browser.is_open)

    async def test_a_window_nobody_named_does_not_replace_a_crashed_page(self) -> None:
        browser = self.browser()
        page = await browser.page()
        connection = page.session.connection
        left = await connection.send("Target.createTarget", {"url": self.site.page("list.html")})
        await self.crash(page)
        replacement = await browser.page()
        self.assertNotIn(replacement.session.target_id, (left["targetId"], page.session.target_id))
        await self.become(replacement, sorted([left["targetId"], replacement.session.target_id]))

    async def become(self, page: Page, targets: list[str]) -> None:
        async with asyncio.timeout(5):
            while await self.targets(page) != targets:
                await asyncio.sleep(0.02)

    async def test_named_tabs_keep_their_own_pages_and_work_at_the_same_time(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        self.assertIsNot(main, second)
        self.assertIs(await browser.page("second"), second)
        self.assertEqual(sorted(browser.tabs), ["main", "second"])
        self.assertEqual(browser.generation, 1)

        clock = asyncio.get_running_loop().time

        async def visit(page: Page, name: str) -> tuple[str, float, float]:
            await page.goto(self.site.page(name))
            arrived = clock()
            await asyncio.sleep(0.3)
            return (await page.location())["title"], arrived, clock()

        form, listing = await asyncio.gather(visit(main, "form.html"), visit(second, "list.html"))
        self.assertEqual((form[0], listing[0]), ("Fixture: Form", "Fixture: List"))
        # Each was on its page while the other was on its own.
        self.assertLess(max(form[1], listing[1]), min(form[2], listing[2]))

    async def test_a_tab_behind_another_acts_and_is_captured_like_the_one_in_front(self) -> None:
        browser = self.browser()
        behind, front = await browser.page(), await browser.page("front")
        await front.goto(self.site.page("list.html"))
        await behind.goto(self.site.page("index.html"))
        await behind.click("#change")
        self.assertEqual(await self.text(behind, "#message"), "Clicked")
        state = await behind.evaluate("[document.visibilityState, document.hasFocus()]")
        self.assertEqual(state, ["visible", True])
        self.assertTrue((await behind.screenshot()).png.startswith(b"\x89PNG"))

    async def test_a_tab_behind_another_takes_typing_like_the_one_in_front(self) -> None:
        browser = self.browser()
        behind, front = await browser.page(), await browser.page("front")
        await front.goto(self.site.page("list.html"))
        await behind.goto(self.site.page("form.html"))
        await behind.type("#name", "Typed behind")
        await behind.press("Tab")
        self.assertEqual(await self.text(behind, "#live-name"), "Typed behind")
        self.assertEqual(await behind.evaluate("document.activeElement.id"), "city")

    async def test_two_tabs_type_at_the_same_time(self) -> None:
        browser = self.browser()
        one, two = await browser.page(), await browser.page("two")
        await asyncio.gather(*(page.goto(self.site.page("form.html")) for page in (one, two)))
        # When each page saw its first and its last key, on one clock for both.
        note_keys = """window.keys = [];
            addEventListener('keydown', () => keys.push(performance.timeOrigin + performance.now()));
            0"""
        await asyncio.gather(one.evaluate(note_keys), two.evaluate(note_keys))

        # Chrome can take a second over a pointer move in one tab, in which the
        # other would be done typing. So both begin once both have clicked, which
        # they never have if one tab waits for the other.
        clicked, type_text = asyncio.Barrier(2), HumanInput.type

        async def type_together(human: HumanInput, text: str) -> None:
            async with asyncio.timeout(10):
                await clicked.wait()
            await type_text(human, text)

        words = "typed in two tabs at once"
        with mock.patch.object(HumanInput, "type", type_together):
            await asyncio.gather(
                one.type("#message", f"One {words}"), two.type("#message", words)
            )

        self.assertEqual(await self.text(one, "#live-message"), f"One {words}")
        self.assertEqual(await self.text(two, "#live-message"), words)
        keys = "[keys[0], keys[keys.length - 1]]"
        (one_first, one_last), (two_first, two_last) = [
            await page.evaluate(keys) for page in (one, two)
        ]
        # Each tab took keys while the other was taking its own.
        self.assertLess(max(one_first, two_first), min(one_last, two_last))

    async def test_a_link_to_another_program_leaves_the_tab_taking_input(self) -> None:
        # On Linux Chrome would ask whether to open the program, from a link or
        # a script, and the tab would take no input while it asks. On a Mac it
        # asks only for the scheme of an installed app, which this one is not.
        browser = self.browser()
        page = await browser.page()
        await page.goto(self.site.page("form.html"))
        await page.evaluate(
            "document.body.prepend(Object.assign(document.createElement('a'), "
            "{id: 'app', href: 'adam-made-up-app://open', textContent: 'Open the app'})); 0"
        )
        await page.click("#app")
        await page.evaluate("location.href = 'adam-made-up-app://again'; 0")

        await page.type("#name", "Still here")
        await page.click("#subscribe")
        self.assertEqual(await self.text(page, "#live-name"), "Still here")
        self.assertEqual(await self.text(page, "#live-subscribe"), "yes")
        self.assertEqual(await page.evaluate("location.pathname"), "/form.html")

    async def test_closing_a_tab_leaves_the_others_and_closing_the_last_quits(self) -> None:
        browser = self.browser()
        main, second = await browser.page(), await browser.page("second")
        await main.goto(self.site.page("index.html"))

        self.assertIs(await browser.close_tab("second"), True)
        self.assertIs(await browser.close_tab("second"), False)
        self.assertTrue(second.session.closed or not browser.tabs.get("second"))
        self.assertEqual(list(browser.tabs), ["main"])
        self.assertEqual(await self.text(main, "h1"), "Fixture site")

        self.assertIs(await browser.close_tab("main"), True)
        self.assertFalse(browser.is_open)
        self.assertEqual(browsers_on(self.profile), [])

    async def test_no_more_tabs_are_opened_than_allowed(self) -> None:
        browser = ChromeBrowser(
            ChromeOptions(profile_dir=self.profile, headless=True), human_speed=0, max_tabs=2
        )
        self.addAsyncCleanup(browser.close)
        await browser.page("one")
        await browser.page("two")
        with self.assertRaisesRegex(TabLimit, "one, two"):
            await browser.page("three")
        await browser.page("two")
        await browser.close_tab("one")
        await browser.page("three")
        self.assertEqual(sorted(browser.tabs), ["three", "two"])


if __name__ == "__main__":
    unittest.main()
