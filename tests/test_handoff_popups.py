"""Tabs and windows the handed-over page opens: the person follows them and comes back."""

from __future__ import annotations

import asyncio
import unittest
from typing import Any

from test_handoff import ADD_FILE_INPUT, ATTACHED, LiveCase, click, eventually_text
from test_handoff_support import Person, centre, evaluate, eventually, finish, text_of

from adam.chrome.cdp import Session
from adam.handoff.live import CLOSE_ENDED

OPEN_WINDOW_ON_CLICK = """document.getElementById('change').addEventListener('click', () => {
  window.open('dialogs.html', 'sign-in', 'width=520,height=640');
})"""


class PopupCase(LiveCase):
    """A handed-over index page, whose `#link-new-tab` opens another page in a new tab."""

    async def popups(self) -> list[dict[str, Any]]:
        """The tabs that were opened from another tab."""
        found = await self.chrome.connection.send("Target.getTargets")
        return [
            target
            for target in found["targetInfos"]
            if target["type"] == "page" and target.get("openerId")
        ]

    async def popup(self, opener: Session | None = None) -> Session:
        """A session of the test's own on the tab that `opener` opened, once it is there."""
        opened_by = (opener or self.session).target_id

        async def opened() -> dict[str, Any] | None:
            popups = [popup for popup in await self.popups() if popup["openerId"] == opened_by]
            return popups[0] if popups else None

        target = await eventually_async(opened)
        session = await self.chrome.connection.attach(target["targetId"])
        await eventually_async(lambda: self.loaded(session))
        return session

    async def loaded(self, session: Session) -> bool:
        ready = "document.readyState === 'complete' && location.href !== 'about:blank'"
        return await evaluate(session, ready)

    async def open_tab(self, person: Person, page: str = "article.html") -> Session:
        """The person clicks the link that opens `page` in a new tab."""
        await evaluate(self.session, f"document.getElementById('link-new-tab').href = {page!r}")
        await person.click(*await centre(self.session, "#link-new-tab"))
        return await self.popup()

    async def close(self, popup: Session) -> None:
        await self.chrome.connection.send("Target.closeTarget", {"targetId": popup.target_id})

    def tabs(self, person: Person) -> list[bool]:
        """Every change of tab the person was told of: whether it was to a popup."""
        return [notice["popup"] for notice in person.notices if notice["t"] == "tab"]

    def place(self, person: Person) -> str:
        """The title of the page the person was last told they are on."""
        pages = [notice for notice in person.notices if notice["t"] == "page"]
        return pages[-1]["title"] if pages else ""


class FollowingTest(PopupCase):
    async def test_the_first_page_is_not_called_a_popup(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        self.assertEqual(self.tabs(person), [False])

    async def test_a_tab_the_page_opens_is_shown_instead_and_named_as_a_popup(self) -> None:
        person = await self.arrive(self.handoff)
        first, _ = await person.frame()

        popup = await self.open_tab(person)

        await eventually(lambda: self.tabs(person) == [False, True])
        await eventually(lambda: self.place(person) == "Fixture: Article")
        where = [notice for notice in person.notices if notice["t"] == "page"][-1]
        self.assertEqual(where["url"], self.site.page("article.html"))
        # The first tab is in the background and sends nothing: these are the popup's.
        header, picture = await person.frame(after=first["seq"])
        self.assertEqual(header["w"], await evaluate(popup, "innerWidth"))
        self.assertGreater(len(picture), 1000)

    async def test_the_persons_input_goes_to_the_popup(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person, "form.html")
        await eventually(lambda: self.place(person) == "Fixture: Form")

        await person.click(*await centre(popup, "#name"))
        await person.send({"t": "text", "text": "typed into the popup"})

        await eventually_async(lambda: has_text(popup, "#live-name", "typed into the popup"))
        self.assertEqual(await text_of(self.session, "#click-count"), "0")

    async def test_closing_the_popup_brings_the_first_page_back(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person)
        await eventually(lambda: self.place(person) == "Fixture: Article")
        seen = (await person.frame())[0]["seq"]

        await self.close(popup)

        await eventually(lambda: self.tabs(person) == [False, True, False])
        await eventually(lambda: self.place(person) == "Fixture: Index")
        await person.frame(after=seen)
        await person.click(*await centre(self.session, "#change"))
        await eventually_text(self, "#message", "Clicked")
        self.assertEqual(self.handoff.status, "active")

    async def test_a_popup_that_closes_itself_brings_the_first_page_back(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person)
        await eventually(lambda: self.tabs(person) == [False, True])

        # What a sign-in window does when it is finished.
        await popup.send("Runtime.evaluate", {"expression": "window.close()"})

        await eventually(lambda: self.tabs(person) == [False, True, False])
        await eventually(lambda: self.place(person) == "Fixture: Index")

    async def test_a_window_opened_by_script_is_followed_like_a_tab(self) -> None:
        await evaluate(self.session, OPEN_WINDOW_ON_CLICK)
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#change"))
        popup = await self.popup()

        await eventually(lambda: self.tabs(person) == [False, True])
        await eventually(lambda: self.place(person) == "Fixture: Dialogs")
        await person.click(*await centre(popup, "#alert-button"))
        self.assertEqual((await person.notice("dialog"))["message"], "Fixture alert")

    async def test_a_tab_opened_from_a_popup_is_followed_and_closing_it_goes_one_back(
        self,
    ) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        first = await self.open_tab(person, "index.html?popup")
        await eventually(lambda: self.tabs(person) == [False, True])

        await person.click(*await centre(first, "#link-new-tab"))
        second = await self.popup(first)

        await eventually(lambda: self.tabs(person) == [False, True, True])
        await eventually(lambda: self.place(person) == "Fixture: Article")
        await self.close(second)
        await eventually(lambda: self.tabs(person) == [False, True, True, True])
        await eventually(lambda: self.place(person) == "Fixture: Index")
        # Back in the first popup, not in the page everything started from.
        await person.click(*await centre(first, "#change"))
        await eventually_async(lambda: has_text(first, "#message", "Clicked"))
        self.assertEqual(await text_of(self.session, "#message"), "Not clicked yet")

    async def test_someone_arriving_while_a_popup_is_open_is_shown_the_popup(self) -> None:
        first = await self.arrive(self.handoff)
        await first.frame()
        await self.open_tab(first)
        await eventually(lambda: self.tabs(first) == [False, True])
        await first.leave()
        await eventually(lambda: self.handoff.status == "waiting")

        back = await self.arrive(self.handoff)

        await back.frame()
        self.assertEqual(self.tabs(back), [True])
        await eventually(lambda: self.place(back) == "Fixture: Article")

    async def test_a_popup_opened_while_nobody_watched_is_shown_to_who_comes(self) -> None:
        await evaluate(self.session, "document.getElementById('link-new-tab').href = 'form.html'")
        await click(self.session, *await centre(self.session, "#link-new-tab"))
        popup = await self.popup()

        person = await self.arrive(self.handoff)

        # At once, or a moment later if the desk was still taking the new tab up.
        await eventually(lambda: self.tabs(person)[-1:] == [True])
        await eventually(lambda: self.place(person) == "Fixture: Form")
        await person.click(*await centre(popup, "#name"))
        await person.send({"t": "text", "text": "hello"})
        await eventually_async(lambda: has_text(popup, "#live-name", "hello"))

    async def test_a_popup_that_was_already_open_when_the_handoff_began_is_followed(self) -> None:
        await self.desk.cancel(self.handoff.id)
        await click(self.session, *await centre(self.session, "#link-new-tab"))
        await self.popup()

        handoff = await self.desk.open(self.session, kind="authenticate", instructions="Sign in.")
        person = await self.arrive(handoff)

        await person.frame()
        self.assertEqual(self.tabs(person), [True])
        await eventually(lambda: self.place(person) == "Fixture: Article")

    async def test_a_tab_that_another_page_opened_is_not_followed(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await self.chrome.connection.send("Target.createTarget", {"url": "about:blank"})
        await asyncio.sleep(0.5)

        self.assertEqual(self.tabs(person), [False])


class PopupPromptsTest(PopupCase):
    """Dialogs and file choosers of a popup reach the person like those of the first page."""

    async def test_a_dialog_in_the_popup_is_answered_by_the_person(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person, "dialogs.html")
        await eventually(lambda: self.place(person) == "Fixture: Dialogs")

        await person.click(*await centre(popup, "#prompt-button"))

        asked = await person.notice("dialog")
        self.assertEqual((asked["kind"], asked["message"]), ("prompt", "Fixture prompt"))
        await person.send({"t": "dialog", "accept": True, "text": "from the person"})
        await eventually_async(lambda: has_text(popup, "#prompt-result", "answer: from the person"))

    async def test_a_file_chosen_in_the_popup_is_attached_there_and_kept_for_it(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person, "form.html")
        await eventually(lambda: self.place(person) == "Fixture: Form")
        await evaluate(popup, ADD_FILE_INPUT % "false")

        await person.click(*await centre(popup, "#document"))
        await person.notice("file")
        reply = await self.upload("id.txt", b"identity")

        self.assertEqual((reply.status, reply.json), (200, {"attached": 1}))
        attached = await evaluate(popup, ATTACHED)
        self.assertEqual((attached["names"], attached["texts"]), (["id.txt"], ["identity"]))
        # It outlives the handoff for as long as the popup's page is there to send it.
        await finish(self.link, "done")
        await asyncio.sleep(0.7)
        self.assertEqual(self.uploaded_files(), ["id.txt"])
        self.assertEqual((await evaluate(popup, ATTACHED))["texts"], ["identity"])
        await self.close(popup)
        await eventually(lambda: self.uploaded_files() == [])

    async def test_a_dialog_of_the_first_page_waits_until_the_popup_is_closed(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person)
        await eventually(lambda: self.tabs(person) == [False, True])
        await self.session.send(
            "Runtime.evaluate",
            {"expression": "setTimeout(() => { document.title = 'ok: ' + confirm('Go on?'); }, 0)"},
        )
        await asyncio.sleep(0.4)
        self.assertEqual([notice for notice in person.notices if notice["t"] == "dialog"], [])

        await self.close(popup)

        self.assertEqual((await person.notice("dialog"))["message"], "Go on?")
        await person.send({"t": "dialog", "accept": True})
        await eventually_async(lambda: self.titled("ok: true"))

    async def titled(self, expected: str) -> bool:
        return await evaluate(self.session, "document.title") == expected


class PopupEndingTest(PopupCase):
    async def chooser_caught(self, session: Session) -> bool:
        """Whether a click on a file input in this tab is still intercepted."""
        await session.send("Page.enable")
        await evaluate(
            session, "document.body.insertAdjacentHTML('afterbegin', '<input type=file id=probe>')"
        )
        caught = session.expect("Page.fileChooserOpened", timeout=0.5)
        await session.send(
            "Runtime.evaluate",
            {"expression": "document.getElementById('probe').click()", "userGesture": True},
        )
        try:
            await caught
        except TimeoutError:
            return False
        return True

    async def test_a_popup_still_open_at_the_end_is_left_open_and_given_back(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person)
        await eventually(lambda: self.tabs(person) == [False, True])
        await person.frame()

        await finish(self.link, "done")

        self.assertEqual(await person.closed(), CLOSE_ENDED)
        self.assertEqual([target["targetId"] for target in await self.popups()], [popup.target_id])
        self.assertEqual(await evaluate(popup, "document.title"), "Fixture: Article")
        # Nothing of the handoff is left switched on in either tab, but for the
        # catching of file choosers in the agent's own, which its driver wants.
        frames: list[str] = []
        stop = self.chrome.connection.subscribe(
            lambda method, _params, _session: frames.append(method)
        )
        await evaluate(popup, "document.body.append('changed')")
        await asyncio.sleep(0.4)
        stop()
        self.assertNotIn("Page.screencastFrame", frames)
        self.assertFalse(await self.chooser_caught(popup))
        self.assertTrue(await self.chooser_caught(self.session))

    async def test_a_dialog_left_open_in_a_popup_is_dismissed_at_the_end(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        popup = await self.open_tab(person, "dialogs.html")
        await eventually(lambda: self.place(person) == "Fixture: Dialogs")
        await person.click(*await centre(popup, "#confirm-button"))
        await person.notice("dialog")

        await self.desk.cancel(self.handoff.id)

        await eventually_async(lambda: has_text(popup, "#confirm-result", "dismissed"))

    async def test_the_first_page_closing_ends_the_handoff_even_with_a_popup_open(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await self.open_tab(person)
        await eventually(lambda: self.tabs(person) == [False, True])

        target = {"targetId": self.session.target_id}
        await self.chrome.connection.send("Target.closeTarget", target)

        finished = await asyncio.wait_for(self.desk.wait(self.handoff.id), 4)
        self.assertEqual(finished.status, "failed")

    async def test_the_page_can_be_handed_over_again_with_the_old_popup_still_open(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await self.open_tab(person)
        await eventually(lambda: self.tabs(person) == [False, True])
        await finish(self.link, "done")
        await person.closed()

        again = await self.desk.open(self.session, kind="authenticate", instructions="Once more.")
        back = await self.arrive(again)

        await back.frame()
        self.assertEqual(self.tabs(back), [True])


async def has_text(session: Session, selector: str, expected: str) -> bool:
    return await text_of(session, selector) == expected


async def eventually_async(check: Any, *, seconds: float = 8.0) -> Any:
    """Wait until the coroutine `check()` gives something truthy and return it."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        found = await check()
        if found:
            return found
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"Not within {seconds:g} seconds: {check}")
        await asyncio.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
