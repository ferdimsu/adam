from __future__ import annotations

import asyncio
import contextlib
import socket
import unittest
from typing import Any
from unittest import mock

from proxy_site import FakeProxy

from adam.chrome import forward
from adam.chrome.forward import Forwarder
from adam.proxies import Proxy

_LOG = "adam.chrome.forward"
_SECONDS = 10.0


def _plain(url: str, *headers: str) -> bytes:
    """A plain-http request as Chrome sends it to a proxy."""
    host = url.removeprefix("http://").partition("/")[0]
    lines = [f"GET {url} HTTP/1.1", f"Host: {host}", "Proxy-Connection: keep-alive", *headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _connect(target: str) -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()


def _status(answer: bytes) -> int:
    return int(answer.split(b" ", 2)[1])


def _summary(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: entry[key] for key in ("how", "target", "login", "ok")}


class _Client:
    """Chrome's end of one connection to the forwarder."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def head(self) -> bytes:
        return await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), _SECONDS)

    async def line(self) -> bytes:
        return await asyncio.wait_for(self.reader.readline(), _SECONDS)

    async def rest(self) -> bytes:
        """Everything until the forwarder ends the connection."""
        return await asyncio.wait_for(self.reader.read(), _SECONDS)

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(OSError):
            await self.writer.wait_closed()


class ForwarderTest(unittest.IsolatedAsyncioTestCase):
    def fake(self, kind: str = "http", username: str = "", password: str = "") -> FakeProxy:
        fake = FakeProxy("upstream", kind=kind, username=username, password=password)
        self.addCleanup(fake.close)
        return fake

    async def forwarder(
        self, fake: FakeProxy, *, scheme: str = "", username: str = "", password: str = ""
    ) -> Forwarder:
        upstream = Proxy(
            name="test",
            scheme=scheme or fake.kind,
            host="127.0.0.1",
            port=fake.port,
            username=username,
            password=password,
        )
        forwarder = Forwarder(upstream)
        await forwarder.start()
        self.addAsyncCleanup(forwarder.close)
        return forwarder

    async def client(self, forwarder: Forwarder) -> _Client:
        port = int(forwarder.address.rpartition(":")[2])
        client = _Client(*await asyncio.open_connection("127.0.0.1", port))
        self.addAsyncCleanup(client.close)
        return client

    async def ask(self, forwarder: Forwarder, request: bytes) -> bytes:
        """The whole answer to one request, as Chrome would read it."""
        client = await self.client(forwarder)
        client.writer.write(request)
        answer = await client.rest()
        await client.close()
        return answer

    async def tunnel(self, forwarder: Forwarder, target: str) -> _Client:
        client = await self.client(forwarder)
        client.writer.write(_connect(target))
        self.assertEqual(await client.head(), b"HTTP/1.1 200 Connection established\r\n\r\n")
        return client

    def assert_page(self, answer: bytes, host: str) -> None:
        self.assertEqual(_status(answer), 200, answer)
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertIn(b'<p id="via">upstream</p>', body)
        self.assertIn(f'<p id="host">{host}</p>'.encode(), body)
        self.assertEqual(head.lower().count(b"\r\nconnection: close"), 1, head)

    async def assert_fails(
        self, forwarder: Forwarder, request: bytes, reason: str, *, secret: str = ""
    ) -> None:
        """A 502 that says why, logged once, never a 407, and never with the password."""
        with self.assertLogs(_LOG, "WARNING") as logs:
            answer = await self.ask(forwarder, request)
        self.assertEqual(_status(answer), 502, answer)
        self.assertNotIn(b"407", answer)
        head, _, body = answer.partition(b"\r\n\r\n")
        self.assertIn(b"\r\nConnection: close", head)
        self.assertIn(reason, body.decode())
        # The page is for the agent, who is not told where the proxy is or who logs in.
        upstream = forwarder.upstream
        self.assertNotIn(f"{upstream.host}:{upstream.port}", body.decode())
        if len(upstream.username) > 3:
            self.assertNotIn(upstream.username, body.decode())
        self.assertEqual(len(logs.records), 1)
        self.assertIn(reason, logs.output[0])
        self.assertIn(upstream.address, logs.output[0])
        if secret:
            self.assertNotIn(secret.encode(), answer)
            self.assertNotIn(secret, logs.output[0])

    # Plain http.

    async def test_a_plain_request_goes_through_an_http_proxy_with_its_login(self) -> None:
        fake = self.fake(username="alice", password="s3cret")
        forwarder = await self.forwarder(fake, username="alice", password="s3cret")
        self.assertRegex(forwarder.address, r"^http://127\.0\.0\.1:\d+$")
        answer = await self.ask(
            forwarder,
            _plain(
                "http://example.test/path?q=1",
                "Proxy-Authorization: Basic Y2hyb21lOm93bg==",
                "Connection: keep-alive",
                "User-Agent: test",
            ),
        )
        self.assert_page(answer, "example.test")
        [entry] = fake.seen
        self.assertEqual(
            _summary(entry),
            {"how": "plain", "target": "example.test:80", "login": "alice:s3cret", "ok": True},
        )
        self.assertEqual(entry["request"], "GET http://example.test/path?q=1 HTTP/1.1")
        headers = entry["headers"]
        self.assertNotIn("proxy-connection", headers)
        self.assertEqual(headers["connection"], "close")
        self.assertEqual(headers["host"], "example.test")
        self.assertEqual(headers["user-agent"], "test")

    async def test_a_plain_request_goes_through_a_socks5_proxy_by_host_name(self) -> None:
        fake = self.fake("socks5", username="alice", password="s3cret")
        forwarder = await self.forwarder(fake, username="alice", password="s3cret")
        answer = await self.ask(forwarder, _plain("http://example.test/path?q=1"))
        self.assert_page(answer, "example.test")
        [entry] = fake.seen
        # The name, for the proxy to resolve: example.test resolves nowhere.
        self.assertEqual(
            _summary(entry),
            {"how": "socks", "target": "example.test:80", "login": "alice:s3cret", "ok": True},
        )
        # The site is sent the path alone, and never the proxy's login.
        self.assertEqual(entry["request"], "GET /path?q=1 HTTP/1.1")
        self.assertNotIn("proxy-connection", entry["headers"])
        self.assertNotIn("proxy-authorization", entry["headers"])
        self.assertEqual(entry["headers"]["connection"], "close")

    async def test_a_plain_request_goes_to_port_80_or_the_one_it_names(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind)
                forwarder = await self.forwarder(fake)
                self.assert_page(await self.ask(forwarder, _plain("http://a.test")), "a.test")
                self.assert_page(
                    await self.ask(forwarder, _plain("http://b.test:8080/x")), "b.test"
                )
                self.assertEqual([e["target"] for e in fake.seen], ["a.test:80", "b.test:8080"])
                first = "GET http://a.test HTTP/1.1" if kind == "http" else "GET / HTTP/1.1"
                self.assertEqual(fake.seen[0]["request"], first)

    async def test_an_upstream_without_a_login_is_sent_none(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind)
                forwarder = await self.forwarder(fake)
                self.assert_page(await self.ask(forwarder, _plain("http://a.test/")), "a.test")
                tunnel = await self.tunnel(forwarder, "b.test:443")
                tunnel.writer.write(b"GET / HTTP/1.1\r\nHost: b.test\r\n\r\n")
                self.assert_page(await tunnel.rest(), "b.test")
                self.assertEqual([(e["login"], e["ok"]) for e in fake.seen], [(None, True)] * 2)
                self.assertNotIn("proxy-authorization", fake.seen[0]["headers"])

    # Tunnels.

    async def test_a_tunnel_carries_a_request_to_the_host_it_names(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind, username="alice", password="s3cret")
                forwarder = await self.forwarder(fake, username="alice", password="s3cret")
                tunnel = await self.tunnel(forwarder, "example.test:443")
                tunnel.writer.write(b"GET /inside HTTP/1.1\r\nHost: example.test\r\n\r\n")
                self.assert_page(await tunnel.rest(), "example.test")
                [entry] = fake.seen
                self.assertEqual(
                    _summary(entry),
                    {
                        "how": "connect" if kind == "http" else "socks",
                        "target": "example.test:443",
                        "login": "alice:s3cret",
                        "ok": True,
                    },
                )
                self.assertEqual(entry["request"], "GET /inside HTTP/1.1")

    async def test_a_tunnel_carries_bytes_both_ways_and_passes_the_end_on(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind, username="alice", password="s3cret")
                forwarder = await self.forwarder(fake, username="alice", password="s3cret")
                tunnel = await self.tunnel(forwarder, "echo.test:7")
                tunnel.writer.write(b"ECHO one\n")
                self.assertEqual(await tunnel.line(), b"ECHO one\n")
                tunnel.writer.write(b"two\n")
                self.assertEqual(await tunnel.line(), b"two\n")
                # Chrome ends its side; the far end hears it and ends its own.
                tunnel.writer.write(b"three\n")
                tunnel.writer.write_eof()
                self.assertEqual(await tunnel.rest(), b"three\n")

    async def test_a_tunnel_to_an_ip_address_keeps_it(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind)
                forwarder = await self.forwarder(fake)
                for target in ("192.0.2.1:443", "[2001:db8::1]:443"):
                    tunnel = await self.tunnel(forwarder, target)
                    tunnel.writer.write(b"GET / HTTP/1.1\r\n\r\n")
                    await tunnel.rest()
                self.assertEqual(
                    [e["target"] for e in fake.seen], ["192.0.2.1:443", "[2001:db8::1]:443"]
                )

    # Failures.

    async def test_a_wrong_password_is_a_502_without_the_password(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind, username="alice", password="s3cret")
                forwarder = await self.forwarder(fake, username="alice", password="wrong-pass")
                reason = "refused the login"
                await self.assert_fails(
                    forwarder, _plain("http://a.test/"), reason, secret="wrong-pass"
                )
                await self.assert_fails(
                    forwarder, _connect("b.test:443"), reason, secret="wrong-pass"
                )
                self.assertEqual(
                    [(e["login"], e["ok"]) for e in fake.seen], [("alice:wrong-pass", False)] * 2
                )

    async def test_a_login_the_upstream_wants_but_does_not_have_is_a_502(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind, username="alice", password="s3cret")
                forwarder = await self.forwarder(fake)
                reason = "asks for a login, and none is configured"
                await self.assert_fails(forwarder, _plain("http://a.test/"), reason)
                await self.assert_fails(forwarder, _connect("b.test:443"), reason)

    async def test_an_upstream_that_is_down_is_a_502(self) -> None:
        for kind in ("http", "socks5"):
            with self.subTest(kind=kind):
                fake = self.fake(kind)
                forwarder = await self.forwarder(fake)
                fake.close()
                await self.assert_fails(forwarder, _plain("http://a.test/"), "could not connect")
                await self.assert_fails(forwarder, _connect("b.test:443"), "could not connect")

    async def test_an_upstream_that_does_not_answer_is_a_502_in_time(self) -> None:
        # It takes the connection and then says nothing.
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        upstream = Proxy("silent", "socks5", "127.0.0.1", silent.getsockname()[1])
        forwarder = Forwarder(upstream)
        await forwarder.start()
        self.addAsyncCleanup(forwarder.close)
        with mock.patch.object(forward, "_UPSTREAM_SECONDS", 0.2):
            await self.assert_fails(forwarder, _connect("b.test:443"), "gave no answer")

    async def test_an_https_upstream_is_reached_by_tls_or_not_at_all(self) -> None:
        # The fake speaks no TLS, so the handshake fails; nothing goes through in the clear.
        fake = self.fake()
        forwarder = await self.forwarder(fake, scheme="https", username="a", password="s3cret")
        await self.assert_fails(
            forwarder, _plain("http://a.test/"), "could not connect to it over TLS", secret="s3cret"
        )
        self.assertEqual(fake.seen, [])

    # Chrome's side.

    async def test_only_proxy_requests_are_taken(self) -> None:
        fake = self.fake()
        forwarder = await self.forwarder(fake)
        for request in (
            b"GET / HTTP/1.1\r\nHost: a.test\r\n\r\n",
            b"GET https://a.test/ HTTP/1.1\r\n\r\n",
            b"CONNECT a.test HTTP/1.1\r\n\r\n",
            b"CONNECT a.test:99999 HTTP/1.1\r\n\r\n",
            b"CONNECT us@a.test:443 HTTP/1.1\r\n\r\n",
            b"GET http://a.test/ HTTP/2\r\n\r\n",
            b"nonsense\r\n\r\n",
        ):
            with self.subTest(request=request):
                self.assertEqual(_status(await self.ask(forwarder, request)), 400)
        self.assertEqual(fake.seen, [])

    async def test_an_oversized_head_ends_the_connection(self) -> None:
        fake = self.fake()
        forwarder = await self.forwarder(fake)
        client = await self.client(forwarder)
        client.writer.write(b"GET http://a.test/ HTTP/1.1\r\nX-Big: " + b"x" * 70_000)
        try:
            answer = await client.rest()
        except ConnectionResetError:
            answer = b""
        # The answer may be lost to a reset, as the client's bytes go unread.
        if answer:
            self.assertEqual(_status(answer), 431)
        self.assertEqual(fake.seen, [])

    async def test_a_head_that_does_not_arrive_in_time_ends_the_connection(self) -> None:
        fake = self.fake()
        forwarder = await self.forwarder(fake)
        with mock.patch.object(forward, "_HEAD_SECONDS", 0.2):
            client = await self.client(forwarder)
            client.writer.write(b"GET http://a.test/ HTTP/1.1\r\n")
            self.assertEqual(_status(await client.rest()), 408)
        self.assertEqual(fake.seen, [])

    async def test_several_connections_are_served_at_once(self) -> None:
        fake = self.fake("socks5", username="alice", password="s3cret")
        forwarder = await self.forwarder(fake, username="alice", password="s3cret")
        # Open tunnels stay open while plain requests come and go beside them.
        tunnels = [await self.tunnel(forwarder, f"echo{n}.test:7") for n in range(3)]
        hosts = [f"site{n}.test" for n in range(10)]
        answers = await asyncio.gather(
            *(self.ask(forwarder, _plain(f"http://{host}/")) for host in hosts)
        )
        for host, answer in zip(hosts, answers, strict=True):
            self.assert_page(answer, host)
        for n, tunnel in enumerate(tunnels):
            tunnel.writer.write(f"ECHO {n}\n".encode())
            self.assertEqual(await tunnel.line(), f"ECHO {n}\n".encode())
        self.assertEqual(len(fake.seen), 13)

    async def test_close_ends_open_tunnels_and_frees_the_port(self) -> None:
        fake = self.fake()
        forwarder = await self.forwarder(fake)
        port = int(forwarder.address.rpartition(":")[2])
        tunnel = await self.tunnel(forwarder, "echo.test:7")
        tunnel.writer.write(b"ECHO open\n")
        self.assertEqual(await tunnel.line(), b"ECHO open\n")
        self.assertTrue(forwarder.running)
        await asyncio.wait_for(forwarder.close(), _SECONDS)
        self.assertFalse(forwarder.running)
        with contextlib.suppress(ConnectionResetError):
            self.assertEqual(await tunnel.rest(), b"")
        # The upstream end of the tunnel is closed too.
        for _ in range(100):
            if not fake._connections:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(fake._connections, set())
        with self.assertRaises(ConnectionRefusedError):
            await asyncio.open_connection("127.0.0.1", port)
        with self.assertRaises(RuntimeError):
            _ = forwarder.address

    def test_socks4_and_unknown_schemes_are_refused(self) -> None:
        for scheme in ("socks4", "ftp"):
            with self.subTest(scheme=scheme), self.assertRaises(ValueError):
                Forwarder(Proxy("old", scheme, "127.0.0.1", 1080))

    def test_a_socks5_login_must_fit_the_protocol(self) -> None:
        with self.assertRaises(ValueError):
            Forwarder(Proxy("long", "socks5", "127.0.0.1", 1080, "alice", "x" * 256))


if __name__ == "__main__":
    unittest.main()
