"""The handoff page itself, opened in a second real browser that plays the person.

The other handoff tests speak the page's protocol by hand. These load the page
the server sends, on a phone-sized touch screen and on a desktop, and operate
it with real touch, mouse and key events, to check what only the page's own
script decides: where a tap lands, what the keyboard sends, what is shown.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from pathlib import Path
from typing import Any

from fixture_site import FixtureSite
from test_handoff_support import (
    WAIT_SECONDS,
    BrowserCase,
    centre,
    evaluate,
    goto,
    text_of,
)

from adam.chrome.cdp import Session
from adam.chrome.launcher import Chrome

PHONE = {"width": 390, "height": 844, "deviceScaleFactor": 3, "mobile": True}
DESKTOP = {"width": 1100, "height": 900, "deviceScaleFactor": 2, "mobile": False}
# Collects what must never happen: script errors and anything the page's own
# security policy had to block.
WATCH_FOR_PROBLEMS = """
window.__problems = [];
addEventListener('error', (event) => __problems.push('error: ' + event.message));
addEventListener('unhandledrejection', (event) => __problems.push('rejected: ' + event.reason));
document.addEventListener('securitypolicyviolation', (event) =>
  __problems.push('blocked: ' + event.violatedDirective + ' ' + event.blockedURI));
"""
INSTRUCTIONS = "Please sign in to the shop.\nThen press Done."
ADD_FILE_INPUT = """(() => {
  const input = document.createElement('input');
  input.type = 'file';
  input.id = 'document';
  document.body.prepend(input);
})()"""


class PersonPage:
    """The handoff page in the person's browser, operated from outside like a user would."""

    def __init__(self, session: Session, *, has_touch: bool) -> None:
        self.session = session
        self.has_touch = has_touch

    @classmethod
    async def open(cls, chrome: Chrome, link: str, *, screen: dict[str, Any]) -> PersonPage:
        session = await chrome.page()
        has_touch = bool(screen["mobile"])
        await session.send("Emulation.setDeviceMetricsOverride", screen)
        if has_touch:
            await session.send(
                "Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5}
            )
        await session.send("Page.enable")
        await session.send(
            "Page.addScriptToEvaluateOnNewDocument", {"source": WATCH_FOR_PROBLEMS}
        )
        await goto(session, link)
        return cls(session, has_touch=has_touch)

    async def value(self, expression: str) -> Any:
        return await evaluate(self.session, expression)

    async def until(self, expression: str, *, seconds: float = WAIT_SECONDS) -> Any:
        deadline = time.monotonic() + seconds
        while True:
            found = await self.value(expression)
            if found:
                return found
            if time.monotonic() > deadline:
                raise AssertionError(f"Not within {seconds:g} seconds for the person: {expression}")
            await asyncio.sleep(0.03)

    async def text(self, element_id: str) -> str:
        return await self.value(f"document.getElementById({element_id!r}).textContent")

    async def is_hidden(self, element_id: str) -> bool:
        return await self.value(f"document.getElementById({element_id!r}).hidden")

    async def shown(self, element_id: str) -> None:
        await self.until(f"!document.getElementById({element_id!r}).hidden")

    async def hidden(self, element_id: str) -> None:
        await self.until(f"document.getElementById({element_id!r}).hidden")

    async def until_text(self, element_id: str, expected: str) -> None:
        await self.until(f"document.getElementById({element_id!r}).textContent === {expected!r}")

    async def view_width(self) -> float:
        return await self.value("document.getElementById('view').getBoundingClientRect().width")

    async def state(self) -> str:
        return await self.text("state")

    async def live(self) -> None:
        await self.until("document.getElementById('state').dataset.state === 'live'")

    async def on_screen(
        self, remote: tuple[float, float], viewport: list[int], *, bring_into_view: bool = True
    ) -> tuple[float, float]:
        """Where a point of the remote page is on the person's screen right now."""
        if bring_into_view:
            await self.value("document.getElementById('stage').scrollIntoView({ block: 'center' })")
        box = await self.value(
            "(() => { const b = document.getElementById('view').getBoundingClientRect();"
            " return [b.x, b.y, b.width, b.height]; })()"
        )
        return (
            box[0] + remote[0] / viewport[0] * box[2],
            box[1] + remote[1] / viewport[1] * box[3],
        )

    async def pinch(self, centre: tuple[float, float], start: float, end: float) -> None:
        """Two fingers side by side around `centre`, from `start` apart to `end` apart."""
        x, y = centre

        def fingers(apart: float) -> list[dict[str, Any]]:
            return [{"x": x - apart / 2, "y": y, "id": 1}, {"x": x + apart / 2, "y": y, "id": 2}]

        await self.touch("touchStart", fingers(start))
        for step in range(1, 9):
            await self.touch("touchMove", fingers(start + (end - start) * step / 8))
            await asyncio.sleep(0.02)
        await self.touch("touchEnd", [])

    async def touch_path(self, points: list[tuple[float, float]], *, hold: float = 0.0) -> None:
        """One finger down at the first point, resting `hold` seconds, along the others, and up."""
        await self.touch("touchStart", [{"x": points[0][0], "y": points[0][1], "id": 1}])
        if hold:
            await asyncio.sleep(hold)
        for x, y in points[1:]:
            await self.touch("touchMove", [{"x": x, "y": y, "id": 1}])
            await asyncio.sleep(0.02)
        await self.touch("touchEnd", [])

    async def touch(self, kind: str, fingers: list[dict[str, Any]]) -> None:
        await self.session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": fingers})

    async def mouse(self, kind: str, at: tuple[float, float], **extra: Any) -> None:
        event = {"type": kind, "x": at[0], "y": at[1], "button": "none", "buttons": 0, **extra}
        await self.session.send("Input.dispatchMouseEvent", event)

    async def press_at(self, at: tuple[float, float]) -> None:
        """A tap on a touch screen, a click with a mouse."""
        if self.has_touch:
            await self.touch_path([at])
            return
        await self.mouse("mouseMoved", at)
        await self.mouse("mousePressed", at, button="left", buttons=1, clickCount=1)
        await self.mouse("mouseReleased", at, button="left", clickCount=1)

    async def press_element(self, selector: str) -> None:
        box = await self.value(
            f"(() => {{ const e = document.querySelector({selector!r});"
            " e.scrollIntoView({ block: 'center' });"
            " const b = e.getBoundingClientRect();"
            " return [b.x + b.width / 2, b.y + b.height / 2]; })()"
        )
        await self.press_at((box[0], box[1]))

    async def key(
        self, key: str, code: str, key_code: int, *, text: str = "", modifiers: int = 0
    ) -> None:
        stroke: dict[str, Any] = {"key": key, "code": code, "modifiers": modifiers}
        stroke["windowsVirtualKeyCode"] = key_code
        down = {**stroke, "type": "keyDown" if text else "rawKeyDown"}
        if text:
            down["text"] = text
        await self.session.send("Input.dispatchKeyEvent", down)
        await self.session.send("Input.dispatchKeyEvent", {**stroke, "type": "keyUp"})

    async def fill(self, selector: str, text: str) -> None:
        """Type into one of the page's own fields."""
        await self.press_element(selector)
        await self.session.send("Input.insertText", {"text": text})


class PageCase(BrowserCase):
    """A handed-over fixture page and a second browser for the person."""

    screen = DESKTOP
    page_name = "index.html"
    kind = "authenticate"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.site = FixtureSite()
        self.site.__enter__()
        self.addCleanup(self.site.__exit__, None, None, None)
        await goto(self.session, self.site.page(self.page_name))
        self.viewport = await evaluate(self.session, "[innerWidth, innerHeight]")
        self.handoff = await self.desk.open(self.session, kind=self.kind, instructions=INSTRUCTIONS)
        self.persons_browser = await self.launch("person")
        self.person = await PersonPage.open(
            self.persons_browser, self.desk.link(self.handoff), screen=self.screen
        )
        self.addAsyncCleanup(self.check_the_page_had_no_problems)

    async def check_the_page_had_no_problems(self) -> None:
        if self.persons_browser.running:
            self.assertEqual(await self.person.value("window.__problems"), [])

    async def at(self, selector: str) -> tuple[float, float]:
        """Where an element of the remote page is on the person's screen."""
        return await self.person.on_screen(await centre(self.session, selector), self.viewport)

    async def remote_text(self, selector: str, expected: str) -> None:
        found = ""
        for _ in range(250):
            found = await text_of(self.session, selector)
            if found == expected:
                return
            await asyncio.sleep(0.02)
        self.assertEqual(found, expected)


class PhoneTest(PageCase):
    screen = PHONE

    async def test_the_page_fits_a_phone_and_shows_instructions_before_the_view(self) -> None:
        await self.person.live()

        layout = await self.person.value(
            "(() => { const top = (id) => document.getElementById(id).getBoundingClientRect().top;"
            " const view = document.getElementById('view').getBoundingClientRect();"
            " return { wide: document.documentElement.scrollWidth, screen: innerWidth,"
            "  instructions: top('instructions-text'), view: view.top, viewWidth: view.width,"
            "  viewHeight: view.height, finish: top('done'),"
            "  text: document.getElementById('instructions-text').textContent,"
            "  buttons: Array.from(document.querySelectorAll('#finish button'),"
            "    (b) => [b.textContent, b.getBoundingClientRect().height]) }; })()"
        )

        self.assertEqual(layout["screen"], 390)
        self.assertLessEqual(layout["wide"], 390)
        self.assertLess(layout["instructions"], layout["view"])
        self.assertLess(layout["view"], layout["finish"])
        self.assertEqual(layout["text"], INSTRUCTIONS)
        # The whole remote page is visible, scaled down to the width of the screen.
        self.assertGreater(layout["viewWidth"], 330)
        shape = layout["viewWidth"] / layout["viewHeight"]
        self.assertAlmostEqual(shape, self.viewport[0] / self.viewport[1], places=1)
        self.assertEqual([name for name, _ in layout["buttons"]], ["Done", "I couldn't do it"])
        for _, height in layout["buttons"]:
            self.assertGreaterEqual(height, 44)

    async def test_a_tap_clicks_the_spot_under_the_finger(self) -> None:
        await self.person.live()

        await self.person.press_at(await self.at("#change"))

        await self.remote_text("#message", "Clicked")
        self.assertEqual(await text_of(self.session, "#click-count"), "1")

    async def test_a_tap_still_lands_after_zooming_in_with_the_buttons(self) -> None:
        await self.person.live()
        await self.person.press_element("#zoom-in")
        await self.person.press_element("#zoom-in")
        zoomed = await self.person.view_width()
        self.assertGreater(zoomed, 700)
        # The picture is now larger than its frame; the person moves to its lower left part.
        await self.person.value("document.getElementById('stage').scrollTo(0, 100000)")

        await self.person.press_at(await self.at("#change"))

        await self.remote_text("#message", "Clicked")

    async def test_pinching_zooms_in_around_the_fingers_and_a_tap_still_lands(self) -> None:
        await self.person.live()
        button = await self.at("#change")
        before = await self.person.view_width()

        await self.person.pinch(button, 60, 180)

        after = await self.person.view_width()
        self.assertAlmostEqual(after / before, 3, delta=0.2)
        # What was between the fingers is still there, three times the size.
        still = await self.person.on_screen(
            await centre(self.session, "#change"), self.viewport, bring_into_view=False
        )
        self.assertAlmostEqual(still[0], button[0], delta=2)
        self.assertAlmostEqual(still[1], button[1], delta=2)
        self.assertEqual(await text_of(self.session, "#message"), "Not clicked yet")

        await self.person.press_at(still)

        await self.remote_text("#message", "Clicked")
        self.assertEqual(await text_of(self.session, "#click-count"), "1")

    async def test_a_swipe_scrolls_the_remote_page_with_the_finger(self) -> None:
        await goto(self.session, self.site.page("long.html"))
        await self.person.live()
        x, y = await self.person.on_screen((640, 400), self.viewport)
        scale = self.viewport[0] / await self.person.view_width()

        await self.person.touch_path([(x, y - step) for step in range(0, 101, 10)])

        # 100 pixels on the phone are 100 pixels of the picture, so more of the page.
        await eventually_scrolled(self, round(100 * scale))
        self.assertEqual(await text_of(self.session, "#bottom-status"), "Bottom button not clicked")

    async def test_holding_a_finger_down_drags_instead_of_scrolling(self) -> None:
        await goto(self.session, self.site.page("events.html"))
        await self.person.live()
        start = await self.at("#target")

        await self.person.touch_path(
            [start, (start[0] + 20, start[1]), (start[0] + 40, start[1])], hold=0.6
        )

        await self.remote_text("#count-mouseup", "1")
        events = await evaluate(
            self.session,
            "__events.filter((e) => e.type !== 'click').map((e) => [e.type, e.buttons])",
        )
        self.assertEqual(events[0], ["mousemove", 0])
        self.assertEqual(events[1], ["mousedown", 1])
        self.assertEqual(events[-1], ["mouseup", 0])
        self.assertTrue(all(event == ["mousemove", 1] for event in events[2:-1]), events)
        self.assertGreaterEqual(len(events), 5)
        self.assertEqual(await text_of(self.session, "#count-wheel"), "0")

    async def test_text_is_typed_through_the_box_and_keys_through_the_buttons(self) -> None:
        await goto(self.session, self.site.page("events.html"))
        await self.person.live()
        self.assertIs(await self.person.value("document.getElementById('typing').open"), True)
        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")

        await self.person.fill("#type-text", "olá there")
        await self.person.press_element("#type-form button")
        await self.remote_text("#field-value", "olá there")
        self.assertEqual(await self.person.value("document.getElementById('type-text').value"), "")

        await self.person.press_element("#keys button[data-key=Backspace]")
        await self.remote_text("#field-value", "olá ther")

    async def test_hiding_what_is_typed_and_pressing_enter_after(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(self.session, "document.getElementById('query').scrollIntoView()")
        await self.person.live()
        await self.person.press_at(await self.at("#query"))
        await eventually_focused(self, "query")

        await self.person.press_element("#type-hide")
        hidden = await self.person.value("document.getElementById('type-text').type")
        self.assertEqual(hidden, "password")
        await self.person.press_element("#type-enter")
        await self.person.fill("#type-text", "chairs")
        await self.person.press_element("#type-form button")

        for _ in range(250):
            if (await evaluate(self.session, "location.search")) == "?q=chairs":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(await evaluate(self.session, "location.search"), "?q=chairs")

    async def test_a_drop_down_list_is_chosen_from_on_the_persons_own_screen(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await self.person.live()

        await self.person.press_at(await self.at("#country"))
        await self.person.shown("select-prompt")
        offered = await self.person.value(
            "Array.from(document.querySelectorAll('#select-options button'), (b) => b.textContent)"
        )
        self.assertEqual(offered, ["Choose a country", "Germany", "France", "Japan"])
        await self.person.press_element("#select-options button:nth-of-type(4)")

        await self.remote_text("#live-country", "jp")
        self.assertTrue(await self.person.is_hidden("select-prompt"))

    async def test_a_file_from_the_phone_reaches_the_remote_form(self) -> None:
        await evaluate(self.session, ADD_FILE_INPUT)
        await self.person.live()
        document = self.temp / "id-card.txt"
        document.write_text("front of my id card")

        await self.person.press_at(await self.at("#document"))
        await self.person.shown("file-prompt")
        self.assertIn("25 MB", await self.person.text("file-prompt"))
        self.assertIn("only until the page has sent it", await self.person.text("file-prompt"))
        # The person picks a file in their own browser's chooser.
        picker = await self.person.session.send(
            "Runtime.evaluate", {"expression": "document.getElementById('file-input')"}
        )
        await self.person.session.send(
            "DOM.setFileInputFiles",
            {"files": [str(document)], "objectId": picker["result"]["objectId"]},
        )

        await self.person.hidden("file-prompt")
        attached = await evaluate(
            self.session,
            "(async () => { const f = document.getElementById('document').files[0];"
            " return [f.name, await f.text()]; })()",
        )
        self.assertEqual(attached, ["id-card.txt", "front of my id card"])
        self.assertIn("File attached", await self.person.text("notice"))

    async def test_too_many_files_are_refused_before_any_is_sent_and_can_be_chosen_again(
        self,
    ) -> None:
        await evaluate(self.session, ADD_FILE_INPUT)
        await evaluate(self.session, "document.getElementById('document').multiple = true")
        await self.person.live()
        documents = [self.temp / f"page-{number}.txt" for number in range(11)]
        for document in documents:
            document.write_text(document.name)
        await self.person.press_at(await self.at("#document"))
        await self.person.shown("file-prompt")

        async def choose(files: list[Path]) -> None:
            picker = await self.person.session.send(
                "Runtime.evaluate", {"expression": "document.getElementById('file-input')"}
            )
            await self.person.session.send(
                "DOM.setFileInputFiles",
                {"files": [str(file) for file in files], "objectId": picker["result"]["objectId"]},
            )

        await choose(documents)
        await self.says("file-status", "at most 10 files")
        # The last of three does not get through; chosen again, the same three arrive once.
        await evaluate(
            self.person.session,
            "const real = window.fetch; let sent = 0; window.fetch = (...given) => {"
            " if (++sent === 3) { window.fetch = real; return Promise.reject(new Error()); }"
            " return real(...given); }; undefined",
        )
        await choose(documents[:3])
        await self.says("file-status", "Check your connection")
        await choose(documents[:3])
        await self.person.hidden("file-prompt")
        names = await evaluate(
            self.session,
            "Array.from(document.getElementById('document').files, (file) => file.name)",
        )
        self.assertEqual(names, ["page-0.txt", "page-1.txt", "page-2.txt"])

    async def test_a_file_picked_for_one_field_is_not_sent_for_the_next(self) -> None:
        await evaluate(self.session, ADD_FILE_INPUT)
        await self.person.live()
        document = self.temp / "private.txt"
        document.write_text("private")
        await self.person.press_at(await self.at("#document"))
        await self.person.shown("file-prompt")
        # The device's picker is open for this field as the page asks for another file.
        first = await self.person.session.send(
            "Runtime.evaluate", {"expression": "document.getElementById('file-input')"}
        )
        await evaluate(
            self.person.session, "window.first = document.getElementById('file-input'); undefined"
        )
        await self.person.press_at(await self.at("#document"))
        async with asyncio.timeout(10):
            while await evaluate(
                self.person.session, "document.getElementById('file-input') === first"
            ):
                await asyncio.sleep(0.02)
        await self.person.session.send(
            "DOM.setFileInputFiles",
            {"files": [str(document)], "objectId": first["result"]["objectId"]},
        )
        await asyncio.sleep(0.5)
        attached = "document.getElementById('document').files.length"
        self.assertEqual(await evaluate(self.session, attached), 0)
        self.assertEqual(await self.person.text("file-status"), "")

    async def says(self, element: str, words: str) -> None:
        """Wait until an element of the person's page says this."""
        async with asyncio.timeout(10):
            while words not in await self.person.text(element):
                await asyncio.sleep(0.02)

    async def test_a_dialog_of_the_remote_page_is_answered_on_the_persons_screen(self) -> None:
        await goto(self.session, self.site.page("dialogs.html"))
        await self.person.live()

        await self.person.press_at(await self.at("#confirm-button"))
        await self.person.shown("dialog-prompt")
        self.assertEqual(
            await self.person.text("dialog-message"),
            "Fixture confirm?",
        )
        await self.person.press_element("#dialog-cancel")

        await self.remote_text("#confirm-result", "dismissed")
        await self.person.hidden("dialog-prompt")

    async def test_done_with_a_note_ends_the_handoff_and_says_thank_you(self) -> None:
        await self.person.live()
        waiting = asyncio.create_task(self.desk.wait(self.handoff.id))

        await self.person.fill("#note", "Signed in, the code was 1234")
        await self.person.press_element("#done")

        finished = await asyncio.wait_for(waiting, WAIT_SECONDS)
        self.assertEqual((finished.status, finished.note), ("done", "Signed in, the code was 1234"))
        await self.person.shown("closed")
        self.assertEqual(await self.person.text("closed-title"), "Thank you")
        self.assertTrue(await self.person.is_hidden("open"))
        self.assertEqual(await self.person.state(), "Finished")

    async def test_i_could_not_do_it_ends_the_handoff_as_failed(self) -> None:
        await self.person.live()

        await self.person.press_element("#failed")

        finished = await asyncio.wait_for(self.desk.wait(self.handoff.id), WAIT_SECONDS)
        self.assertEqual(finished.status, "failed")
        await self.person.shown("closed")
        self.assertEqual(
            await self.person.text("closed-title"),
            "Noted",
        )


class DesktopTest(PageCase):
    screen = DESKTOP
    page_name = "events.html"

    async def test_the_text_box_is_folded_away_until_asked_for(self) -> None:
        await self.person.live()
        shown = "document.getElementById('type-text').checkVisibility()"
        self.assertIs(await self.person.value("document.getElementById('typing').open"), False)
        self.assertIs(await self.person.value(shown), False)

        await self.person.press_element("#typing summary")
        self.assertIs(await self.person.value(shown), True)

        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")
        await self.person.fill("#type-text", "from the box")
        await self.person.press_element("#type-form button")
        await self.remote_text("#field-value", "from the box")

    async def test_a_click_lands_where_the_pointer_is_at_any_pixel_density(self) -> None:
        await self.person.live()
        picture = await self.person.value(
            "[document.getElementById('view').width, devicePixelRatio,"
            " document.getElementById('view').getBoundingClientRect().width]"
        )
        # A 1280 pixel picture shown about 1070 wide on a screen with two pixels per unit.
        self.assertEqual(picture[:2], [1280, 2])
        self.assertLess(picture[2], 1100)

        await self.person.press_at(await self.at("#target"))

        await self.remote_text("#target-clicks", "1")
        landed = await evaluate(
            self.session, "(() => { const e = __events.find((e) => e.type === 'click');"
            " return [e.clientX, e.clientY, e.isTrusted]; })()"
        )
        expected = await centre(self.session, "#target")
        self.assertAlmostEqual(landed[0], expected[0], delta=1.5)
        self.assertAlmostEqual(landed[1], expected[1], delta=1.5)
        self.assertTrue(landed[2])

    async def test_a_double_click_and_a_right_click_are_passed_on(self) -> None:
        await self.person.live()
        at = await self.at("#target")

        await self.person.mouse("mouseMoved", at)
        for count in (1, 2):
            await self.person.mouse("mousePressed", at, button="left", buttons=1, clickCount=count)
            await self.person.mouse("mouseReleased", at, button="left", clickCount=count)
        await self.remote_text("#count-dblclick", "1")
        await asyncio.sleep(0.6)
        await self.person.mouse("mousePressed", at, button="right", buttons=2, clickCount=1)
        await self.person.mouse("mouseReleased", at, button="right", clickCount=1)

        await self.remote_text("#count-contextmenu", "1")

    async def test_the_keyboard_goes_to_the_remote_page_once_the_view_was_clicked(self) -> None:
        await self.person.live()
        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")
        framed = "document.getElementById('stage').classList.contains('focused')"
        self.assertTrue(await self.person.value(framed))

        await self.person.key("Shift", "ShiftLeft", 16, modifiers=8)
        await self.person.key("H", "KeyH", 72, text="H", modifiers=8)
        await self.person.key("i", "KeyI", 73, text="i")
        await self.remote_text("#field-value", "Hi")

        await self.person.key("Backspace", "Backspace", 8)
        await self.remote_text("#field-value", "H")
        typed = await evaluate(
            self.session,
            "__events.filter((e) => e.type === 'keydown').map((e) => [e.key, e.code, e.shiftKey])",
        )
        self.assertEqual(
            typed,
            [["Shift", "ShiftLeft", True], ["H", "KeyH", True], ["i", "KeyI", False],
             ["Backspace", "Backspace", False]],
        )
        # Nothing of it stays behind in the person's own page.
        self.assertEqual(await self.person.value("document.getElementById('capture').value"), "")

    async def test_select_all_is_translated_from_the_persons_shortcut(self) -> None:
        await self.person.live()
        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")
        await self.person.session.send("Input.insertText", {"text": "x"})
        await self.person.until("document.getElementById('capture').value === ''")
        await self.remote_text("#field-value", "x")
        await self.person.key("o", "KeyO", 79, text="o")
        await self.person.key("l", "KeyL", 76, text="l")
        await self.person.key("d", "KeyD", 68, text="d")
        await self.remote_text("#field-value", "xold")

        mac = "Mac" in await self.person.value("navigator.platform")
        shortcut = 4 if mac else 2
        await self.person.key("a", "KeyA", 65, modifiers=shortcut)
        await self.person.key("n", "KeyN", 78, text="n")

        await self.remote_text("#field-value", "n")

    async def test_pasted_text_goes_to_the_remote_page(self) -> None:
        await self.person.live()
        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")

        # What the browser hands the page when the person pastes.
        await self.person.value(
            "(() => { const data = new DataTransfer(); data.setData('text/plain', 'pasted ✓');"
            " const how = { clipboardData: data, bubbles: true, cancelable: true };"
            " document.activeElement.dispatchEvent(new ClipboardEvent('paste', how)); })()"
        )

        await self.remote_text("#field-value", "pasted ✓")

    async def test_text_composed_with_an_input_method_arrives_once_it_is_committed(self) -> None:
        await self.person.live()
        await self.person.press_at(await self.at("#field"))
        await eventually_focused(self, "field")

        await self.person.session.send(
            "Input.imeSetComposition", {"text": "にほ", "selectionStart": 2, "selectionEnd": 2}
        )
        await asyncio.sleep(0.2)
        self.assertEqual(await text_of(self.session, "#field-value"), "")
        await self.person.session.send("Input.insertText", {"text": "日本"})

        await self.remote_text("#field-value", "日本")

    async def test_the_wheel_over_the_view_scrolls_the_remote_page_not_the_persons(self) -> None:
        await goto(self.session, self.site.page("long.html"))
        await self.person.live()
        at = await self.person.on_screen((640, 300), self.viewport)
        before = await self.person.value("scrollY")
        await self.person.value(
            "addEventListener('wheel', (event) => { window.__turned = event.deltaY; }, true)"
        )

        await self.person.mouse("mouseMoved", at)
        await self.person.mouse("mouseWheel", at, deltaX=0, deltaY=400)

        # As far as the person's own browser says the wheel turned, no more and no less.
        turned = await self.person.until("window.__turned")
        await eventually_scrolled(self, round(turned))
        self.assertEqual(await self.person.value("scrollY"), before)

    async def test_the_address_and_title_of_the_remote_page_are_shown(self) -> None:
        await self.person.live()

        await self.person.until_text("page-title", "Fixture: Events")
        self.assertEqual(
            await self.person.text("page-url"),
            self.site.page("events.html"),
        )

        await goto(self.session, self.site.page("form.html"))

        await self.person.until_text("page-title", "Fixture: Form")


class PopupPageTest(PageCase):
    """A tab the remote page opens, as the person's own page shows it."""

    async def popup(self) -> Session:
        """A session of the test's own on the tab the remote page opened."""
        connection = self.chrome.connection
        for _ in range(250):
            targets = (await connection.send("Target.getTargets"))["targetInfos"]
            opened = [t for t in targets if t.get("openerId") == self.session.target_id]
            if opened:
                return await connection.attach(opened[0]["targetId"])
            await asyncio.sleep(0.02)
        self.fail("The remote page opened no tab.")

    async def test_a_popup_is_marked_as_one_until_it_closes(self) -> None:
        link = "document.getElementById('link-new-tab')"
        await evaluate(self.session, f"{link}.href = 'dialogs.html'")
        await self.person.live()
        await self.person.until_text("page-title", "Fixture: Index")
        self.assertTrue(await self.person.is_hidden("popup-badge"))

        await self.person.press_at(await self.at("#link-new-tab"))

        await self.person.shown("popup-badge")
        self.assertEqual(await self.person.text("popup-badge"), "Popup")
        await self.person.until_text("page-title", "Fixture: Dialogs")
        self.assertEqual(await self.person.text("page-url"), self.site.page("dialogs.html"))
        # The person works in the popup: its dialog comes up on their screen.
        popup = await self.popup()
        button = await centre(popup, "#confirm-button")
        await self.person.press_at(await self.person.on_screen(button, self.viewport))
        await self.person.shown("dialog-prompt")

        await self.chrome.connection.send("Target.closeTarget", {"targetId": popup.target_id})

        await self.person.hidden("popup-badge")
        await self.person.until_text("page-title", "Fixture: Index")
        # What the popup had asked went with it.
        await self.person.hidden("dialog-prompt")
        await self.person.press_at(await self.at("#change"))
        await self.remote_text("#message", "Clicked")


class StateTest(PageCase):
    async def test_a_second_window_is_told_the_request_is_open_elsewhere(self) -> None:
        await self.person.live()
        second_browser = await self.launch("second")
        second = await PersonPage.open(second_browser, self.desk.link(self.handoff), screen=PHONE)

        await second.until("document.getElementById('state').dataset.state === 'busy'")

        self.assertEqual(await second.state(), "Open elsewhere")
        self.assertIn("another window", await second.text("veil"))
        self.assertEqual(await self.person.state(), "Live")
        # It gets in by itself once the first window is closed.
        await self.persons_browser.close()
        await second.live()
        self.assertEqual(await second.value("window.__problems"), [])

    async def test_the_page_reconnects_by_itself_after_the_connection_drops(self) -> None:
        await self.person.live()

        await self.served.restart()

        await self.person.until("document.getElementById('state').dataset.state === 'reconnecting'")
        self.assertIn("Reconnecting", await self.person.text("veil"))
        await self.person.live()
        self.assertTrue(await self.person.is_hidden("veil"))
        await self.person.press_at(await self.at("#change"))
        await self.remote_text("#message", "Clicked")

    async def test_the_page_says_so_when_the_request_expires(self) -> None:
        await self.person.live()

        self.clock_offset = 1000

        await self.person.shown("closed")
        self.assertEqual(
            await self.person.text("closed-title"),
            "This request has expired",
        )
        self.assertEqual(self.handoff.status, "expired")

    async def test_the_page_says_so_when_the_browser_page_goes_away(self) -> None:
        await self.person.live()

        target = {"targetId": self.session.target_id}
        await self.chrome.connection.send("Target.closeTarget", target)

        await self.person.shown("closed")
        self.assertEqual(
            await self.person.text("closed-title"),
            "This request is closed",
        )

    async def test_a_link_that_has_ended_shows_a_plain_page(self) -> None:
        await self.desk.cancel(self.handoff.id)

        await goto(self.person.session, self.desk.link(self.handoff))

        self.assertEqual(await self.person.value("document.querySelector('h1').textContent"),
                         "This request was withdrawn")
        self.assertIsNone(await self.person.value("document.querySelector('script')"))


class QuestionPageTest(PageCase):
    kind = "decide"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # A second request that needs no browser, opened in the same person's browser.
        self.question = await self.desk.open(
            None, kind="decide", instructions="Which colour should the logo be?"
        )
        await goto(self.person.session, self.desk.link(self.question))

    async def test_a_question_shows_no_live_view_and_wants_an_answer(self) -> None:
        await self.person.until("document.getElementById('state').dataset.state === 'live'")
        self.assertEqual(await self.person.state(), "Connected")
        self.assertTrue(await self.person.is_hidden("live"))
        self.assertEqual(
            await self.person.value("document.querySelector('label[for=note]').textContent"),
            "Your answer",
        )

        await self.person.press_element("#done")
        await self.person.shown("finish-error")
        self.assertEqual(self.question.status, "active")

        await self.person.fill("#note", "Dark green")
        await self.person.press_element("#done")

        finished = await asyncio.wait_for(self.desk.wait(self.question.id), WAIT_SECONDS)
        self.assertEqual((finished.status, finished.note), ("done", "Dark green"))


async def eventually_focused(case: PageCase, element_id: str) -> None:
    for _ in range(250):
        if await evaluate(case.session, "document.activeElement.id") == element_id:
            return
        await asyncio.sleep(0.02)
    case.fail(f"#{element_id} did not get the focus in the remote page.")


async def eventually_scrolled(case: PageCase, expected: int) -> None:
    found = 0
    for _ in range(250):
        found = await evaluate(case.session, "Math.round(scrollY)")
        if abs(found - expected) <= 3:
            return
        await asyncio.sleep(0.02)
    case.assertAlmostEqual(found, expected, delta=3)


if __name__ == "__main__":
    unittest.main()
