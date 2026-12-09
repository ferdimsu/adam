"""A person takes over a real browser page through the handoff desk, end to end."""

from __future__ import annotations

import asyncio
import http.client
import json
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
from adam.chrome.cdp import Session
from adam.handoff import live
from adam.handoff.uploads import UPLOAD_KEEP_SECONDS, UPLOAD_LIMIT_BYTES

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
WATCH_COUNTRY = """(() => {
  window.__seen = [];
  const country = document.getElementById('country');
  for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
    country.addEventListener(type, (event) => __seen.push(type + (event.isTrusted ? '' : '?')));
  }
  document.getElementById('name').addEventListener('click', () => __seen.push('name clicked'));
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
        self, name: str, content: bytes | list[bytes], *, more: bool = False
    ) -> Any:
        url = f"{self.link}/upload?name={quote(name)}{'&more=1' if more else ''}"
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
        second = await self.upload("back.txt", b"back")

        self.assertEqual((first.json, second.json), ({"attached": 0}, {"attached": 2}))
        attached = await evaluate(self.session, ATTACHED)
        self.assertEqual(attached["names"], ["front.txt", "back.txt"])
        self.assertEqual(attached["texts"], ["front", "back"])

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
        await self.open_chooser(person)

        status = await asyncio.to_thread(self.announce_upload, UPLOAD_LIMIT_BYTES + 1)

        self.assertEqual(status, 413)
        self.assertEqual(self.uploaded_files(), [])

    def announce_upload(self, size: int) -> int:
        """Send only the headers of an upload of `size` bytes; the status that comes back."""
        address = urlsplit(self.link)
        connection = http.client.HTTPConnection(address.netloc, timeout=5)
        try:
            connection.putrequest("POST", f"{address.path}/upload?name=huge.bin")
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

    async def test_a_press_on_a_drop_down_list_reaches_the_page_like_any_other(self) -> None:
        await goto(self.session, self.site.page("form.html"))
        await evaluate(self.session, WATCH_COUNTRY)
        person = await self.arrive(self.handoff)
        await person.frame()

        await person.click(*await centre(self.session, "#country"))

        await person.notice("select")
        pressed = ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]
        await eventually_seen(self, pressed)
        self.assertEqual(await evaluate(self.session, "document.activeElement.id"), "country")
        # No list was left open in the browser itself, where it would swallow the next click.
        await person.send({"t": "select_cancel"})
        await person.click(*await centre(self.session, "#name"))
        await eventually_seen(self, [*pressed, "name clicked"])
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


async def eventually_seen(case: LiveCase, expected: list[str]) -> None:
    """Wait until the page under `WATCH_COUNTRY` has recorded exactly these events."""
    found: list[str] = []
    for _ in range(200):
        found = await evaluate(case.session, "window.__seen")
        if found == expected:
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
