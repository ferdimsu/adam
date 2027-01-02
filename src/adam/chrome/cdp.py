"""A client for the Chrome DevTools Protocol (CDP): commands, replies and events.

One `Connection` carries the whole browser. Pages are reached through sessions
in flat mode: every message names its session, so there is a single stream to
read and no connection per tab. It is small and written for Adam, instead of
an automation library that brings its own habits into the page.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as _open_websocket
from websockets.exceptions import ConnectionClosed as _WebSocketClosed

_log = logging.getLogger(__name__)

# Screenshots and page content arrive as single messages, so the limit is generous.
_MESSAGE_LIMIT = 256 * 1024 * 1024

EventHandler = Callable[[str, dict[str, Any], str | None], None]
"""Called with an event's method, its params and its session id (None: the browser's)."""


class CDPError(Exception):
    """A command Chrome rejected."""

    def __init__(self, message: str, code: int | None = None) -> None:
        self.code = code
        super().__init__(message)


class ConnectionClosed(CDPError):
    """The connection to Chrome is gone."""


class TargetClosed(CDPError):
    """The page of a session is gone: its tab closed or crashed, or the session was detached."""


class Transport(Protocol):
    """Whole CDP messages as text, to and from one browser."""

    async def send(self, message: str) -> None:
        """Deliver one message; any exception means the browser cannot be reached."""
        ...

    async def receive(self) -> str | None:
        """The next message, or None once the browser has closed its end."""
        ...

    async def close(self) -> None: ...


class WebSocketTransport:
    """The endpoint of `--remote-debugging-port`: one JSON message per text frame."""

    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket

    @classmethod
    async def open(cls, url: str, *, timeout: float = 10.0) -> WebSocketTransport:
        socket = await _open_websocket(
            url,
            # The endpoint is on this machine: a proxy from the environment must not be used.
            proxy=None,
            compression=None,
            max_size=_MESSAGE_LIMIT,
            open_timeout=timeout,
            # Chrome is silent while a page is idle; that must not count as a dead connection.
            ping_interval=None,
            close_timeout=2.0,
        )
        return cls(socket)

    async def send(self, message: str) -> None:
        await self._socket.send(message)

    async def receive(self) -> str | None:
        try:
            return await self._socket.recv(decode=True)
        except _WebSocketClosed:
            return None

    async def close(self) -> None:
        await self._socket.close()


@dataclass
class _Call:
    future: asyncio.Future[dict[str, Any]]
    session_id: str | None


@dataclass(eq=False)
class _Waiter:
    method: str
    session_id: str | None
    predicate: Callable[[dict[str, Any]], bool] | None
    future: asyncio.Future[dict[str, Any]]

    def offer(self, method: str, params: dict[str, Any], session_id: str | None) -> None:
        if self.future.done() or (method, session_id) != (self.method, self.session_id):
            return
        try:
            wanted = self.predicate is None or self.predicate(params)
        except Exception as error:
            self.future.set_exception(error)
            return
        if wanted:
            self.future.set_result(params)


class Connection:
    """One connection to a browser, carrying every session (flat mode).

    Create it inside the running event loop: it starts reading at once.
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._ids = itertools.count(1)
        self._calls: dict[int, _Call] = {}
        self._waiters: set[_Waiter] = set()
        self._subscribers: list[EventHandler] = []
        # Why each session that ended did so. Chrome answers a command to one of
        # them like any command it refuses, which would hide that the page is gone.
        self._ended: dict[str, str] = {}
        self._crashed: set[str] = set()
        self._closed_because: str | None = None
        self._reader = asyncio.get_running_loop().create_task(self._read())

    @property
    def closed(self) -> bool:
        return self._closed_because is not None

    def ended(self, session_id: str) -> bool:
        """Whether a session of this connection is over, while the connection lives on."""
        return session_id in self._ended

    def crashed(self, session_id: str) -> bool:
        """Whether a session is over because its page crashed."""
        return session_id in self._crashed

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Run one command and return its result."""
        if self._closed_because is not None:
            raise ConnectionClosed(self._closed_because)
        if session_id in self._ended:
            raise TargetClosed(self._ended[session_id])
        call_id = next(self._ids)
        message: dict[str, Any] = {"id": call_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        # Written with escapes: half of a character pair, as a page or a model may
        # hand on, cannot be sent as it is, and a failed send ends the connection.
        text = json.dumps(message)
        future = _future()
        self._calls[call_id] = _Call(future, session_id)
        try:
            async with asyncio.timeout(timeout):
                await self._write(text)
                return await future
        except TimeoutError:
            raise TimeoutError(
                f"Chrome did not answer {method} within {timeout:g} seconds."
            ) from None
        finally:
            self._calls.pop(call_id, None)

    def expect(
        self,
        method: str,
        *,
        session_id: str | None = None,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 30.0,
    ) -> asyncio.Future[dict[str, Any]]:
        """A future for the params of the next matching event, listening from now.

        `session_id=None` means the browser's own events, not those of any session.
        """
        future = _future()
        if self._closed_because is not None:
            future.set_exception(ConnectionClosed(self._closed_because))
            return future
        if session_id in self._ended:
            future.set_exception(TargetClosed(self._ended[session_id]))
            return future
        waiter = _Waiter(method, session_id, predicate, future)
        self._waiters.add(waiter)
        timer = future.get_loop().call_later(
            timeout, _fail, future, TimeoutError(f"No {method} within {timeout:g} seconds.")
        )

        def forget(_: asyncio.Future[dict[str, Any]]) -> None:
            timer.cancel()
            self._waiters.discard(waiter)

        future.add_done_callback(forget)
        return future

    def subscribe(self, handler: EventHandler) -> Callable[[], None]:
        """Call `handler` for every event from now on; returns the way to stop."""
        self._subscribers.append(handler)

        def unsubscribe() -> None:
            if handler in self._subscribers:
                self._subscribers.remove(handler)

        return unsubscribe

    async def attach(self, target_id: str) -> Session:
        """Open a session on a target, such as a page."""
        result = await self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        return Session(self, result["sessionId"], target_id)

    async def close(self) -> None:
        self._shut("The connection to Chrome was closed.")
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)
        try:
            await self._transport.close()
        except Exception:
            _log.debug("Closing the transport failed.", exc_info=True)

    async def _write(self, text: str) -> None:
        try:
            await self._transport.send(text)
        except Exception as error:
            self._shut(f"The connection to Chrome broke: {error}")
            raise ConnectionClosed(self._closed_because or "") from error

    async def _read(self) -> None:
        reason = "Chrome closed the connection."
        try:
            while (text := await self._transport.receive()) is not None:
                self._dispatch(json.loads(text))
        except Exception as error:
            reason = f"The connection to Chrome broke: {error}"
        finally:
            self._shut(reason)

    def _shut(self, reason: str) -> None:
        if self._closed_because is not None:
            return
        self._closed_because = reason
        for future in self._open_futures():
            _fail(future, ConnectionClosed(reason))
        self._subscribers.clear()

    def _open_futures(self, session_id: str | None = None) -> list[asyncio.Future[dict[str, Any]]]:
        """The future of every unfinished call and waiter, or only those of one session."""
        entries: list[_Call | _Waiter] = [*self._calls.values(), *self._waiters]
        return [
            entry.future
            for entry in entries
            if session_id is None or entry.session_id == session_id
        ]

    def _dispatch(self, message: dict[str, Any]) -> None:
        if "id" in message:
            self._answer(message)
            return
        method = message.get("method", "")
        params = message.get("params", {})
        session_id = message.get("sessionId")
        if method == "Target.detachedFromTarget" and "sessionId" in params:
            self._end_session(params["sessionId"])
        elif method == "Inspector.targetCrashed" and session_id is not None:
            # The tab stays, showing that its page crashed, and so does the session.
            self._crashed.add(session_id)
            self._end_session(session_id)
        for waiter in tuple(self._waiters):
            waiter.offer(method, params, session_id)
        for handler in tuple(self._subscribers):
            try:
                handler(method, params, session_id)
            except Exception:
                _log.exception("A subscriber failed on the event %s.", method)

    def _answer(self, message: dict[str, Any]) -> None:
        call = self._calls.pop(message["id"], None)
        if call is None or call.future.done():
            return
        error = message.get("error")
        if error is None:
            call.future.set_result(message.get("result", {}))
            return
        text = error.get("message", "Chrome reported an error without a message.")
        if detail := error.get("data"):
            text = f"{text} ({detail})"
        call.future.set_exception(CDPError(text, error.get("code")))

    def _end_session(self, session_id: str) -> None:
        # Chrome answers nothing more for a session whose tab closed or crashed,
        # so whoever waits on it would otherwise wait for the full timeout.
        reason = f"Session {session_id} ended: its target closed, crashed or was detached."
        self._ended[session_id] = reason
        for future in self._open_futures(session_id):
            _fail(future, TargetClosed(reason))


@dataclass(frozen=True)
class Session:
    """A Connection bound to one page target."""

    connection: Connection
    session_id: str
    target_id: str

    @property
    def closed(self) -> bool:
        """Whether nothing more can be asked of the page: it or the browser is gone."""
        return self.connection.closed or self.connection.ended(self.session_id)

    @property
    def crashed(self) -> bool:
        """Whether the page crashed. Its tab is still there, but is not used again."""
        return self.connection.crashed(self.session_id)

    async def send(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0
    ) -> dict[str, Any]:
        return await self.connection.send(
            method, params, session_id=self.session_id, timeout=timeout
        )

    def expect(
        self,
        method: str,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 30.0,
    ) -> asyncio.Future[dict[str, Any]]:
        return self.connection.expect(
            method, session_id=self.session_id, predicate=predicate, timeout=timeout
        )

    def subscribe(self, handler: Callable[[str, dict[str, Any]], None]) -> Callable[[], None]:
        def own(method: str, params: dict[str, Any], session_id: str | None) -> None:
            if session_id == self.session_id:
                handler(method, params)

        return self.connection.subscribe(own)


async def connect(url: str, *, timeout: float = 10.0) -> Connection:
    """Connect to a browser's DevTools endpoint, `ws://127.0.0.1:PORT/devtools/browser/ID`."""
    return Connection(await WebSocketTransport.open(url, timeout=timeout))


def _future() -> asyncio.Future[dict[str, Any]]:
    future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    # A caller may drop a future it no longer needs; asyncio would otherwise log
    # its failure as "exception was never retrieved" when it is collected.
    future.add_done_callback(lambda done: done.cancelled() or done.exception())
    return future


def _fail(future: asyncio.Future[dict[str, Any]], error: Exception) -> None:
    if not future.done():
        future.set_exception(error)
