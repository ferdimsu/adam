"""The daemon as an MCP client sees it: real headless Chrome on the fixture site."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import inspect
import io
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable, Collection, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import mcp_types
import uvicorn
from fixture_site import FixtureSite
from mcp import Client
from test_chrome_page import CHROME, PNG_SIGNATURE, browsers_on, click_as_a_person, data_page

from adam.agent_tools import AgentTools, ToolResult
from adam.chrome.cdp import Connection
from adam.chrome.steps import STEPS_SCHEMA
from adam.config import load_config
from adam.daemon import (
    _serve,
    _to_mcp,
    addressed_to,
    build_desk_app,
    build_servers,
    build_tools,
    startup_notes,
    tell_operator,
)
from adam.handoff import Handoff
from adam.handoff.live import Takeover
from adam.home import init_home
from adam.vault import GENERATED_LENGTH, Account, Vault

TEST_SECONDS = 60.0
SHOP_PASSWORD = "correct horse battery"
CARD_NUMBER = "4242424242424242"


UPLOAD_PAGE = data_page(
    '<button id="pick">Choose a file</button><input id="field" type="file" hidden>'
    '<p id="got"></p><script>'
    "const field = document.getElementById('field');"
    "document.getElementById('pick').onclick = () => field.click();"
    "field.onchange = async () => {"
    "  const [file] = field.files;"
    "  document.getElementById('got').textContent = file.name + ':' + await file.text();"
    "};</script>"
)

class DownloadSite:
    """A page with a link to a file the browser downloads instead of showing."""

    PAGE = b'<!doctype html><title>Download</title><a id="get" href="/report.csv">Report</a>'
    REPORT = b"month,revenue\nNovember,1200\n"

    def __init__(self) -> None:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/report.csv":
                    body, headers = site.REPORT, {
                        "Content-Type": "text/csv",
                        "Content-Disposition": 'attachment; filename="report.csv"',
                    }
                else:
                    body, headers = site.PAGE, {"Content-Type": "text/html"}
                self.send_response(200)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _on_class_loop(test: Callable[[Any], Coroutine[Any, Any, None]]) -> Callable[[Any], None]:
    def run(self: DaemonTest) -> None:
        self.loop.run(asyncio.wait_for(test(self), TEST_SECONDS))

    run.__name__ = test.__name__
    return run


def tests_on_class_loop[T: type](cls: T) -> T:
    for name, member in list(vars(cls).items()):
        if name.startswith("test") and inspect.iscoroutinefunction(member):
            setattr(cls, name, _on_class_loop(member))
    return cls


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class AnswerTest(unittest.TestCase):
    def test_an_answer_is_written_as_it_reads(self) -> None:
        data = {"\u540d\u524d": "\u65e5\u672c\u8a9e \U0001f642", "path": "a\\u00e9", "cut": "half \ud83d"}
        [content] = _to_mcp(ToolResult(data)).content
        assert isinstance(content, mcp_types.TextContent)
        self.assertIn('"\u540d\u524d": "\u65e5\u672c\u8a9e \U0001f642"', content.text)
        content.text.encode()
        self.assertEqual(json.loads(content.text), {**data, "cut": "half \ufffd"})


@tests_on_class_loop
class DaemonTest(unittest.TestCase):
    """One daemon, its two listeners (MCP and the handoff desk), and one browser for all tests.

    A browser connection belongs to the event loop it was made on, so the
    daemon and every test run on one loop for the class.
    """

    loop: ClassVar[asyncio.Runner]
    site: ClassVar[FixtureSite]
    downloads: ClassVar[DownloadSite]
    home: ClassVar[Path]
    profiles: ClassVar[Path]
    tools: ClassVar[AgentTools]
    links: ClassVar[list[str]]
    # When each link was handed out, by the clock of `time.time`.
    notified: ClassVar[list[float]]
    mcp_url: ClassVar[str]
    desk_url: ClassVar[str]
    servers: ClassVar[tuple[uvicorn.Server, uvicorn.Server]]
    serving: ClassVar[list[asyncio.Task[None]]]

    @classmethod
    def setUpClass(cls) -> None:
        if CHROME is None:
            raise unittest.SkipTest("No Chrome or Chromium is installed.")
        cls.loop = asyncio.Runner()
        cls.addClassCleanup(cls.loop.close)
        cls.site = FixtureSite().__enter__()
        cls.addClassCleanup(cls.site.__exit__)
        cls.downloads = DownloadSite()
        cls.addClassCleanup(cls.downloads.close)
        folder = Path(tempfile.mkdtemp(prefix="adam-daemon-test-")).resolve()
        cls.addClassCleanup(shutil.rmtree, folder, ignore_errors=True)
        cls.home, cls.profiles = folder / "home", folder / "profiles"
        init_home(cls.home)
        (cls.home / "adam.toml").write_text(
            f"[daemon]\nport = {free_port()}\n[handoff]\nport = {free_port()}\n"
            f'[browser]\nprofiles_dir = "{cls.profiles}"\nheadless = true\nhuman_speed = 0\n'
            f'[vault]\nfile = "{folder / "vault.json"}"\n'
            f'[proxies]\nfile = "{folder / "proxies.json"}"\n'
        )
        config = load_config(cls.home)
        # The fixture site is the one site this agent has an account for.
        Vault(config.vault_file).put(
            Account(
                name="shop",
                sites=("127.0.0.1",),
                login="adam@shop.example",
                about="The fixture shop",
                secrets={"password": SHOP_PASSWORD, "card_number": CARD_NUMBER},
            )
        )
        cls.mcp_url, cls.desk_url = config.daemon.url, config.handoff_base_url
        cls.links, cls.notified = [], []

        async def remember(handoff: Handoff, link: str) -> None:
            cls.links.append(link)
            cls.notified.append(time.time())

        cls.tools = build_tools(config, notify=remember, wait_seconds=1.0)
        cls.addClassCleanup(cls.require_no_browser_left)
        cls.servers = build_servers(cls.tools, config, log_level="warning")
        cls.serving = [
            cls.loop.get_loop().create_task(server.serve()) for server in cls.servers
        ]
        cls.addClassCleanup(cls.stop_daemon)
        cls.loop.run(cls.until_started())

    @classmethod
    async def until_started(cls) -> None:
        for server, serving in zip(cls.servers, cls.serving):
            while not server.started:
                if serving.done():
                    serving.result()
                await asyncio.sleep(0.01)

    @classmethod
    def stop_daemon(cls) -> None:
        # In the daemon's own order: the agent's side first, which closes the tools.
        for server, serving in zip(cls.servers, cls.serving):
            server.should_exit = True
            cls.loop.run(serving)

    @classmethod
    def require_no_browser_left(cls) -> None:
        left = browsers_on(cls.profiles / "default")
        assert not left, f"a browser of this test is still running: {left}"

    @property
    def workspace(self) -> Path:
        return self.home / "workspace"

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        """The tool's JSON answer, and the MCP result it came in."""
        async with Client(self.mcp_url) as client:
            result = await client.call_tool(name, arguments)
        answer = result.content[0]
        assert isinstance(answer, mcp_types.TextContent), answer
        return json.loads(answer.text), result

    async def run_steps(self, *steps: dict[str, Any], **arguments: Any) -> dict[str, Any]:
        data, _ = await self.call("browser_run", {"steps": list(steps), **arguments})
        return data

    async def finish(self, handoff_id: str, outcome: str, note: str) -> None:
        """What the person's page sends when they press Done or give up."""
        request = urllib.request.Request(
            f"{self.desk_url}/handoff/{handoff_id}/finish",
            data=json.dumps({"outcome": outcome, "note": note}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with await asyncio.to_thread(urllib.request.urlopen, request, timeout=10) as answer:
            self.assertEqual(json.load(answer), {"status": outcome})

    def handoff_id(self) -> str:
        return self.links[-1].rsplit("/", 1)[1]

    async def test_lists_the_tools_with_their_schemas(self) -> None:
        async with Client(self.mcp_url) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            instructions = client.instructions or ""
        self.assertEqual(
            sorted(tools),
            [
                "accounts_change",
                "accounts_create",
                "accounts_list",
                "browser_close",
                "browser_create_profile",
                "browser_run",
                "browser_tabs",
                "human_request",
                "human_wait",
                "secrets_generate",
            ],
        )
        run = tools["browser_run"]
        self.assertEqual(run.input_schema["properties"]["steps"], STEPS_SCHEMA)
        self.assertEqual(run.input_schema["required"], ["steps"])
        assert run.description is not None
        self.assertIn("snapshot", run.description)
        self.assertEqual(tools["human_request"].input_schema["required"], ["kind", "instructions"])
        for word in ("browser_run", "snapshot", "human_request", "human_wait", "HUMAN_IN_CONTROL"):
            self.assertIn(word, instructions)

    async def test_steps_run_in_the_browser(self) -> None:
        data = await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#change"},
            {"do": "read", "selector": "#message", "format": "text"},
        )
        self.assertTrue(data["completed"])
        self.assertEqual(data["steps"][2]["content"], "Clicked")
        self.assertEqual(data["title"], "Fixture: Index")

    async def test_screenshots_arrive_as_images_and_are_saved_in_the_workspace(self) -> None:
        data, result = await self.call(
            "browser_run",
            {
                "steps": [
                    {"do": "goto", "url": self.site.page("index.html")},
                    {"do": "screenshot", "name": "front"},
                ],
                "save_files_to": "shots",
            },
        )
        self.assertEqual(data["steps"][1]["saved_to"], "shots/front.png")
        image = result.content[1]
        self.assertEqual((image.type, image.mime_type), ("image", "image/png"))
        picture = base64.b64decode(image.data)
        self.assertTrue(picture.startswith(PNG_SIGNATURE))
        self.assertEqual((self.workspace / "shots/front.png").read_bytes(), picture)

    async def test_files_are_never_saved_outside_the_workspace(self) -> None:
        (self.workspace / "link").symlink_to(self.home)
        self.addCleanup((self.workspace / "link").unlink)
        for folder in ("..", "../wiki", "/tmp/adam-out", "link", "link/wiki"):
            with self.subTest(folder):
                data, result = await self.call(
                    "browser_run",
                    {"steps": [{"do": "screenshot"}], "save_files_to": folder},
                )
                self.assertTrue(result.is_error)
                self.assertEqual(data["error"]["code"], "INVALID_PATH")
        self.assertFalse((self.home / "screenshot-1.png").exists())

    async def test_an_invalid_step_list_is_refused_with_the_validators_message(self) -> None:
        data, result = await self.call("browser_run", {"steps": [{"do": "fly", "to": "moon"}]})
        self.assertTrue(result.is_error)
        self.assertEqual(data["error"]["code"], "INVALID_STEPS")
        self.assertIn("step 1", data["error"]["message"].lower())
        self.assertIn("fly", data["error"]["message"])
        data, _ = await self.call("browser_run", {})
        self.assertEqual(data["error"]["code"], "INVALID_ARGUMENTS")

    async def test_a_restarted_browser_comes_with_a_notice(self) -> None:
        await self.run_steps({"do": "goto", "url": self.site.page("index.html")})
        await self.tools.browser.close()
        restarted = await self.run_steps({"do": "read", "format": "text", "max_chars": 50})
        self.assertIn("restarted", restarted["notice"])
        again = await self.run_steps({"do": "read", "format": "text", "max_chars": 50})
        self.assertNotIn("notice", again)

    async def test_browser_close_quits_the_browser(self) -> None:
        await self.run_steps({"do": "goto", "url": self.site.page("index.html")})
        self.assertTrue(self.tools.browser.is_open)
        data, _ = await self.call("browser_close", {})
        self.assertEqual(
            data,
            {"closed": True, "profile": "default", "tab": "main", "browser_running": False},
        )
        self.assertFalse(self.tools.browser.is_open)
        self.assertEqual(browsers_on(self.profiles / "default"), [])

    async def tabs(self) -> dict[str, dict[str, dict[str, Any]]]:
        """What browser_tabs lists: per profile, its open tabs by name."""
        data, _ = await self.call("browser_tabs", {})
        return {
            profile["name"]: {tab["name"]: tab for tab in profile["tabs"]}
            for profile in data["profiles"]
        }

    def close_afterwards(self, *tabs: str, profile: str | None = None) -> None:
        """Leave no tab of this test open for the next one."""
        self.addCleanup(lambda: self.loop.run(self.close_tabs(*tabs, profile=profile)))

    async def close_tabs(self, *tabs: str, profile: str | None = None) -> None:
        for tab in tabs:
            arguments = {"tab": tab} | ({"profile": profile} if profile else {})
            await self.call("browser_close", arguments)

    async def test_two_tabs_are_worked_at_the_same_time_and_keep_their_own_pages(self) -> None:
        self.close_afterwards("forms", "lists")
        form, listing = await asyncio.gather(
            self.run_steps(*self.timed_visit("form.html"), tab="forms"),
            self.run_steps(*self.timed_visit("list.html"), tab="lists"),
        )
        for run, title in ((form, "Fixture: Form"), (listing, "Fixture: List")):
            self.assertTrue(run["completed"], run)
            self.assertEqual("Fixture: " + run["steps"][3]["content"], title)
        # Each stayed 600 ms on its page, and they did so during the same time.
        began = max(run["steps"][1]["value"] for run in (form, listing))
        ended = min(run["steps"][4]["value"] for run in (form, listing))
        self.assertGreater(ended - began, 300)

        # Each tab still has its page in the next call.
        again = await self.run_steps({"do": "read", "selector": "h1", "format": "text"}, tab="forms")
        self.assertEqual(again["title"], "Fixture: Form")
        open_tabs = (await self.tabs())["default"]
        self.assertEqual(open_tabs["forms"]["url"], self.site.page("form.html"))
        self.assertEqual(open_tabs["lists"]["title"], "Fixture: List")
        self.assertIs(open_tabs["lists"]["person_has_it"], False)

        closed, _ = await self.call("browser_close", {"tab": "forms"})
        self.assertEqual((closed["closed"], closed["browser_running"]), (True, True))
        self.assertEqual(
            sorted(set((await self.tabs())["default"]) & {"forms", "lists"}), ["lists"]
        )
        again, _ = await self.call("browser_close", {"tab": "forms"})
        self.assertIs(again["closed"], False)

    def aged(self, tab: str, minutes: float) -> None:
        """Have a tab of the default profile last used that much earlier."""
        state = self.tools._tabs["default", tab]  # pyright: ignore[reportPrivateUsage]
        state.used_at -= minutes * 60

    async def test_the_list_says_how_long_each_tab_was_idle(self) -> None:
        self.close_afterwards("older", "newer")
        for tab in ("older", "newer"):
            await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab=tab)
        self.aged("older", 2.5)
        # Listing a tab is not using it; working in it is.
        for _ in range(2):
            listed = (await self.tabs())["default"]
            self.assertEqual((listed["older"]["idle_minutes"], listed["newer"]["idle_minutes"]), (2, 0))
        await self.run_steps({"do": "read", "selector": "h1", "format": "text"}, tab="older")
        self.assertEqual((await self.tabs())["default"]["older"]["idle_minutes"], 0)

    async def test_a_tab_is_not_idle_while_a_call_works_in_it(self) -> None:
        self.close_afterwards("busy")
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="busy")
        run = asyncio.create_task(self.run_steps({"do": "wait", "ms": 1500}, tab="busy"))
        await asyncio.sleep(0.5)
        self.aged("busy", 10)
        self.assertFalse(run.done())
        self.assertEqual((await self.tabs())["default"]["busy"]["idle_minutes"], 0)
        await run
        self.assertEqual((await self.tabs())["default"]["busy"]["idle_minutes"], 0)

    async def test_a_tab_closed_while_a_call_waits_for_it_keeps_one_lock(self) -> None:
        self.close_afterwards("keeps", "reused")
        for tab in ("keeps", "reused"):
            await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab=tab)
        state = self.tools._tabs["default", "reused"]  # pyright: ignore[reportPrivateUsage]
        async with state.lock:
            closing = asyncio.create_task(self.call("browser_close", {"tab": "reused"}))
            await asyncio.sleep(0.3)
            waiting = asyncio.create_task(self.run_steps({"do": "wait", "ms": 1500}, tab="reused"))
            await asyncio.sleep(0.3)
        await closing
        await asyncio.sleep(0.5)
        self.aged("reused", 10)
        self.assertFalse(waiting.done())
        self.assertEqual((await self.tabs())["default"]["reused"]["idle_minutes"], 0)
        self.assertNotIn("notice", await waiting)

    async def test_a_tab_a_person_has_is_not_idle(self) -> None:
        self.close_afterwards("handed")
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")}, tab="handed")
        await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in.", "tab": "handed"},
        )
        self.aged("handed", 10)
        listed = (await self.tabs())["default"]["handed"]
        self.assertEqual((listed["person_has_it"], listed["idle_minutes"]), (True, 0))

        # The person finishes while nobody waits for them, and it is noticed later.
        await self.finish(self.handoff_id(), "done", "Logged in.")
        page = self.tools.browser.tabs["handed"]
        handling = (page.accept_dialogs, page.close_new_tabs)
        self.assertEqual(handling, (False, False))
        self.aged("handed", 5)
        # Not even the desk remembers the request by then.
        with mock.patch.object(self.tools.desk, "_clock", lambda: time.time() + 86_400):
            self.tools.desk._forget_old()  # pyright: ignore[reportPrivateUsage]
        listed = (await self.tabs())["default"]["handed"]
        self.assertEqual((listed["person_has_it"], listed["idle_minutes"]), (False, 5))
        # Listing only looks: the page's dialogs and windows are still the person's.
        self.assertEqual((page.accept_dialogs, page.close_new_tabs), handling)
        await self.run_steps({"do": "read", "selector": "h1", "format": "text"}, tab="handed")
        self.assertEqual((page.accept_dialogs, page.close_new_tabs), (True, True))

    async def test_a_window_is_not_idle_while_a_person_has_the_tab_that_opened_it(self) -> None:
        self.close_afterwards("signin", "signin-popup")
        opened = await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="signin",
        )
        self.assertEqual(opened["steps"][1]["new_tab"]["tab"], "signin-popup")
        await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in.", "tab": "signin"},
        )
        self.aged("signin-popup", 10)
        listed = (await self.tabs())["default"]["signin-popup"]
        self.assertEqual((listed["person_has_it"], listed["idle_minutes"]), (True, 0))
        # It was in use until the person finished, and counts from then on.
        await self.finish(self.handoff_id(), "done", "Logged in.")
        self.assertEqual((await self.tabs())["default"]["signin-popup"]["idle_minutes"], 0)
        self.aged("signin-popup", 3)
        self.assertEqual((await self.tabs())["default"]["signin-popup"]["idle_minutes"], 3)

    async def test_a_tab_is_not_idle_while_its_request_is_ending(self) -> None:
        self.close_afterwards("ending")
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")}, tab="ending")
        await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in.", "tab": "ending"},
        )
        self.aged("ending", 10)
        stop, stopping, go_on = Takeover.stop, asyncio.Event(), asyncio.Event()

        async def held_up(takeover: Takeover) -> None:
            stopping.set()
            await go_on.wait()
            await stop(takeover)

        with mock.patch.object(Takeover, "stop", held_up):
            finishing = asyncio.create_task(self.finish(self.handoff_id(), "done", ""))
            await stopping.wait()
            listed = (await self.tabs())["default"]["ending"]
            go_on.set()
            await finishing
        self.assertEqual(listed["idle_minutes"], 0)

    async def test_a_window_left_open_is_not_mixed_up_with_a_new_tab_of_its_openers_name(
        self,
    ) -> None:
        self.close_afterwards("named", "named-popup")
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="named",
        )
        await self.close_tabs("named")
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")}, tab="named")
        self.aged("named-popup", 10)
        await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in.", "tab": "named"},
        )
        self.assertEqual((await self.tabs())["default"]["named-popup"]["idle_minutes"], 10)
        await self.finish(self.handoff_id(), "done", "Logged in.")
        self.assertEqual((await self.tabs())["default"]["named-popup"]["idle_minutes"], 10)

    async def test_a_window_that_closed_itself_unused_leaves_nothing_behind(self) -> None:
        self.close_afterwards("opener")
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="opener",
        )
        states = self.tools._tabs  # pyright: ignore[reportPrivateUsage]
        self.assertIn(("default", "opener-popup"), states)
        page = self.tools.browser.tabs["opener-popup"]
        await page.session.connection.send(
            "Target.closeTarget", {"targetId": page.session.target_id}
        )
        while "opener-popup" in self.tools.browser.tabs:
            await asyncio.sleep(0.01)
        await self.run_steps({"do": "read", "selector": "h1", "format": "text"}, tab="opener")
        self.assertNotIn(("default", "opener-popup"), states)

    async def test_a_closed_tab_leaves_nothing_behind(self) -> None:
        self.close_afterwards("keeps")
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="keeps")
        before = set(self.tools._tabs)  # pyright: ignore[reportPrivateUsage]
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="passing")
        await self.close_tabs("passing", "never-opened")
        self.assertEqual(set(self.tools._tabs), before)  # pyright: ignore[reportPrivateUsage]

    async def test_reading_the_memory_holds_up_nothing_else(self) -> None:
        self.close_afterwards("moving")
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="moving")

        def slowly(groups: Collection[int]) -> dict[int, int]:
            time.sleep(1.0)
            return {group: 7 for group in groups}

        with mock.patch("adam.agent_tools.memory_of_groups", slowly):
            listing = asyncio.create_task(self.call("browser_tabs", {}))
            longest, last = 0.0, time.monotonic()
            while not listing.done():
                await asyncio.sleep(0.01)
                longest, last = max(longest, time.monotonic() - last), time.monotonic()
        self.assertEqual((await listing)[0]["profiles"][0]["memory_mb"], 7)
        self.assertLess(longest, 0.5)

    async def test_listing_the_tabs_sends_nothing_to_their_pages(self) -> None:
        self.close_afterwards("quiet", "hung")
        for tab in ("quiet", "hung"):
            await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab=tab)
        await self.run_steps(
            {"do": "evaluate", "expression": "void setTimeout(() => { for (;;); }, 200)"}, tab="hung"
        )
        await asyncio.sleep(0.4)
        sent: list[tuple[str, str | None]] = []
        send = Connection.send

        async def noted(
            connection: Connection, method: str, *arguments: Any, **options: Any
        ) -> dict[str, Any]:
            session = options.get("session_id") or (arguments[1] if len(arguments) > 1 else None)
            sent.append((method, session))
            return await send(connection, method, *arguments, **options)

        began = time.monotonic()
        with mock.patch.object(Connection, "send", noted):
            listed = (await self.tabs())["default"]
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(set(sent), {("Target.getTargetInfo", None)})
        # A page that hangs is listed like any other.
        for tab in ("quiet", "hung"):
            self.assertEqual(listed[tab]["url"], self.site.page("list.html"))
            self.assertEqual(listed[tab]["title"], "Fixture: List")

    async def test_the_list_says_what_a_running_browser_takes(self) -> None:
        self.close_afterwards("big")
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="big")
        profile = (await self.call("browser_tabs", {}))[0]["profiles"][0]
        if not sys.platform.startswith("linux"):
            self.assertNotIn("memory_mb", profile)
            return
        await self.run_steps(
            {"do": "evaluate", "expression": "(self.kept = new Uint8Array(200e6).fill(1)).length"},
            tab="big",
        )
        after = (await self.call("browser_tabs", {}))[0]["profiles"][0]
        self.assertGreater(after["memory_mb"], profile["memory_mb"] + 100)

    async def test_a_tab_name_must_be_plain(self) -> None:
        for name in ("Main", "a b", "../x", "", 3):
            with self.subTest(name):
                data, result = await self.call(
                    "browser_run", {"steps": [{"do": "read"}], "tab": name}
                )
                self.assertTrue(result.is_error)
                self.assertEqual(data["error"]["code"], "INVALID_ARGUMENTS")

    async def test_a_person_has_one_tab_while_the_agent_works_in_another(self) -> None:
        self.close_afterwards("login", "research")
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")}, tab="login")
        await self.run_steps({"do": "goto", "url": self.site.page("list.html")}, tab="research")
        asked, _ = await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in.", "tab": "login"},
        )
        self.assertEqual(asked["status"], "waiting")
        handoff_id = self.handoff_id()

        refused, result = await self.call(
            "browser_run", {"steps": [{"do": "read"}], "tab": "login"}
        )
        self.assertTrue(result.is_error)
        self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
        free = await self.run_steps(
            {"do": "read", "selector": "h1", "format": "text"}, tab="research"
        )
        self.assertTrue(free["completed"], free)
        self.assertEqual(free["title"], "Fixture: List")
        open_tabs = (await self.tabs())["default"]
        self.assertIs(open_tabs["login"]["person_has_it"], True)
        self.assertIs(open_tabs["research"]["person_has_it"], False)

        await self.finish(handoff_id, "done", "Logged in.")
        done, _ = await self.call("human_wait", {"id": asked["id"]})
        self.assertEqual((done["status"], done["tab"], done["profile"]), ("done", "login", "default"))
        # The daemon's record has it, beside the vault, by the id the agent was given.
        recorded = [
            json.loads(line)
            for line in load_config(self.home).requests_file.read_text().splitlines()
            if f'"id": "{asked["id"]}"' in line
        ]
        self.assertEqual([line["event"] for line in recorded], ["opened", "ended"])
        self.assertEqual(
            (recorded[0]["profile"], recorded[0]["tab"], recorded[0]["link"]),
            ("default", "login", self.links[-1]),
        )
        self.assertEqual(recorded[1]["outcome"], "done")
        self.assertEqual(done["url"], self.site.page("form.html"))
        back = await self.run_steps({"do": "read", "selector": "h1", "format": "text"}, tab="login")
        self.assertTrue(back["completed"], back)

    async def test_a_new_profile_is_another_identity_with_a_browser_of_its_own(self) -> None:
        self.close_afterwards("main", "again")
        self.close_afterwards("main", profile="second-shop")
        unknown, result = await self.call(
            "browser_run", {"steps": [{"do": "read"}], "profile": "second-shop"}
        )
        self.assertTrue(result.is_error)
        self.assertEqual(unknown["error"]["code"], "UNKNOWN_PROFILE")
        self.assertIn("browser_create_profile", unknown["error"]["message"])

        created, _ = await self.call("browser_create_profile", {"name": "second-shop"})
        self.assertEqual(created["created"], "second-shop")
        for name, code in (("second-shop", "PROFILE_EXISTS"), ("../escape", "INVALID_NAME")):
            refused, result = await self.call("browser_create_profile", {"name": name})
            self.assertTrue(result.is_error)
            self.assertEqual(refused["error"]["code"], code)
        self.assertFalse((self.profiles.parent / "escape").exists())

        page = self.site.page("index.html")
        cookie = {"do": "evaluate", "expression": "document.cookie"}
        await self.run_steps(
            {"do": "goto", "url": page},
            {"do": "evaluate", "expression": "document.cookie = 'who=first; max-age=600'"},
        )
        same = await self.run_steps({"do": "goto", "url": page}, cookie, tab="again")
        self.assertEqual(same["steps"][1]["value"], "who=first")
        other = await self.run_steps({"do": "goto", "url": page}, cookie, profile="second-shop")
        self.assertEqual(other["steps"][1]["value"], "")

        listed = await self.tabs()
        self.assertEqual(sorted(listed), ["default", "second-shop"])
        self.assertEqual(sorted(listed["default"]), ["again", "main"])
        self.assertEqual(listed["second-shop"]["main"]["url"], page)
        self.assertTrue(browsers_on(self.profiles / "second-shop"))

        closed, _ = await self.call("browser_close", {"profile": "second-shop"})
        self.assertEqual((closed["closed"], closed["browser_running"]), (True, False))
        self.assertEqual(browsers_on(self.profiles / "second-shop"), [])

    async def test_a_file_from_the_workspace_is_uploaded(self) -> None:
        (self.workspace / "papers").mkdir(exist_ok=True)
        (self.workspace / "papers" / "invoice.txt").write_text("total 12")
        data = await self.run_steps(
            {"do": "goto", "url": UPLOAD_PAGE},
            {"do": "upload", "selector": "#pick", "files": ["papers/invoice.txt"]},
            {"do": "wait", "text": "invoice.txt:total 12"},
        )
        self.assertTrue(data["completed"], data)
        self.assertEqual(data["steps"][1]["files"], ["papers/invoice.txt"])
        # The page got a copy: nothing in the answer says where it is kept.
        self.assertNotIn("adam-upload-", json.dumps(data))

    async def test_only_files_inside_the_workspace_are_uploaded(self) -> None:
        (self.home / "private.txt").write_text("not the agent's to send")
        self.addCleanup((self.home / "private.txt").unlink)
        (self.workspace / "shortcut.txt").symlink_to(self.home / "private.txt")
        self.addCleanup((self.workspace / "shortcut.txt").unlink)
        await self.run_steps({"do": "goto", "url": UPLOAD_PAGE})
        for name in ("../private.txt", str(self.home / "private.txt"), "shortcut.txt", "none.txt"):
            with self.subTest(name):
                data = await self.run_steps(
                    {"do": "upload", "selector": "#pick", "files": [name]}
                )
                self.assertFalse(data["completed"])
                self.assertEqual(data["steps"][0]["error"]["code"], "INVALID_PATH")
        read = await self.run_steps({"do": "read", "selector": "#got", "format": "text"})
        self.assertEqual(read["steps"][0]["content"], "")

    async def test_file_choosers_stay_caught_after_a_person_had_the_page(self) -> None:
        await self.run_steps({"do": "goto", "url": UPLOAD_PAGE})
        asked, _ = await self.call(
            "human_request", {"kind": "other", "instructions": "Have a look."}
        )
        waiting = asyncio.ensure_future(self.call("human_wait", {"id": asked["id"]}))
        await asyncio.sleep(0.2)
        await self.finish(self.handoff_id(), "done", "Looked.")
        await waiting
        # No system file dialog opens on the machine: the click says what happened.
        data = await self.run_steps({"do": "click", "selector": "#pick"})
        self.assertIn("upload step", data["steps"][0]["file_chooser"])

    async def test_the_agent_sees_its_accounts_without_their_secrets(self) -> None:
        data, result = await self.call("accounts_list", {})
        self.assertEqual(
            data,
            {
                "accounts": [
                    {
                        "name": "shop",
                        "about": "The fixture shop",
                        "login": "adam@shop.example",
                        "sites": ["127.0.0.1"],
                        "secrets": ["shop.card_number", "shop.password"],
                        "made_by": "operator",
                    }
                ]
            },
        )
        self.assertNotIn(SHOP_PASSWORD, result.content[0].text)

    async def test_a_stored_password_is_typed_and_never_comes_back(self) -> None:
        data, result = await self.call(
            "browser_run",
            {
                "steps": [
                    {"do": "goto", "url": self.site.page("form.html")},
                    {"do": "type", "selector": "#name", "text": "Adam"},
                    {"do": "type", "selector": "#password", "secret": "shop.password"},
                    {"do": "read", "selector": "#live-password-length", "format": "text"},
                    # A card number goes into a field that shows what it holds.
                    {"do": "type", "selector": "#city", "secret": "shop.card_number", "clear": True},
                    {"do": "snapshot"},
                    {"do": "read", "selector": "#live", "format": "text"},
                    {"do": "evaluate", "expression": "document.querySelector('#city').value"},
                    {"do": "click", "selector": "#submit"},
                    {"do": "read", "format": "text"},
                ]
            },
        )
        steps = data["steps"]
        self.assertTrue(data["completed"], data)
        self.assertEqual(
            steps[2],
            {"do": "type", "ok": True, "selector": "#password", "secret": "shop.password"},
        )
        # The page did get the real values.
        self.assertEqual(steps[3]["content"], str(len(SHOP_PASSWORD)))
        self.assertEqual(steps[7]["value"], "[secret shop.card_number]")
        # Wherever a value would come back, its name comes back in its place.
        everything = result.content[0].text
        self.assertNotIn(SHOP_PASSWORD, everything)
        self.assertNotIn(CARD_NUMBER, everything)
        city = next(e for e in steps[5]["elements"] if e["selector"] == 'input[name="city"]')
        self.assertEqual(city["value"], "[secret shop.card_number]")
        self.assertIn("[secret shop.card_number]", steps[6]["content"])
        # The form was sent with them, and the page that answers shows them too.
        self.assertIn("[secret shop.password]", steps[9]["content"])
        self.assertIn("Adam", steps[9]["content"])

    async def test_a_secret_is_not_typed_into_another_site(self) -> None:
        elsewhere = self.site.page("form.html").replace("127.0.0.1", "localhost")
        for address in (elsewhere, data_page('<input id="password" type="password">')):
            with self.subTest(address=address[:40]):
                data = await self.run_steps(
                    {"do": "goto", "url": address},
                    {"do": "type", "selector": "#password", "secret": "shop.password"},
                )
                refused = data["steps"][1]["error"]
                self.assertEqual(refused["code"], "WRONG_SITE")
                self.assertIn("127.0.0.1", refused["message"])
                self.assertNotIn(SHOP_PASSWORD, json.dumps(data))
        unknown = await self.run_steps(
            {"do": "type", "selector": "#password", "secret": "shop.pin"}
        )
        self.assertEqual(unknown["steps"][0]["error"]["code"], "UNKNOWN_SECRET")
        self.assertIn("shop.password", unknown["steps"][0]["error"]["message"])

    async def test_an_account_added_while_the_daemon_runs_can_be_used(self) -> None:
        vault = Vault(load_config(self.home).vault_file)
        vault.put(Account(name="later", sites=("127.0.0.1",), secrets={"password": "added later"}))
        self.addCleanup(vault.remove, "later")
        data = await self.run_steps(
            {"do": "goto", "url": self.site.page("form.html")},
            {"do": "type", "selector": "#password", "secret": "later.password"},
            {"do": "read", "selector": "#live-password-length", "format": "text"},
        )
        self.assertEqual(data["steps"][2]["content"], str(len("added later")))
        listed, _ = await self.call("accounts_list", {})
        self.assertEqual([account["name"] for account in listed["accounts"]], ["later", "shop"])

    @property
    def vault(self) -> Vault:
        """The daemon's vault, as the operator sees it: values and all."""
        return Vault(load_config(self.home).vault_file)

    async def answer(self, name: str, arguments: dict[str, Any], answers: list[str]) -> dict[str, Any]:
        """A tool's answer that must not be an error; its text is added to `answers`."""
        data, result = await self.call(name, arguments)
        answers.append(result.content[0].text)
        self.assertFalse(result.is_error, data)
        return data

    async def test_the_agent_signs_up_with_a_password_it_never_sees(self) -> None:
        email = "adam@fixture.example"
        self.addCleanup(self.vault.remove, "fixture")
        answers: list[str] = []
        with self.assertLogs("adam", level="DEBUG") as logs:
            created = await self.answer(
                "accounts_create",
                {"name": "fixture", "sites": ["127.0.0.1"], "login": email, "about": "The fixture site"},
                answers,
            )
            made = await self.answer(
                "secrets_generate", {"secret": "fixture.password", "length": 24}, answers
            )
            signup = await self.answer(
                "browser_run",
                {
                    "steps": [
                        {"do": "goto", "url": self.site.page("signup.html")},
                        {"do": "type", "selector": "#email", "text": email},
                        {"do": "type", "selector": "#password", "secret": "fixture.password"},
                        {"do": "type", "selector": "#confirm", "secret": "fixture.password"},
                        {"do": "snapshot"},
                        {"do": "click", "selector": "#submit"},
                        {"do": "read", "selector": "#result", "format": "text"},
                    ]
                },
                answers,
            )
            login = await self.answer(
                "browser_run",
                {
                    "steps": [
                        {"do": "goto", "url": self.site.page("login.html")},
                        {"do": "type", "selector": "#email", "text": email},
                        {"do": "type", "selector": "#password", "secret": "fixture.password",
                         "submit": True},
                        {"do": "wait", "selector": "#result"},
                        {"do": "read", "selector": "#result", "format": "text"},
                    ]
                },
                answers,
            )
            listed = await self.answer("accounts_list", {}, answers)
        account = self.vault.get("fixture")
        assert account is not None
        value = account.secrets["password"]
        self.assertEqual(len(value), 24)

        self.assertEqual(
            created["created"],
            {
                "name": "fixture",
                "about": "The fixture site",
                "login": email,
                "sites": ["127.0.0.1"],
                "secrets": [],
                "made_by": "you",
            },
        )
        self.assertEqual(
            (made["secret"], made["length"], made["characters"]),
            ("fixture.password", 24, "letters_digits_symbols"),
        )
        self.assertTrue(signup["completed"], signup)
        self.assertEqual(signup["steps"][6]["content"], f"Account created for {email}.")
        # The page was given the same value twice, and it is the one stored.
        (sent,) = [fields for fields in self.site.signups if fields["email"] == email]
        self.assertEqual((sent["password"], sent["confirm"]), (value, value))
        # And the site takes it again later.
        self.assertTrue(login["completed"], login)
        self.assertEqual(login["steps"][-1]["content"], f"Welcome, {email}.")
        mine = next(entry for entry in listed["accounts"] if entry["name"] == "fixture")
        self.assertEqual((mine["secrets"], mine["made_by"]), (["fixture.password"], "you"))
        # Nothing the agent was told held the value, nor did the daemon's log.
        self.assertEqual(len(answers), 5)
        for answer in answers:
            self.assertNotIn(value, answer)
        for line in logs.output:
            self.assertNotIn(value, line)
        self.assertTrue(any("fixture.password generated" in line for line in logs.output), logs.output)

    async def refused(self, name: str, arguments: dict[str, Any], code: str, words: str) -> str:
        """The message of a refusal the agent gets; it never holds a secret's value."""
        data, result = await self.call(name, arguments)
        self.assertTrue(result.is_error, data)
        self.assertEqual(data["error"]["code"], code, data)
        self.assertIn(words, data["error"]["message"])
        for account in self.vault.accounts():
            for value in account.secrets.values():
                self.assertNotIn(value, result.content[0].text)
        return data["error"]["message"]

    async def test_what_the_agent_cannot_do_to_the_vault(self) -> None:
        vault = self.vault
        vault.put(Account("theirs", ("127.0.0.1",), "op", "The operator's", {"password": "operator-set"}))
        self.addCleanup(vault.remove, "theirs")
        self.addCleanup(vault.remove, "mine")
        await self.answer("accounts_create", {"name": "mine", "sites": ["127.0.0.1"]}, [])
        operators = vault.get("theirs")
        for name, arguments, code, words in (
            ("accounts_create", {"name": "theirs", "sites": ["example.com"]}, "ACCOUNT_EXISTS",
             "only your operator can change them"),
            ("accounts_create", {"name": "mine", "sites": ["127.0.0.1"]}, "ACCOUNT_EXISTS",
             "choose another name, such as mine-2"),
            ("accounts_create", {"name": "wide", "sites": ["com"]}, "SITE_TOO_BROAD",
             "top-level domain"),
            ("accounts_create", {"name": "wide", "sites": ["0.0.1"]}, "SITE_TOO_BROAD",
             "not a whole IP address"),
            ("accounts_create", {"name": "wide", "sites": ["github.io"]}, "SITE_TOO_BROAD",
             "anybody can have a site under github.io"),
            ("accounts_create", {"name": "Wide", "sites": ["wide.example"]}, "INVALID_NAME",
             "lower-case"),
            ("secrets_generate", {"secret": "theirs.password"}, "SECRET_EXISTS",
             "Choose another name, such as theirs.password_2"),
            ("secrets_generate", {"secret": "nobody.password"}, "UNKNOWN_ACCOUNT", "accounts_create"),
            ("secrets_generate", {"secret": "mine.pin", "length": 4}, "INVALID_LENGTH", "8 to 64"),
            ("accounts_change", {"name": "theirs", "login": "me"}, "NOT_YOURS",
             "only they can change it"),
            ("accounts_change", {"name": "mine", "sites": ["localhost"]}, "INVALID_ARGUMENTS",
             "sites"),
        ):
            with self.subTest(name=name, arguments=arguments):
                await self.refused(name, arguments, code, words)
        self.assertEqual(vault.get("theirs"), operators)
        self.assertEqual([account.name for account in vault.accounts()], ["mine", "shop", "theirs"])
        # No tool deletes or replaces anything.
        async with Client(self.mcp_url) as client:
            names = [tool.name for tool in (await client.list_tools()).tools]
        undoing = {"delete", "remove", "replace", "set"}
        self.assertEqual([name for name in names if undoing & set(name.split("_"))], [])

        # Its own account's login and description it may change; never its sites.
        changed = await self.answer("accounts_change", {"name": "mine", "login": "adam-1"}, [])
        self.assertEqual((changed["changed"]["login"], changed["changed"]["sites"]), ("adam-1", ["127.0.0.1"]))

        # A new secret on the operator's account is typed into that account's sites only.
        await self.answer("secrets_generate", {"secret": "theirs.password_2"}, [])
        typed = await self.run_steps(
            {"do": "goto", "url": self.site.page("form.html")},
            {"do": "type", "selector": "#password", "secret": "theirs.password_2"},
            {"do": "read", "selector": "#live-password-length", "format": "text"},
        )
        self.assertEqual(typed["steps"][2]["content"], str(GENERATED_LENGTH))
        elsewhere = self.site.page("form.html").replace("127.0.0.1", "localhost")
        for address in (elsewhere, data_page('<input id="password" type="password">')):
            with self.subTest(address=address[:40]):
                data = await self.run_steps(
                    {"do": "goto", "url": address},
                    {"do": "type", "selector": "#password", "secret": "theirs.password_2"},
                )
                self.assertEqual(data["steps"][1]["error"]["code"], "WRONG_SITE")
        theirs = vault.get("theirs")
        assert theirs is not None
        self.assertEqual(theirs.secrets["password"], "operator-set")
        self.assertEqual(list(theirs.agent_secrets), ["password_2"])

    async def test_a_key_a_page_shows_is_kept_and_typed_back_by_name(self) -> None:
        api_key, webhook, code = "fx_live_4hT9qL2mZ8vR1nW6", "whsec_P7d3Kc9Xb2Lq", "4821-9037"
        self.addCleanup(self.vault.remove, "keys")
        answers: list[str] = []
        await self.answer("accounts_create", {"name": "keys", "sites": ["127.0.0.1"]}, answers)
        with self.assertLogs("adam", level="DEBUG") as logs:
            kept = await self.answer(
                "browser_run",
                {
                    "steps": [
                        {"do": "goto", "url": self.site.page("keys.html")},
                        {"do": "keep", "selector": "#api-key", "secret": "keys.api_key"},
                        {"do": "keep", "selector": "#webhook-secret", "secret": "keys.webhook"},
                        {"do": "keep", "selector": "#backup-code-1", "secret": "keys.backup_code_1"},
                        {"do": "read", "selector": "#keys", "format": "text"},
                        {"do": "snapshot"},
                    ]
                },
                answers,
            )
        self.assertTrue(kept["completed"], kept)
        self.assertEqual(
            kept["steps"][1],
            {"do": "keep", "ok": True, "selector": "#api-key", "secret": "keys.api_key", "length": 24},
        )
        self.assertEqual(kept["steps"][2]["length"], len(webhook))
        keys = self.vault.get("keys")
        assert keys is not None
        self.assertEqual(
            dict(keys.secrets), {"api_key": api_key, "webhook": webhook, "backup_code_1": code}
        )
        self.assertEqual(sorted(keys.agent_secrets), ["api_key", "backup_code_1", "webhook"])
        # From then on the page shows the names in their place, in the same answer too.
        shown = kept["steps"][4]["content"]
        for name in ("keys.api_key", "keys.backup_code_1"):
            self.assertIn(f"[secret {name}]", shown)
        field = next(e for e in kept["steps"][5]["elements"] if e["selector"] == "#webhook-secret")
        self.assertEqual(field["value"], "[secret keys.webhook]")

        # It is typed back by name, and the page gets the value itself.
        typed = await self.answer(
            "browser_run",
            {
                "steps": [
                    {"do": "goto", "url": self.site.page("form.html")},
                    {"do": "type", "selector": "#name", "secret": "keys.api_key"},
                    {"do": "read", "selector": "#live-name", "format": "text"},
                ]
            },
            answers,
        )
        self.assertEqual(typed["steps"][2]["content"], "[secret keys.api_key]")
        for answer in answers:
            for value in (api_key, webhook, code):
                self.assertNotIn(value, answer)
        for line in logs.output:
            for value in (api_key, webhook, code):
                self.assertNotIn(value, line)

        # What is not kept, and why.
        elsewhere = self.site.page("keys.html").replace("127.0.0.1", "localhost")
        for steps, code_, words in (
            ([{"do": "goto", "url": self.site.page("keys.html")},
              {"do": "keep", "selector": "#api-key", "secret": "keys.api_key"}],
             "SECRET_EXISTS", "keys.api_key_2"),
            ([{"do": "keep", "selector": "#pin", "secret": "keys.pin"}], "TOO_SHORT", "at least 6"),
            ([{"do": "keep", "selector": "#nothing", "secret": "keys.pin"}],
             "SELECTOR_NOT_FOUND", "#nothing"),
            ([{"do": "keep", "selector": "#api-key", "secret": "nobody.api_key"}],
             "UNKNOWN_ACCOUNT", "accounts_create"),
            ([{"do": "goto", "url": elsewhere},
              {"do": "keep", "selector": "#backup-code-2", "secret": "keys.backup_code_2"}],
             "WRONG_SITE", "belongs to 127.0.0.1"),
            # A stored secret typed into a field is not copied out of it.
            ([{"do": "goto", "url": self.site.page("form.html")},
              {"do": "type", "selector": "#name", "secret": "shop.password"},
              {"do": "keep", "selector": "#name", "secret": "keys.copy"}],
             "HOLDS_SECRET", "shop.password"),
        ):
            with self.subTest(code=code_):
                data, result = await self.call("browser_run", {"steps": steps})
                self.assertFalse(data["completed"], data)
                error = data["steps"][-1]["error"]
                self.assertEqual(error["code"], code_, data)
                self.assertIn(words, error["message"])
                self.assertNotIn(SHOP_PASSWORD, result.content[0].text)
        self.assertEqual(sorted(self.vault.get("keys").secrets), ["api_key", "backup_code_1", "webhook"])  # type: ignore[union-attr]

    async def test_with_the_switch_off_only_the_operator_adds(self) -> None:
        tools = AgentTools(
            self.tools.profiles, self.tools.desk, None, vault=self.vault, vault_writes=False
        )
        before = self.vault.accounts()
        for name, arguments in (
            ("accounts_create", {"name": "mine", "sites": ["127.0.0.1"]}),
            ("accounts_change", {"name": "shop", "login": "me"}),
            ("secrets_generate", {"secret": "shop.password_2"}),
        ):
            with self.subTest(name=name):
                result = await tools.call(name, arguments)
                self.assertEqual(result.data["error"]["code"], "NOT_ALLOWED")
                self.assertIn("Only your operator can add", result.data["error"]["message"])
        self.close_afterwards("switched-off")
        kept = await tools.call(
            "browser_run",
            {
                "steps": [
                    {"do": "goto", "url": self.site.page("keys.html")},
                    {"do": "keep", "selector": "#api-key", "secret": "shop.api_key"},
                ],
                "tab": "switched-off",
            },
        )
        error = kept.data["steps"][1]["error"]
        self.assertEqual(error["code"], "NOT_ALLOWED")
        self.assertIn("Only your operator can add secrets", error["message"])
        self.assertEqual(self.vault.accounts(), before)

    async def test_downloads_land_in_the_workspace(self) -> None:
        data = await self.run_steps(
            {"do": "goto", "url": self.downloads.url},
            {"do": "click", "selector": "#get"},
        )
        self.assertTrue(data["completed"], data)
        report = self.workspace / "downloads" / "report.csv"
        deadline = time.monotonic() + 10
        while not report.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        self.assertEqual(report.read_bytes(), DownloadSite.REPORT)

    async def test_a_person_takes_over_the_browser_and_gives_it_back(self) -> None:
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")})
        asked, _ = await self.call(
            "human_request",
            {"kind": "authenticate", "instructions": "Log in as the shop owner."},
        )
        self.assertEqual(asked["status"], "waiting")
        request = asked["id"]
        handoff_id = self.handoff_id()
        self.assertNotIn(handoff_id, json.dumps(asked))

        for name, arguments in (
            ("browser_run", {"steps": [{"do": "read"}]}),
            ("browser_close", {}),
            ("human_request", {"kind": "captcha", "instructions": "Solve it."}),
        ):
            with self.subTest(name):
                refused, result = await self.call(name, arguments)
                self.assertTrue(result.is_error)
                self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
                self.assertIn(request, refused["error"]["message"])
        self.assertTrue(self.tools.browser.is_open)

        waiting = asyncio.ensure_future(self.call("human_wait", {"id": request}))
        await asyncio.sleep(0.2)
        await self.finish(handoff_id, "done", "Logged in.")
        done, _ = await waiting
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["note"], "Logged in.")
        self.assertEqual(done["url"], self.site.page("form.html"))
        self.assertEqual(done["title"], "Fixture: Form")
        self.assertNotIn(handoff_id, json.dumps(done))

        after = await self.run_steps({"do": "read", "selector": "h1", "format": "text"})
        self.assertTrue(after["completed"])
        again, _ = await self.call("human_wait", {"id": request})
        self.assertEqual(again["status"], "done")

    async def test_the_tab_stays_the_persons_until_it_has_been_given_back(self) -> None:
        await self.run_steps({"do": "goto", "url": self.site.page("form.html")})
        asked, _ = await self.call(
            "human_request", {"kind": "authenticate", "instructions": "Log in."}
        )
        giving_back = threading.Event()
        stop = Takeover.stop

        async def slow(takeover: Takeover) -> None:
            while not giving_back.is_set():
                await asyncio.sleep(0.02)
            await stop(takeover)

        with (
            mock.patch.object(Takeover, "stop", slow),
            mock.patch.object(self.tools, "_wait_seconds", 0.3),
        ):
            finishing = asyncio.ensure_future(self.finish(self.handoff_id(), "done", ""))
            try:
                await asyncio.sleep(0.3)
                refused = await self.run_steps({"do": "read"})
                self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
                standing, _ = await self.call("human_wait", {"id": asked["id"]})
                self.assertEqual(standing["status"], "waiting")
                self.assertIn("being given back", standing["message"])
            finally:
                giving_back.set()
                await finishing
        done, _ = await self.call("human_wait", {"id": asked["id"]})
        self.assertEqual(done["status"], "done")
        self.assertTrue((await self.run_steps({"do": "read"}))["completed"])

    async def test_a_decision_needs_no_browser(self) -> None:
        asked, _ = await self.call(
            "human_request",
            {
                "kind": "decide",
                "instructions": "Which plan should we buy, free or pro?",
                "use_browser": False,
            },
        )
        self.assertEqual(asked["status"], "waiting")
        meanwhile = await self.run_steps({"do": "goto", "url": self.site.page("index.html")})
        self.assertTrue(meanwhile["completed"])
        await self.finish(self.handoff_id(), "done", "pro")
        answer, _ = await self.call("human_wait", {"id": asked["id"]})
        self.assertEqual((answer["status"], answer["note"]), ("done", "pro"))
        self.assertNotIn("url", answer)

    async def test_bad_human_requests_are_refused(self) -> None:
        for name, arguments, code in (
            ("human_wait", {"id": "nope"}, "NOT_FOUND"),
            ("human_request", {"kind": "dance", "instructions": "x"}, "INVALID_ARGUMENTS"),
            ("human_request", {"kind": "decide", "instructions": " "}, "INVALID_ARGUMENTS"),
        ):
            with self.subTest(name=name, arguments=arguments):
                data, result = await self.call(name, arguments)
                self.assertTrue(result.is_error)
                self.assertEqual(data["error"]["code"], code)


    # The two listeners.

    async def status(self, url: str, **options: Any) -> int:
        request = urllib.request.Request(url, **options)
        try:
            with await asyncio.to_thread(urllib.request.urlopen, request, timeout=10) as answer:
                return answer.status
        except urllib.error.HTTPError as refused:
            with refused:
                return refused.code

    async def test_the_desk_is_not_served_where_the_tools_are_nor_the_tools_at_the_desk(
        self,
    ) -> None:
        asked, _ = await self.call(
            "human_request",
            {"kind": "decide", "instructions": "Free or pro?", "use_browser": False},
        )
        link = self.links[-1]
        self.assertTrue(link.startswith(self.desk_url + "/handoff/"), self.desk_url)
        self.assertNotEqual(self.desk_url + "/mcp", self.mcp_url)
        self.assertEqual(await self.status(link), 200)
        on_the_tools_port = link.replace(self.desk_url, self.mcp_url.removesuffix("/mcp"))
        self.assertEqual(await self.status(on_the_tools_port), 404)
        initialize = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        self.assertEqual(
            await self.status(self.desk_url + "/mcp", data=initialize, headers=headers), 404
        )
        self.assertNotEqual(
            await self.status(self.mcp_url, data=initialize, headers=headers), 404
        )
        await self.finish(self.handoff_id(), "done", "pro")
        await self.call("human_wait", {"id": asked["id"]})

    async def test_the_tools_still_refuse_a_request_made_under_another_host_name(self) -> None:
        """A web page that points its own name at 127.0.0.1 must not reach the tools."""
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        refused = await self.status(
            self.mcp_url, data=ping, headers={**headers, "Host": "evil.example:80"}
        )
        self.assertEqual(refused, 421)
        refused = await self.status(
            self.mcp_url, data=ping, headers={**headers, "Origin": "http://evil.example"}
        )
        self.assertEqual(refused, 403)

    # A person in control.

    async def hand_over(self, instructions: str) -> str:
        asked, _ = await self.call(
            "human_request", {"kind": "authenticate", "instructions": instructions}
        )
        self.assertEqual(asked["status"], "waiting")
        return asked["id"]

    async def take_back(self, request: str) -> None:
        await self.finish(self.handoff_id(), "done", "")
        done, _ = await self.call("human_wait", {"id": request})
        self.assertEqual(done["status"], "done")

    async def page_addresses(self) -> list[str]:
        page = await self.tools.browser.page()
        targets = (await page.session.connection.send("Target.getTargets"))["targetInfos"]
        return sorted(target["url"] for target in targets if target["type"] == "page")

    async def close_other_tabs(self) -> None:
        page = await self.tools.browser.page()
        connection = page.session.connection
        for target in (await connection.send("Target.getTargets"))["targetInfos"]:
            if target["type"] == "page" and target["targetId"] != page.session.target_id:
                await connection.send("Target.closeTarget", {"targetId": target["targetId"]})

    async def test_a_tab_the_person_opens_is_still_there_when_the_agent_goes_on(self) -> None:
        index, article = self.site.page("index.html"), self.site.page("article.html")
        await self.run_steps({"do": "goto", "url": index})
        self.addCleanup(lambda: self.loop.run(self.close_other_tabs()))
        request = await self.hand_over("Sign in; the site opens a window for it.")
        page = await self.tools.browser.page()
        self.assertEqual((page.accept_dialogs, page.close_new_tabs), (False, False))
        await click_as_a_person(page, "#link-new-tab")
        async with asyncio.timeout(5):
            while len(await self.page_addresses()) < 2:
                await asyncio.sleep(0.02)
        await self.take_back(request)
        self.assertEqual((page.accept_dialogs, page.close_new_tabs), (True, True))
        # The agent's page keeps reporting "visible" even behind the person's tab
        # (headed and headless alike), so this guards that it keeps rendering.
        self.assertEqual(await page.evaluate("document.visibilityState"), "visible")

        after = await self.run_steps(
            {"do": "click", "selector": "#change"},
            {"do": "read", "selector": "#message", "format": "text"},
            {"do": "snapshot"},
        )
        self.assertTrue(after["completed"], after)
        self.assertEqual(after["steps"][1]["content"], "Clicked")
        self.assertNotIn("new_tab", json.dumps(after))
        self.assertEqual(await self.page_addresses(), [article, index])

        # A tab the agent's own click opens is the agent's, by name; the person's is not.
        own = await self.run_steps({"do": "click", "selector": "#link-new-tab"})
        self.assertEqual(own["steps"][0]["new_tab"]["url"], article)
        self.assertEqual(own["steps"][0]["new_tab"]["tab"], "main-popup")
        self.assertEqual(await self.page_addresses(), [article, article, index])
        listed, _ = await self.call("browser_tabs", {})
        self.assertEqual(
            [tab["name"] for tab in listed["profiles"][0]["tabs"]], ["main", "main-popup"]
        )
        await self.call("browser_close", {"tab": "main-popup"})

    async def test_the_watch_is_shown_the_tab_the_agent_works_in(self) -> None:
        index, article = self.site.page("index.html"), self.site.page("article.html")
        for tab in ("watched-a", "watched-b"):
            self.addCleanup(self.loop.run, self.call("browser_close", {"tab": tab}))
        await self.run_steps({"do": "goto", "url": index}, tab="watched-a")
        watched = self.tools.watched()
        assert watched is not None
        self.assertEqual((watched.profile, watched.tab), ("default", "watched-a"))
        self.assertEqual(watched.target_id, self.tools.browser.tabs["watched-a"].session.target_id)
        await self.run_steps({"do": "goto", "url": index}, tab="watched-b")
        self.assertEqual(self.tools.watched().tab, "watched-b")  # type: ignore[union-attr]
        # A window a page opens is shown from the moment it is taken up.
        opened = await self.run_steps(
            {"do": "click", "selector": "#change"},
            {"do": "evaluate", "expression": f"void window.open({json.dumps(article)}, 'w')"},
            tab="watched-b",
        )
        self.assertEqual(opened["steps"][1]["new_tab"]["tab"], "watched-b-popup")
        self.assertEqual(self.tools.watched().tab, "watched-b-popup")  # type: ignore[union-attr]
        # Back to the tab the agent acts in, also while the window is open.
        await self.run_steps({"do": "read"}, tab="watched-a")
        self.assertEqual(self.tools.watched().tab, "watched-a")  # type: ignore[union-attr]
        await self.run_steps({"do": "read"}, tab="watched-b-popup")
        await self.call("browser_close", {"tab": "watched-b-popup"})
        self.assertEqual(self.tools.watched().tab, "watched-a")  # type: ignore[union-attr]
        await self.call("browser_close", {"tab": "watched-a"})
        self.assertEqual(self.tools.watched().tab, "watched-b")  # type: ignore[union-attr]

    async def test_a_window_the_agent_opened_is_handed_to_a_person_like_any_tab(self) -> None:
        index, article = self.site.page("index.html"), self.site.page("article.html")
        self.addCleanup(lambda: self.loop.run(self.close_other_tabs()))
        opened = await self.run_steps(
            {"do": "goto", "url": index},
            # A click first: a page may open a window only just after one.
            {"do": "click", "selector": "#change"},
            {"do": "evaluate", "expression": f"void window.open({json.dumps(article)}, 'w')"},
        )
        tab = opened["steps"][2]["new_tab"]["tab"]
        self.assertEqual(tab, "main-popup")
        asked, _ = await self.call(
            "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": tab}
        )
        self.assertEqual(asked["status"], "waiting")
        refused = await self.run_steps({"do": "read"}, tab=tab)
        self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
        # A click in the page that opened it would take the focus from the person.
        refused = await self.run_steps({"do": "click", "selector": "#change"})
        self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
        self.assertIn('the tab "main-popup"', refused["error"]["message"])
        self.assertTrue((await self.run_steps({"do": "read"}, tab="unrelated"))["completed"])
        await self.call("browser_close", {"tab": "unrelated"})
        await self.finish(self.handoff_id(), "done", "")
        done, _ = await self.call("human_wait", {"id": asked["id"]})
        self.assertEqual((done["status"], done["tab"], done["url"]), ("done", tab, article))
        read = await self.run_steps(
            {"do": "read", "selector": "#headline", "format": "text"}, tab=tab
        )
        self.assertEqual(read["steps"][0]["content"], "Keeping a tidy desk")

        # Handed over again, the window closes itself, as a sign-in window does.
        asked, _ = await self.call(
            "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": tab}
        )
        window = self.tools.browser.tabs[tab]
        await window.session.send("Runtime.evaluate", {"expression": "window.close()"})
        ended = {"status": "waiting"}
        while ended["status"] == "waiting":
            ended, _ = await self.call("human_wait", {"id": asked["id"]})
        self.assertIn('Carry on in "main"', ended["message"])
        refused = await self.run_steps({"do": "read"}, tab=tab)
        self.assertEqual(refused["error"]["code"], "TAB_CLOSED")

    async def test_a_person_who_has_a_page_has_the_windows_it_opened_too(self) -> None:
        self.close_afterwards("family", "family-popup")
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="family",
        )
        tabs = self.tools.browser.tabs
        both = [tabs["family"], tabs["family-popup"]]

        def whose() -> list[tuple[bool, bool]]:
            return [(page.accept_dialogs, page.close_new_tabs) for page in both]

        asking = {"kind": "authenticate", "instructions": "Sign in."}
        with mock.patch.object(Takeover, "start", side_effect=TimeoutError("no answer")):
            failed, _ = await self.call("human_request", {**asking, "tab": "family"})
        self.assertEqual(failed["error"]["code"], "HANDOFF_FAILED")
        self.assertEqual(whose(), [(True, True)] * 2)

        asked, _ = await self.call("human_request", {**asking, "tab": "family"})
        self.assertEqual(whose(), [(False, False)] * 2)
        for name, arguments in (
            ("browser_run", {"steps": [{"do": "read"}]}),
            ("browser_close", {}),
            ("human_request", asking),
        ):
            with self.subTest(tool=name):
                refused, _ = await self.call(name, {**arguments, "tab": "family-popup"})
                self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
                self.assertIn(asked["id"], refused["error"]["message"])
        # Done while nobody waits: the next call in either takes both back.
        await self.finish(self.handoff_id(), "done", "")
        read = await self.run_steps({"do": "read"}, tab="family-popup")
        self.assertTrue(read["completed"], read)
        self.assertEqual(whose(), [(True, True)] * 2)

    async def test_a_window_is_given_back_though_the_page_that_opened_it_has_closed(self) -> None:
        self.close_afterwards("gone", "gone-popup")
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="gone",
        )
        tabs = self.tools.browser.tabs
        opener, popup = tabs["gone"].session, tabs["gone-popup"]
        await self.call(
            "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": "gone"}
        )
        self.assertIs(popup.accept_dialogs, False)
        await opener.connection.send("Target.closeTarget", {"targetId": opener.target_id})
        async with asyncio.timeout(10):
            while self.tools._person_has(("default", "gone-popup")):  # pyright: ignore[reportPrivateUsage]
                await asyncio.sleep(0.02)
        # Nobody waits for the request, and the window is all that is left.
        read = await self.run_steps({"do": "read"}, tab="gone-popup")
        self.assertTrue(read["completed"], read)
        self.assertEqual((popup.accept_dialogs, popup.close_new_tabs), (True, True))

    async def test_a_window_that_opened_late_is_handed_over_with_its_page(self) -> None:
        self.close_afterwards("late", "late-popup")
        address = json.dumps(self.site.page("article.html"))
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {
                "do": "evaluate",
                "expression": "document.getElementById('change').addEventListener('click', () =>"
                f" setTimeout(() => window.open({address}), 300))",
            },
            {"do": "click", "selector": "#change"},
            tab="late",
        )
        page = self.tools.browser.tabs["late"]
        async with asyncio.timeout(5):
            while not await page._tabs():  # pyright: ignore[reportPrivateUsage]
                await asyncio.sleep(0.02)
        start, tried = Takeover.start, list[Any]()

        async def and_somebody_looks(takeover: Takeover, *arguments: Any, **options: Any) -> Any:
            # It is listed by now, and a call to it waits until the person has it.
            listed = (await self.tabs())["default"]
            self.assertIn("late-popup", listed)
            tried.append(asyncio.ensure_future(self.run_steps({"do": "read"}, tab="late-popup")))
            await asyncio.sleep(0.5)
            self.assertFalse(tried[0].done())
            return await start(takeover, *arguments, **options)

        with mock.patch.object(Takeover, "start", and_somebody_looks):
            asked, _ = await self.call(
                "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": "late"}
            )
        self.assertEqual(asked["new_tab"]["tab"], "late-popup")
        self.assertEqual((await tried[0])["error"]["code"], "HUMAN_IN_CONTROL")
        self.assertIs(self.tools.browser.tabs["late-popup"].accept_dialogs, False)
        await self.finish(self.handoff_id(), "done", "")

    async def test_a_late_window_without_room_is_left_to_the_person(self) -> None:
        self.close_afterwards("late")
        await self.run_steps({"do": "goto", "url": self.site.page("index.html")}, tab="late")
        page = self.tools.browser.tabs["late"]
        address = json.dumps(self.site.page("article.html"))
        await self.run_steps(
            {
                "do": "evaluate",
                "expression": "document.getElementById('change').addEventListener('click', () =>"
                f" setTimeout(() => window.open({address}), 300))",
            },
            {"do": "click", "selector": "#change"},
            tab="late",
        )
        async with asyncio.timeout(5):
            while not (opened := await page._tabs()):  # pyright: ignore[reportPrivateUsage]
                await asyncio.sleep(0.02)
        with mock.patch.object(page, "adopt", mock.AsyncMock(return_value=None)):
            await self.call(
                "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": "late"}
            )
        left = await page._tabs()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual([tab["targetId"] for tab in left], [opened[0]["targetId"]])
        await self.finish(self.handoff_id(), "done", "")
        await page.session.connection.send("Target.closeTarget", {"targetId": opened[0]["targetId"]})

    async def test_a_request_waits_for_a_run_in_a_window_of_the_page(self) -> None:
        self.close_afterwards("busy", "busy-popup")
        await self.run_steps(
            {"do": "goto", "url": self.site.page("index.html")},
            {"do": "click", "selector": "#link-new-tab"},
            tab="busy",
        )
        running = asyncio.ensure_future(
            self.run_steps(
                # Between two steps the page is free, but the run is not over.
                {"do": "wait", "ms": 200},
                {"do": "wait", "ms": 200},
                {"do": "wait", "ms": 200},
                {"do": "evaluate", "expression": "Date.now()"},
                tab="busy-popup",
            )
        )
        state = self.tools._state(("default", "busy-popup"))  # pyright: ignore[reportPrivateUsage]
        while not state.lock.locked():
            await asyncio.sleep(0.01)
        await self.call(
            "human_request", {"kind": "authenticate", "instructions": "Sign in.", "tab": "busy"}
        )
        run = await running
        self.assertTrue(run["completed"], run)
        self.assertGreaterEqual(self.notified[-1] * 1000, run["steps"][3]["value"])
        await self.finish(self.handoff_id(), "done", "")

    async def test_a_dialog_waits_for_the_person_while_they_have_the_page(self) -> None:
        await self.run_steps({"do": "goto", "url": self.site.page("dialogs.html")})
        request = await self.hand_over("Answer the question the page asks.")
        page = await self.tools.browser.page()
        opened = page.session.expect("Page.javascriptDialogOpening")
        await click_as_a_person(page, "#confirm-button")
        self.assertEqual((await opened)["message"], "Fixture confirm?")
        await asyncio.sleep(0.3)
        # Chrome refuses to answer a dialog that is no longer showing.
        await page.session.send("Page.handleJavaScriptDialog", {"accept": False})
        await self.take_back(request)

        after = await self.run_steps(
            {"do": "read", "selector": "#confirm-result", "format": "text"},
            {"do": "click", "selector": "#confirm-button"},
            {"do": "read", "selector": "#confirm-result", "format": "text"},
        )
        self.assertEqual(after["steps"][0]["content"], "dismissed")
        self.assertEqual(
            after["steps"][1]["dialogs"], [{"type": "confirm", "message": "Fixture confirm?"}]
        )
        self.assertEqual(after["steps"][2]["content"], "accepted")

    # Calls that arrive together.

    def timed_visit(self, name: str) -> list[dict[str, Any]]:
        """Steps that stay on a page for a while and note when they began and ended."""
        clock = {"do": "evaluate", "expression": "Date.now()"}
        return [
            {"do": "goto", "url": self.site.page(name)},
            clock,
            {"do": "wait", "ms": 600},
            {"do": "read", "selector": "h1", "format": "text"},
            clock,
        ]

    async def test_two_runs_that_arrive_together_take_turns_on_the_page(self) -> None:
        form, listing = await asyncio.gather(
            self.run_steps(*self.timed_visit("form.html")),
            self.run_steps(*self.timed_visit("list.html")),
        )
        for run, title in ((form, "Fixture: Form"), (listing, "Fixture: List")):
            self.assertTrue(run["completed"], run)
            self.assertEqual(run["title"], title)
            # Each read its own page, though the other run wanted the page meanwhile.
            self.assertEqual("Fixture: " + run["steps"][3]["content"], title)
        spans = sorted(
            (run["steps"][1]["value"], run["steps"][4]["value"]) for run in (form, listing)
        )
        (first_began, first_ended), (second_began, _) = spans
        self.assertGreaterEqual(first_ended - first_began, 600)
        self.assertLessEqual(first_ended, second_began)

    async def test_a_request_for_a_person_waits_for_the_run_under_way(self) -> None:
        visit = self.timed_visit("index.html?visit=watched")
        running = asyncio.ensure_future(
            self.run_steps(
                *visit,
                {"do": "click", "selector": "#change"},
                {"do": "read", "selector": "#message", "format": "text"},
                {"do": "evaluate", "expression": "Date.now()"},
            )
        )
        page = await self.tools.browser.page()
        async with asyncio.timeout(10):
            while (await page.location())["url"] != visit[0]["url"]:
                await asyncio.sleep(0.02)
        asked_at = time.time() * 1000
        asked, _ = await self.call(
            "human_request", {"kind": "captcha", "instructions": "Solve the challenge."}
        )
        run = await running
        self.assertTrue(run["completed"], run)
        self.assertEqual(run["steps"][6]["content"], "Clicked")
        ended = run["steps"][7]["value"]
        self.assertLess(asked_at + 100, ended, "the request did not arrive during the run")
        # The person is told, and gets the page, only once the run is over.
        self.assertGreaterEqual(self.notified[-1] * 1000, ended)
        self.assertEqual(asked["status"], "waiting")
        refused = await self.run_steps({"do": "read"})
        self.assertEqual(refused["error"]["code"], "HUMAN_IN_CONTROL")
        await self.take_back(asked["id"])


class ListenersTest(unittest.IsolatedAsyncioTestCase):
    """What `adam serve` does around the tools: say where it listens, and stop in order."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-daemon-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.home = folder / "home"
        init_home(self.home)
        self.ports = free_port(), free_port()
        self.settings = (
            f"[daemon]\nport = {self.ports[0]}\n[handoff]\nport = {self.ports[1]}\n"
            # The browser's table stays last: tests add keys to it.
            f'[vault]\nfile = "{folder / "vault.json"}"\n'
            f'[proxies]\nfile = "{folder / "proxies.json"}"\n'
            f'[browser]\nprofiles_dir = "{folder / "profiles"}"\n'
        )

    def config(self, more: str = "") -> Any:
        (self.home / "adam.toml").write_text(self.settings + more)
        return load_config(self.home)

    def listening(self) -> list[bool]:
        answers: list[bool] = []
        for port in self.ports:
            with socket.socket() as probe:
                probe.settimeout(1)
                answers.append(probe.connect_ex(("127.0.0.1", port)) == 0)
        return answers

    async def test_both_listeners_run_until_the_process_is_told_to_stop(self) -> None:
        agent, desk = build_servers(build_tools(self.config()), self.config(), log_level="warning")
        serving = asyncio.ensure_future(_serve(agent, desk))
        async with asyncio.timeout(10):
            while not (agent.started and desk.started):
                self.assertFalse(serving.done(), "the daemon stopped by itself")
                await asyncio.sleep(0.01)
        self.assertEqual(self.listening(), [True, True])
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(serving, 10)
        self.assertEqual(self.listening(), [False, False])

    async def test_the_daemon_says_where_it_listens(self) -> None:
        notes = startup_notes(self.config())
        self.assertIn(f"http://127.0.0.1:{self.ports[0]}/mcp", notes[0])
        self.assertIn(f"http://127.0.0.1:{self.ports[1]}", notes[1])
        self.assertNotIn("warning", " ".join(notes))

    async def test_with_the_watch_on_the_desk_serves_it_with_a_key_of_the_daemons(self) -> None:
        settings = self.settings.replace("[handoff]\n", "[handoff]\nwatch = true\n")
        (self.home / "adam.toml").write_text(settings)
        config = load_config(self.home)
        self.assertFalse(config.watch_key_file.exists())
        tools = build_tools(config)
        self.addAsyncCleanup(tools.close)
        key = config.watch_key_file.read_text().strip()
        self.assertEqual(oct(config.watch_key_file.stat().st_mode & 0o777), "0o600")
        self.assertNotIn(str(config.home), str(config.watch_key_file))
        self.assertIsNotNone(tools.desk.watching)
        paths = [getattr(route, "path", "") for route in build_desk_app(tools).routes]
        self.assertIn("/watch/{key}", paths)
        self.assertIn("/watch/{key}/live", paths)
        # Made once: a daemon that starts again keeps the link working.
        self.addAsyncCleanup(build_tools(config).close)
        self.assertEqual(config.watch_key_file.read_text().strip(), key)
        self.assertIn("`adam watch` prints its link", " ".join(startup_notes(config)))
        # The agent's tools never name it.
        self.assertNotIn(key, json.dumps([tool.description for tool in tools.tools]))

    async def test_with_the_watch_off_there_is_no_watch(self) -> None:
        config = self.config()
        tools = build_tools(config)
        self.addAsyncCleanup(tools.close)
        self.assertIsNone(tools.desk.watching)
        self.assertFalse(config.watch_key_file.exists())
        paths = [getattr(route, "path", "") for route in build_desk_app(tools).routes]
        self.assertFalse([path for path in paths if path.startswith("/watch")])
        self.assertNotIn("watch", " ".join(startup_notes(config)))

    async def test_a_headless_browser_comes_with_a_warning(self) -> None:
        notes = startup_notes(self.config("headless = true\n"))
        (warning,) = [note for note in notes if note.startswith("warning")]
        for expected in ("headless = true", "HeadlessChrome", "every site", "virtual display"):
            self.assertIn(expected, warning)

    async def test_tools_opened_to_other_machines_come_with_a_warning(self) -> None:
        self.settings = self.settings.replace(
            "[daemon]\n", '[daemon]\nhost = "0.0.0.0"\nallow_remote = true\n'
        )
        (warning,) = [note for note in startup_notes(self.config()) if note.startswith("warning")]
        self.assertIn("allow_remote", warning)
        self.assertIn("no password", warning)

    async def test_a_listen_address_binds_both_listeners_and_leaves_the_addresses_alone(
        self,
    ) -> None:
        config = self.config()
        agent, desk = build_servers(build_tools(config), config, listen="0.0.0.0")
        self.assertEqual([agent.config.host, desk.config.host], ["0.0.0.0", "0.0.0.0"])
        self.assertEqual([agent.config.port, desk.config.port], list(self.ports))
        notes = startup_notes(config, listen="0.0.0.0")
        self.assertIn(f"http://127.0.0.1:{self.ports[0]}/mcp", notes[0])
        self.assertIn(f"http://127.0.0.1:{self.ports[1]}", notes[1])
        (warning,) = [note for note in notes if note.startswith("warning")]
        for expected in ("--listen", "0.0.0.0", str(self.ports[0]), "no password", "publish"):
            self.assertIn(expected, warning)

    async def test_in_a_cell_the_warning_is_about_the_network_not_about_publishing(self) -> None:
        self.settings = self.settings.replace(
            "[daemon]\n", '[daemon]\nhost = "daemon"\nallow_remote = true\n'
        )
        notes = startup_notes(self.config(), listen="0.0.0.0")
        self.assertIn(f"http://daemon:{self.ports[0]}/mcp", notes[0])
        (warning,) = [note for note in notes if note.startswith("warning")]
        for expected in ("the name daemon", "unpublished", "no password", str(self.ports[0])):
            self.assertIn(expected, warning)
        self.assertNotIn("publish both ports", warning)

    async def test_without_a_listen_address_the_configured_hosts_are_bound(self) -> None:
        config = self.config()
        agent, desk = build_servers(build_tools(config), config)
        self.assertEqual([agent.config.host, desk.config.host], ["127.0.0.1", "127.0.0.1"])

    async def test_a_listen_address_on_this_machine_needs_no_warning(self) -> None:
        notes = startup_notes(self.config(), listen="127.0.0.1")
        self.assertNotIn("warning", " ".join(notes))

    async def test_the_tools_still_refuse_another_host_name_behind_a_listen_address(
        self,
    ) -> None:
        # Bound to this machine here, so that no test opens a port to others.
        config = self.config()
        agent, desk = build_servers(
            build_tools(config), config, listen="127.0.0.1", log_level="warning"
        )
        serving = asyncio.ensure_future(_serve(agent, desk))
        try:
            async with asyncio.timeout(10):
                while not (agent.started and desk.started):
                    self.assertFalse(serving.done(), "the daemon stopped by itself")
                    await asyncio.sleep(0.01)
            # The refusal is logged as a warning, which is expected here.
            with self.assertLogs("mcp", level="WARNING"):
                answers = [
                    await asyncio.to_thread(self.status_for_host, name)
                    for name in (
                        f"127.0.0.1:{self.ports[0]}",
                        f"elsewhere.example:{self.ports[0]}",
                    )
                ]
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(serving, 10)
        self.assertNotEqual(answers[0], 421)
        self.assertEqual(answers[1], 421)

    async def test_tools_reached_by_a_name_answer_to_that_name_only(self) -> None:
        """On a container network the tools go by a name, and a page in the browser
        beside them must not reach them under another, nor from another site."""
        self.settings = self.settings.replace(
            "[daemon]\n", '[daemon]\nhost = "daemon"\nallow_remote = true\n'
        )
        config = self.config()
        agent, desk = build_servers(
            build_tools(config), config, listen="127.0.0.1", log_level="warning"
        )
        serving = asyncio.ensure_future(_serve(agent, desk))
        port = self.ports[0]
        try:
            async with asyncio.timeout(10):
                while not (agent.started and desk.started):
                    self.assertFalse(serving.done(), "the daemon stopped by itself")
                    await asyncio.sleep(0.01)
            with self.assertLogs("mcp", level="WARNING"):
                by_name = await asyncio.to_thread(self.status_for_host, f"daemon:{port}")
                by_address = await asyncio.to_thread(self.status_for_host, f"127.0.0.1:{port}")
                from_a_page = await asyncio.to_thread(
                    self.status_for_host, f"daemon:{port}", "http://elsewhere.example"
                )
                from_itself = await asyncio.to_thread(
                    self.status_for_host, f"daemon:{port}", f"http://daemon:{port}"
                )
        finally:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(serving, 10)
        self.assertNotIn(by_name, (403, 421))
        self.assertEqual(by_address, 421)
        self.assertEqual(from_a_page, 403)
        self.assertNotIn(from_itself, (403, 421))

    async def test_tools_on_every_address_cannot_tell_whom_a_request_is_for(self) -> None:
        self.assertIsNone(addressed_to("0.0.0.0"))
        self.assertIsNone(addressed_to("::"))
        ours = addressed_to("::1")
        assert ours is not None
        self.assertIn("[::1]:*", ours.allowed_hosts)
        named = addressed_to("fd00::5")
        assert named is not None
        self.assertEqual(named.allowed_hosts, ["[fd00::5]:*"])

    def test_every_loopback_host_the_settings_accept_is_answered(self) -> None:
        for host in ("127.0.0.1", "127.0.0.2", "adam.localhost", "localhost", "::1"):
            with self.subTest(host=host):
                security = addressed_to(host)
                assert security is not None
                name = f"[{host}]" if ":" in host else host
                self.assertIn(f"{name}:*", security.allowed_hosts)
                self.assertIn("127.0.0.1:*", security.allowed_hosts)
                self.assertIn(f"http://{name}:*", security.allowed_origins)

    def status_for_host(self, name: str, origin: str | None = None) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", self.ports[0], timeout=5)
        try:
            connection.putrequest("POST", "/mcp", skip_host=True)
            connection.putheader("Host", name)
            if origin is not None:
                connection.putheader("Origin", origin)
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Accept", "application/json, text/event-stream")
            connection.putheader("Content-Length", "2")
            connection.endheaders(b"{}")
            return connection.getresponse().status
        finally:
            connection.close()


class OperatorTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_link_and_instructions_go_to_the_terminal(self) -> None:
        handoff = Handoff("secret-id", "approve", "Approve the order:\n2 lamps, 80 EUR.",
                          "waiting", 0.0, 900.0)
        printed = io.StringIO()
        with contextlib.redirect_stderr(printed):
            await tell_operator(handoff, "http://127.0.0.1:8765/handoff/secret-id")
        text = printed.getvalue()
        self.assertIn("http://127.0.0.1:8765/handoff/secret-id", text)
        self.assertIn("  2 lamps, 80 EUR.", text)
        self.assertIn("approve", text)

    async def test_the_agents_control_characters_are_written_out(self) -> None:
        # Erase the line, go up one, and hide what follows: the link among it.
        handoff = Handoff("secret-id", "other", "Hi\x1b[2K\x1b[1A\x1b[8m\rthere\u2028x",
                          "waiting", 0.0, 900.0)
        printed = io.StringIO()
        with contextlib.redirect_stderr(printed):
            await tell_operator(handoff, "http://127.0.0.1:8765/handoff/secret-id")
        text = printed.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\r", text)
        self.assertIn("  Hi\\x1b[2K\\x1b[1A\\x1b[8m\\x0dthere\\u2028x\n", text)
        self.assertIn("\n  http://127.0.0.1:8765/handoff/secret-id\n", text)


if __name__ == "__main__":
    unittest.main()
