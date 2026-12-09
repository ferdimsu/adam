"""The view-only watch: an operator looks at the agent's browser, and nothing they do reaches it."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import stat
from typing import Any
from unittest import mock

from fixture_site import FixtureSite
from test_handoff_support import (
    WAIT_SECONDS,
    BrowserCase,
    HandoffCase,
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
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.typing import Origin

from adam.chrome.cdp import Session
from adam.handoff import watch as watch_module
from adam.handoff.live import CLOSE_BUSY
from adam.handoff.logs import hide_ids
from adam.handoff.watch import (
    CLOSE_REPLACED_LINK,
    MAX_WATCHERS,
    Watch,
    Watched,
    WatchError,
    WatchKey,
)

ANIMATE_THEN_END = """(() => {
  const box = document.createElement('div');
  box.id = 'box';
  box.style.cssText = 'position:fixed;inset:0;font:120px sans-serif';
  document.body.append(box);
  const start = performance.now();
  let n = 0;
  const tick = () => {
    n += 1;
    box.textContent = n;
    box.style.background = 'hsl(' + (n * 7 % 360) + ',80%,60%)';
    if (performance.now() - start < 1500) requestAnimationFrame(tick);
    else { box.textContent = 'END'; box.style.background = 'rgb(255,0,0)'; }
  };
  requestAnimationFrame(tick);
})()"""


class _FakeConnection:
    """Enough of a browser connection for the watch, with a slow `Page.stopScreencast`."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str | None]] = []
        self.attached: list[str] = []
        self.closed = False

    def ended(self, session_id: str) -> bool:
        return False

    def subscribe(self, handler: Any) -> Any:
        return lambda: None

    async def attach(self, target_id: str) -> Session:
        session = Session(self, f"s{len(self.attached) + 1}", target_id)  # type: ignore[arg-type]
        self.attached.append(session.session_id)
        return session

    async def send(
        self, method: str, params: dict[str, Any] | None = None, *, session_id: str | None = None,
        timeout: float = 30.0,
    ) -> Any:
        given: dict[str, Any] = params or {}
        self.sent.append((method, given.get("sessionId", session_id)))
        if method == "Page.stopScreencast":
            await asyncio.sleep(0.3)
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 0, "entries": [{"url": "u", "title": "t"}]}
        return {}


class _Sink:
    def frame(self, frame: Any) -> None:
        pass

    def notice(self, message: Any) -> None:
        pass


# What filming a tab takes, and all the watch may ask of the browser.
FILMING = {
    "Target.attachToTarget",
    "Page.startScreencast",
    "Page.screencastFrameAck",
    "Page.getNavigationHistory",
    "Page.stopScreencast",
    "Target.detachFromTarget",
}
# Everything the page of a handoff sends, and more.
EVERY_INPUT: list[dict[str, Any]] = [
    {"t": "mouse", "a": "move", "x": 100, "y": 100, "mods": 0},
    {"t": "mouse", "a": "down", "x": 100, "y": 100, "button": "left", "count": 1, "mods": 0},
    {"t": "mouse", "a": "up", "x": 100, "y": 100, "button": "left", "count": 1, "mods": 0},
    {"t": "wheel", "x": 100, "y": 100, "dx": 0, "dy": 300, "mods": 0},
    {"t": "key", "a": "down", "key": "a", "code": "KeyA", "keyCode": 65, "mods": 0},
    {"t": "key", "a": "up", "key": "a", "code": "KeyA", "keyCode": 65, "mods": 0},
    {"t": "text", "text": "typed"},
    {"t": "dialog", "accept": True, "text": "x"},
    {"t": "select", "index": 1},
    {"t": "select_cancel"},
    {"t": "file_cancel"},
    {"t": "finish", "outcome": "done"},
]


class KeyTest(HandoffCase):
    async def test_the_key_is_long_random_and_for_its_owner_only(self) -> None:
        key = WatchKey(self.temp / "state" / "watch.key")
        self.assertIsNone(key.read())
        made = key.ensure()
        self.assertRegex(made, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(key.ensure(), made)
        self.assertEqual(stat.S_IMODE(key.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(key.path.parent.stat().st_mode), 0o700)
        replaced = key.make()
        self.assertNotEqual(replaced, made)
        self.assertEqual(key.read(), replaced)
        self.assertEqual(os.listdir(key.path.parent), ["watch.key"])

    async def test_a_key_file_others_may_read_or_that_is_no_key_is_refused(self) -> None:
        key = WatchKey(self.temp / "watch.key")
        key.make()
        key.path.chmod(0o644)
        with self.assertRaisesRegex(WatchError, "chmod 600"):
            key.read()
        key.path.write_text("short\n")
        key.path.chmod(0o600)
        with self.assertRaisesRegex(WatchError, "holds no key"):
            key.read()
        key.path.unlink()
        key.path.symlink_to(self.temp / "elsewhere")
        with self.assertRaisesRegex(WatchError, "cannot read"):
            key.read()

    async def test_the_key_is_kept_out_of_the_servers_logs(self) -> None:
        key = "Ab3_" * 11
        self.assertEqual(hide_ids(f"GET /watch/{key}/live HTTP/1.1"), "GET /watch/Ab3_Ab…/live HTTP/1.1")


class StopTest(HandoffCase):
    async def test_the_last_watcher_leaving_mid_change_leaves_no_session_attached(self) -> None:
        connection = _FakeConnection()
        tab = {"now": "A"}
        watch = Watch(
            lambda: Watched(connection, tab["now"], "default", tab["now"]),  # type: ignore[arg-type]
            follow_seconds=0.05,
        )
        sink = _Sink()
        await watch.show(sink)
        await eventually(lambda: connection.attached == ["s1"])
        # The agent moves on: the next look stops filming A, which takes a while ...
        tab["now"] = "B"
        await eventually(lambda: ("Page.stopScreencast", "s1") in connection.sent)
        # ... and the last watcher leaves meanwhile.
        await watch.hide(sink)
        detached = [str(session) for method, session in connection.sent if method == "Target.detachFromTarget"]
        self.assertEqual(sorted(detached), sorted(connection.attached))


class WatchCase(HandoffCase):
    """A desk with the watch on, showing whatever `self.watched` names."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.watched: Watched | None = None
        self.key = WatchKey(self.temp / "state" / "watch.key")
        self.key.ensure()
        watching = self.desk.add_watch(self.key, lambda: self.watched)
        self.served._app.router.routes.extend(watching.routes())
        self.watching = watching

    def link(self, key: str | None = None) -> str:
        return f"{self.served.url}/watch/{key or self.key.read()}"

    async def watcher(self, *, key: str | None = None, acknowledge: bool = True) -> Person:
        socket = await connect(
            self.link(key).replace("http", "ws", 1) + "/live?client=w",
            origin=Origin(self.served.url),
            proxy=None,
            max_size=None,
        )
        watcher = Person(socket, acknowledge=acknowledge)
        self.addAsyncCleanup(watcher.leave)
        return watcher

    @staticmethod
    async def state(watcher: Person, **expected: Any) -> dict[str, Any]:
        """The newest state the watch has told `watcher`, once it has these values."""

        def found() -> dict[str, Any] | None:
            states = [notice for notice in watcher.notices if notice["t"] == "watch"]
            newest = states[-1] if states else None
            if newest and all(newest.get(name) == value for name, value in expected.items()):
                return newest
            return None

        return await eventually(found)


class WatchPageTest(WatchCase):
    async def test_the_page_says_it_is_view_only_and_loads_nothing_from_elsewhere(self) -> None:
        page = await request(self.link())
        self.assertEqual(page.status, 200)
        self.assertIn("View only.", page.text)
        loaded = re.findall(r"""\s(?:src|href|action|poster|srcset)=["']?([^"'\s>]+)""", page.text)
        self.assertEqual(loaded, ["data:,"])
        self.assertNotRegex(page.text, r"https?://|@import|url\(")
        self.assertNotRegex(page.text, r"""\son[a-z]+\s*=|\sstyle\s*=""")
        nonces = set(re.findall(r'nonce="([^"]+)"', page.text))
        self.assertEqual(len(nonces), 1)
        policy = page.headers["content-security-policy"]
        self.assertIn(f"script-src 'nonce-{nonces.pop()}'", policy)
        self.assertIn("default-src 'none'", policy)
        self.assertNotIn("unsafe", policy)
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        # Its script listens to no pointer or key and sends nothing but these two.
        script = page.text[page.text.index("<script") :]
        self.assertNotRegex(script, r"addEventListener\('(pointer|mouse|key|wheel|touch|paste|input)")
        self.assertEqual(sorted(set(re.findall(r"send\(\{ t: '(\w+)'", script))), ["ack", "hb", "seen"])

    async def test_a_person_handed_the_browser_is_told_others_may_see(self) -> None:
        handoff = await self.desk.open(None, kind="authenticate", instructions="x")
        page = await request(self.desk.link(handoff))
        self.assertIn('data-watched="1"', page.text)
        self.assertIn("Others may see this page", page.text)
        self.desk.watching = None
        self.assertIn('data-watched="0"', (await request(self.desk.link(handoff))).text)

    async def test_a_wrong_key_or_another_site_gets_nothing(self) -> None:
        for wrong in ("x" * 43, (self.key.read() or "")[:-1] + "!", ""):
            with self.subTest(key=wrong):
                page = await request(f"{self.served.url}/watch/{wrong}")
                self.assertIn(page.status, (404, 405) if not wrong else (404,))
                self.assertNotIn("View only", page.text)
        for key, origin in ((self.key.read(), "http://evil.example"), ("y" * 43, self.served.url), (self.key.read(), None)):
            with self.subTest(origin=origin), self.assertRaises(InvalidStatus) as refused:
                await connect(
                    f"{self.link(key).replace('http', 'ws', 1)}/live",
                    origin=None if origin is None else Origin(origin),
                    proxy=None,
                )
            self.assertEqual(refused.exception.response.status_code, 403)

    async def test_with_nothing_to_show_it_says_so_and_takes_nothing(self) -> None:
        watcher = await self.watcher()
        hello = await watcher.notice("hello")
        self.assertTrue(hello["view_only"])
        state = await self.state(watcher, showing=False)
        self.assertFalse(state["busy"])
        for message in EVERY_INPUT:
            await watcher.send(message)
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        await self.state(watcher, showing=False, busy=True)
        await finish(self.desk.link(handoff), "done")
        await self.state(watcher, showing=False, busy=False)
        self.assertEqual(watcher.frames, [])

    async def test_a_replaced_key_sends_its_watchers_away(self) -> None:
        old = self.key.read()
        watcher = await self.watcher()
        await watcher.notice("hello")
        new = self.key.make()
        self.assertEqual(await asyncio.wait_for(watcher.closed(), 4), CLOSE_REPLACED_LINK)
        self.assertEqual(watcher.notices[-1], {"t": "replaced"})
        self.assertEqual((await request(self.link(old))).status, 404)
        self.assertEqual((await request(self.link(new))).status, 200)
        again = await self.watcher(key=new)
        await again.notice("hello")
        self.key.path.unlink()
        self.assertEqual(await asyncio.wait_for(again.closed(), 4), CLOSE_REPLACED_LINK)

    async def test_a_few_may_watch_at_once(self) -> None:
        watchers = [await self.watcher() for _ in range(MAX_WATCHERS)]
        for watcher in watchers:
            await watcher.notice("hello")
        refused = await self.watcher()
        self.assertEqual(await refused.closed(), CLOSE_BUSY)
        self.assertEqual(refused.notices, [{"t": "busy"}])
        await watchers[0].leave()
        await eventually(lambda: self.watching.watch.watchers == MAX_WATCHERS - 1)
        late = await self.watcher()
        await late.notice("hello")

    async def test_watchers_are_sent_away_when_the_desk_closes(self) -> None:
        watcher = await self.watcher()
        await watcher.notice("hello")
        await self.desk.close()
        self.assertEqual(await watcher.closed(), 4410)
        self.assertEqual((await request(self.link())).status, 404)


class FilmedCase(WatchCase, BrowserCase):
    """The watch on a real page, with every command sent to the browser recorded."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.site = FixtureSite()
        self.site.__enter__()
        self.addCleanup(self.site.__exit__, None, None, None)
        await goto(self.session, self.site.page("events.html"))
        self.sent: list[tuple[str, str | None]] = []
        connection = self.session.connection
        original = connection.send

        async def recording(method: str, params: Any = None, **options: Any) -> Any:
            self.sent.append((method, options.get("session_id")))
            return await original(method, params, **options)

        patched = mock.patch.object(connection, "send", side_effect=recording)
        patched.start()
        self.addCleanup(patched.stop)
        self.watched = self.watched_tab(self.session, "main")

    @staticmethod
    def watched_tab(session: Session, tab: str) -> Watched:
        return Watched(session.connection, session.target_id, "default", tab)

    def watchs_commands(self) -> list[str]:
        """What was sent to the browser other than on the agent's session."""
        return [method for method, session in self.sent if session != self.session.session_id]


class FilmedTest(FilmedCase):
    async def test_the_watcher_sees_the_page_and_nothing_reaches_it(self) -> None:
        watcher = await self.watcher()
        state = await self.state(watcher, showing=True)
        self.assertEqual((state["profile"], state["tab"], state["handoff"]), ("default", "main", None))
        where = await watcher.notice("page")
        self.assertEqual((where["url"], where["title"]), (self.site.page("events.html"), "Fixture: Events"))
        header, picture = await watcher.frame()
        width, height = jpeg_size(picture)
        self.assertAlmostEqual(width / height, header["w"] / header["h"], places=2)

        x, y = await centre(self.session, "#target")
        for message in EVERY_INPUT:
            await watcher.send({**message, **({"x": x, "y": y} if "x" in message else {})})
        await evaluate(self.session, "document.body.append('changed')")
        # The page changed, so a new picture follows; the messages before it were read.
        await watcher.frame(after=header["seq"])
        await asyncio.sleep(0.3)
        self.assertEqual(await text_of(self.session, "#count-total"), "0")
        self.assertEqual(await text_of(self.session, "#target-clicks"), "0")
        self.assertTrue(set(self.watchs_commands()) <= FILMING, self.watchs_commands())
        self.assertFalse([method for method, _ in self.sent if method.startswith("Input.")])
        # Nothing of the agent's own session was asked for.
        own = {method for method, session in self.sent if session == self.session.session_id}
        self.assertEqual(own, {"Runtime.evaluate"})

        await watcher.leave()
        await eventually(lambda: "Target.detachFromTarget" in self.watchs_commands())
        self.assertEqual(self.watchs_commands().count("Target.attachToTarget"), 1)

    async def test_it_follows_the_agent_from_tab_to_tab(self) -> None:
        watcher = await self.watcher()
        await self.state(watcher, showing=True, tab="main")
        first, _ = await watcher.frame()
        other = await self.chrome.new_page()
        await goto(other, self.site.page("article.html"))
        self.watched = self.watched_tab(other, "main-popup")
        await self.state(watcher, showing=True, tab="main-popup")

        def on_article() -> bool:
            pages = [notice for notice in watcher.notices if notice["t"] == "page"]
            return bool(pages) and pages[-1]["title"] == "Fixture: Article"

        await eventually(on_article)
        await watcher.frame(after=first["seq"])
        # The tab watched before was let go.
        self.assertEqual(self.watchs_commands().count("Target.detachFromTarget"), 1)

        await other.connection.send("Target.closeTarget", {"targetId": other.target_id})
        # Gone: the watch shows nothing until the agent's page says otherwise.
        self.watched = None
        await self.state(watcher, showing=False)
        self.watched = self.watched_tab(self.session, "main")
        await self.state(watcher, showing=True, tab="main")

    async def test_one_who_comes_after_everyone_left_is_told_nothing_old(self) -> None:
        first = await self.watcher()
        await self.state(first, showing=True, tab="main")
        await first.leave()
        await eventually(lambda: "Target.detachFromTarget" in self.watchs_commands())
        self.watched = None
        later = await self.watcher()
        await self.state(later, showing=False)
        self.assertEqual([notice for notice in later.notices if notice.get("showing")], [])
        self.assertEqual(later.frames, [])

    async def test_a_newcomer_gets_the_last_picture_of_a_page_that_does_not_change(self) -> None:
        first = await self.watcher()
        await first.frame()
        second = await self.watcher()
        await second.notice("page")
        await second.frame()

    async def test_an_animation_is_filmed_a_few_times_a_second_and_its_end_is_shown(self) -> None:
        watcher = await self.watcher()
        await watcher.frame()
        before = len(watcher.frames)
        await evaluate(self.session, ANIMATE_THEN_END)
        await asyncio.sleep(1.5)
        during = len(watcher.frames) - before
        # At most one picture per FRAME_SECONDS, and the few Chrome films ahead.
        self.assertLessEqual(during, 1.5 / watch_module.FRAME_SECONDS + 3, during)
        self.assertGreaterEqual(during, 3, during)
        # Once the page has stopped changing, the last picture is of the page as it is:
        # the same as the first picture of a watch that starts now.
        await asyncio.sleep(watch_module.SETTLE_SECONDS * 2.5)
        last = watcher.frames[-1][1]
        fresh = Watch(lambda: self.watched)
        newcomer = _Collect()
        await fresh.show(newcomer)
        try:
            await eventually(lambda: newcomer.frames)
        finally:
            await fresh.hide(newcomer)
        self.assertEqual(last, base64.b64decode(newcomer.frames[0].data))

    async def test_nothing_is_filmed_while_no_watchers_page_is_in_sight(self) -> None:
        watcher = await self.watcher()
        await watcher.frame()
        await watcher.send({"t": "seen", "visible": False})
        await self.state(watcher, showing=False, unseen=True)
        await eventually(lambda: "Target.detachFromTarget" in self.watchs_commands())
        count = len(watcher.frames)
        await evaluate(self.session, "document.body.append('while hidden')")
        await asyncio.sleep(0.5)
        self.assertEqual(len(watcher.frames), count)
        # Filmed again once the page is back in sight.
        last = watcher.frames[-1][0]["seq"]
        await watcher.send({"t": "seen", "visible": True})
        await self.state(watcher, showing=True)
        # Filmed afresh: a picture of the page as it is now comes by itself.
        await watcher.frame(after=last)
        self.assertTrue(set(self.watchs_commands()) <= FILMING, self.watchs_commands())

    async def test_a_watcher_that_does_not_acknowledge_holds_nobody_up(self) -> None:
        slow = await self.watcher(acknowledge=False)
        quick = await self.watcher()
        await slow.frame()
        seen = (await quick.frame())[0]["seq"]
        for step in range(3):
            await evaluate(self.session, f"document.body.append('step {step}')")
            seen = (await quick.frame(after=seen))[0]["seq"]
        # The slow one was sent one picture and waits; no others piled up for it.
        self.assertEqual(len(slow.frames), 1)


class _Collect:
    def __init__(self) -> None:
        self.frames: list[Any] = []

    def frame(self, frame: Any) -> None:
        self.frames.append(frame)

    def notice(self, message: Any) -> None:
        pass


class DuringAHandoffTest(FilmedCase):
    async def test_the_watch_shows_what_the_person_works_on_and_both_get_pictures(self) -> None:
        handoff = await self.desk.open(self.session, kind="authenticate", instructions="Sign in.")
        person = await Person.arrive(self.served, handoff)
        self.addAsyncCleanup(person.leave)
        watcher = await self.watcher()
        await self.state(watcher, showing=True, handoff="here")
        person_seen, _ = await person.frame()
        watcher_seen, _ = await watcher.frame()

        await person.click(*await centre(self.session, "#target"))
        async with asyncio.timeout(WAIT_SECONDS):
            while await text_of(self.session, "#target-clicks") != "1":
                await asyncio.sleep(0.05)
        # Both streams of pictures run at once.
        await person.frame(after=person_seen["seq"])
        await watcher.frame(after=watcher_seen["seq"])

        await watcher.leave()
        person_seen = (await person.frame())[0]
        await evaluate(self.session, "document.body.append('after the watcher left')")
        await person.frame(after=person_seen["seq"])

        again = await self.watcher()
        await self.state(again, showing=True, handoff="here")
        await finish(self.desk.link(handoff), "done")
        await self.state(again, showing=True, handoff=None)
        seen = (await again.frame())[0]["seq"]
        await evaluate(self.session, "document.body.append('after the handoff')")
        await again.frame(after=seen)
