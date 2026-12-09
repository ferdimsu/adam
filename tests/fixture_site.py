"""A small local website for browser tests, served from `tests/fixtures/site/`.

Tests of the Chrome driver need pages whose content and behaviour are known
exactly, and must never touch the network. `FixtureSite` serves the fixture
pages on 127.0.0.1 with a free port, plus two dynamic routes: `/echo`, that
lists the form fields it was sent so form submission can be checked, and
`/account`, where the forms of `signup.html` and `login.html` create an
account and log in to it, so that a password can be shown to work.
"""

from __future__ import annotations

import html
import mimetypes
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

SITE_ROOT = Path(__file__).parent / "fixtures" / "site"
ECHO_ROUTE = "/echo"
ACCOUNT_ROUTE = "/account"
_ROUTES = (ECHO_ROUTE, ACCOUNT_ROUTE)
_FORM_TYPE = "application/x-www-form-urlencoded"
_BODY_LIMIT = 1_000_000
_ECHO_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Fixture: Echo</title>
<link rel="icon" href="data:,">
</head>
<body>
<h1 id="title">Echo</h1>
<p>Method: <span id="method">{method}</span></p>
<p>Fields: <span id="count">{count}</span></p>
<table id="fields">
<thead><tr><th>Name</th><th>Value</th></tr></thead>
<tbody>
{rows}</tbody>
</table>
<p><a id="back" href="/form.html">Back to the form</a></p>
</body>
</html>
"""
_ECHO_ROW = (
    '<tr class="field" data-name="{name}">'
    '<th class="name">{name}</th><td class="value">{value}</td></tr>\n'
)
_ACCOUNT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Fixture: Account</title>
<link rel="icon" href="data:,">
</head>
<body>
<h1 id="title">Account</h1>
<p id="result">{result}</p>
<p><a id="login" href="/login.html">Log in</a></p>
</body>
</html>
"""
_ERROR_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Fixture: {phrase}</title>
<link rel="icon" href="data:,">
</head>
<body>
<h1 id="title">{phrase}</h1>
</body>
</html>
"""


class FixtureSite:
    """The fixture pages on a local port, for the length of a `with` block."""

    def __init__(self, root: Path = SITE_ROOT) -> None:
        self.url = ""
        self._root = root
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> FixtureSite:
        if self._server is not None:
            raise RuntimeError("This fixture site is already running.")
        server = _Server(self._root)
        self._server = server
        # A daemon, so a test run that dies before __exit__ can still end.
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fixture-site",
            daemon=True,
        )
        self._thread.start()
        self.url = f"http://127.0.0.1:{server.server_port}"
        return self

    def __exit__(self, *exc: object) -> None:
        server, thread = self._server, self._thread
        if server is None or thread is None:
            return
        self._server = self._thread = None
        self.url = ""
        server.shutdown()
        # A browser keeps idle connections open; their handler threads would
        # otherwise sit in a read, and server_close() waits for every thread.
        server.drop_connections()
        server.server_close()
        thread.join()

    def page(self, name: str) -> str:
        """The full URL of a fixture page, such as `form.html` or `long.html#target`."""
        if not self.url:
            raise RuntimeError(
                "The fixture site is not running; use it in a `with` block."
            )
        name = name.removeprefix("/")
        path = "/" + urlsplit(name).path
        if path not in _ROUTES and _page_file(self._root, path) is None:
            raise ValueError(f"No fixture page named {name!r} in {self._root}.")
        return f"{self.url}/{name}"

    @property
    def signups(self) -> list[dict[str, str]]:
        """The fields of every sign-up `/account` was sent, as sent, in order."""
        if self._server is None:
            raise RuntimeError("The fixture site is not running; use it in a `with` block.")
        with self._server.lock:
            return [dict(fields) for fields in self._server.signups]


def _page_file(root: Path, url_path: str) -> Path | None:
    """The file a URL path names, or None: only files directly in `root` are pages."""
    name = unquote(url_path).removeprefix("/") or "index.html"
    if "/" in name or "\\" in name or "\x00" in name or name.startswith("."):
        return None
    file = root / name
    # A link in the folder must not lead out of it either.
    if not file.is_file() or file.resolve().parent != root.resolve():
        return None
    return file


class _Server(ThreadingHTTPServer):
    # Handler threads are joined on close, so none outlives the site.
    daemon_threads = False

    def __init__(self, root: Path) -> None:
        self.root = root
        self._connections: set[socket.socket] = set()
        # Guards the connections, and the accounts that handler threads share.
        self.lock = threading.Lock()
        # The password of each account, by email, and the sign-ups as sent.
        self.accounts: dict[str, str] = {}
        self.signups: list[dict[str, str]] = []
        super().__init__(("127.0.0.1", 0), _Handler)

    def get_request(self) -> tuple[Any, Any]:
        connection, address = super().get_request()
        with self.lock:
            self._connections.add(connection)
        return connection, address

    def shutdown_request(self, request: Any) -> None:
        with self.lock:
            self._connections.discard(request)
        super().shutdown_request(request)

    def drop_connections(self) -> None:
        with self.lock:
            connections = list(self._connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A client that hangs up mid-request is routine for a browser and not
        # worth a traceback; anything else is a bug in this file and is shown.
        if not isinstance(sys.exception(), OSError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == ECHO_ROUTE:
            self._echo(url.query)
        elif url.path == ACCOUNT_ROUTE:
            self._send(HTTPStatus.OK, _ACCOUNT_PAGE.format(result="No form was sent."))
        else:
            self._file(url.path)

    def do_POST(self) -> None:
        route = urlsplit(self.path).path
        if route not in _ROUTES:
            self._refuse(HTTPStatus.NOT_FOUND)
            return
        length = self.headers.get("Content-Length", "0")
        if (
            self.headers.get_content_type() != _FORM_TYPE
            or not length.isdecimal()
            or int(length) > _BODY_LIMIT
        ):
            self._refuse(HTTPStatus.BAD_REQUEST)
            return
        body = self.rfile.read(int(length)).decode("utf-8", "replace")
        if route == ECHO_ROUTE:
            self._echo(body)
        else:
            self._account(dict(parse_qsl(body, keep_blank_values=True)))

    def _account(self, fields: dict[str, str]) -> None:
        """Create an account, or log in to one, as the form that was sent asks."""
        assert isinstance(self.server, _Server)
        email, password = fields.get("email", ""), fields.get("password", "")
        with self.server.lock:
            if fields.get("action") == "signup":
                self.server.signups.append(fields)
                if not email or not password:
                    result = "Give an email and a password."
                elif password != fields.get("confirm"):
                    result = "The passwords differ."
                elif email in self.server.accounts:
                    result = f"There is already an account for {email}."
                else:
                    self.server.accounts[email] = password
                    result = f"Account created for {email}."
            elif fields.get("action") == "login":
                known = self.server.accounts.get(email)
                ok = known is not None and known == password
                result = f"Welcome, {email}." if ok else "Wrong email or password."
            else:
                result = "No form was sent."
        self._send(HTTPStatus.OK, _ACCOUNT_PAGE.format(result=html.escape(result)))

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _echo(self, encoded: str) -> None:
        fields = parse_qsl(encoded, keep_blank_values=True)
        rows = "".join(
            _ECHO_ROW.format(name=html.escape(name), value=html.escape(value))
            for name, value in fields
        )
        page = _ECHO_PAGE.format(method=self.command, count=len(fields), rows=rows)
        self._send(HTTPStatus.OK, page)

    def _file(self, url_path: str) -> None:
        # Only a `_Server` makes these handlers.
        assert isinstance(self.server, _Server)
        file = _page_file(self.server.root, url_path)
        if file is None:
            self._refuse(HTTPStatus.NOT_FOUND)
            return
        kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if kind.startswith("text/"):
            kind += "; charset=utf-8"
        self._send(HTTPStatus.OK, file.read_bytes(), kind)

    def _refuse(self, status: HTTPStatus) -> None:
        self._send(status, _ERROR_PAGE.format(phrase=status.phrase))

    def _send(
        self,
        status: HTTPStatus,
        body: str | bytes,
        kind: str = "text/html; charset=utf-8",
    ) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        # Every load must show the file as it is now, never a cached copy.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
