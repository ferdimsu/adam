"""A forwarder on this machine that logs in to a browser profile's proxy for Chrome.

Chrome has no place on its command line for a proxy's login, and cannot log in
to a SOCKS5 proxy at all, so for a proxy with a login it is pointed at a
`Forwarder` on 127.0.0.1, which passes every connection on to the proxy.

The forwarder never connects to a site itself nor looks up a site's name.
What fails on the way to a site is answered `502 Bad Gateway`, never `407`;
what a site behind a SOCKS5 proxy sends, or fails to send, is passed on. The
password is never written into an answer or the log, and an answer, which the
agent can read, does not say where the proxy is or who logs in there either.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import re
import ssl
from dataclasses import dataclass

from ..proxies import Proxy

_log = logging.getLogger(__name__)

_SCHEMES = ("http", "https", "socks5")

# No browser sends a head this large; a client that does is not let near the proxy.
_HEAD_LIMIT = 64 * 1024
_HEAD_SECONDS = 30.0
# Chrome takes no longer head than this of an answer either.
_ANSWER_HEAD_LIMIT = 256 * 1024
# Reaching the proxy and logging in there, together.
_UPSTREAM_SECONDS = 20.0
_CHUNK = 64 * 1024
_END = b"\r\n\r\n"
# Chrome takes bare line ends in an answer too.
_ANSWER_ENDS = (b"\n\r\n", b"\n\n")

# Headers about the connection to the forwarder, or Chrome's own idea of a login:
# none of them is for the proxy or the site.
_REQUEST_HOP_HEADERS = frozenset({"connection", "proxy-connection", "proxy-authorization"})
# Each request sent to an http proxy has a connection of its own, so no answer
# may promise to keep it.
_ANSWER_HOP_HEADERS = frozenset({"connection", "proxy-connection", "keep-alive"})
_PROXY_CONNECTION = frozenset({"proxy-connection"})

# A host name as it may be sent on: letters, digits, dots, dashes (Chrome has
# already turned international names into this form). It also keeps a SOCKS5
# name within the 255 bytes the protocol has room for.
_HOST_NAME = re.compile(r"[A-Za-z0-9_.-]{1,253}")
_STATUS_LINE = re.compile(r"HTTP/1\.[01] (\d{3})(?: .*)?")
# What Chrome may take for the status of a proxy login, however odd, and for
# that of an interim answer: it forgives more than the pattern above. Only
# where an answer can begin, since any header may hold such a number.
_ODD_LOGIN = re.compile(rb"(?is)(?:\A|\n\r?\n).{0,4}http[^ \n]* +0*407(?!\d)")
_ODD_INTERIM = re.compile(rb"(?is).{0,4}http[^ \n]* +0*1(?!01)\d\d(?!\d)")
_ODD_PROXY_CONNECTION = re.compile(rb"(?im)^proxy-connection[ \t]*:[^\n]*\n")

_REASONS = {
    400: "Bad Request",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
}
_SOCKS_ERRORS = {
    1: "the proxy failed",
    2: "its rules do not allow it",
    3: "the network is unreachable",
    4: "the host is unreachable",
    5: "the site refused the connection",
    6: "it took too long",
    7: "it does not support connecting",
    8: "it does not support this kind of address",
}

type _Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


class _Refusal(Exception):
    """What Chrome is answered instead of a connection.

    The message becomes a page, which the agent can read. `logged` says the
    same for the operator, with what the page leaves out.
    """

    def __init__(self, status: int, message: str, logged: str | None = None) -> None:
        self.status = status
        self.logged = message if logged is None else logged
        super().__init__(message)

    def answer(self) -> bytes:
        body = f"{self}\n".encode()
        head = _head(
            f"HTTP/1.1 {self.status} {_REASONS[self.status]}",
            "Content-Type: text/plain; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Connection: close",
        )
        return head + body


@dataclass(frozen=True)
class _Request:
    method: str
    target: str
    version: str
    line: str
    headers: list[str]


class Forwarder:
    """An HTTP proxy on 127.0.0.1 that sends everything on through `upstream`."""

    def __init__(self, upstream: Proxy) -> None:
        if upstream.scheme not in _SCHEMES:
            raise ValueError(
                f"Cannot forward to a {upstream.scheme} proxy; it must be one of "
                f"{', '.join(_SCHEMES)}."
            )
        if upstream.scheme == "socks5" and (
            len(upstream.username.encode()) > 255 or len(upstream.password.encode()) > 255
        ):
            raise ValueError(
                "A SOCKS5 login has room for at most 255 bytes of user name and of password."
            )
        self.upstream = upstream
        # The proxy's certificate is checked against the system's trust, as a site's would be.
        self._tls = ssl.create_default_context() if upstream.scheme == "https" else None
        self._server: asyncio.Server | None = None
        self._port = 0
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def address(self) -> str:
        """Where Chrome is to send its traffic, for `--proxy-server=`."""
        if self._server is None:
            raise RuntimeError("The forwarder is not running.")
        return f"http://127.0.0.1:{self._port}"

    @property
    def running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self) -> None:
        if self._server is not None:
            raise RuntimeError("The forwarder is already running.")
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", 0, limit=_HEAD_LIMIT
        )
        self._port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Stop listening and end every open connection."""
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        tasks = list(self._connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        # A connection accepted just as the forwarder closes is not started at all.
        if task is None or not self.running:
            writer.close()
            return
        self._connections.add(task)
        try:
            await self._forward(reader, writer)
        except _Refusal as refusal:
            if refusal.status == 502:
                _log.warning("%s", refusal.logged)
            with contextlib.suppress(OSError):
                writer.write(refusal.answer())
                await writer.drain()
        except (OSError, EOFError):
            # Chrome hung up; there is no one left to tell.
            pass
        finally:
            writer.close()
            self._connections.discard(task)

    async def _forward(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await _read_request(reader)
        if request.method == "CONNECT":
            host, port = _host_and_port(request.target, default=None)
            up_reader, up_writer = await self._reach(host, port)
            try:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
            finally:
                up_writer.close()
            return

        if self.upstream.scheme == "socks5":
            await self._stand_in(request, reader, writer)
            return
        _absolute_http(request.target)
        up_reader, up_writer = await self._reach(None)
        try:
            headers = _without(request.headers, _REQUEST_HOP_HEADERS)
            login = self._login_header()
            up_writer.write(_head(request.line, *headers, *login, "Connection: close"))
            await self._relay(reader, writer, up_reader, up_writer)
        finally:
            up_writer.close()

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> None:
        """Pass a plain request's body on and its answer back, checking the answer first."""
        # The body goes on while the answer is awaited: a server may answer
        # only once it has the whole body.
        sending = asyncio.create_task(_pipe(reader, up_writer))
        try:
            status, lines = await self._answer_head(up_reader)
            # Passed on, a 407 would make Chrome ask for a login nobody can give.
            if status == 407:
                raise self._login_refused()
            answer = _without(lines[1:], _ANSWER_HOP_HEADERS)
            writer.write(_head(lines[0], *answer, "Connection: close"))
            await _pipe(up_reader, writer)
        finally:
            # With the answer passed back, or failed, a body still coming has nowhere to go.
            sending.cancel()
            await asyncio.wait([sending])

    async def _stand_in(
        self,
        request: _Request | None,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Pass plain requests on to the sites themselves, through a SOCKS5 proxy.

        The site is at the end of the tunnel, and must see what it sees of
        Chrome with no forwarder in between: its headers as they are, and one
        connection for request after request, for as long as both sides keep it.
        """
        up: _Streams | None = None
        site: tuple[str, int] | None = None
        try:
            while request is not None:
                host, port, path = _absolute_http(request.target)
                if up is not None and site != (host, port):
                    up[1].close()
                    up = None
                if up is None:
                    up = await self._reach(host, port)
                    site = (host, port)
                up[1].write(
                    _head(
                        f"{request.method} {path} {request.version}",
                        *_as_without_proxy(request.headers),
                    )
                )
                request = await self._exchange(request, reader, writer, up, f"{host}:{port}")
        finally:
            if up is not None:
                up[1].close()

    async def _exchange(
        self,
        request: _Request,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        up: _Streams,
        target: str,
    ) -> _Request | None:
        """Pass one request's body on and its answer back; returns the next request, if any.

        Where the answer ends is not looked for: Chrome knows, and only then
        sends its next request or hangs up. A kept connection the site gave up
        ends without an answer, on which Chrome asks again on a new one.
        """
        asking = asyncio.create_task(_body_then_next(request, reader, up[1]))
        answering = asyncio.create_task(self._answer_from_site(up[0], writer, target))
        try:
            await asyncio.wait({asking, answering}, return_when=asyncio.FIRST_COMPLETED)
            if not answering.done():
                try:
                    return asking.result()
                except _SiteStoppedReading:
                    # It may still answer, as with 413 to a body it does not want.
                    pass
            await answering
            return None
        finally:
            for task in (asking, answering):
                task.cancel()
            await asyncio.gather(asking, answering, return_exceptions=True)

    async def _answer_from_site(
        self, up_reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str
    ) -> None:
        """Pass on what a site sends, from the head of an answer until it hangs up.

        Whatever is wrong with it is Chrome's to judge, as without a proxy: an
        answer made up here would tell the site's scripts of the forwarder.
        """
        while True:
            head = b""
            try:
                head = await up_reader.readuntil(_ANSWER_ENDS)
                while not head.strip() and len(head) <= 4:
                    # Empty lines before an answer are no head of their own, as
                    # long as Chrome looks past them for one.
                    head += await up_reader.readuntil(_ANSWER_ENDS)
            except asyncio.IncompleteReadError as error:
                if _ODD_LOGIN.search(head + error.partial) is None:
                    writer.write(head + error.partial)
                return
            except asyncio.LimitOverrunError:
                return
            # Passed on, a 407 would make Chrome ask for a login nobody can give.
            if _ODD_LOGIN.search(head) is not None:
                _log.warning("The site at %s asked for a proxy login.", target)
                return
            lines = head[: -len(_END)].decode("latin-1").split("\r\n")
            regular = head.endswith(_END) and head.count(b"\n") == head.count(b"\r\n")
            match = _STATUS_LINE.fullmatch(lines[0]) if regular else None
            if match is None:
                writer.write(_ODD_PROXY_CONNECTION.sub(b"", head))
                if _ODD_INTERIM.match(head) is not None:
                    # What follows it could be a 407 again.
                    continue
                break
            # Meant for a proxy, this header would show the site that Chrome obeys it.
            writer.write(_head(lines[0], *_without(lines[1:], _PROXY_CONNECTION)))
            if match[1] == "101" or not match[1].startswith("1"):
                break
        await _pipe(up_reader, writer)

    async def _reach(self, host: str | None, port: int = 0) -> _Streams:
        """A connection to the proxy, logged in; with a host, a tunnel on to host:port."""
        try:
            return await asyncio.wait_for(self._reach_now(host, port), _UPSTREAM_SECONDS)
        except TimeoutError:
            raise self._failed(
                f"it gave no answer within {_UPSTREAM_SECONDS:.0f} seconds"
            ) from None
        except ssl.SSLCertVerificationError as error:
            raise self._failed(
                "its TLS certificate is not trusted", f" ({error.verify_message})"
            ) from None
        except ssl.SSLError as error:
            raise self._failed("the TLS connection to it failed", f" ({error.reason})") from None
        except OSError as error:
            over = " over TLS" if self._tls is not None else ""
            raise self._failed(f"could not connect to it{over}", f" ({_describe(error)})") from None

    async def _reach_now(self, host: str | None, port: int) -> _Streams:
        proxy = self.upstream
        reader, writer = await asyncio.open_connection(
            proxy.host, proxy.port, ssl=self._tls, limit=_ANSWER_HEAD_LIMIT
        )
        try:
            if host is not None and proxy.scheme == "socks5":
                await self._socks_connect(reader, writer, host, port)
            elif host is not None:
                await self._http_connect(reader, writer, host, port)
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _http_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int
    ) -> None:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        writer.write(
            _head(f"CONNECT {authority} HTTP/1.1", f"Host: {authority}", *self._login_header())
        )
        status, lines = await self._answer_head(reader)
        if status == 407:
            raise self._login_refused()
        if not 200 <= status < 300:
            raise self._failed(f"it answered {lines[0][:100]!r} when asked for {authority}")

    async def _socks_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int
    ) -> None:
        proxy = self.upstream
        # Offer exactly one way in: user name and password (RFC 1929) when there
        # is a login, none when there is not.
        method = 2 if proxy.needs_login else 0
        writer.write(bytes((5, 1, method)))
        version, chosen = await self._socks_read(reader, 2)
        if version != 5:
            raise self._failed("it does not answer as a SOCKS5 proxy")
        if chosen != method:
            if method == 0:
                raise self._login_refused()
            raise self._failed("it does not take a login by user name and password")
        if method == 2:
            user, password = proxy.username.encode(), proxy.password.encode()
            writer.write(bytes((1, len(user))) + user + bytes((len(password),)) + password)
            _, status = await self._socks_read(reader, 2)
            if status != 0:
                raise self._login_refused()

        writer.write(bytes((5, 1, 0)) + _socks_address(host) + port.to_bytes(2, "big"))
        _, status, _, kind = await self._socks_read(reader, 4)
        if status != 0:
            reason = _SOCKS_ERRORS.get(status, f"error {status}")
            raise self._failed(f"it could not connect to {host}:{port}: {reason}")
        # The answer ends with the address the proxy connects from, which is of
        # no use here but must be read to reach the start of the tunnel.
        if kind == 3:
            (length,) = await self._socks_read(reader, 1)
        elif kind in (1, 4):
            length = 4 if kind == 1 else 16
        else:
            raise self._failed("its answer is not SOCKS5")
        await self._socks_read(reader, length + 2)

    async def _socks_read(self, reader: asyncio.StreamReader, count: int) -> bytes:
        try:
            return await reader.readexactly(count)
        except asyncio.IncompleteReadError:
            raise self._failed("it closed the connection during the SOCKS5 handshake") from None

    async def _answer_head(self, reader: asyncio.StreamReader) -> tuple[int, list[str]]:
        """The status and the lines of an answer's head, from the proxy or a site behind it."""
        try:
            head = await reader.readuntil(_END)
        except asyncio.IncompleteReadError:
            raise self._failed("the connection closed before an answer came") from None
        except asyncio.LimitOverrunError:
            raise self._failed(
                f"the answer's head is larger than {_ANSWER_HEAD_LIMIT // 1024} KB"
            ) from None
        except OSError as error:
            raise self._failed(
                "the connection broke before an answer came", f" ({_describe(error)})"
            ) from None
        lines = head[: -len(_END)].decode("latin-1").split("\r\n")
        match = _STATUS_LINE.fullmatch(lines[0])
        if match is None:
            raise self._failed("the answer is not HTTP")
        return int(match[1]), lines

    def _login_header(self) -> list[str]:
        proxy = self.upstream
        if not proxy.needs_login:
            return []
        token = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
        return [f"Proxy-Authorization: Basic {token}"]

    def _login_refused(self) -> _Refusal:
        proxy = self.upstream
        if not proxy.needs_login:
            return self._failed("it asks for a login, and none is configured for it")
        return self._failed(
            "it refused the login",
            f' of user "{proxy.username}"; check the user name and password',
        )

    def _failed(self, what: str, more: str = "") -> _Refusal:
        """A failure of the proxy; `more` is for the log alone."""
        proxy = self.upstream
        return _Refusal(
            502,
            f'Could not go through the proxy "{proxy.name}" of this browser profile: {what}. '
            "Only the operator can fix this.",
            f'Could not go through proxy "{proxy.name}" at {proxy.address}: {what}{more}.',
        )


class _SiteStoppedReading(Exception):
    """The site takes no more of a request's body."""


async def _body_then_next(
    request: _Request, reader: asyncio.StreamReader, sink: asyncio.StreamWriter
) -> _Request | None:
    """Pass a request's body on, then wait for the next request; None once Chrome hangs up."""
    lengths = [
        value.strip()
        for name, _, value in (line.partition(":") for line in request.headers)
        if name.strip().lower() == "content-length"
    ]
    if any(line.lower().startswith("transfer-encoding:") for line in request.headers):
        # Chrome gives a length with every body it sends over HTTP/1.
        raise _Refusal(400, "A request body needs a Content-Length.")
    if lengths and not (len(set(lengths)) == 1 and lengths[0].isascii() and lengths[0].isdigit()):
        raise _Refusal(400, "The Content-Length is not a number.")
    left = int(lengths[0]) if lengths else 0
    try:
        while left:
            data = await reader.read(min(left, _CHUNK))
            if not data:
                return None
            left -= len(data)
            try:
                sink.write(data)
                await sink.drain()
            except OSError:
                raise _SiteStoppedReading from None
        return await _read_request(reader, kept=True)
    except (OSError, EOFError):
        return None


async def _read_request(reader: asyncio.StreamReader, *, kept: bool = False) -> _Request:
    """The next request; on a `kept` connection it may be a long time coming."""
    try:
        head = await asyncio.wait_for(reader.readuntil(_END), None if kept else _HEAD_SECONDS)
    except TimeoutError:
        raise _Refusal(408, "The request did not arrive in time.") from None
    except asyncio.LimitOverrunError:
        raise _Refusal(431, f"The request head is larger than {_HEAD_LIMIT // 1024} KB.") from None
    lines = head[: -len(_END)].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if (
        len(parts) != 3
        or not parts[2].startswith("HTTP/1.")
        or not all(":" in line for line in lines[1:])
    ):
        raise _Refusal(400, "This is not an HTTP/1 proxy request.")
    method, target, version = parts
    return _Request(method, target, version, lines[0], lines[1:])


def _absolute_http(target: str) -> tuple[str, int, str]:
    """The host, port and path of a plain request's `http://host[:port]/path` target."""
    if target[:7].lower() != "http://":
        raise _Refusal(400, "Only CONNECT and http:// URLs in absolute form can be forwarded.")
    rest = target[7:]
    ends = [index for index in (rest.find("/"), rest.find("?")) if index >= 0]
    end = min(ends, default=len(rest))
    authority, path = rest[:end], rest[end:]
    host, port = _host_and_port(authority, default=80)
    return host, port, path if path.startswith("/") else "/" + path


def _host_and_port(authority: str, *, default: int | None) -> tuple[str, int]:
    """Split `host:port`, checking the host is a name or an address and nothing more."""
    bad = _Refusal(400, f"{authority[:100]!r} is not a host and port.")
    if authority.startswith("["):
        host, bracket, rest = authority[1:].partition("]")
        if not bracket or (rest and not rest.startswith(":")):
            raise bad
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise bad from None
        port_text = rest[1:]
    else:
        host, _, port_text = authority.partition(":")
        if not _HOST_NAME.fullmatch(host):
            raise bad
    if not port_text and default is not None:
        return host, default
    if not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
        raise bad
    return host, int(port_text)


def _socks_address(host: str) -> bytes:
    """The host in SOCKS5 form: an address as an address, a name as a name for the proxy."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        name = host.encode("ascii")
        return bytes((3, len(name))) + name
    return bytes((1 if address.version == 4 else 4,)) + address.packed


def _describe(error: OSError) -> str:
    # A connection lost in a handshake comes as an error with no text at all.
    return error.strerror or str(error) or "the connection was closed"


def _without(lines: list[str], names: frozenset[str]) -> list[str]:
    return [line for line in lines if line.partition(":")[0].strip().lower() not in names]


def _as_without_proxy(lines: list[str]) -> list[str]:
    """A request's headers as Chrome sends them to a site itself.

    There `Connection` stands where a proxy is sent `Proxy-Connection`, with
    the same value (Chrome 156): anything else shows the site a forwarder.
    """
    kept = _without(lines, frozenset({"connection", "proxy-authorization"}))
    return [
        line[len("Proxy-") :] if line.lower().startswith("proxy-connection:") else line
        for line in kept
    ]


def _head(*lines: str) -> bytes:
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    """Copy bytes one way until that way ends, then pass the end on."""
    # A broken connection ends the copy like a closed one: asyncio closes its
    # transport, so the copy the other way ends too.
    with contextlib.suppress(OSError):
        while data := await source.read(_CHUNK):
            sink.write(data)
            await sink.drain()
    # Pass on only the end of this direction where the connection allows it,
    # so an answer still on its way back is not cut off. A TLS connection
    # cannot be half closed, so it is closed whole.
    with contextlib.suppress(OSError):
        if sink.can_write_eof():
            sink.write_eof()
        else:
            sink.close()
