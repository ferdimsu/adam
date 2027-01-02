from __future__ import annotations

import asyncio
import gc
import json
import unittest
import weakref
from typing import Any

from websockets.asyncio.server import ServerConnection, serve

from adam.chrome.cdp import (
    CDPError,
    Connection,
    ConnectionClosed,
    Session,
    TargetClosed,
    connect,
)


class FakeBrowser:
    """The browser's end of a connection: records what is sent, says what the test tells it to."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.refuses_writes = False
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, message: str) -> None:
        if self.refuses_writes:
            raise BrokenPipeError("the browser is gone")
        self.sent.append(json.loads(message))

    async def receive(self) -> str | None:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True

    def say(self, message: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(message))

    def say_raw(self, text: str) -> None:
        self._incoming.put_nowait(text)

    def reply(self, call_id: int, result: dict[str, Any] | None = None) -> None:
        self.say({"id": call_id, "result": result or {}})

    def reject(self, call_id: int, code: int, message: str, data: str | None = None) -> None:
        error = {"code": code, "message": message} | ({"data": data} if data else {})
        self.say({"id": call_id, "error": error})

    def event(self, method: str, params: dict[str, Any], session_id: str | None = None) -> None:
        message: dict[str, Any] = {"method": method, "params": params}
        if session_id is not None:
            message["sessionId"] = session_id
        self.say(message)

    def hang_up(self) -> None:
        self._incoming.put_nowait(None)


class Predicate:
    """Accepts every event; an object, so a test can see when nothing refers to it any more."""

    def __call__(self, params: dict[str, Any]) -> bool:
        return True


async def settle() -> None:
    """Let the connection read and dispatch everything the fake browser has said."""
    for _ in range(5):
        await asyncio.sleep(0)


class ConnectionCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.browser = FakeBrowser()
        self.connection = Connection(self.browser)
        self.addAsyncCleanup(self.connection.close)

    async def call(self, *args: Any, **kwargs: Any) -> asyncio.Task[dict[str, Any]]:
        """Start a command and return once it has been written to the browser."""
        task = asyncio.ensure_future(self.connection.send(*args, **kwargs))
        self.addCleanup(task.cancel)
        await settle()
        return task


class SendTests(ConnectionCase):
    async def test_returns_the_result_of_its_own_reply(self) -> None:
        first = await self.call("Browser.getVersion")
        second = await self.call("Target.getTargets")
        first_id, second_id = (message["id"] for message in self.browser.sent)
        self.assertNotEqual(first_id, second_id)

        self.browser.reply(second_id, {"targetInfos": []})
        self.browser.reply(first_id, {"product": "Chrome/158"})

        self.assertEqual(await first, {"product": "Chrome/158"})
        self.assertEqual(await second, {"targetInfos": []})

    async def test_writes_method_params_and_session(self) -> None:
        await self.call("Target.getTargets")
        await self.call("Page.navigate", {"url": "about:blank"}, session_id="S1")

        browser_call, page_call = self.browser.sent
        self.assertEqual(browser_call["method"], "Target.getTargets")
        self.assertEqual(browser_call["params"], {})
        self.assertNotIn("sessionId", browser_call)
        self.assertEqual(page_call["method"], "Page.navigate")
        self.assertEqual(page_call["params"], {"url": "about:blank"})
        self.assertEqual(page_call["sessionId"], "S1")

    async def test_a_reply_without_a_result_is_an_empty_result(self) -> None:
        call = await self.call("Page.enable")
        self.browser.say({"id": self.browser.sent[0]["id"]})
        self.assertEqual(await call, {})

    async def test_an_error_reply_raises_with_chromes_message_and_code(self) -> None:
        call = await self.call("Page.navigate", {"url": "nonsense"})
        self.browser.reject(self.browser.sent[0]["id"], -32000, "Cannot navigate to invalid URL")

        with self.assertRaises(CDPError) as raised:
            await call
        self.assertEqual(str(raised.exception), "Cannot navigate to invalid URL")
        self.assertEqual(raised.exception.code, -32000)
        self.assertNotIsInstance(raised.exception, ConnectionClosed)

    async def test_an_error_reply_keeps_chromes_detail(self) -> None:
        call = await self.call("Page.navigate", {})
        call_id = self.browser.sent[0]["id"]
        self.browser.reject(call_id, -32602, "Invalid parameters", "url: missing")

        with self.assertRaises(CDPError) as raised:
            await call
        self.assertIn("Invalid parameters", str(raised.exception))
        self.assertIn("url: missing", str(raised.exception))

    async def test_times_out_when_chrome_does_not_answer(self) -> None:
        with self.assertRaises(TimeoutError) as raised:
            await self.connection.send("Page.navigate", {"url": "about:blank"}, timeout=0.01)
        self.assertIn("Page.navigate", str(raised.exception))
        self.assertFalse(self.connection.closed)

    async def test_a_late_reply_to_a_timed_out_call_is_ignored(self) -> None:
        with self.assertRaises(TimeoutError):
            await self.connection.send("Page.navigate", timeout=0.01)
        self.browser.reply(self.browser.sent[0]["id"], {"frameId": "late"})

        call = await self.call("Browser.getVersion")
        self.browser.reply(self.browser.sent[1]["id"], {"product": "Chrome/158"})
        self.assertEqual(await call, {"product": "Chrome/158"})

    async def test_a_reply_nobody_waits_for_is_ignored(self) -> None:
        self.browser.reply(999, {"stray": True})
        await settle()
        self.assertFalse(self.connection.closed)

    async def test_a_cancelled_call_does_not_disturb_the_next_one(self) -> None:
        cancelled = await self.call("Page.navigate")
        cancelled.cancel()
        await settle()
        self.browser.reply(self.browser.sent[0]["id"], {"frameId": "late"})

        call = await self.call("Browser.getVersion")
        self.browser.reply(self.browser.sent[1]["id"], {"product": "Chrome/158"})
        self.assertEqual(await call, {"product": "Chrome/158"})


class HalfCharacterTests(unittest.IsolatedAsyncioTestCase):
    async def test_half_a_character_does_not_end_the_connection(self) -> None:
        class Strict(FakeBrowser):
            """Refuses what a WebSocket cannot carry as text, as the real transport does."""

            async def send(self, message: str) -> None:
                message.encode()
                await super().send(message)

        browser = Strict()
        connection = Connection(browser)
        self.addAsyncCleanup(connection.close)
        for text in ("cut \ud83d", "\ude42 off", "\u65e5\u672c \U0001f642"):
            call = asyncio.ensure_future(connection.send("Input.insertText", {"text": text}))
            await settle()
            self.assertEqual(browser.sent[-1]["params"], {"text": text})
            browser.reply(browser.sent[-1]["id"])
            await call
        self.assertFalse(connection.closed)


class ConnectionLossTests(ConnectionCase):
    async def test_every_pending_call_and_waiter_fails_when_chrome_hangs_up(self) -> None:
        browser_call = await self.call("Browser.getVersion")
        page_call = await self.call("Page.enable", session_id="S1")
        waiter = self.connection.expect("Page.loadEventFired", session_id="S1")

        self.browser.hang_up()

        for pending in (browser_call, page_call, waiter):
            with self.assertRaises(ConnectionClosed):
                await pending
        self.assertTrue(self.connection.closed)

    async def test_nothing_can_be_sent_or_expected_after_the_connection_is_lost(self) -> None:
        self.browser.hang_up()
        await settle()

        with self.assertRaises(ConnectionClosed):
            await self.connection.send("Browser.getVersion")
        self.assertEqual(self.browser.sent, [])
        with self.assertRaises(ConnectionClosed):
            await self.connection.expect("Page.loadEventFired")

    async def test_a_failed_write_closes_the_connection(self) -> None:
        waiter = self.connection.expect("Page.loadEventFired")
        self.browser.refuses_writes = True

        with self.assertRaises(ConnectionClosed) as raised:
            await self.connection.send("Browser.getVersion")
        self.assertIn("the browser is gone", str(raised.exception))
        self.assertTrue(self.connection.closed)
        with self.assertRaises(ConnectionClosed):
            await waiter

    async def test_a_message_that_is_not_json_closes_the_connection(self) -> None:
        call = await self.call("Browser.getVersion")
        self.browser.say_raw("not json")

        with self.assertRaises(ConnectionClosed):
            await call
        self.assertTrue(self.connection.closed)

    async def test_close_fails_pending_work_and_closes_the_transport(self) -> None:
        call = await self.call("Browser.getVersion")
        waiter = self.connection.expect("Page.loadEventFired")
        self.assertFalse(self.connection.closed)

        await self.connection.close()

        self.assertTrue(self.connection.closed)
        self.assertTrue(self.browser.closed)
        for pending in (call, waiter):
            with self.assertRaises(ConnectionClosed):
                await pending

    async def test_close_can_be_called_again(self) -> None:
        await self.connection.close()
        await self.connection.close()
        self.assertTrue(self.connection.closed)

    async def test_a_dropped_waiter_that_fails_is_not_reported_as_unhandled(self) -> None:
        unhandled: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _, context: unhandled.append(context))

        self.connection.expect("Page.loadEventFired")
        self.connection.expect("Page.loadEventFired", timeout=0.01)
        await asyncio.sleep(0.03)
        self.browser.hang_up()
        await settle()
        gc.collect()
        await settle()
        self.assertEqual(unhandled, [])


class ExpectTests(ConnectionCase):
    async def test_catches_an_event_that_arrives_before_the_command_returns(self) -> None:
        loaded = self.connection.expect("Page.loadEventFired", session_id="S1")
        navigation = await self.call("Page.navigate", {"url": "about:blank"}, session_id="S1")

        self.browser.event("Page.loadEventFired", {"timestamp": 1.5}, "S1")
        self.browser.reply(self.browser.sent[0]["id"], {"frameId": "F"})

        self.assertEqual(await navigation, {"frameId": "F"})
        self.assertEqual(await loaded, {"timestamp": 1.5})

    async def test_only_the_named_event_of_the_named_session_counts(self) -> None:
        waiter = self.connection.expect("Page.loadEventFired", session_id="S1")

        self.browser.event("Page.domContentEventFired", {"n": 1}, "S1")
        self.browser.event("Page.loadEventFired", {"n": 2}, "S2")
        self.browser.event("Page.loadEventFired", {"n": 3})
        await settle()
        self.assertFalse(waiter.done())

        self.browser.event("Page.loadEventFired", {"n": 4}, "S1")
        self.assertEqual(await waiter, {"n": 4})

    async def test_without_a_session_it_waits_for_a_browser_event(self) -> None:
        waiter = self.connection.expect("Target.targetCreated")

        self.browser.event("Target.targetCreated", {"n": 1}, "S1")
        await settle()
        self.assertFalse(waiter.done())

        self.browser.event("Target.targetCreated", {"n": 2})
        self.assertEqual(await waiter, {"n": 2})

    async def test_the_predicate_chooses_among_events(self) -> None:
        waiter = self.connection.expect(
            "Network.responseReceived", predicate=lambda params: params["requestId"] == "wanted"
        )

        self.browser.event("Network.responseReceived", {"requestId": "other"})
        await settle()
        self.assertFalse(waiter.done())

        self.browser.event("Network.responseReceived", {"requestId": "wanted"})
        self.assertEqual(await waiter, {"requestId": "wanted"})

    async def test_a_failing_predicate_fails_the_waiter_not_the_connection(self) -> None:
        waiter = self.connection.expect(
            "Page.frameNavigated", predicate=lambda params: params["absent"]
        )

        self.browser.event("Page.frameNavigated", {})

        with self.assertRaises(KeyError):
            await waiter
        self.assertFalse(self.connection.closed)

    async def test_one_event_satisfies_every_waiter_for_it(self) -> None:
        first = self.connection.expect("Page.loadEventFired")
        second = self.connection.expect("Page.loadEventFired")

        self.browser.event("Page.loadEventFired", {"n": 1})

        self.assertEqual(await first, {"n": 1})
        self.assertEqual(await second, {"n": 1})

    async def test_times_out(self) -> None:
        waiter = self.connection.expect("Page.loadEventFired", timeout=0.01)

        with self.assertRaises(TimeoutError) as raised:
            await waiter
        self.assertIn("Page.loadEventFired", str(raised.exception))

    async def test_a_timed_out_waiter_is_released(self) -> None:
        predicate = Predicate()
        released = weakref.ref(predicate)
        waiter = self.connection.expect("Page.loadEventFired", predicate=predicate, timeout=0.01)
        with self.assertRaises(TimeoutError):
            await waiter

        del predicate, waiter
        gc.collect()
        self.assertIsNone(released(), "the connection still holds a waiter that timed out")

    async def test_a_cancelled_waiter_is_released(self) -> None:
        predicate = Predicate()
        released = weakref.ref(predicate)
        waiter = self.connection.expect("Page.loadEventFired", predicate=predicate)
        waiter.cancel()
        await settle()

        del predicate, waiter
        gc.collect()
        self.assertIsNone(released(), "the connection still holds a waiter that was cancelled")
        self.browser.event("Page.loadEventFired", {"n": 1})
        await settle()
        self.assertFalse(self.connection.closed)

    async def test_a_satisfied_waiter_is_released(self) -> None:
        predicate = Predicate()
        released = weakref.ref(predicate)
        waiter = self.connection.expect("Page.loadEventFired", predicate=predicate)
        self.browser.event("Page.loadEventFired", {"n": 1})
        self.assertEqual(await waiter, {"n": 1})

        del predicate, waiter
        gc.collect()
        self.assertIsNone(released(), "the connection still holds a waiter that was satisfied")

    async def test_a_satisfied_waiter_is_not_offered_later_events(self) -> None:
        offered: list[dict[str, Any]] = []

        def first_one(params: dict[str, Any]) -> bool:
            offered.append(params)
            return True

        waiter = self.connection.expect("Page.loadEventFired", predicate=first_one)
        self.browser.event("Page.loadEventFired", {"n": 1})
        self.browser.event("Page.loadEventFired", {"n": 2})
        await settle()

        self.assertEqual(await waiter, {"n": 1})
        self.assertEqual(offered, [{"n": 1}])


class SubscribeTests(ConnectionCase):
    async def test_a_subscriber_sees_every_event_until_it_unsubscribes(self) -> None:
        seen: list[tuple[str, dict[str, Any], str | None]] = []
        unsubscribe = self.connection.subscribe(
            lambda method, params, session_id: seen.append((method, params, session_id))
        )

        self.browser.event("Target.targetCreated", {"n": 1})
        self.browser.event("Page.loadEventFired", {"n": 2}, "S1")
        await settle()
        unsubscribe()
        unsubscribe()
        self.browser.event("Page.loadEventFired", {"n": 3}, "S1")
        await settle()

        self.assertEqual(
            seen,
            [("Target.targetCreated", {"n": 1}, None), ("Page.loadEventFired", {"n": 2}, "S1")],
        )

    async def test_a_reply_is_not_an_event(self) -> None:
        seen: list[str] = []
        self.connection.subscribe(lambda method, params, session_id: seen.append(method))

        call = await self.call("Browser.getVersion")
        self.browser.reply(self.browser.sent[0]["id"], {})
        await call

        self.assertEqual(seen, [])

    async def test_a_failing_subscriber_does_not_stop_the_others(self) -> None:
        seen: list[str] = []

        def broken(method: str, params: dict[str, Any], session_id: str | None) -> None:
            raise RuntimeError("subscriber bug")

        self.connection.subscribe(broken)
        self.connection.subscribe(lambda method, params, session_id: seen.append(method))
        waiter = self.connection.expect("Page.loadEventFired")

        with self.assertLogs("adam.chrome.cdp", level="ERROR"):
            self.browser.event("Page.loadEventFired", {"n": 1})
            await waiter
            await settle()

        self.assertEqual(seen, ["Page.loadEventFired"])
        self.assertFalse(self.connection.closed)


class SessionTests(ConnectionCase):
    async def test_attach_opens_a_flat_session_on_the_target(self) -> None:
        attaching = asyncio.ensure_future(self.connection.attach("T1"))
        await settle()
        call = self.browser.sent[0]
        self.assertEqual(call["method"], "Target.attachToTarget")
        self.assertEqual(call["params"], {"targetId": "T1", "flatten": True})

        self.browser.reply(call["id"], {"sessionId": "S1"})
        session = await attaching

        self.assertIs(session.connection, self.connection)
        self.assertEqual((session.session_id, session.target_id), ("S1", "T1"))

    async def test_send_goes_to_its_own_session(self) -> None:
        session = Session(self.connection, "S1", "T1")
        call = asyncio.ensure_future(session.send("Page.navigate", {"url": "about:blank"}))
        await settle()

        self.assertEqual(self.browser.sent[0]["sessionId"], "S1")
        call_id = self.browser.sent[0]["id"]
        self.browser.say({"id": call_id, "sessionId": "S1", "result": {"frameId": "F"}})
        self.assertEqual(await call, {"frameId": "F"})

    async def test_send_times_out_like_the_connection(self) -> None:
        session = Session(self.connection, "S1", "T1")
        with self.assertRaises(TimeoutError):
            await session.send("Page.navigate", timeout=0.01)

    async def test_expect_and_subscribe_see_only_its_own_events(self) -> None:
        session = Session(self.connection, "S1", "T1")
        seen: list[tuple[str, dict[str, Any]]] = []
        unsubscribe = session.subscribe(lambda method, params: seen.append((method, params)))
        waiter = session.expect("Page.loadEventFired", predicate=lambda params: params["n"] > 1)

        self.browser.event("Page.loadEventFired", {"n": 5}, "S2")
        self.browser.event("Page.loadEventFired", {"n": 6})
        self.browser.event("Page.loadEventFired", {"n": 1}, "S1")
        self.browser.event("Page.loadEventFired", {"n": 2}, "S1")
        self.assertEqual(await waiter, {"n": 2})
        unsubscribe()
        self.browser.event("Page.loadEventFired", {"n": 3}, "S1")
        await settle()

        self.assertEqual(
            seen, [("Page.loadEventFired", {"n": 1}), ("Page.loadEventFired", {"n": 2})]
        )

    async def test_expect_times_out(self) -> None:
        session = Session(self.connection, "S1", "T1")
        with self.assertRaises(TimeoutError):
            await session.expect("Page.loadEventFired", timeout=0.01)

    async def test_a_session_whose_target_went_away_fails_its_pending_work_only(self) -> None:
        gone = Session(self.connection, "S1", "T1")
        other = Session(self.connection, "S2", "T2")
        gone_call = asyncio.ensure_future(gone.send("Runtime.evaluate", {"expression": "1"}))
        gone_waiter = gone.expect("Page.loadEventFired")
        other_call = asyncio.ensure_future(other.send("Runtime.evaluate", {"expression": "2"}))
        other_waiter = other.expect("Page.loadEventFired")
        detached = self.connection.expect("Target.detachedFromTarget")
        await settle()

        self.browser.event("Target.detachedFromTarget", {"sessionId": "S1", "targetId": "T1"})

        for pending in (gone_call, gone_waiter):
            with self.assertRaises(CDPError) as raised:
                await pending
            self.assertNotIsInstance(raised.exception, ConnectionClosed)
            self.assertIn("S1", str(raised.exception))
        self.assertEqual((await detached)["sessionId"], "S1")
        self.assertFalse(other_waiter.done())
        self.browser.reply(self.browser.sent[1]["id"], {"result": {"value": 2}})
        self.assertEqual(await other_call, {"result": {"value": 2}})
        self.assertFalse(self.connection.closed)


    async def test_nothing_more_is_asked_of_a_session_whose_target_went_away(self) -> None:
        gone = Session(self.connection, "S1", "T1")
        other = Session(self.connection, "S2", "T2")
        self.assertFalse(gone.closed)
        self.browser.event("Target.detachedFromTarget", {"sessionId": "S1", "targetId": "T1"})
        await settle()

        self.assertTrue(gone.closed)
        self.assertFalse(other.closed)
        with self.assertRaises(TargetClosed) as raised:
            await gone.send("Page.reload")
        self.assertIn("S1", str(raised.exception))
        with self.assertRaises(TargetClosed):
            await gone.expect("Page.loadEventFired")
        self.assertEqual(self.browser.sent, [])
        waiting = other.expect("Page.loadEventFired", timeout=1)
        self.browser.event("Page.loadEventFired", {"timestamp": 1}, session_id="S2")
        self.assertEqual(await waiting, {"timestamp": 1})

    async def test_a_crashed_page_ends_its_session_and_everyone_hears_of_it(self) -> None:
        crashed = Session(self.connection, "S1", "T1")
        other = Session(self.connection, "S2", "T2")
        heard: list[str] = []
        crashed.subscribe(lambda method, _: heard.append(method))
        call = asyncio.ensure_future(crashed.send("Runtime.evaluate", {"expression": "1"}))
        waiter = crashed.expect("Page.loadEventFired")
        await settle()

        self.browser.event("Inspector.targetCrashed", {}, "S1")

        for pending in (call, waiter):
            with self.assertRaises(TargetClosed):
                await pending
        self.assertEqual(heard, ["Inspector.targetCrashed"])
        self.assertTrue(crashed.closed and crashed.crashed)
        self.assertFalse(other.closed or other.crashed)
        # A tab that closed is not one that crashed.
        self.browser.event("Target.detachedFromTarget", {"sessionId": "S2", "targetId": "T2"})
        await settle()
        self.assertTrue(other.closed)
        self.assertFalse(other.crashed)

    async def test_every_session_is_closed_with_the_connection(self) -> None:
        session = Session(self.connection, "S1", "T1")
        await self.connection.close()
        self.assertTrue(session.closed)
        with self.assertRaises(ConnectionClosed):
            await session.send("Page.reload")


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    """The real transport, against a WebSocket server standing in for the browser."""

    async def asyncSetUp(self) -> None:
        self.origins: list[str | None] = []
        server = await serve(self.answer, "127.0.0.1", 0)
        self.addAsyncCleanup(self.stop, server)
        port = server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/devtools/browser/test"

    @staticmethod
    async def stop(server: Any) -> None:
        server.close()
        await server.wait_closed()

    async def answer(self, socket: ServerConnection) -> None:
        assert socket.request is not None
        self.origins.append(socket.request.headers.get("Origin"))
        async for text in socket:
            message = json.loads(text)
            if message["method"] == "Test.hangUp":
                await socket.close()
                return
            if message["method"] == "Test.event":
                event = {"method": "Test.happened", "params": message["params"]}
                await socket.send(json.dumps(event))
            size = message["params"].get("size", 0)
            await socket.send(json.dumps({"id": message["id"], "result": {"data": "x" * size}}))

    async def test_commands_events_and_large_messages_cross_the_socket(self) -> None:
        connection = await connect(self.url)
        self.addAsyncCleanup(connection.close)

        happened = connection.expect("Test.happened", timeout=5)
        self.assertEqual(await connection.send("Test.event", {"n": 1}), {"data": ""})
        self.assertEqual(await happened, {"n": 1})
        # A screenshot is far larger than the WebSocket library's default limit of 1 MiB.
        large = await connection.send("Test.large", {"size": 3 * 1024 * 1024})
        self.assertEqual(len(large["data"]), 3 * 1024 * 1024)
        # Chrome turns away a WebSocket that names an origin it was not told to allow.
        self.assertEqual(self.origins, [None])

    async def test_pending_work_fails_when_the_server_closes_the_socket(self) -> None:
        connection = await connect(self.url)
        self.addAsyncCleanup(connection.close)
        waiter = connection.expect("Test.happened", timeout=5)

        with self.assertRaises(ConnectionClosed):
            await connection.send("Test.hangUp", timeout=5)
        with self.assertRaises(ConnectionClosed):
            await waiter
        self.assertTrue(connection.closed)
        with self.assertRaises(ConnectionClosed):
            await connection.send("Browser.getVersion")

    async def test_close_ends_the_socket(self) -> None:
        connection = await connect(self.url)
        await connection.close()
        self.assertTrue(connection.closed)
        with self.assertRaises(ConnectionClosed):
            await connection.send("Browser.getVersion")

    async def test_connecting_to_nothing_fails(self) -> None:
        server = await serve(self.answer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        await self.stop(server)
        with self.assertRaises(OSError):
            await connect(f"ws://127.0.0.1:{port}/devtools/browser/test", timeout=2)


if __name__ == "__main__":
    unittest.main()
