"""How a handoff begins and ends, and that nothing of it outlives it."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Callable
from typing import Any
from unittest import mock

from fixture_site import FixtureSite
from test_handoff_support import (
    BrowserCase,
    HandoffCase,
    centre,
    evaluate,
    eventually,
    finish,
    goto,
    request,
    text_of,
)
from websockets.exceptions import InvalidStatus

from adam.chrome.cdp import TargetClosed
from adam.handoff import KINDS, Handoff, HandoffError, live
from adam.handoff.live import CLOSE_BUSY, CLOSE_ENDED, CLOSE_REPLACED


class AnsweringWithoutABrowserTest(HandoffCase):
    async def test_an_approval_shows_the_question_and_comes_back_approved(self) -> None:
        handoff = await self.desk.open(
            None, kind="approve", instructions="Buy 3 chairs for <b>€240</b>?"
        )
        link = self.desk.link(handoff)
        self.assertEqual(link, f"{self.served.url}/handoff/{handoff.id}")
        self.assertEqual(handoff.status, "waiting")

        page = await request(link)

        self.assertEqual(page.status, 200)
        self.assertIn("Buy 3 chairs for &lt;b&gt;€240&lt;/b&gt;?", page.text)
        self.assertIn('data-live="0"', page.text)
        self.assertIn(">Approve</button>", page.text)
        self.assertIn(">Decline</button>", page.text)

        waiting = asyncio.create_task(self.desk.wait(handoff.id))
        await asyncio.sleep(0.05)
        self.assertFalse(waiting.done())

        reply = await finish(link, "done", "  fine by me ")

        self.assertEqual((reply.status, reply.json), (200, {"status": "done"}))
        finished = await asyncio.wait_for(waiting, 2)
        self.assertIs(finished, handoff)
        self.assertEqual((handoff.status, handoff.note), ("done", "fine by me"))

    async def test_a_decision_needs_an_answer_and_returns_it_as_the_note(self) -> None:
        handoff = await self.desk.open(None, kind="decide", instructions="Red or blue?")
        link = self.desk.link(handoff)

        empty = await finish(link, "done", "   ")
        self.assertEqual(empty.status, 400)
        self.assertEqual(handoff.status, "waiting")

        await finish(link, "done", "Blue")

        self.assertEqual((await self.desk.wait(handoff.id)).note, "Blue")

    async def test_declining_comes_back_as_failed(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="Pay the invoice?")

        await finish(self.desk.link(handoff), "failed", "too expensive")

        finished = await self.desk.wait(handoff.id)
        self.assertEqual((finished.status, finished.note), ("failed", "too expensive"))

    async def test_an_answer_that_is_neither_done_nor_failed_is_refused(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="Anything")
        link = self.desk.link(handoff)

        for body in (b'{"outcome": "maybe"}', b"not json", b"[]", b'{"outcome":"done","note":5}'):
            reply = await request(f"{link}/finish", method="POST", body=body)
            self.assertEqual(reply.status, 400, body)

        self.assertEqual(handoff.status, "waiting")

    async def test_a_very_long_note_is_cut(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="Anything")

        await finish(self.desk.link(handoff), "done", "n" * 10_000)

        self.assertEqual(len(handoff.note), 4000)

    async def test_the_person_is_connected_while_they_look_and_told_when_it_ends(self) -> None:
        handoff = await self.desk.open(None, kind="decide", instructions="Red or blue?")
        person = await self.arrive(handoff)

        hello = await person.notice("hello")
        self.assertFalse(hello["live"])
        self.assertGreater(hello["expires_in"], 890)
        self.assertEqual(handoff.status, "active")

        await finish(self.desk.link(handoff), "done", "Red")

        self.assertEqual((await person.notice("end"))["status"], "done")
        self.assertEqual(await person.closed(), CLOSE_ENDED)

    async def test_every_kind_can_be_opened_and_no_other(self) -> None:
        for kind in KINDS:
            handoff = await self.desk.open(None, kind=kind, instructions="x")
            self.assertEqual((await request(self.desk.link(handoff))).status, 200, kind)

        with self.assertRaises(ValueError):
            await self.desk.open(None, kind="chat", instructions="x")
        with self.assertRaises(ValueError):
            await self.desk.open(None, kind="other", instructions="x", timeout_s=0)

    async def test_waiting_for_or_cancelling_an_unknown_handoff_is_an_error(self) -> None:
        with self.assertRaises(LookupError):
            await self.desk.wait("no-such-id")
        with self.assertRaises(LookupError):
            await self.desk.cancel("no-such-id")
        self.assertIsNone(self.desk.get("no-such-id"))


class EndingTest(HandoffCase):
    async def test_a_request_nobody_finishes_expires(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x", timeout_s=0.3)
        person = await self.arrive(handoff)

        finished = await asyncio.wait_for(self.desk.wait(handoff.id), 3)

        self.assertEqual(finished.status, "expired")
        self.assertEqual((await person.notice("end"))["status"], "expired")
        self.assertEqual(await person.closed(), CLOSE_ENDED)
        self.assertEqual((await request(self.desk.link(handoff))).status, 410)
        self.assertEqual((await finish(self.desk.link(handoff), "done")).status, 410)
        self.assertEqual(handoff.status, "expired")

    async def test_expiry_follows_the_desks_clock(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x", timeout_s=900)
        self.assertEqual(handoff.expires_at - handoff.created_at, 900)

        self.clock_offset = 901

        # Refused at once, even before the desk has noticed the time by itself.
        self.assertEqual((await request(self.desk.link(handoff))).status, 410)
        self.assertEqual((await self.desk.wait(handoff.id)).status, "expired")

    async def test_cancelling_ends_it_for_the_person_and_for_whoever_waits(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        person = await self.arrive(handoff)
        waiting = asyncio.create_task(self.desk.wait(handoff.id))

        await self.desk.cancel(handoff.id)

        self.assertEqual((await asyncio.wait_for(waiting, 2)).status, "cancelled")
        self.assertEqual((await person.notice("end"))["status"], "cancelled")
        self.assertEqual(self.desk.get(handoff.id), handoff)

    async def test_what_has_ended_stays_as_it_ended(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        await finish(self.desk.link(handoff), "done", "yes")

        await self.desk.cancel(handoff.id)
        late = await finish(self.desk.link(handoff), "failed", "no")

        self.assertEqual(late.status, 410)
        self.assertEqual((handoff.status, handoff.note), ("done", "yes"))

    async def test_a_link_opened_after_the_end_says_so(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        await finish(self.desk.link(handoff), "done")

        page = await request(self.desk.link(handoff))
        late = await self.arrive(handoff)

        self.assertEqual(page.status, 410)
        self.assertIn("finished", page.text)
        self.assertEqual((await late.notice("end"))["status"], "done")
        self.assertEqual(await late.closed(), CLOSE_ENDED)

    async def test_a_finished_request_is_forgotten_after_an_hour(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        await finish(self.desk.link(handoff), "done")

        self.clock_offset = 3700
        await self.desk.open(None, kind="approve", instructions="next")

        self.assertIsNone(self.desk.get(handoff.id))
        self.assertEqual((await request(self.desk.link(handoff))).status, 404)

    async def test_closing_the_desk_withdraws_what_is_open(self) -> None:
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        person = await self.arrive(handoff)

        await self.desk.close()

        self.assertEqual(handoff.status, "cancelled")
        self.assertEqual(await person.closed(), CLOSE_ENDED)


class NotifyingTest(HandoffCase):
    async def asyncSetUp(self) -> None:
        self.told: list[tuple[Handoff, str]] = []
        self.notify = self.tell
        self.fail_to_tell = False
        await super().asyncSetUp()

    async def tell(self, handoff: Handoff, link: str) -> None:
        if self.fail_to_tell:
            raise ConnectionError("The messenger is down.")
        self.told.append((handoff, link))

    async def test_the_person_is_sent_the_link_when_a_request_opens(self) -> None:
        handoff = await self.desk.open(None, kind="decide", instructions="Red or blue?")

        self.assertEqual(self.told, [(handoff, self.desk.link(handoff))])

    async def test_a_request_nobody_could_be_told_about_is_not_kept(self) -> None:
        self.fail_to_tell = True
        opened: list[str] = []

        def remember_id(length: int) -> str:
            opened.append("i" * 43)
            return opened[-1]

        with mock.patch("secrets.token_urlsafe", side_effect=remember_id):
            with self.assertRaises(ConnectionError):
                await self.desk.open(None, kind="decide", instructions="Red or blue?")

        self.assertEqual(len(opened), 1)
        self.assertIsNone(self.desk.get(opened[0]))
        self.assertEqual((await request(f"{self.served.url}/handoff/{opened[0]}")).status, 404)


class StuckPage:
    """Stands in for the session of a page, and for its connection.

    It answers every command with nothing, except that the first one waits
    for as long as `stuck` is set, or fails with `broken`.
    """

    session_id = "session-of-a-stuck-page"
    target_id = "target-of-a-stuck-page"
    closed = False

    def __init__(self) -> None:
        self.connection = self
        self.stuck = False
        self.broken: Exception | None = None
        self.reached = asyncio.Event()
        self.listening = 0
        self.watches: list[asyncio.Future[dict[str, Any]]] = []

    def subscribe(self, handler: Callable[..., None]) -> Callable[[], None]:
        self.listening += 1
        stopped = False

        def unsubscribe() -> None:
            nonlocal stopped
            self.listening -= 0 if stopped else 1
            stopped = True

        return unsubscribe

    def expect(self, method: str, **options: Any) -> asyncio.Future[dict[str, Any]]:
        self.watches.append(asyncio.get_running_loop().create_future())
        return self.watches[-1]

    async def send(
        self, method: str, params: dict[str, Any] | None = None, **options: Any
    ) -> dict[str, Any]:
        self.reached.set()
        if self.broken is not None:
            problem, self.broken = self.broken, None
            raise problem
        if self.stuck:
            self.stuck = False
            await asyncio.Event().wait()
        return {}

    @property
    def held(self) -> int:
        """How much is still listening to this page."""
        return self.listening + sum(not watch.done() for watch in self.watches)


class InterruptedOpeningTest(HandoffCase):
    """However `open` ends, the page is free again and nothing keeps listening to it."""

    async def asyncSetUp(self) -> None:
        self.cancel_while_telling = False
        self.notify = self.tell
        await super().asyncSetUp()
        self.page: Any = StuckPage()

    async def tell(self, handoff: Handoff, link: str) -> None:
        if self.cancel_while_telling:
            self.cancel_while_telling = False
            await asyncio.Event().wait()

    async def test_a_cancelled_open_leaves_the_page_free_for_the_next_one(self) -> None:
        self.page.stuck = True
        opening = asyncio.create_task(
            self.desk.open(self.page, kind="authenticate", instructions="Sign in.")
        )
        await asyncio.wait_for(self.page.reached.wait(), 2)

        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)

        self.assertTrue(opening.cancelled())
        self.assertEqual(self.page.held, 0)
        again = await asyncio.wait_for(
            self.desk.open(self.page, kind="authenticate", instructions="Sign in."), 2
        )
        self.assertEqual(again.status, "waiting")

    async def test_an_open_that_fails_unexpectedly_leaves_the_page_free(self) -> None:
        self.page.broken = RuntimeError("Something nobody planned for.")

        with self.assertRaises(RuntimeError):
            await self.desk.open(self.page, kind="authenticate", instructions="Sign in.")

        self.assertEqual(self.page.held, 0)
        again = await self.desk.open(self.page, kind="authenticate", instructions="Sign in.")
        self.assertEqual(again.status, "waiting")

    async def test_an_open_cancelled_while_the_person_is_told_leaves_the_page_free(self) -> None:
        self.cancel_while_telling = True
        opening = asyncio.create_task(
            self.desk.open(self.page, kind="authenticate", instructions="Sign in.")
        )
        await asyncio.wait_for(self.page.reached.wait(), 2)
        await asyncio.sleep(0.05)

        opening.cancel()
        await asyncio.gather(opening, return_exceptions=True)

        self.assertTrue(opening.cancelled())
        self.assertEqual(self.page.held, 0)
        again = await self.desk.open(self.page, kind="authenticate", instructions="Sign in.")
        self.assertEqual(again.status, "waiting")

    async def test_a_page_stays_taken_while_its_handoff_is_open(self) -> None:
        await self.desk.open(self.page, kind="authenticate", instructions="Sign in.")

        with self.assertRaises(HandoffError):
            await self.desk.open(self.page, kind="authenticate", instructions="Again.")


class OnePersonAtATimeTest(HandoffCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.handoff = await self.desk.open(None, kind="approve", instructions="x")

    async def test_a_second_viewer_is_refused_while_the_first_is_there(self) -> None:
        first = await self.arrive(self.handoff, client="tab-1")
        await first.notice("hello")

        second = await self.arrive(self.handoff, client="tab-2")

        await second.notice("busy")
        self.assertEqual(await second.closed(), CLOSE_BUSY)
        self.assertEqual(self.handoff.status, "active")
        # The first one is not disturbed.
        await first.send({"t": "hb"})
        self.assertIsNone(first.close_code)

    async def test_the_seat_is_free_again_once_the_first_has_left(self) -> None:
        first = await self.arrive(self.handoff, client="tab-1")
        await first.notice("hello")
        await first.leave()
        await eventually(lambda: self.handoff.status == "waiting")

        second = await self.arrive(self.handoff, client="tab-2")

        await second.notice("hello")
        self.assertEqual(self.handoff.status, "active")

    async def test_the_same_tab_reconnecting_takes_over_its_own_old_connection(self) -> None:
        old = await self.arrive(self.handoff, client="tab-1")
        await old.notice("hello")

        new = await self.arrive(self.handoff, client="tab-1")

        await new.notice("hello")
        self.assertEqual(await old.closed(), CLOSE_REPLACED)
        self.assertEqual(self.handoff.status, "active")

    async def test_a_viewer_that_fell_silent_gives_way_to_a_new_one(self) -> None:
        with mock.patch.object(live, "VIEWER_STALE_SECONDS", 0.2):
            silent = await self.arrive(self.handoff, client="tab-1")
            await silent.notice("hello")
            await asyncio.sleep(0.3)

            new = await self.arrive(self.handoff, client="tab-2")

            await new.notice("hello")
        self.assertEqual(await silent.closed(), CLOSE_REPLACED)

    async def test_a_viewer_that_keeps_sending_heartbeats_keeps_the_seat(self) -> None:
        with mock.patch.object(live, "VIEWER_STALE_SECONDS", 0.3):
            first = await self.arrive(self.handoff, client="tab-1")
            for _ in range(4):
                await asyncio.sleep(0.1)
                await first.send({"t": "hb"})

            second = await self.arrive(self.handoff, client="tab-2")

            await second.notice("busy")


class BrowserLifecycleTest(BrowserCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.site = FixtureSite()
        self.site.__enter__()
        self.addCleanup(self.site.__exit__, None, None, None)
        await goto(self.session, self.site.page("events.html"))
        self.handoff = await self.desk.open(
            self.session, kind="captcha", instructions="Please pass the check."
        )
        self.link = self.desk.link(self.handoff)

    async def filming(self, *, stopped: bool = False) -> bool:
        """Whether the browser is still sending pictures of the page.

        `stopped`: filming should just have ended. Chrome (159) may still send
        one picture then, a few milliseconds after it has answered.
        """
        if stopped:
            await asyncio.sleep(0.2)
        seen: list[str] = []
        stop = self.session.subscribe(lambda method, _: seen.append(method))
        try:
            await evaluate(self.session, "document.body.append('changed')")
            await asyncio.sleep(0.4)
        finally:
            stop()
        return "Page.screencastFrame" in seen

    async def intercepting_file_choosers(self) -> bool:
        """Whether a click on a file input is still caught instead of opening a dialog."""
        await evaluate(
            self.session,
            "document.body.insertAdjacentHTML('afterbegin', '<input type=file id=probe>')",
        )
        caught = self.session.expect("Page.fileChooserOpened", timeout=0.5)
        # A file chooser only opens for something the user did, so this counts as that.
        await self.session.send(
            "Runtime.evaluate",
            {"expression": "document.getElementById('probe').click()", "userGesture": True},
        )
        try:
            await caught
        except TimeoutError:
            return False
        return True

    async def test_done_returns_the_note_and_gives_the_page_back(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        self.assertTrue(await self.filming())
        self.assertTrue(await self.intercepting_file_choosers())
        waiting = asyncio.create_task(self.desk.wait(self.handoff.id))

        reply = await finish(self.link, "done", "Signed in as sam")

        self.assertEqual(reply.status, 200)
        finished = await asyncio.wait_for(waiting, 3)
        self.assertEqual((finished.status, finished.note), ("done", "Signed in as sam"))
        self.assertEqual((await person.notice("end"))["status"], "done")
        self.assertEqual(await person.closed(), CLOSE_ENDED)
        self.assertFalse(await self.filming(stopped=True))
        # File choosers stay caught. The agent's driver wants them caught too,
        # so that none ever opens as a system dialog on the machine.
        self.assertTrue(await self.intercepting_file_choosers())
        self.assertEqual((await request(self.link)).status, 410)
        # The page is the agent's again and still works.
        self.assertEqual(await text_of(self.session, "#title"), "Events")

    async def test_the_page_is_not_filmed_until_someone_is_watching(self) -> None:
        self.assertFalse(await self.filming())

        person = await self.arrive(self.handoff)
        await person.frame()

        self.assertTrue(await self.filming())

    async def test_closing_the_tab_stops_the_filming_and_coming_back_resumes_it(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.leave()

        await eventually(lambda: self.handoff.status == "waiting")
        self.assertFalse(await self.filming(stopped=True))

        back = await self.arrive(self.handoff)
        header, _ = await back.frame()

        self.assertEqual(self.handoff.status, "active")
        self.assertEqual(header["w"], 1280)
        await back.click(*await centre(self.session, "#target"))
        await eventually_count(self, "#target-clicks", "1")

    async def test_a_button_held_when_the_person_vanishes_is_released(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        x, y = await centre(self.session, "#target")
        shift = {"t": "key", "key": "Shift", "code": "ShiftLeft", "keyCode": 16}
        await person.send({"t": "mouse", "a": "move", "x": x, "y": y, "mods": 0})
        await person.send({"t": "mouse", "a": "down", "x": x, "y": y, "button": "left", "count": 1})
        await person.send({**shift, "a": "down"})
        await eventually_count(self, "#count-keydown", "1")

        await person.leave()

        await eventually_count(self, "#count-mouseup", "1")
        await eventually_count(self, "#count-keyup", "1")

    async def test_expiry_while_someone_is_watching_releases_the_page(self) -> None:
        await self.desk.cancel(self.handoff.id)
        handoff = await self.desk.open(
            self.session, kind="captcha", instructions="Quick.", timeout_s=0.6
        )
        person = await self.arrive(handoff)
        await person.frame()

        finished = await asyncio.wait_for(self.desk.wait(handoff.id), 4)

        self.assertEqual(finished.status, "expired")
        self.assertEqual(await person.closed(), CLOSE_ENDED)
        self.assertFalse(await self.filming(stopped=True))
        self.assertTrue(await self.intercepting_file_choosers())

    async def test_cancelling_while_someone_is_watching_releases_the_page(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await self.desk.cancel(self.handoff.id)

        self.assertEqual(self.handoff.status, "cancelled")
        self.assertEqual(await person.closed(), CLOSE_ENDED)
        self.assertFalse(await self.filming(stopped=True))

    async def test_the_browser_tab_closing_ends_the_handoff_as_failed(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        target = {"targetId": self.session.target_id}
        await self.chrome.connection.send("Target.closeTarget", target)

        finished = await asyncio.wait_for(self.desk.wait(self.handoff.id), 4)
        self.assertEqual(finished.status, "failed")
        self.assertIn("closed", finished.note)
        self.assertEqual((await person.notice("end"))["status"], "failed")
        self.assertEqual(await person.closed(), CLOSE_ENDED)

    async def test_the_browser_quitting_ends_the_handoff_as_failed(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await self.chrome.close()

        finished = await asyncio.wait_for(self.desk.wait(self.handoff.id), 4)
        self.assertEqual(finished.status, "failed")
        self.assertEqual(await person.closed(), CLOSE_ENDED)

    async def test_the_page_crashing_ends_the_handoff_as_failed(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        with self.assertRaises(TargetClosed):
            await self.session.send("Page.crash", timeout=4)

        finished = await asyncio.wait_for(self.desk.wait(self.handoff.id), 4)
        self.assertEqual((finished.status, finished.note), ("failed", "The browser page crashed."))

    async def test_the_agents_own_page_events_keep_coming_after_the_handoff(self) -> None:
        # The agent's driver listens on this session too; `goto` switched the events on.
        person = await self.arrive(self.handoff)
        await person.frame()
        await finish(self.link, "done")
        await self.desk.wait(self.handoff.id)

        navigated = self.session.expect("Page.frameNavigated", timeout=3)
        await self.session.send("Page.navigate", {"url": self.site.page("index.html")})

        self.assertEqual((await navigated)["frame"]["url"], self.site.page("index.html"))

    async def test_a_page_cannot_be_handed_over_twice_at_once(self) -> None:
        with self.assertRaises(HandoffError):
            await self.desk.open(self.session, kind="other", instructions="Again")

        await self.desk.cancel(self.handoff.id)
        again = await self.desk.open(self.session, kind="other", instructions="Again")
        self.assertEqual(again.status, "waiting")

    async def test_a_page_that_is_already_gone_cannot_be_handed_over(self) -> None:
        await self.desk.cancel(self.handoff.id)
        await self.chrome.close()

        with self.assertRaises(HandoffError):
            await self.desk.open(self.session, kind="other", instructions="Too late")

    async def test_a_refused_viewer_does_not_disturb_the_one_who_is_working(self) -> None:
        first = await self.arrive(self.handoff, client="tab-1")
        await first.frame()

        second = await self.arrive(self.handoff, client="tab-2")
        self.assertEqual(await second.closed(), CLOSE_BUSY)

        self.assertTrue(await self.filming())
        await first.click(*await centre(self.session, "#target"))
        await eventually_count(self, "#target-clicks", "1")

    async def test_a_viewer_from_another_site_is_turned_away_before_anything_starts(self) -> None:
        with self.assertRaises(InvalidStatus):
            await self.arrive(self.handoff, origin="http://evil.example")

        self.assertEqual(self.handoff.status, "waiting")
        self.assertFalse(await self.filming())


async def eventually_count(case: BrowserLifecycleTest, selector: str, expected: str) -> None:
    found = ""
    for _ in range(200):
        found = await text_of(case.session, selector)
        if found == expected:
            return
        await asyncio.sleep(0.02)
    case.assertEqual(found, expected)


if __name__ == "__main__":
    unittest.main()
