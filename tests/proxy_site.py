"""A fake upstream proxy for tests, standing in for the proxy and the whole internet.

Tests of proxy forwarding must show which proxy a connection went through,
with which login, and to which site, without touching the network. A
`FakeProxy` listens on 127.0.0.1 and never connects anywhere: whatever site
it is asked for, it answers itself, as if it were that site, with a small page
naming the proxy and the host that was asked for. It records every request it
accepted or refused in `seen`.

It runs in threads with blocking sockets, so it needs no event loop and can be
used from tests that run their own.
"""

from __future__ import annotations

import base64
import html
import ipaddress
import socket
import threading
from io import BufferedReader
from typing import Any
from urllib.parse import quote

_KINDS = ("http", "socks5")
_LINE_LIMIT = 64 * 1024
# How long, after answering, it waits for the client to hang up before it does.
_LINGER_SECONDS = 2.0


class _Dropped(Exception):
    """The client hung up or sent something this fake does not take."""


class FakeProxy:
    """A proxy on a free local port that answers every request itself.

    `seen` holds one entry per request it accepted or refused, in order:
    `how` ("plain", "connect" or "socks"), `target` ("host:port"; None for a
    SOCKS5 client refused before it said where to), `login` ("user:pass" as
    presented, or None), `ok`, and, once it has answered a page, `request`
    (the request line it answered: the proxy request for a plain one, the
    request inside the tunnel otherwise) and `headers` (that request's
    headers, by lower-case name).
    """

    def __init__(
        self, name: str, *, kind: str = "http", username: str = "", password: str = ""
    ) -> None:
        if kind not in _KINDS:
            raise ValueError(f"A fake proxy is one of {', '.join(_KINDS)}, not {kind!r}.")
        self.name = name
        self.kind = kind
        self.username = username
        self.password = password
        self.seen: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._closed = False
        self._connections: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()
        self._listener = socket.create_server(("127.0.0.1", 0))
        # Accepting polls, so that close() is noticed on every platform.
        self._listener.settimeout(0.05)
        self.port: int = self._listener.getsockname()[1]
        login = (
            f"{quote(username, safe='')}:{quote(password, safe='')}@"
            if username or password
            else ""
        )
        self.url = f"{kind}://{login}127.0.0.1:{self.port}"
        self._accepting = threading.Thread(
            target=self._accept, name=f"fake-proxy-{name}", daemon=True
        )
        self._accepting.start()

    def close(self) -> None:
        """Stop listening and drop every connection: the proxy is down."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._accepting.join(timeout=5)
        with self._lock:
            connections, threads = list(self._connections), list(self._threads)
        for connection in connections:
            # Shutting down wakes the thread blocked reading it, which then closes it.
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in threads:
            thread.join(timeout=5)

    def _accept(self) -> None:
        try:
            while not self._closed:
                try:
                    connection, _ = self._listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                connection.settimeout(None)
                thread = threading.Thread(
                    target=self._serve, args=(connection,), name=f"fake-proxy-{self.name}",
                    daemon=True,
                )
                with self._lock:
                    if self._closed:
                        connection.close()
                        return
                    self._connections.add(connection)
                    self._threads.add(thread)
                thread.start()
        finally:
            self._listener.close()

    def _serve(self, connection: socket.socket) -> None:
        reader = connection.makefile("rb")
        try:
            if self.kind == "socks5":
                self._socks(reader, connection)
            else:
                self._http(reader, connection)
        except (OSError, ValueError, _Dropped):
            pass
        finally:
            reader.close()
            connection.close()
            with self._lock:
                self._connections.discard(connection)
                self._threads.discard(threading.current_thread())

    def _http(self, reader: BufferedReader, connection: socket.socket) -> None:
        # Not a request at all (a TLS hello, say): drop it rather than wait for a line.
        if not reader.peek(1)[:1].isalpha():
            return
        line, headers = _read_head(reader)
        method, target, _ = line.split(" ")
        login = _presented(headers.get("proxy-authorization"))
        ok = self._login_ok(login)
        if method == "CONNECT":
            host, port = _split(target, None)
            entry = self._record("connect", _join(host, port), login, ok)
        else:
            if not target.startswith("http://"):
                raise _Dropped
            host, port = _split(target[7:].partition("/")[0].partition("?")[0], 80)
            entry = self._record("plain", _join(host, port), login, ok)
        if not ok:
            connection.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="proxy"\r\n'
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            _linger(reader, connection)
            return
        if method == "CONNECT":
            connection.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            self._inside_tunnel(reader, connection, host, entry)
        else:
            self._answer(reader, connection, host, entry, line, headers)

    def _socks(self, reader: BufferedReader, connection: socket.socket) -> None:
        version, count = _exactly(reader, 2)
        if version != 5:
            raise _Dropped
        methods = _exactly(reader, count)
        login: str | None = None
        if self.username or self.password:
            if 2 not in methods:
                self._record("socks", None, None, False)
                connection.sendall(b"\x05\xff")
                return
            connection.sendall(b"\x05\x02")
            _, length = _exactly(reader, 2)
            user = _exactly(reader, length).decode()
            (length,) = _exactly(reader, 1)
            password = _exactly(reader, length).decode()
            login = f"{user}:{password}"
            if not self._login_ok(login):
                self._record("socks", None, login, False)
                connection.sendall(b"\x01\x01")
                return
            connection.sendall(b"\x01\x00")
        else:
            if 0 not in methods:
                self._record("socks", None, None, False)
                connection.sendall(b"\x05\xff")
                return
            connection.sendall(b"\x05\x00")

        _, command, _, kind = _exactly(reader, 4)
        if kind == 3:
            (length,) = _exactly(reader, 1)
            host = _exactly(reader, length).decode("ascii")
        elif kind in (1, 4):
            host = str(ipaddress.ip_address(_exactly(reader, 4 if kind == 1 else 16)))
        else:
            raise _Dropped
        port = int.from_bytes(_exactly(reader, 2), "big")
        if command != 1:
            self._record("socks", _join(host, port), login, False)
            connection.sendall(b"\x05\x07\x00\x01" + bytes(6))
            return
        entry = self._record("socks", _join(host, port), login, True)
        connection.sendall(b"\x05\x00\x00\x01" + bytes(6))
        self._inside_tunnel(reader, connection, host, entry)

    def _inside_tunnel(
        self, reader: BufferedReader, connection: socket.socket, host: str,
        entry: dict[str, Any],
    ) -> None:
        """Be the site at the end of a tunnel: answer an HTTP request, or echo lines."""
        first = reader.peek(5)[:5]
        if first == b"ECHO ":
            while line := reader.readline(_LINE_LIMIT):
                connection.sendall(line)
            return
        if not first[:1].isalpha():
            return
        line, headers = _read_head(reader)
        self._answer(reader, connection, host, entry, line, headers)

    def _answer(
        self, reader: BufferedReader, connection: socket.socket, host: str,
        entry: dict[str, Any], line: str, headers: dict[str, str],
    ) -> None:
        with self._lock:
            entry["request"] = line
            entry["headers"] = headers
        body = (
            f"<!doctype html><title>{html.escape(self.name)}</title>"
            f'<p id="via">{html.escape(self.name)}</p><p id="host">{html.escape(host)}</p>'
        ).encode()
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + body
        )
        _linger(reader, connection)

    def _login_ok(self, login: str | None) -> bool:
        if not (self.username or self.password):
            return True
        return login == f"{self.username}:{self.password}"

    def _record(
        self, how: str, target: str | None, login: str | None, ok: bool
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {"how": how, "target": target, "login": login, "ok": ok}
        with self._lock:
            self.seen.append(entry)
        return entry


def _read_head(reader: BufferedReader) -> tuple[str, dict[str, str]]:
    line = reader.readline(_LINE_LIMIT).decode("latin-1").rstrip("\r\n")
    headers: dict[str, str] = {}
    while header := reader.readline(_LINE_LIMIT).decode("latin-1").rstrip("\r\n"):
        name, colon, value = header.partition(":")
        if not colon:
            raise _Dropped
        headers[name.strip().lower()] = value.strip()
    return line, headers


def _split(authority: str, default: int | None) -> tuple[str, int]:
    """The host and port of `host[:port]` or `[v6][:port]`."""
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest.removeprefix(":")
    else:
        host, _, port = authority.partition(":")
    if not port and default is not None:
        return host, default
    return host, int(port)


def _join(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _presented(value: str | None) -> str | None:
    """The `user:pass` of a Basic login as presented, or the header as it is."""
    if value is None:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "basic":
        return value
    try:
        return base64.b64decode(token, validate=True).decode()
    except ValueError:
        return value


def _exactly(reader: BufferedReader, count: int) -> bytes:
    data = reader.read(count)
    if len(data) != count:
        raise _Dropped
    return data


def _linger(reader: BufferedReader, connection: socket.socket) -> None:
    """End the answer, then let the client hang up first.

    Closing with unread bytes from the client (a request body, say) would
    reset the connection, and the client could lose the answer.
    """
    connection.shutdown(socket.SHUT_WR)
    connection.settimeout(_LINGER_SECONDS)
    while reader.read1(_LINE_LIMIT):
        pass
