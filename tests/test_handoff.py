"""A person takes over a real browser page through the handoff desk, end to end."""

from __future__ import annotations

import asyncio
import http.client
import json
import sys
import time
import unittest
from typing import Any
from unittest import mock
from urllib.parse import quote, urlsplit

from fixture_site import FixtureSite
from test_chrome_frames import FrameSite
from test_handoff_support import (
    BrowserCase,
    Person,
    centre,
    evaluate,
    eventually,
    finish,
    goto,
    jpeg_size,
    request,
    text_of,
)

from adam.chrome.browser import page_for
from adam.chrome.cdp import CDPError, Session
from adam.handoff import live
from adam.handoff.lists import press_in_list
from adam.handoff.uploads import UPLOAD_KEEP_SECONDS, UPLOAD_LIMIT_BYTES, UPLOAD_LIMIT_FILES

ADD_FILE_INPUT = """(() => {
  const input = document.createElement('input');
  input.type = 'file';
  input.id = 'document';
  input.name = 'document';
  if (%s) input.multiple = true;
  document.getElementById('form').prepend(input);
})()"""
ATTACHED = """(async () => {
  const files = Array.from(document.getElementById('document').files);
  const form = new FormData(document.getElementById('form'));
  return {
    names: files.map((file) => file.name),
    texts: await Promise.all(files.map((file) => file.text())),
    inForm: form.getAll('document').map((file) => file.name),
  };
})()"""
# A site that reads the chosen file when the form is sent, as an upload does, and
# sends what it read along; the form itself only carries the file's name.
READ_FILE_ON_SUBMIT = """(() => {
  const form = document.getElementById('form');
  const content = document.createElement('input');
  content.type = 'hidden';
  content.name = 'document-content';
  form.append(content);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    content.value = await document.getElementById('document').files[0].text();
    // The form's own `submit` is hidden by its button of that name.
    HTMLFormElement.prototype.submit.call(form);
  });
})()"""
WATCH_CHOICE = """(() => {
  // What the list itself hears, when, and whatever no person could have caused.
  window.__seen = []; window.__times = []; window.__odd = [];
  const country = document.getElementById('country');
  for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'focus',
                      'keydown', 'keyup', 'input', 'change']) {
    country.addEventListener(type, (event) => {
      __seen.push(type);
      __times.push(performance.now());
      if (!event.isTrusted) __odd.push(type + ' scripted');
      if (event.defaultPrevented) __odd.push(type + ' prevented');
    });
  }
})()"""
ANIMATE = """(() => {
  let step = 0;
  const tick = () => {
    document.getElementById('intro').textContent = 'step ' + (step += 1);
    window.__animation = requestAnimationFrame(tick);
  };
  tick();
})()"""


class LiveCase(BrowserCase):
    """A handoff of a fixture page, with the person connected."""

    page_name = "index.html"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.site = FixtureSite()
        self.site.__enter__()
        self.addCleanup(self.site.__exit__, None, None, None)
        await goto(self.session, self.site.page(self.page_name))
        self.handoff = await self.desk.open(
            self.session, kind="authenticate", instructions="Please sign in."
        )
        self.link = self.desk.link(self.handoff)

    async def frames_stopped(self) -> bool:
        """Whether the browser has stopped filming the page."""
        seen: list[str] = []
        stop = self.session.subscribe(lambda method, _: seen.append(method))
        try:
            await evaluate(self.session, "document.body.append('changed')")
            await asyncio.sleep(0.4)
        finally:
            stop()
        return "Page.screencastFrame" not in seen

    async def upload(
        self,
        name: str,
        content: bytes | list[bytes],
        *,
        more: bool = False,
        first: bool = True,
        choice: str = "one",
        chooser: str | None = None,
    ) -> Any:
        """Send a file as the person's page does, for the chooser it last heard of or another."""
        asked = [notice["id"] for notice in self.person.notices if notice["t"] == "file"]
        named = chooser or (asked[-1] if asked else "none")
        url = f"{self.link}/upload?name={quote(name)}&choice={named}.{choice}"
        url += ("&first=1" if first else "") + ("&more=1" if more else "")
        return await request(url, method="POST", body=content)


class SeeingAndClickingTest(LiveCase):
    async def test_the_person_sees_the_page_and_a_click_lands_on_the_button(self) -> None:
        person = await self.arrive(self.handoff)

        hello = await person.notice("hello")
        self.assertTrue(hello["live"])
        header, picture = await person.frame()
        width, height = jpeg_size(picture)
        self.assertEqual(header["w"], 1280)
        self.assertAlmostEqual(width / height, header["w"] / header["h"], places=2)
        self.assertEqual(self.handoff.status, "active")

        where = await person.notice("page")
        self.assertEqual(where["url"], self.site.page("index.html"))
        self.assertEqual(where["title"], "Fixture: Index")

        await person.click(*await centre(self.session, "#change"))

        await eventually_text(self, "#message", "Clicked")
        self.assertEqual(await text_of(self.session, "#click-count"), "1")
        # The page changed, so a new picture follows.
        await person.frame(after=header["seq"])

    async def test_following_a_link_tells_the_person_where_they_are_now(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#link-form"))

        def arrived() -> bool:
            pages = [notice for notice in person.notices if notice["t"] == "page"]
            return pages[-1]["title"] == "Fixture: Form" if pages else False

        await eventually(arrived)
        self.assertEqual(person.notices[-1]["url"], self.site.page("form.html"))

    async def test_a_double_click_and_a_right_click_arrive_as_such(self) -> None:
        await goto(self.session, self.site.page("events.html"))
        person = await self.arrive(self.handoff)
        await person.frame()
        x, y = await centre(self.session, "#target")

        await person.click(x, y)
        await person.click(x, y, count=2)
        await person.click(x, y, button="right")

        await eventually_text(self, "#count-contextmenu", "1")
        self.assertEqual(await text_of(self.session, "#count-dblclick"), "1")
        self.assertEqual(await text_of(self.session, "#target-clicks"), "2")
        self.assertEqual(await text_of(self.session, "#count-untrusted"), "0")

    async def test_a_position_outside_the_page_is_pulled_back_inside(self) -> None:
        await goto(self.session, self.site.page("events.html"))
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.send({"t": "mouse", "a": "move", "x": 1e9, "y": -50, "mods": 0})

        await eventually_text(self, "#count-mousemove", "1")
        moved = await evaluate(self.session, "[__events[0].clientX, __events[0].clientY]")
        self.assertEqual(moved, [1279, 0])

    async def test_nonsense_from_the_persons_browser_is_ignored(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.socket.send("not json")
        await person.socket.send("[1, 2]")
        await person.socket.send(b"\x00\x01")
        for message in (
            {"t": "mouse", "a": "down", "x": "left", "y": 1, "button": "left"},
            {"t": "mouse", "a": "down", "x": 1, "y": 1, "button": "fourth"},
            {"t": "key", "a": "down", "key": "", "code": "KeyA", "keyCode": 65},
            {"t": "key", "a": "down", "key": "a", "code": "KeyA", "keyCode": 9999},
            {"t": "wheel", "x": 1, "y": 1, "dx": None, "dy": float("inf")},
            {"t": "text", "text": "x" * 30_000},
            {"t": "unheard-of"},
            {"no": "type"},
        ):
            await person.send(message)

        # The connection is still served: a real click still works.
        await person.click(*await centre(self.session, "#change"))
        await eventually_text(self, "#message", "Clicked")


class TypingTest(LiveCase):
    page_name = "form.html"

    async def test_keys_typed_by_the_person_reach_the_focused_field(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#name"))

        await person.press("Shift", "ShiftLeft", 16, mods=8, location=1)
        await person.press("H", "KeyH", 72, mods=8)
        await person.press("i", "KeyI", 73)
        await person.press("!", "Digit1", 49, mods=8)

        await eventually_text(self, "#live-name", "Hi!")

    async def test_pasted_and_composed_text_is_inserted_as_a_whole(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#message"))

        await person.send({"t": "text", "text": "Olá from 東京\nsecond line"})

        await eventually_text(self, "#live-message", "Olá from 東京\nsecond line")

    async def test_select_all_works_whatever_shortcut_the_persons_machine_uses(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#city"))

        # Ctrl+A as a Windows or Linux keyboard sends it; the page marks it as "select all".
        await person.press("a", "KeyA", 65, mods=2, cmd="selectAll")
        await person.press("x", "KeyX", 88)

        await eventually_text(self, "#live-city", "x")

    async def test_enter_and_tab_do_what_they_do_on_a_keyboard(self) -> None:
        await evaluate(self.session, "document.getElementById('query').scrollIntoView()")
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#query"))
        await person.send({"t": "text", "text": "desk"})

        await person.press("Enter", "Enter", 13)

        await eventually_url(self, "/echo?q=desk")


class ScrollingTest(LiveCase):
    page_name = "long.html"

    async def test_the_wheel_scrolls_the_page_and_the_picture_follows(self) -> None:
        person = await self.arrive(self.handoff)
        header, _ = await person.frame()

        await person.send({"t": "wheel", "x": 400, "y": 300, "dx": 0, "dy": 700, "mods": 0})

        await eventually_text(self, "#scroll-y", "700")
        await person.frame(after=header["seq"])


class FrameUploadTest(LiveCase):
    """A file field in a frame of another site, which Chrome runs in a process of its own."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.frames = FrameSite()
        self.addCleanup(self.frames.close)
        await goto(self.session, self.frames.url + "/outer-upload")
        # The agent's driver, which knows where things are inside frames.
        self.driver = page_for(self.session, speed=0)
        self.addCleanup(self.driver.close)
        await self.driver.wait(selector="#papers >> #one")

    async def middle(self, selector: str) -> tuple[float, float]:
        seen = (await self.driver._measure(selector))["seen"]
        return seen["x"] + seen["width"] / 2, seen["y"] + seen["height"] / 2

    async def log(self) -> list[dict[str, Any]]:
        """What the page in the frame wrote down, once it has written something."""
        deadline = time.monotonic() + 5
        while True:
            text = (await self.driver.read(selector="#papers >> #log", format="text"))["content"]
            if text.strip() or time.monotonic() > deadline:
                return [json.loads(line) for line in text.splitlines() if line.strip()]
            await asyncio.sleep(0.05)

    async def test_the_person_gives_a_file_to_a_field_inside_the_frame(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await self.middle("#papers >> #one"))
        asked = await person.notice("file")
        self.assertFalse(asked["multiple"])

        reply = await self.upload("id card.txt", b"my id")

        self.assertEqual((reply.status, reply.json), (200, {"attached": 1}))
        await person.notice("file_done")
        self.assertEqual(
            await self.log(), [{"field": "one", "files": [["id card.txt", "my id"]], "trusted": True}]
        )
        self.assertEqual(self.uploaded_files(), ["id card.txt"])

        # The file stays for as long as the frame shows the document that holds it.
        await finish(self.link, "done")
        await asyncio.sleep(0.8)
        self.assertEqual(self.uploaded_files(), ["id card.txt"])
        await self.driver.evaluate(
            "document.querySelector('#papers').src = "
            "document.querySelector('#papers').src.replace('/upload', '/inner')"
        )
        await eventually(lambda: not self.uploaded_files())

    async def test_the_frame_is_let_go_of_when_the_handoff_ends(self) -> None:
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await self.middle("#papers >> #pick"))
        self.assertTrue((await person.notice("file"))["multiple"])
        await finish(self.link, "done")
        # Only the driver's own session on the frame is left, and it still
        # catches the file choosers the agent's clicks open.
        clicked = await self.driver.click("#papers >> #pick")
        self.assertIn("upload step", clicked["file_chooser"])
        targets = (await self.chrome.connection.send("Target.getTargets"))["targetInfos"]
        self.assertEqual([t["attached"] for t in targets if t["type"] == "iframe"], [True])
        self.driver.close()


class UploadTest(LiveCase):
    page_name = "form.html"

    async def open_chooser(self, person: Person, *, multiple: bool = False) -> dict[str, Any]:
        await evaluate(self.session, ADD_FILE_INPUT % ("true" if multiple else "false"))
        await person.frame()
        await person.click(*await centre(self.session, "#document"))
        return await person.notice("file")

    async def test_a_file_from_the_persons_device_is_attached_to_the_form(self) -> None:
        person = await self.arrive(self.handoff)
        asked = await self.open_chooser(person)
        self.assertFalse(asked["multiple"])

        reply = await self.upload("passport scan.txt", b"my passport")

        self.assertEqual((reply.status, reply.json), (200, {"attached": 1}))
        self.assertEqual((await person.notice("file_done"))["count"], 1)
        attached = await evaluate(self.session, ATTACHED)
        self.assertEqual(attached["names"], ["passport scan.txt"])
        self.assertEqual(attached["texts"], ["my passport"])
        self.assertEqual(attached["inForm"], ["passport scan.txt"])
        self.assertEqual(self.uploaded_files(), ["passport scan.txt"])

    async def attach(self, name: str = "passport.txt", content: bytes = b"my passport") -> None:
        """A person arrives, picks a file for the form, and it is attached."""
        person = await self.arrive(self.handoff)
        await self.open_chooser(person)
        self.assertEqual((await self.upload(name, content)).status, 200)
        await person.notice("file_done")

    async def stays(self, seconds: float = 0.8) -> None:
        """The file is still on disk after the desk has had time to look twice."""
        await asyncio.sleep(seconds)
        self.assertEqual(self.uploaded_files(), ["passport.txt"])

    async def test_the_site_can_still_read_the_file_after_the_person_has_finished(self) -> None:
        await self.attach()
        await evaluate(self.session, READ_FILE_ON_SUBMIT)

        await finish(self.link, "done")
        await self.desk.wait(self.handoff.id)
        self.assertEqual(self.uploaded_files(), ["passport.txt"])
        # The agent carries on where the person stopped and sends the form.
        await evaluate(self.session, "document.getElementById('submit').scrollIntoView()")
        await click(self.session, *await centre(self.session, "#submit"))

        await eventually_url(self, "/echo")
        sent = await evaluate(
            self.session,
            "Object.fromEntries(Array.from(document.querySelectorAll('tr.field'),"
            " (row) => [row.dataset.name, row.querySelector('.value').textContent]))",
        )
        self.assertEqual(sent["document"], "passport.txt")
        self.assertEqual(sent["document-content"], "my passport")
        # The form's page is gone, and with it the last reader of the file.
        await eventually(lambda: self.uploaded_files() == [])

    async def test_a_file_is_deleted_as_soon_as_its_page_is_left(self) -> None:
        await self.attach()

        # Still the same document: the file must stay.
        await evaluate(self.session, "location.hash = 'further-down'")
        await self.stays()
        await goto(self.session, self.site.page("index.html"))

        await eventually(lambda: self.uploaded_files() == [])
        self.assertEqual(self.handoff.status, "active")

    async def test_a_file_is_deleted_when_its_tab_closes(self) -> None:
        await self.attach()
        await finish(self.link, "done")
        await self.stays()

        target = {"targetId": self.session.target_id}
        await self.chrome.connection.send("Target.closeTarget", target)

        await eventually(lambda: self.uploaded_files() == [])

    async def test_a_file_is_deleted_when_the_browser_quits(self) -> None:
        await self.attach()
        await finish(self.link, "done")
        await self.stays()

        await self.chrome.close()

        await eventually(lambda: self.uploaded_files() == [])

    async def test_a_file_is_kept_no_longer_than_half_an_hour_after_the_end(self) -> None:
        self.assertEqual(UPLOAD_KEEP_SECONDS, 30 * 60)
        await self.attach()
        await finish(self.link, "done")

        self.clock_offset = 29 * 60
        await self.stays()
        self.clock_offset = 30 * 60 + 1

        await eventually(lambda: self.uploaded_files() == [])
        # The page was not touched to get there: its form still names the file.
        named = await evaluate(self.session, "document.getElementById('document').files[0].name")
        self.assertEqual(named, "passport.txt")

    async def test_the_half_hour_only_starts_when_the_handoff_ends(self) -> None:
        await self.desk.cancel(self.handoff.id)
        self.handoff = await self.desk.open(
            self.session, kind="identify", instructions="Your passport.", timeout_s=7200
        )
        self.link = self.desk.link(self.handoff)
        await self.attach()

        self.clock_offset = 3600

        await self.stays()
        self.assertEqual(self.handoff.status, "active")

    async def test_closing_the_desk_deletes_every_file_it_kept(self) -> None:
        await self.attach()
        await finish(self.link, "done")
        await self.stays(0.2)

        await self.desk.close()

        self.assertEqual(self.uploaded_files(), [])

    async def test_a_file_the_page_never_got_is_deleted_when_the_handoff_ends(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person, multiple=True)
        self.assertEqual((await self.upload("front.txt", b"front", more=True)).json["attached"], 0)
        self.assertEqual(self.uploaded_files(), ["front.txt"])

        await finish(self.link, "done")

        self.assertEqual(self.uploaded_files(), [])

    async def test_several_files_can_be_given_to_a_chooser_that_takes_several(self) -> None:
        person = await self.arrive(self.handoff)
        asked = await self.open_chooser(person, multiple=True)
        self.assertTrue(asked["multiple"])

        first = await self.upload("front.txt", b"front", more=True)
        second = await self.upload("back.txt", b"back", first=False)

        self.assertEqual((first.json, second.json), ({"attached": 0}, {"attached": 2}))
        attached = await evaluate(self.session, ATTACHED)
        self.assertEqual(attached["names"], ["front.txt", "back.txt"])
        self.assertEqual(attached["texts"], ["front", "back"])

    async def test_files_chosen_again_after_a_failure_are_not_attached_twice(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person, multiple=True)
        # As many as fit, and then the last one never makes it.
        for number in range(UPLOAD_LIMIT_FILES):
            sent = await self.upload(f"{number}.txt", b"old", more=True, first=number == 0)
            self.assertEqual(sent.status, 200)
        self.assertEqual((await self.upload("ten.txt", b"old", first=False)).status, 413)

        await self.upload("front.txt", b"front", more=True, choice="two")
        # What still arrives of the first choice does not get in between.
        late = await self.upload("late.txt", b"old", more=True, first=False)
        self.assertEqual(late.status, 409)
        reply = await self.upload("back.txt", b"back", first=False, choice="two")

        self.assertEqual(reply.json, {"attached": 2})
        attached = await evaluate(self.session, ATTACHED)
        self.assertEqual(attached["names"], ["front.txt", "back.txt"])
        self.assertNotIn("0.txt", self.uploaded_files())

    async def test_a_file_chosen_for_one_field_does_not_reach_another(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person, multiple=True)
        asked = (await person.notice("file"))["id"]
        await self.upload("front.txt", b"front", more=True)
        # The page asks again before the rest has arrived.
        await self.ask_again(person)

        for first in (False, True):
            late = await self.upload("back.txt", b"back", first=first, chooser=asked)
            self.assertEqual(late.status, 409)
            self.assertEqual(self.uploaded_files(), ["front.txt"])
        self.assertEqual((await evaluate(self.session, ATTACHED))["names"], [])
        self.assertEqual((await self.upload("both.txt", b"both", choice="two")).status, 200)
        self.assertEqual((await evaluate(self.session, ATTACHED))["names"], ["both.txt"])

    async def ask_again(self, person: Person) -> None:
        """Press the file field once more, and wait until the person is asked again."""
        await person.click(*await centre(self.session, "#document"))
        await eventually(
            lambda: len([notice for notice in person.notices if notice["t"] == "file"]) == 2
        )

    async def test_a_field_the_page_asks_for_as_the_file_goes_in_keeps_its_prompt(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person)
        start = live.DocumentWatch.start

        async def and_ask_again(*arguments: Any) -> Any:
            await self.ask_again(person)
            return await start(*arguments)

        with mock.patch.object(live.DocumentWatch, "start", and_ask_again):
            self.assertEqual((await self.upload("old.txt", b"old")).status, 409)
        self.assertEqual((await evaluate(self.session, ATTACHED))["names"], [])
        self.assertNotIn("file_done", [notice["t"] for notice in person.notices])
        self.assertEqual((await self.upload("new.txt", b"new")).json, {"attached": 1})

    async def test_a_new_choice_is_not_ended_by_the_one_before_it(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person, multiple=True)
        send, chosen_again = Session.send, False

        async def and_choose_again(session: Session, method: str, *rest: Any, **more: Any) -> Any:
            nonlocal chosen_again
            answer = await send(session, method, *rest, **more)
            if method == "DOM.setFileInputFiles" and not chosen_again:
                chosen_again = True
                await self.upload("new.txt", b"new", more=True, choice="two")
            return answer

        with mock.patch.object(Session, "send", and_choose_again):
            self.assertEqual((await self.upload("old.txt", b"old")).status, 200)
        self.assertNotIn("file_done", [notice["t"] for notice in person.notices])
        reply = await self.upload("rest.txt", b"rest", first=False, choice="two")
        self.assertEqual(reply.json, {"attached": 2})
        names = (await evaluate(self.session, ATTACHED))["names"]
        self.assertEqual(names[-2:], ["new.txt", "rest.txt"])

    async def test_a_file_over_the_limit_is_refused_and_not_kept(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person)

        # Sent in pieces without saying how much is coming, so only counting can catch it.
        pieces = [b"\0" * (1024 * 1024)] * (UPLOAD_LIMIT_BYTES // (1024 * 1024)) + [b"\0"]
        reply = await self.upload("huge.bin", pieces)

        self.assertEqual(reply.status, 413)
        self.assertIn("25 MB", reply.json["error"])
        self.assertEqual(self.uploaded_files(), [])
        self.assertEqual((await evaluate(self.session, ATTACHED))["names"], [])
        # The chooser is still waiting, so a smaller file can follow.
        self.assertEqual((await self.upload("small.txt", b"ok")).status, 200)

    async def test_a_file_announced_as_too_large_is_refused_before_it_is_sent(self) -> None:
        person = await self.arrive(self.handoff)
        query = f"choice={(await self.open_chooser(person))['id']}.one&first=1"

        status = await asyncio.to_thread(self.announce_upload, UPLOAD_LIMIT_BYTES + 1, query)

        self.assertEqual(status, 413)
        self.assertEqual(self.uploaded_files(), [])

    def announce_upload(self, size: int, query: str) -> int:
        """Send only the headers of an upload of `size` bytes; the status that comes back."""
        address = urlsplit(self.link)
        connection = http.client.HTTPConnection(address.netloc, timeout=5)
        try:
            connection.putrequest("POST", f"{address.path}/upload?name=huge.bin&{query}")
            connection.putheader("Content-Length", str(size))
            connection.endheaders()
            return connection.getresponse().status
        finally:
            connection.close()

    async def test_a_file_nobody_asked_for_is_refused(self) -> None:
        await self.arrive(self.handoff)

        reply = await self.upload("unasked.txt", b"data")

        self.assertEqual(reply.status, 409)
        self.assertEqual(self.uploaded_files(), [])

    async def test_a_file_name_cannot_leave_its_folder(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person)

        reply = await self.upload("../../escape.txt", b"data")

        self.assertEqual(reply.status, 200)
        self.assertEqual((await evaluate(self.session, ATTACHED))["names"], ["_.._escape.txt"])
        self.assertEqual(list(self.temp.rglob("escape.txt")), [])

    async def test_cancelling_the_chooser_takes_no_file(self) -> None:
        person = await self.arrive(self.handoff)
        await self.open_chooser(person)

        await person.send({"t": "file_cancel"})
        await person.send({"t": "hb"})
        await asyncio.sleep(0.1)

        self.assertEqual((await self.upload("late.txt", b"data")).status, 409)


class OutsideThePictureTest(LiveCase):
    """What the browser draws outside the page and the screencast cannot show."""

    async def test_a_drop_down_list_is_offered_to_the_person_and_their_choice_applied(
        self,
    ) -> None:
        await goto(self.session, self.site.page("form.html"))
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#country"))

        offered = await person.notice("select")
        labels = [option["label"] for option in offered["options"]]
        self.assertEqual(labels, ["Choose a country", "Germany", "France", "Japan"])
        self.assertEqual(offered["selected"], 0)

        await person.send({"t": "select", "index": 2})

        await eventually_text(self, "#live-country", "fr")
        self.assertEqual(await text_of(self.session, "#country-events"), "input change")
        self.assertEqual(await evaluate(self.session, "document.activeElement.id"), "country")

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_the_page_cannot_tell_a_choice_from_one_made_at_the_browser(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(self.session, WATCH_CHOICE)
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#country"))
        await person.notice("select")
        # While the person makes up their mind, the page has heard nothing.
        self.assertEqual(await evaluate(self.session, "window.__seen"), [])
        await person.send({"t": "select", "index": 3})

        await eventually_text(self, "#live-country", "jp")
        await asyncio.sleep(0.2)
        seen = await evaluate(self.session, "window.__seen")
        self.assertEqual(
            seen,
            "pointerdown mousedown focus pointerup mouseup click input change".split()
            # What Chrome tells of the key and the press that chose, from its own list.
            + ["click", "keyup"],
        )
        self.assertEqual(await evaluate(self.session, "window.__odd"), [])
        times = await evaluate(self.session, "window.__times")
        self.assertGreater(times[4] - times[1], 40, "the button is held")
        self.assertGreater(times[7] - times[4], 250, "the list is looked at")
        self.assertGreater(times[9] - times[7], 30, "the key is held")

    async def make_ready(self, script: str) -> Person:
        """A person who has pressed the list on a page prepared with a script about `country`."""
        await goto(self.session, self.site.page("form.html"))
        await evaluate(self.session, WATCH_CHOICE)
        await evaluate(
            self.session,
            f"(() => {{ const country = document.getElementById('country'); {script} }})()",
        )
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#country"))
        await person.notice("select")
        return person

    async def list_is_closed(self) -> None:
        async with asyncio.timeout(5):
            while await evaluate(
                self.session, "document.getElementById('country').matches(':open')"
            ):
                await asyncio.sleep(0.02)

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_the_option_offered_is_chosen_wherever_the_page_moves_it(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => country.prepend("
            "new Option('Japan', 'other'), new Option('France', 'another')), { once: true });"
        )
        await person.send({"t": "select", "index": 3})
        await eventually_text(self, "#live-country", "jp")
        self.assertEqual(await evaluate(self.session, "window.__odd"), [])

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_choice_the_page_stands_in_the_way_of_is_not_made(self) -> None:
        for what, script in (
            ("gone before the choice", "setTimeout(() => country.options[2].remove(), 200);"),
            ("moved away", "setTimeout(() => country.style.marginTop = '300px', 200);"),
            (
                "gone with the press",
                "country.addEventListener('mousedown', () => country.options[2].remove());",
            ),
            (
                "closed soon after",
                "country.addEventListener('mousedown', () => setTimeout(() => country.blur(), 80));",
            ),
            (
                "gone from a list that is kept shut",
                "country.addEventListener('mousedown', (event) => {"
                " event.preventDefault(); country.options[2].remove(); });",
            ),
            (
                "replaced by another list, which is kept shut",
                "country.addEventListener('mousedown', (event) => {"
                " event.preventDefault(); country.replaceWith(country.cloneNode(true)); });",
            ),
        ):
            with self.subTest(what):
                person = await self.make_ready(script)
                await asyncio.sleep(0.4)
                await person.send({"t": "select", "index": 2})
                await person.notice("select_failed")
                await self.list_is_closed()
                self.assertEqual(await text_of(self.session, "#country-events"), "")
                self.assertNotIn(
                    "change scripted", await evaluate(self.session, "window.__odd")
                )
                await person.leave()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_no_list_is_left_open_when_the_page_takes_long_over_the_press(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => {"
            " const end = performance.now() + 3000; while (performance.now() < end); });"
        )
        await person.send({"t": "select", "index": 2})
        await asyncio.sleep(0.2)
        # The handoff ends while the page is still at it: the tab is given back whole.
        await self.desk.cancel(self.handoff.id)
        await self.list_is_closed()
        before = await evaluate(self.session, "window.__seen.length")
        await asyncio.sleep(0.5)
        self.assertEqual(await evaluate(self.session, "window.__seen.length"), before)

    async def test_a_list_changed_while_it_is_worked_gets_no_more_keys(self) -> None:
        asked = iter([["Home", "ArrowDown", "Escape"], ["changed"], ["Home", "Escape"]])
        pressed: list[str] = []

        async def look(again: bool) -> list[str] | None:
            return next(asked, ["Home", "Escape"])

        async def press(key: str) -> None:
            pressed.append(key)

        self.assertIsNone(await press_in_list(look, press))
        self.assertEqual(pressed, ["Home"])
        self.assertEqual(await press_in_list(look, press), "Escape")
        self.assertEqual(pressed, ["Home", "Home", "Escape"])

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_dialog_that_a_choice_opens_can_be_answered(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(
            self.session,
            """document.getElementById('country').addEventListener('change', () => {
              document.title = confirm('Clear the cart?') ? 'cleared' : 'kept';
            })""",
        )
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#country"))
        await person.notice("select")

        await person.send({"t": "select", "index": 1})
        await person.notice("dialog")
        started = time.monotonic()
        await person.send({"t": "dialog", "accept": True})
        await person.notice("dialog_closed")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(await evaluate(self.session, "document.title"), "cleared")

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_keys_meant_for_an_offered_list_reach_no_other_field(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(
            self.session,
            """(() => {
              window.__heard = [];
              for (const type of ['keydown', 'keyup', 'input', 'submit']) {
                document.addEventListener(type, (event) => __heard.push(type), true);
              }
            })()""",
        )
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#name"))
        await person.click(*await centre(self.session, "#country"))
        await person.notice("select")
        await person.press("j", "KeyJ", 74, text="j")
        await person.send({"t": "text", "text": "Japan"})
        await person.press("Enter", "Enter", 13)
        await person.press("Escape", "Escape", 27)
        await person.notice("select_closed")
        await asyncio.sleep(0.3)
        self.assertEqual(await evaluate(self.session, "window.__heard"), [])
        # The list is no longer offered: keys go to the page again.
        await person.press("j", "KeyJ", 74, text="j")
        async with asyncio.timeout(5):
            while "keyup" not in await evaluate(self.session, "window.__heard"):
                await asyncio.sleep(0.02)

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_the_pointer_stays_on_the_list_while_the_person_is_at_the_options(self) -> None:
        for what in ("with a mouse", "with a finger"):
            with self.subTest(what):
                await goto(self.session, self.site.page("form.html"))
                person = await self.arrive(self.handoff)
                await person.frame()
                await person.send({"t": "mouse", "a": "move", "x": 5, "y": 5})
                await asyncio.sleep(0.2)
                await evaluate(
                    self.session,
                    "(() => { window.__pointer = []; for (const type of ['mousemove', 'mousedown'])"
                    " document.addEventListener(type, (event) => __pointer.push("
                    "[type, event.clientX, event.clientY, event.buttons, performance.now()]),"
                    " true); })()",
                )
                x, y = await centre(self.session, "#country")
                if what == "with a mouse":
                    for step in (40, 20, 0):
                        await person.send({"t": "mouse", "a": "move", "x": x + step, "y": y})
                    await asyncio.sleep(0.2)
                await press_only(person, x, y)
                await person.notice("select")
                for down in (30, 60, 90):
                    await person.send({"t": "mouse", "a": "move", "x": x, "y": y + down})
                await person.send({"t": "select", "index": 2})
                await eventually_text(self, "#live-country", "fr")
                seen = await evaluate(self.session, "window.__pointer")
                self.assertLessEqual(max(abs(event[2] - y) for event in seen), 2)
                moved, pressed = seen[-2:]
                self.assertEqual((moved[0], moved[3]), ("mousemove", 0))
                self.assertEqual((pressed[0], pressed[3]), ("mousedown", 1))
                self.assertEqual(moved[1:3], pressed[1:3])
                self.assertGreater(pressed[4] - moved[4], 30)
                await person.leave()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_nothing_that_came_above_the_list_is_pressed(self) -> None:
        """The pointer arriving at the list opens a menu there, as hovering may."""
        for what, script in (
            ("a choice", ""),
            ("a list still to be filled", "country.innerHTML = '';"),
        ):
            with self.subTest(what):
                await goto(self.session, self.site.page("form.html"))
                person = await self.arrive(self.handoff)
                await person.frame()
                await person.send({"t": "mouse", "a": "move", "x": 5, "y": 5})
                await asyncio.sleep(0.2)
                await evaluate(self.session, WATCH_CHOICE)
                await evaluate(
                    self.session,
                    f"""(() => {{
                      const country = document.getElementById('country');
                      {script}
                      window.__menu = 0;
                      document.addEventListener('mousemove', () => {{
                        const at = country.getBoundingClientRect();
                        const menu = document.createElement('button');
                        menu.id = 'menu';
                        menu.style.cssText = 'position:fixed;z-index:9;left:' + at.left +
                          'px;top:' + at.top + 'px;width:' + at.width + 'px;height:' +
                          at.height + 'px';
                        menu.addEventListener('mousedown', () => window.__menu++);
                        document.body.append(menu);
                      }}, {{ once: true }});
                    }})()""",
                )
                # As with a finger: no pointer comes over the page before the press.
                await press_only(person, *await centre(self.session, "#country"))
                if not script:
                    await person.notice("select")
                    await person.send({"t": "select", "index": 2})
                    await person.notice("select_failed")
                async with asyncio.timeout(5):
                    while not await evaluate(
                        self.session, "document.getElementById('menu') !== null"
                    ):
                        await asyncio.sleep(0.02)
                await asyncio.sleep(0.6)
                if script:
                    self.assertNotIn("select", [notice["t"] for notice in person.notices])
                self.assertEqual(await evaluate(self.session, "window.__menu"), 0)
                self.assertEqual(await evaluate(self.session, "window.__seen"), [])
                await person.leave()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_list_the_page_makes_anew_at_every_press_can_be_chosen_from(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => country.replaceChildren("
            "...[...country.options].map((option) => new Option(option.label, option.value))));"
        )
        await person.send({"t": "select", "index": 2})
        await eventually_text(self, "#live-country", "fr")
        self.assertEqual(await evaluate(self.session, "window.__odd"), [])

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_an_offer_goes_with_its_page(self) -> None:
        inside = "document.querySelector('iframe').contentDocument.querySelector('select')"
        for what, script, offered in (
            ("gone with the press", "country.innerHTML = ''; country.addEventListener("
             "'mousedown', () => location.assign('form.html?next'));", False),
            ("gone meanwhile", "window.__go = () => location.assign('form.html?next');", True),
            ("its frame removed", "const frame = document.createElement('iframe');"
             "frame.style.cssText = 'position:fixed;left:0;top:0;width:300px;height:80px;"
             "z-index:9;border:0'; frame.srcdoc = '<body style=margin:0><select style=\\'width:"
             "300px;height:80px\\'><option>One<option>Two</select>'; document.body.append(frame);"
             "window.__go = () => { frame.remove(); history.replaceState(0, 0, '?next'); };", True),
        ):
            with self.subTest(what):
                await goto(self.session, self.site.page("form.html"))
                await evaluate(
                    self.session,
                    f"(() => {{ const country = document.getElementById('country'); {script} }})()",
                )
                person = await self.arrive(self.handoff)
                await person.frame()
                at = await centre(self.session, "#country")
                if "frame" in what:
                    at = (150, 40)
                    async with asyncio.timeout(5):
                        while not await evaluate(self.session, f"Boolean({inside})"):
                            await asyncio.sleep(0.05)
                await person.click(*at)
                if offered:
                    await person.notice("select")
                    await evaluate(self.session, "window.__go()")
                    await person.notice("select_closed")
                async with asyncio.timeout(10):
                    while not str(await evaluate(self.session, "location.href")).endswith("?next"):
                        await asyncio.sleep(0.05)
                await asyncio.sleep(1.5)
                if not offered:
                    self.assertNotIn("select", [notice["t"] for notice in person.notices])
                # Without another press, which would take a stale offer back too.
                await evaluate(self.session, "document.getElementById('name').focus()")
                await person.send({"t": "text", "text": "Ada"})
                async with asyncio.timeout(5):
                    while await evaluate(
                        self.session, "document.getElementById('name').value"
                    ) != "Ada":
                        await asyncio.sleep(0.02)
                await person.leave()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_choice_cut_short_leaves_no_list_open(self) -> None:
        choose, press = live._Tab._choose_in_list, live._Tab._press_in_list  # pyright: ignore[reportPrivateUsage]
        for what in ("while it is looked at", "between two keys"):
            with self.subTest(what):
                if self.handoff.status == "cancelled":
                    self.handoff = await self.desk.open(
                        self.session, kind="authenticate", instructions="Again."
                    )
                person = await self.make_ready(
                    "for (let n = 0; n < 900; n++) country.add(new Option('Place ' + n));"
                )
                reached = asyncio.Event()
                keys: list[str] = []

                async def look(tab: Any, *rest: Any) -> bool:
                    if what == "while it is looked at":  # noqa: B023
                        reached.set()  # noqa: B023
                    return await choose(tab, *rest)

                async def key(tab: Any, name: str) -> None:
                    await press(tab, name)
                    keys.append(name)  # noqa: B023
                    if keys.count("ArrowDown") == 3:  # noqa: B023
                        reached.set()  # noqa: B023

                with (
                    mock.patch.object(live._Tab, "_choose_in_list", look),  # pyright: ignore[reportPrivateUsage]
                    mock.patch.object(live._Tab, "_press_in_list", key),  # pyright: ignore[reportPrivateUsage]
                    mock.patch.object(live, "_LIST_END_SECONDS", 0.0),
                    mock.patch.object(live, "_RELEASE_TIMEOUT_SECONDS", 0.01),
                ):
                    await person.send({"t": "select", "index": 450})
                    await asyncio.wait_for(reached.wait(), 10)
                    await self.desk.cancel(self.handoff.id)
                self.assertNotIn("Enter", keys)
                self.assertEqual(
                    await evaluate(
                        self.session,
                        "(({ value }, open) => [value, open])(document.getElementById('country'),"
                        " document.getElementById('country').matches(':open'))",
                    ),
                    ["", False],
                )
                self.assertEqual(await text_of(self.session, "#country-events"), "")

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_press_after_one_the_page_was_not_sent_is_a_single_click(self) -> None:
        person = await self.make_ready(
            "window.__clicks = []; for (const type of ['mousedown', 'mouseup', 'dblclick'])"
            " document.getElementById('name').addEventListener(type,"
            " (event) => __clicks.push([type, event.detail]));"
        )
        x, y = await centre(self.session, "#name")
        await person.send({"t": "select", "index": 2})
        # Pressed while the choice is being made, and once more right after it.
        await person.click(x, y)
        await eventually_text(self, "#live-country", "fr")
        await asyncio.sleep(0.5)
        self.assertEqual(await evaluate(self.session, "window.__clicks"), [])
        await person.click(x, y, count=2)
        await person.click(x, y, count=3)
        async with asyncio.timeout(5):
            while len(await evaluate(self.session, "window.__clicks")) < 5:
                await asyncio.sleep(0.02)
        self.assertEqual(
            await evaluate(self.session, "window.__clicks"),
            [["mousedown", 1], ["mouseup", 1], ["mousedown", 2], ["mouseup", 2], ["dblclick", 2]],
        )

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_dialog_the_press_opens_may_be_answered_late(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => {"
            " document.title = confirm('Really?') ? 'yes' : 'no'; });"
        )
        with (
            mock.patch.object(live, "_LIST_PRESS_SECONDS", 0.2),
            mock.patch.object(live, "_LOOKUP_TIMEOUT_SECONDS", 0.5),
        ):
            await person.send({"t": "select", "index": 2})
            await person.notice("dialog")
            await asyncio.sleep(8)
            await person.send({"t": "dialog", "accept": True})
            await person.notice("dialog_closed")
            async with asyncio.timeout(10):
                while await evaluate(self.session, "document.title") != "yes":
                    await asyncio.sleep(0.05)
                # Chrome may open no list after a dialog: then it is chosen all the same.
                while await text_of(self.session, "#live-country") != "fr":
                    await asyncio.sleep(0.05)
        await self.list_is_closed()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_without_a_way_to_see_a_list_open_it_is_kept_shut(self) -> None:
        old = live._SELECT_OPTIONS.replace("selector(:open)", "selector(:nothing-like-it)")  # pyright: ignore[reportPrivateUsage]
        with mock.patch.object(live, "_SELECT_OPTIONS", old):
            person = await self.make_ready("")
            async with asyncio.timeout(5):
                # The press is not kept back for the choice, as it is where the list is used.
                while "mousedown" not in await evaluate(self.session, "window.__seen"):
                    await asyncio.sleep(0.02)
            await self.list_is_closed()
            await person.send({"t": "select", "index": 2})
            await eventually_text(self, "#live-country", "fr")
        self.assertEqual(await text_of(self.session, "#country-events"), "input change")
        odd = await evaluate(self.session, "window.__odd")
        self.assertIn("input scripted", odd)
        self.assertIn("change scripted", odd)
        await self.list_is_closed()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_what_an_offered_list_holds_back_leaves_nothing_half_done(self) -> None:
        person = await self.make_ready(
            "window.__heard = []; document.body.style.height = '5000px';"
            " for (const type of ['keydown', 'keyup', 'wheel', 'mousemove'])"
            " document.addEventListener(type, (event) => __heard.push(type), true);"
        )
        # But for the pointer's way to the list.
        await asyncio.sleep(0.2)
        await evaluate(self.session, "void (window.__heard.length = 0)")
        escape = {"t": "key", "key": "Escape", "code": "Escape", "keyCode": 27, "mods": 0}
        x, y = await centre(self.session, "#name")
        await person.send({"t": "mouse", "a": "move", "x": x, "y": y, "mods": 0})
        await person.send({"t": "wheel", "x": x, "y": y, "dx": 0, "dy": 100, "mods": 0})
        # Escape takes the offer back, and is held for longer than that takes.
        await person.send({**escape, "a": "down"})
        await person.notice("select_closed")
        for _ in range(3):
            await person.send({**escape, "a": "down", "repeat": True})
        await person.send({**escape, "a": "up"})
        await asyncio.sleep(0.4)
        self.assertEqual(await evaluate(self.session, "window.__heard"), [])
        self.assertEqual(await evaluate(self.session, "scrollY"), 0)
        # Pressed anew, and held, it arrives whole.
        await person.send({**escape, "a": "down"})
        await person.send({**escape, "a": "down", "repeat": True})
        await person.send({**escape, "a": "up"})
        async with asyncio.timeout(5):
            while await evaluate(self.session, "window.__heard") != ["keydown", "keydown", "keyup"]:
                await asyncio.sleep(0.02)

    async def test_a_list_is_closed_though_a_key_failed(self) -> None:
        tab = live._Tab(mock.Mock(), mock.Mock(mac=False), popup=False)  # pyright: ignore[reportPrivateUsage]
        pressed: list[str] = []

        async def keys(*_: object) -> list[str] | None:
            return None if "Escape" in pressed else ["Home", "Escape"]

        async def press(key: str) -> None:
            pressed.append(key)
            if len(pressed) == 1:
                raise CDPError("The key did not reach the list.")

        with (
            mock.patch.object(tab, "_list_keys", keys),
            mock.patch.object(tab, "_press_in_list", press),
        ):
            await tab._close_list(mock.Mock())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(pressed, ["Home", "Home", "Escape"])

    async def test_a_list_whose_press_was_refused_is_not_offered(self) -> None:
        sent: list[str] = []

        async def send(method: str, params: Any, **_: Any) -> dict[str, Any]:
            sent.append(params.get("type", method))
            if params.get("type") == "mousePressed":
                raise CDPError("refused")
            if method == "DOM.getNodeForLocation":
                return {"backendNodeId": 7}
            return {"result": {"value": None}}

        tab = live._Tab(mock.Mock(send=send), mock.Mock(mac=False), popup=False)  # pyright: ignore[reportPrivateUsage]
        tab._shown = True  # pyright: ignore[reportPrivateUsage]
        await tab._fill_list(live._Select(7, "object", "frame", (5.0, 5.0)))  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0.02)
        self.assertIn("mousePressed", sent)
        self.assertNotIn("mouseReleased", sent)
        self.assertIsNone(tab._select)  # pyright: ignore[reportPrivateUsage]

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_list_that_keeps_changing_is_closed_all_the_same(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => { country.options[2].remove();"
            " setInterval(() => country.add(new Option('More')), 1); }, { once: true });"
        )
        await person.send({"t": "select", "index": 2})
        await person.notice("select_failed")
        await self.list_is_closed()

    async def test_a_key_pressed_in_a_list_is_lifted_even_when_cut_short(self) -> None:
        for key in ("Enter", "Escape", "Home", "ArrowUp"):
            with self.subTest(key):
                sent: list[str] = []

                async def send(method: str, params: Any, **_: Any) -> dict[str, Any]:
                    if method == "Input.dispatchKeyEvent":
                        sent.append(params["type"])  # noqa: B023
                        if params["type"] != "keyUp":
                            await asyncio.sleep(60)
                    return {}

                tab = live._Tab(  # pyright: ignore[reportPrivateUsage]
                    mock.Mock(send=send), mock.Mock(mac=False), popup=False
                )
                pressing = asyncio.ensure_future(
                    tab._press_in_list(key)  # pyright: ignore[reportPrivateUsage]
                )
                await asyncio.sleep(0.02)
                pressing.cancel()
                await asyncio.gather(pressing, return_exceptions=True)
                await asyncio.sleep(0.02)
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[1], "keyUp")
                await tab.hide()

    async def test_the_keys_change_when_the_list_offers_other_options(self) -> None:
        """Even if the option to choose is as far from the end as it was."""
        await goto(self.session, self.site.page("form.html"))
        options, keys = live._SELECT_OPTIONS, live._SELECT_KEYS  # pyright: ignore[reportPrivateUsage]
        first, second = await evaluate(
            self.session,
            f"""(() => {{
              const country = document.getElementById('country');
              country.matches = () => true;  // as if it were open
              for (const name of ['a', 'b', 'c', 'd', 'e']) country.add(new Option(name, name));
              country.options[2].disabled = true;
              ({options}).call(country, false);
              const first = ({keys}).call(country, 3, false);
              const same = ({keys}).call(country, 3, true);
              country.options[1].disabled = true;
              country.options[2].disabled = false;
              return [[first, same], ({keys}).call(country, 3, true)];
            }})()""",
        )
        self.assertEqual(first, [["Home", "ArrowDown", "ArrowDown", "Enter"]] * 2)
        self.assertEqual(second, ["changed"])

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_a_list_the_page_fills_when_it_is_pressed_is_offered_full(self) -> None:
        for what, before in (
            ("empty", ""),
            ("only a placeholder", "<option value='' disabled selected>Choose</option>"),
        ):
            with self.subTest(what):
                await goto(self.session, self.site.page("form.html"))
                await evaluate(self.session, WATCH_CHOICE)
                await evaluate(
                    self.session,
                    f"""(() => {{
                      const country = document.getElementById('country');
                      country.innerHTML = "{before}";
                      country.addEventListener('mousedown', () => {{
                        if (country.options.length < 2) {{
                          country.add(new Option('Spain', 'es'));
                          country.add(new Option('Italy', 'it'));
                        }}
                      }});
                    }})()""",
                )
                person = await self.arrive(self.handoff)
                await person.frame()
                await person.click(*await centre(self.session, "#country"))
                offered = await person.notice("select")
                labels = [option["label"] for option in offered["options"]]
                self.assertEqual(labels[-2:], ["Spain", "Italy"])
                await self.list_is_closed()
                self.assertEqual(await text_of(self.session, "#country-events"), "")
                await person.send({"t": "select", "index": len(labels) - 1})
                await eventually_text(self, "#live-country", "it")
                self.assertEqual(await evaluate(self.session, "window.__odd"), [])
                await person.leave()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_the_page_is_held_until_a_choice_and_its_dialogs_are_over(self) -> None:
        person = await self.make_ready(
            "country.addEventListener('mousedown', () => {"
            " const end = performance.now() + 2500; while (performance.now() < end); });"
            "country.addEventListener('change', () => {"
            " document.title = confirm('Clear the cart?') ? 'cleared' : 'kept'; });"
        )
        await person.send({"t": "select", "index": 2})
        await asyncio.sleep(0.3)
        ending = asyncio.ensure_future(self.desk.cancel(self.handoff.id))
        await asyncio.sleep(0.3)
        self.assertEqual(self.handoff.status, "cancelled")
        self.assertTrue(self.desk.holds(self.handoff.id))
        # Whoever ended it going away does not cut the clean-up short.
        ending.cancel()
        await asyncio.gather(ending, return_exceptions=True)
        self.assertTrue(self.desk.holds(self.handoff.id))
        async with asyncio.timeout(20):
            await self.desk.wait(self.handoff.id)
        self.assertFalse(self.desk.holds(self.handoff.id))
        # Nothing is showing that would hold up whoever uses the page now.
        async with asyncio.timeout(3):
            self.assertEqual(await evaluate(self.session, "document.title"), "kept")
        await self.list_is_closed()

    @unittest.skipIf(sys.platform == "darwin", "macOS opens a menu of its own.")
    async def test_the_page_hears_nothing_of_an_offer_the_person_leaves(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(self.session, WATCH_CHOICE)
        person = await self.arrive(self.handoff)
        await person.frame()
        at = await centre(self.session, "#country")

        await person.click(*at)
        await person.notice("select")
        await person.send({"t": "select_cancel"})
        # A press elsewhere takes the offer back, and reaches the page.
        await person.click(*at)
        await person.click(*await centre(self.session, "#name"))
        await person.notice("select_closed")
        async with asyncio.timeout(5):
            while await evaluate(self.session, "document.activeElement.id") != "name":
                await asyncio.sleep(0.02)
        # So does leaving.
        await person.click(*at)
        await person.leave()
        await asyncio.sleep(0.3)
        self.assertEqual(await evaluate(self.session, "window.__seen"), [])
        self.assertEqual(await text_of(self.session, "#country-events"), "")

    async def test_a_confirm_dialog_waits_for_the_persons_answer(self) -> None:
        await goto(self.session, self.site.page("dialogs.html"))
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#confirm-button"))

        asked = await person.notice("dialog")
        self.assertEqual((asked["kind"], asked["message"]), ("confirm", "Fixture confirm?"))
        await person.send({"t": "dialog", "accept": True})
        await person.notice("dialog_closed")
        await eventually_text(self, "#confirm-result", "accepted")

    async def test_a_prompt_takes_the_text_the_person_wrote(self) -> None:
        await goto(self.session, self.site.page("dialogs.html"))
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#prompt-button"))

        asked = await person.notice("dialog")
        self.assertEqual((asked["kind"], asked["default"]), ("prompt", "default answer"))
        await person.send({"t": "dialog", "accept": True, "text": "forty-two"})
        await eventually_text(self, "#prompt-result", "answer: forty-two")

    async def test_a_dialog_nobody_answered_is_dismissed_when_the_handoff_ends(self) -> None:
        await goto(self.session, self.site.page("dialogs.html"))
        person = await self.arrive(self.handoff)
        await person.frame()
        await person.click(*await centre(self.session, "#confirm-button"))
        await person.notice("dialog")

        await self.desk.cancel(self.handoff.id)

        await eventually_text(self, "#confirm-result", "dismissed")

    async def test_a_dialog_that_comes_while_the_page_is_given_back_is_dismissed(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        quietly = live._Tab._quietly  # pyright: ignore[reportPrivateUsage]

        async def slowly(tab: Any, method: str, *rest: Any) -> bool:
            if method == "Target.setAutoAttach":
                await evaluate(
                    self.session,
                    "void setTimeout(() => { document.title = confirm('Stay?') ? 'yes' : 'no'; })",
                )
                await asyncio.sleep(0.3)
            return await quietly(tab, method, *rest)

        with mock.patch.object(live._Tab, "_quietly", slowly):  # pyright: ignore[reportPrivateUsage]
            await self.desk.cancel(self.handoff.id)
        async with asyncio.timeout(3):
            self.assertEqual(await evaluate(self.session, "document.title"), "no")

    async def test_someone_arriving_later_is_told_what_is_already_waiting(self) -> None:
        await goto(self.session, self.site.page("dialogs.html"))
        first = await self.arrive(self.handoff)
        await first.frame()
        await first.click(*await centre(self.session, "#alert-button"))
        await first.notice("dialog")
        await first.leave()

        back = await self.arrive(self.handoff)

        self.assertEqual((await back.notice("dialog"))["message"], "Fixture alert")


class FrameFlowTest(LiveCase):
    async def test_a_slow_viewer_gets_the_newest_picture_not_a_backlog(self) -> None:
        person = await self.arrive(self.handoff, acknowledge=False)
        first, _ = await person.frame()

        # About sixty new pictures a second, none of them acknowledged.
        await evaluate(self.session, ANIMATE)
        await asyncio.sleep(1.0)

        self.assertEqual(len(person.frames), 1)

        await evaluate(self.session, "cancelAnimationFrame(window.__animation)")
        await asyncio.sleep(0.3)
        await person.send({"t": "ack", "seq": first["seq"]})
        second, _ = await person.frame(after=first["seq"])

        # The one that follows is the latest, far ahead of the one before it.
        self.assertGreater(second["seq"], first["seq"] + 10)
        self.assertEqual(len(person.frames), 2)

    async def test_a_viewer_who_never_acknowledges_still_gets_a_picture_now_and_then(
        self,
    ) -> None:
        with mock.patch.object(live, "FRAME_ACK_TIMEOUT_SECONDS", 0.3):
            person = await self.arrive(self.handoff, acknowledge=False)
            first, _ = await person.frame()
            await evaluate(self.session, "document.getElementById('intro').textContent = 'new'")

            second, _ = await person.frame(after=first["seq"])

        self.assertGreater(second["seq"], first["seq"])

    async def test_pictures_stay_within_the_size_limits(self) -> None:
        with mock.patch.object(live, "SCREENCAST_MAX_WIDTH", 640):
            person = await self.arrive(self.handoff)
            header, picture = await person.frame()

        self.assertEqual(jpeg_size(picture)[0], 640)
        # The page itself keeps its size: positions are still in its own pixels.
        self.assertEqual(header["w"], 1280)


async def press_only(person: Person, x: float, y: float) -> None:
    """Press and let go without the pointer coming there first."""
    for action in ("down", "up"):
        await person.send(
            {"t": "mouse", "a": action, "x": x, "y": y, "button": "left", "count": 1, "mods": 0}
        )


async def eventually_text(case: LiveCase, selector: str, expected: str) -> None:
    found = ""

    async def read() -> bool:
        nonlocal found
        found = await text_of(case.session, selector)
        return found == expected

    for _ in range(200):
        if await read():
            return
        await asyncio.sleep(0.02)
    case.assertEqual(found, expected)



async def click(session: Session, x: float, y: float) -> None:
    """A click made in the browser itself, as the agent's driver makes one."""
    at = {"x": x, "y": y}
    await session.send("Input.dispatchMouseEvent", {"type": "mouseMoved", **at})
    press = {**at, "button": "left", "clickCount": 1}
    await session.send("Input.dispatchMouseEvent", {"type": "mousePressed", "buttons": 1, **press})
    await session.send("Input.dispatchMouseEvent", {"type": "mouseReleased", **press})


async def eventually_url(case: LiveCase, ending: str) -> None:
    found = ""
    for _ in range(200):
        found = await evaluate(case.session, "location.href")
        if found.endswith(ending):
            return
        await asyncio.sleep(0.02)
    case.assertTrue(found.endswith(ending), found)


if __name__ == "__main__":
    unittest.main()
