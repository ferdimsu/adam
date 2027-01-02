"""Shared pieces of the handoff tests: a served desk, a browser, and a stand-in for the person.

Not a test module itself: it defines no tests. It lies beside the handoff tests
under their name.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import uvicorn
from starlette.applications import Starlette
from starlette.routing import Mount
from uvicorn.config import LOGGING_CONFIG
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from adam.chrome.cdp import Session
from adam.chrome.launcher import Chrome, ChromeError, ChromeOptions, find_chrome
from adam.handoff import Desk, Handoff
from adam.handoff.desk import Notify
from adam.handoff.record import Record


def installed_chrome() -> Path | None:
    try:
        return find_chrome()
    except ChromeError:
        return None


CHROME = installed_chrome()
WAIT_SECONDS = 8.0


class Served:
    """A desk whose routes are mounted in a Starlette app, served by uvicorn on a free port."""

    def __init__(self, app: Starlette, *, quiet: bool) -> None:
        self._app = app
        self._quiet = quiet
        self._server: uvicorn.Server | None = None
        self._serving: asyncio.Task[None] | None = None
        self.port = 0
        self.url = ""
        self.desk: Desk

    @classmethod
    async def start(
        cls,
        *,
        notify: Notify | None = None,
        record: Record | None = None,
        clock: Callable[[], float] = time.time,
        access_log: bool = False,
        prefix: str = "",
    ) -> Served:
        """Serve a new desk; with `prefix`, under that path instead of at the root."""
        app = Starlette()
        served = cls(app, quiet=not access_log)
        await served._serve()
        served.url = f"http://127.0.0.1:{served.port}"
        served.desk = Desk(
            base_url=served.url + prefix, notify=notify, record=record, clock=clock
        )
        # The way the daemon mounts them: added to an app that already exists.
        routes = served.desk.routes()
        app.router.routes.extend([Mount(prefix, routes=routes)] if prefix else routes)
        return served

    async def _serve(self) -> None:
        # With an access log, uvicorn's own handlers are left out so the test
        # output stays clean; the test listens on the loggers itself.
        config = uvicorn.Config(
            self._app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning" if self._quiet else "info",
            log_config=LOGGING_CONFIG if self._quiet else None,
            lifespan="off",
        )
        self._server = uvicorn.Server(config)
        self._serving = asyncio.create_task(self._server.serve())
        while not self._server.started:
            await asyncio.sleep(0.01)
        self.port = self._server.servers[0].sockets[0].getsockname()[1]

    async def _halt(self) -> None:
        assert self._server is not None and self._serving is not None
        self._server.should_exit = True
        await self._serving

    async def restart(self) -> None:
        """Drop every connection, as a network change would, and serve again."""
        await self._halt()
        await self._serve()

    async def stop(self) -> None:
        await self.desk.close()
        await self._halt()

    def live_url(self, handoff: Handoff, client: str = "tab-1") -> str:
        return f"{self.desk.link(handoff).replace('http', 'ws', 1)}/live?client={client}"


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode()

    @property
    def json(self) -> Any:
        return json.loads(self.body)


async def request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | list[bytes] | None = None,
    headers: dict[str, str] | None = None,
) -> Reply:
    """One HTTP request, off the event loop so the server under test can answer it.

    A body given as a list is sent in pieces, without announcing its length.
    """

    def send() -> Reply:
        asked = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(asked, timeout=WAIT_SECONDS) as answer:
                return Reply(answer.status, dict(answer.headers.items()), answer.read())
        except urllib.error.HTTPError as refused:
            with refused:
                return Reply(refused.code, dict(refused.headers.items()), refused.read())

    return await asyncio.to_thread(send)


async def finish(link: str, outcome: str, note: str = "") -> Reply:
    body = json.dumps({"outcome": outcome, "note": note}).encode()
    return await request(
        f"{link}/finish", method="POST", body=body, headers={"Content-Type": "application/json"}
    )


async def eventually(check: Callable[[], Any], *, seconds: float = WAIT_SECONDS) -> Any:
    """Wait until `check()` is truthy and return what it gave."""
    deadline = time.monotonic() + seconds
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"Not within {seconds:g} seconds: {check}")
        await asyncio.sleep(0.02)


class Person:
    """Plays the person's browser on the live WebSocket, as the page's script does."""

    def __init__(self, socket: ClientConnection, *, acknowledge: bool = True) -> None:
        self.socket = socket
        self.acknowledge = acknowledge
        self.notices: list[dict[str, Any]] = []
        self.frames: list[tuple[dict[str, Any], bytes]] = []
        self.close_code: int | None = None
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def arrive(
        cls,
        served: Served,
        handoff: Handoff,
        *,
        client: str = "tab-1",
        acknowledge: bool = True,
        origin: str | None = None,
    ) -> Person:
        socket = await connect(
            served.live_url(handoff, client),
            origin=origin or served.url,  # type: ignore[arg-type]
            proxy=None,
            max_size=None,
        )
        return cls(socket, acknowledge=acknowledge)

    async def _read(self) -> None:
        header: dict[str, Any] | None = None
        try:
            async for message in self.socket:
                if isinstance(message, bytes):
                    assert header is not None, "A picture arrived without its header."
                    self.frames.append((header, message))
                    if self.acknowledge:
                        await self.send({"t": "ack", "seq": header["seq"]})
                    header = None
                    continue
                data = json.loads(message)
                if data["t"] == "frame":
                    header = data
                else:
                    self.notices.append(data)
        except ConnectionClosed:
            pass
        finally:
            self.close_code = self.socket.close_code

    async def send(self, message: dict[str, Any]) -> None:
        await self.socket.send(json.dumps(message))

    async def notice(self, kind: str, *, seconds: float = WAIT_SECONDS) -> dict[str, Any]:
        """The first notice of this kind, waiting for it if it has not come yet."""

        def found() -> dict[str, Any] | None:
            return next((notice for notice in self.notices if notice["t"] == kind), None)

        return await eventually(found, seconds=seconds)

    async def frame(self, *, after: int = 0) -> tuple[dict[str, Any], bytes]:
        """The newest picture with a number above `after`."""

        def found() -> tuple[dict[str, Any], bytes] | None:
            newest = self.frames[-1] if self.frames else None
            return newest if newest and newest[0]["seq"] > after else None

        return await eventually(found)

    async def click(self, x: float, y: float, *, button: str = "left", count: int = 1) -> None:
        await self.send({"t": "mouse", "a": "move", "x": x, "y": y, "mods": 0})
        press = {"t": "mouse", "x": x, "y": y, "button": button, "count": count, "mods": 0}
        await self.send({**press, "a": "down"})
        await self.send({**press, "a": "up"})

    async def press(self, key: str, code: str, key_code: int, **extra: Any) -> None:
        stroke = {"t": "key", "key": key, "code": code, "keyCode": key_code, "mods": 0, **extra}
        await self.send({**stroke, "a": "down"})
        await self.send({**stroke, "a": "up"})

    async def closed(self) -> int | None:
        """Wait until the server has closed the connection; the close code."""
        await asyncio.wait_for(self._reader, WAIT_SECONDS)
        return self.close_code

    async def leave(self) -> None:
        await self.socket.close()
        await asyncio.gather(self._reader, return_exceptions=True)


async def evaluate(session: Session, expression: str) -> Any:
    """The value of a JavaScript expression in the page (promises are awaited)."""
    answer = await session.send(
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": True},
        timeout=WAIT_SECONDS,
    )
    if "exceptionDetails" in answer:
        raise AssertionError(f"{expression} failed: {answer['exceptionDetails']}")
    return answer["result"].get("value")


async def text_of(session: Session, selector: str) -> str:
    return await evaluate(session, f"document.querySelector({selector!r}).textContent")


async def centre(session: Session, selector: str) -> tuple[float, float]:
    """The middle of an element, in the page's own pixels."""
    box = await evaluate(
        session,
        f"(() => {{ const b = document.querySelector({selector!r}).getBoundingClientRect();"
        " return [b.x + b.width / 2, b.y + b.height / 2]; })()",
    )
    return box[0], box[1]


async def goto(session: Session, url: str) -> None:
    await session.send("Page.enable")
    loaded = session.expect("Page.loadEventFired", timeout=WAIT_SECONDS)
    await session.send("Page.navigate", {"url": url})
    await loaded


def jpeg_size(data: bytes) -> tuple[int, int]:
    """Width and height of a JPEG, read from its frame header; raises if it is not one."""
    if data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
        raise ValueError("Not a complete JPEG: the start or end marker is missing.")
    position = 2
    while position < len(data):
        if data[position] != 0xFF:
            raise ValueError("Not a JPEG: a segment marker is missing.")
        marker = data[position + 1]
        length = int.from_bytes(data[position + 2 : position + 4])
        # The start-of-frame segments, which carry the picture's size.
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[position + 5 : position + 7])
            width = int.from_bytes(data[position + 7 : position + 9])
            return width, height
        position += 2 + length
    raise ValueError("Not a JPEG: no frame header.")


class HandoffCase(unittest.IsolatedAsyncioTestCase):
    """A served desk for each test, and proof afterwards that nothing was left behind.

    Everything started is stopped by a cleanup, so it also stops when a test
    or its setup fails. Cleanups run last in, first out: the people leave,
    then the server stops, then the browsers, then the check.
    """

    notify: Notify | None = None

    async def asyncSetUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="handoff-test-"))
        self.addCleanup(shutil.rmtree, self.temp, True)
        # Uploaded files land in the system's temporary folder: give it a private one.
        (self.temp / "uploads").mkdir()
        patched = mock.patch.object(tempfile, "tempdir", str(self.temp / "uploads"))
        patched.start()
        self.addCleanup(patched.stop)
        self.clock_offset = 0.0
        self.addAsyncCleanup(self.check_nothing_is_left)
        await self.start_browser()
        self.served = await Served.start(
            notify=self.notify, record=self.make_record(), clock=self.clock
        )
        self.addAsyncCleanup(self.stop_serving)
        self.desk = self.served.desk

    def clock(self) -> float:
        return time.time() + self.clock_offset

    async def start_browser(self) -> None:
        pass

    def make_record(self) -> Record | None:
        """The desk's record of requests; none unless a test needs one."""
        return None

    async def stop_serving(self) -> None:
        await self.served.stop()

    async def check_nothing_is_left(self) -> None:
        left_on_disk = [path.name for path in (self.temp / "uploads").iterdir()]
        self.assertEqual(left_on_disk, [], "Uploaded files were left on disk.")
        # Whatever is still running now would outlive the daemon's handoffs.
        await asyncio.sleep(0.05)
        left = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        self.assertEqual(left, [], "Tasks were left running.")

    def uploaded_files(self) -> list[str]:
        """The names of the files the desk currently keeps on disk."""
        return sorted(path.name for path in (self.temp / "uploads").rglob("*") if path.is_file())

    async def arrive(self, handoff: Handoff, **options: Any) -> Person:
        person = await Person.arrive(self.served, handoff, **options)
        self.addAsyncCleanup(person.leave)
        self.person = person
        return person


@unittest.skipIf(CHROME is None, "Google Chrome is not installed.")
class BrowserCase(HandoffCase):
    """Adds a real headless Chrome on a temporary profile, for the page that is handed over."""

    async def start_browser(self) -> None:
        self.chrome = await self.launch("agent")
        self.session = await self.chrome.page()

    async def launch(self, name: str, **options: Any) -> Chrome:
        chrome = await Chrome.launch(
            ChromeOptions(profile_dir=self.temp / f"profile-{name}", headless=True, **options)
        )
        self.addAsyncCleanup(chrome.close)
        return chrome
