"""The link is the only credential: who gets in, what the page may load, what is logged."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import string
import unittest
from unittest import mock

from test_handoff_support import HandoffCase, Person, Served, finish, request
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.typing import Origin

from adam.handoff import Desk, HideHandoffIds, protect_uvicorn_logs
from adam.handoff import desk as desk_module
from adam.handoff import page as page_module

URL_SAFE = set(string.ascii_letters + string.digits + "-_")


class LinkTest(HandoffCase):
    async def test_ids_are_long_random_and_different_every_time(self) -> None:
        with mock.patch("secrets.token_urlsafe", wraps=desk_module.secrets.token_urlsafe) as made:
            handoffs = [
                await self.desk.open(None, kind="other", instructions="x") for _ in range(20)
            ]

        self.assertEqual({call.args for call in made.call_args_list}, {(32,)})
        ids = [handoff.id for handoff in handoffs]
        self.assertEqual(len(set(ids)), 20)
        for handoff_id in ids:
            self.assertGreaterEqual(len(handoff_id), 43)
            self.assertLessEqual(set(handoff_id), URL_SAFE)

    async def test_an_id_is_compared_with_every_known_one_in_constant_time(self) -> None:
        handoffs = [await self.desk.open(None, kind="other", instructions="x") for _ in range(3)]
        compared: list[tuple[bytes, bytes]] = []
        constant_time = hmac.compare_digest

        def compare(known: bytes, candidate: bytes) -> bool:
            compared.append((known, candidate))
            return constant_time(known, candidate)

        with mock.patch.object(desk_module.hmac, "compare_digest", side_effect=compare):
            first_id = handoffs[0].id
            almost = first_id[:-1] + ("A" if first_id[-1] != "A" else "B")
            self.assertEqual((await request(f"{self.served.url}/handoff/{almost}")).status, 404)
            self.assertEqual(len(compared), 3)
            # Finding the right one early does not end the comparing early.
            self.assertEqual((await request(self.desk.link(handoffs[0]))).status, 200)
            self.assertEqual(len(compared), 6)

        self.assertEqual({known for known, _ in compared}, {h.id.encode() for h in handoffs})

    async def test_an_unknown_id_gets_nothing_anywhere(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="secret instructions")
        for wrong in ("nope", handoff.id[:20], handoff.id + "x", handoff.id.swapcase()):
            link = f"{self.served.url}/handoff/{wrong}"

            page = await request(link)
            self.assertEqual(page.status, 404, wrong)
            self.assertNotIn("secret instructions", page.text)
            self.assertEqual((await finish(link, "done")).status, 404)
            self.assertEqual(
                (await request(f"{link}/upload?name=a.txt", method="POST", body=b"x")).status, 404
            )
            with self.assertRaises(InvalidStatus) as refused:
                await connect(
                    f"{link.replace('http', 'ws', 1)}/live",
                    origin=Origin(self.served.url),
                    proxy=None,
                )
            self.assertEqual(refused.exception.response.status_code, 403)

        self.assertEqual(handoff.status, "waiting")

    async def test_no_route_lists_or_reveals_requests(self) -> None:
        await self.desk.open(None, kind="other", instructions="x")

        for path in ("/handoff", "/handoff/", "/", "/handoffs"):
            reply = await request(self.served.url + path)
            self.assertEqual(reply.status, 404, path)

    async def test_only_the_expected_methods_are_served(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="x")
        link = self.desk.link(handoff)

        self.assertEqual((await request(link, method="POST", body=b"")).status, 405)
        self.assertEqual((await request(link, method="DELETE")).status, 405)
        self.assertEqual((await request(f"{link}/finish")).status, 405)
        self.assertEqual((await request(f"{link}/upload")).status, 405)
        self.assertEqual(handoff.status, "waiting")

    async def test_an_oversized_answer_is_refused(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="x")

        reply = await request(
            f"{self.desk.link(handoff)}/finish",
            method="POST",
            body=b'{"outcome": "done", "note": "' + b"n" * 100_000 + b'"}',
        )

        self.assertEqual(reply.status, 400)
        self.assertEqual(handoff.status, "waiting")


class OriginTest(HandoffCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.handoff = await self.desk.open(None, kind="approve", instructions="x")
        self.link = self.desk.link(self.handoff)

    async def test_the_live_connection_is_only_for_pages_of_this_server(self) -> None:
        port = self.served.url.rsplit(":", 1)[1]
        others = (
            "http://evil.example",
            f"http://localhost:{port}",
            f"https://127.0.0.1:{port}",
            "http://127.0.0.1:1",
            f"http://127.0.0.1:{port}.evil.example",
            "null",
            None,
        )
        for origin in others:
            with self.assertRaises(InvalidStatus, msg=origin) as refused:
                await connect(
                    self.served.live_url(self.handoff),
                    origin=None if origin is None else Origin(origin),
                    proxy=None,
                )
            self.assertEqual(refused.exception.response.status_code, 403)
        self.assertEqual(self.handoff.status, "waiting")

        # Browsers send it in lower case, but the comparison does not depend on that.
        shouted = self.served.url.upper().replace("HTTP", "http")
        person = await self.arrive(self.handoff, origin=shouted)
        await person.notice("hello")

    async def test_another_sites_page_cannot_finish_or_upload(self) -> None:
        foreign = {"Origin": "http://evil.example", "Content-Type": "application/json"}

        reply = await request(
            f"{self.link}/finish", method="POST", body=b'{"outcome":"done"}', headers=foreign
        )
        upload = await request(
            f"{self.link}/upload?name=a.txt", method="POST", body=b"x", headers=foreign
        )

        self.assertEqual((reply.status, upload.status), (403, 403))
        self.assertEqual(self.handoff.status, "waiting")

        own = {"Origin": self.served.url, "Content-Type": "application/json"}
        reply = await request(
            f"{self.link}/finish", method="POST", body=b'{"outcome":"done"}', headers=own
        )
        self.assertEqual(reply.status, 200)

    async def test_the_default_port_may_be_left_out_of_either_side(self) -> None:
        self.assertEqual(page_module.origin("https://Adam.Example:443/x"), "https://adam.example")
        self.assertEqual(page_module.origin("http://adam.example:80"), "http://adam.example")
        self.assertEqual(page_module.origin("http://[::1]:8080"), "http://[::1]:8080")
        self.assertIsNone(page_module.origin("null"))
        self.assertIsNone(page_module.origin("file:///etc/passwd"))

    async def test_a_desk_needs_a_web_address(self) -> None:
        for bad in ("ftp://host", "host:80", ""):
            with self.assertRaises(ValueError):
                Desk(base_url=bad)

    async def test_the_routes_work_mounted_under_a_path(self) -> None:
        await self.served.stop()
        self.served = await Served.start(prefix="/agent")
        handoff = await self.served.desk.open(None, kind="approve", instructions="Under a path")
        link = self.served.desk.link(handoff)
        self.assertEqual(link, f"{self.served.url}/agent/handoff/{handoff.id}")

        page = await request(link)
        person = await Person.arrive(self.served, handoff)
        self.addAsyncCleanup(person.leave)
        await person.notice("hello")
        reply = await finish(link, "done")

        self.assertEqual((page.status, reply.status), (200, 200))
        self.assertIn("Under a path", page.text)
        self.assertEqual((await person.notice("end"))["status"], "done")
        self.assertEqual((await request(f"{self.served.url}/handoff/{handoff.id}")).status, 404)

    async def test_the_link_follows_a_base_url_with_a_path_and_a_trailing_slash(self) -> None:
        desk = Desk(base_url="https://adam.example/agent/")
        handoff = await desk.open(None, kind="other", instructions="x")
        try:
            self.assertEqual(desk.link(handoff), f"https://adam.example/agent/handoff/{handoff.id}")
        finally:
            await desk.close()


class PageContentTest(HandoffCase):
    async def test_the_page_loads_nothing_from_anywhere_else(self) -> None:
        handoff = await self.desk.open(None, kind="authenticate", instructions="x")

        page = await request(self.desk.link(handoff))

        loaded = re.findall(r"""\s(?:src|href|action|poster|srcset)=["']?([^"'\s>]+)""", page.text)
        self.assertEqual(loaded, ["data:,"])
        self.assertNotRegex(page.text, r"https?://")
        self.assertNotRegex(page.text, r"@import|url\(")
        self.assertNotRegex(page.text, r"<(?:iframe|object|embed|link rel=\"stylesheet\")")

    async def test_the_browser_is_told_to_enforce_that(self) -> None:
        handoff = await self.desk.open(None, kind="authenticate", instructions="x")
        link = self.desk.link(handoff)

        page = await request(link)
        again = await request(link)

        policy = page.headers["content-security-policy"]
        nonces = re.findall(r'nonce="([^"]+)"', page.text)
        self.assertEqual(len(set(nonces)), 1)
        self.assertIn("default-src 'none'", policy)
        self.assertIn(f"script-src 'nonce-{nonces[0]}'", policy)
        self.assertIn(f"style-src 'nonce-{nonces[0]}'", policy)
        self.assertIn(f"connect-src 'self' {self.served.url.replace('http', 'ws')}", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertNotIn("unsafe", policy)
        self.assertNotIn(nonces[0], again.text)
        # No inline handlers or styles that the policy would have to allow.
        self.assertNotRegex(page.text, r"""\son[a-z]+\s*=|\sstyle\s*=""")
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        self.assertEqual(page.headers["x-content-type-options"], "nosniff")

    async def test_instructions_cannot_bring_markup_or_script_into_the_page(self) -> None:
        hostile = '</p><script>alert(1)</script><img src=x onerror="alert(2)"> " \' [[NONCE]] &amp;'
        handoff = await self.desk.open(None, kind="other", instructions=hostile)

        page = await request(self.desk.link(handoff))

        self.assertEqual(page.text.count("<script"), 1)
        self.assertNotIn("<img", page.text)
        self.assertIn(
            "&lt;/p&gt;&lt;script&gt;alert(1)&lt;/script&gt;&lt;img src=x "
            "onerror=&quot;alert(2)&quot;&gt; &quot; &#x27; [[NONCE]] &amp;amp;",
            page.text,
        )

    async def test_dead_links_get_plain_pages_that_say_nothing_about_the_request(self) -> None:
        handoff = await self.desk.open(None, kind="other", instructions="secret instructions")
        await finish(self.desk.link(handoff), "done", "secret note")

        gone = await request(self.desk.link(handoff))
        missing = await request(f"{self.served.url}/handoff/unknown")

        for page in (gone, missing):
            self.assertNotIn("secret", page.text)
            self.assertNotIn("<script", page.text)
            self.assertEqual(page.headers["cache-control"], "no-store")
            self.assertIn("default-src 'none'", page.headers["content-security-policy"])
        self.assertEqual((gone.status, missing.status), (410, 404))


class _Collector(logging.Handler):
    def __init__(self, lines: list[str]) -> None:
        super().__init__()
        self.lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class LogTest(HandoffCase):
    async def test_the_desk_never_logs_an_id_in_full(self) -> None:
        with self.assertLogs("adam.handoff", logging.DEBUG) as logs:
            done = await self.desk.open(None, kind="approve", instructions="x")
            person = await self.arrive(done)
            await person.notice("hello")
            await person.send({"t": "mouse", "a": "nonsense"})
            await finish(self.desk.link(done), "done")
            expired = await self.desk.open(None, kind="approve", instructions="x", timeout_s=0.1)
            await self.desk.wait(expired.id)
            cancelled = await self.desk.open(None, kind="approve", instructions="x")
            await self.desk.cancel(cancelled.id)

        written = "\n".join(logs.output)
        for handoff in (done, expired, cancelled):
            self.assertNotIn(handoff.id, written)
            self.assertNotIn(handoff.id[:12], written)
            self.assertIn(handoff.id[:6], written)

    async def test_the_filter_keeps_ids_out_of_the_servers_logs(self) -> None:
        await self.served.stop()
        loggers = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
        lines: list[str] = []
        collector = _Collector(lines)
        for logger in (*loggers, logging.getLogger("uvicorn")):
            # Only the collector listens, so nothing is printed while the test runs.
            silenced = mock.patch.object(logger, "handlers", [])
            silenced.start()
            self.addCleanup(silenced.stop)
        for logger in loggers:
            logger.addHandler(collector)
            self.addCleanup(logger.filters.clear)
        self.served = await Served.start(access_log=True)
        self.desk = self.served.desk

        protect_uvicorn_logs()
        protect_uvicorn_logs()

        self.assertEqual(
            [sum(isinstance(f, HideHandoffIds) for f in logger.filters) for logger in loggers],
            [1, 1],
        )
        handoff = await self.desk.open(None, kind="approve", instructions="x")
        link = self.desk.link(handoff)
        await request(link)
        person = await self.arrive(handoff)
        await person.notice("hello")
        await finish(link, "done")
        await asyncio.sleep(0.1)

        written = "\n".join(lines)
        self.assertIn(f"/handoff/{handoff.id[:6]}…", written)
        self.assertIn("/finish", written)
        self.assertIn("/live", written)
        self.assertNotIn(handoff.id, written)
        self.assertNotIn(handoff.id[:12], written)
        # Stopped here, while the server's own log output is still switched off.
        await person.leave()
        await self.served.stop()

    async def test_text_without_an_id_passes_the_filter_unchanged(self) -> None:
        record = logging.LogRecord("x", logging.INFO, "", 0, "GET %s -> %d", ("/mcp", 200), None)

        self.assertTrue(HideHandoffIds().filter(record))

        self.assertEqual(record.getMessage(), "GET /mcp -> 200")


if __name__ == "__main__":
    unittest.main()
