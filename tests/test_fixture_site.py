"""The fixture site: its pages are served as written, `/echo` lists what it was sent,
and the server leaves no thread or open port behind."""

from __future__ import annotations

import contextlib
import http.client
import io
import re
import socket
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser

from fixture_site import SITE_ROOT, FixtureSite

EVENT_TYPES = (
    "mousemove mousedown mouseup click dblclick contextmenu wheel keydown keyup input"
).split()

# The ids a browser test may rely on, as listed in the site's README.
PAGE_IDS: dict[str, list[str]] = {
    name: ids.split()
    for name, ids in {
        "index.html": "title intro pages-heading pages link-form link-delayed link-long"
        " link-list link-events link-iframe link-shadow link-info link-dialogs link-covered"
        " link-article link-new-tab button-heading message click-count change",
        "keys.html": "title keys api-key webhook-secret backup-codes backup-code-1"
        " backup-code-2 pin",
        "signup.html": "title form email password confirm submit",
        "login.html": "title form email password submit",
        "form.html": "title form name city password message country subscribe plan plan-free"
        " plan-pro plan-team submit live live-name live-city live-password-length"
        " live-message live-country live-subscribe live-plan country-events search query"
        " search-submit",
        "delayed.html": "title status slot reveals disappears hides load-more load-count"
        " more-slot",
        "long.html": "title position scroll-y top middle scroll-box box-button box-status"
        " target bottom-button bottom-status end "
        + " ".join(f"section-{number}" for number in range(1, 9)),
        "list.html": "title count cards "
        + " ".join(f"card-{number}" for number in range(1, 13)),
        "events.html": "title target target-clicks field field-value reset counts"
        " count-total count-untrusted last-event log "
        + " ".join(f"count-{event_type}" for event_type in EVENT_TYPES),
        "iframe.html": "title outer-text frame frame-message",
        "iframe-inner.html": "inner-title inner-text inner-button inner-input inner-status",
        "shadow.html": "title light-text host light-status",
        "info.html": "title info webdriver language languages timezone user-agent viewport"
        " cookie set-cookie clear-cookie",
        "dialogs.html": "title alert-button confirm-button prompt-button alert-result"
        " confirm-result prompt-result dialog-count arm-beforeunload beforeunload-state"
        " leave",
        "covered.html": "title stage covered overlay covered-status overlay-status"
        " overlay-clicks remove-overlay hidden-button invisible-button hidden-status",
        "article.html": "article headline lead source-link steps-heading steps-intro steps"
        " points-heading points facts-heading facts closing hidden-attribute hidden-style",
    }.items()
}
# Pages the index does not link to.
ACCOUNT_PAGES = ("signup.html", "login.html", "keys.html")
# Created by script inside the shadow root, so absent from the page's markup.
SHADOW_IDS = "shadow-text shadow-button shadow-input shadow-status".split()
ECHO_IDS = "title method count fields back".split()
# A form submission that announces more than it has sent so far.
UNFINISHED_POST = (
    b"POST /echo HTTP/1.1\r\nContent-Type: application/x-www-form-urlencoded\r\n"
    b"Content-Length: 100\r\n\r\na=1"
)
# Runs of ids the README writes once, as a pattern or a range.
PATTERNED_IDS = re.compile(r"(card|section)-\d+|count-(?!total|untrusted)\w+")


@dataclass(frozen=True)
class Response:
    status: int
    content_type: str
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


def fetch(url: str, *, form: list[tuple[str, str]] | None = None) -> Response:
    """GET `url`, or POST `form` to it the way a browser submits a form."""
    data = None if form is None else urllib.parse.urlencode(form).encode()
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, data=data), timeout=5
        ) as reply:
            return Response(
                reply.status, reply.headers.get("Content-Type", ""), reply.read()
            )
    except urllib.error.HTTPError as error:
        with error:
            return Response(
                error.code, error.headers.get("Content-Type", ""), error.read()
            )


def request(
    site: FixtureSite,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    content_type: str | None = None,
) -> Response:
    """Send `path` exactly as written; urllib would tidy some of them up."""
    connection = http.client.HTTPConnection(*address_of(site), timeout=5)
    headers = {} if content_type is None else {"Content-Type": content_type}
    try:
        connection.request(method, path, body=body, headers=headers)
        reply = connection.getresponse()
        return Response(reply.status, reply.getheader("Content-Type", ""), reply.read())
    finally:
        connection.close()


def address_of(site: FixtureSite) -> tuple[str, int]:
    address = urllib.parse.urlsplit(site.url)
    return address.hostname or "", address.port or 0


@dataclass
class Markup(HTMLParser):
    """What a page's markup contains: its ids, classes, and everything it points to."""

    ids: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    echo_rows: list[tuple[str, str]] = field(default_factory=list)
    _cell: str | None = None

    def __post_init__(self) -> None:
        super().__init__(convert_charrefs=True)

    @classmethod
    def of(cls, source: str) -> Markup:
        markup = cls()
        markup.feed(source)
        markup.close()
        return markup

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if name == "id" and value:
                self.ids.append(value)
            elif name == "class" and value:
                self.classes.extend(value.split())
            elif name in ("href", "src", "action") and value is not None:
                self.references.append(value)
        classes = (dict(attrs).get("class") or "").split()
        if tag == "tr" and "field" in classes:
            self.echo_rows.append(("", ""))
        elif tag in ("th", "td") and classes and classes[0] in ("name", "value"):
            self._cell = classes[0]

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td"):
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is None or not self.echo_rows:
            return
        name, value = self.echo_rows[-1]
        if self._cell == "name":
            self.echo_rows[-1] = (name + data, value)
        else:
            self.echo_rows[-1] = (name, value + data)


class SiteTestCase(unittest.TestCase):
    site: FixtureSite

    @classmethod
    def setUpClass(cls) -> None:
        cls.site = cls.enterClassContext(FixtureSite())


class PagesTest(SiteTestCase):
    def test_every_page_is_served_as_html_exactly_as_it_is_on_disk(self) -> None:
        for name in PAGE_IDS:
            with self.subTest(page=name):
                response = fetch(self.site.page(name))
                self.assertEqual(response.status, 200)
                self.assertEqual(response.content_type, "text/html; charset=utf-8")
                self.assertEqual(response.body, (SITE_ROOT / name).read_bytes())
                self.assertTrue(response.text.startswith("<!doctype html>"))
                self.assertIn("<title>Fixture: ", response.text)

    def test_the_documented_pages_are_the_pages_that_exist(self) -> None:
        on_disk = sorted(path.name for path in SITE_ROOT.glob("*.html"))
        self.assertEqual(on_disk, sorted(PAGE_IDS))

    def test_the_root_serves_the_index(self) -> None:
        index = fetch(self.site.page("index.html"))
        self.assertEqual(fetch(self.site.url + "/").body, index.body)

    def test_a_query_string_does_not_change_which_page_is_served(self) -> None:
        response = fetch(self.site.page("dialogs.html?auto=alert"))
        self.assertEqual(response.body, (SITE_ROOT / "dialogs.html").read_bytes())

    def test_every_documented_id_is_in_its_page_exactly_once(self) -> None:
        for name, expected in PAGE_IDS.items():
            ids = Markup.of(fetch(self.site.page(name)).text).ids
            with self.subTest(page=name):
                self.assertEqual([i for i in expected if ids.count(i) != 1], [])
                self.assertEqual(sorted(set(ids)), sorted(ids), "an id is used twice")

    def test_the_shadow_page_builds_its_shadow_content_from_script(self) -> None:
        source = fetch(self.site.page("shadow.html")).text
        self.assertIn("attachShadow({ mode: 'open' })", source)
        for shadow_id in SHADOW_IDS:
            self.assertEqual(source.count(f'id="{shadow_id}"'), 1, shadow_id)
            self.assertNotIn(shadow_id, Markup.of(source).ids)

    def test_pages_load_nothing_from_outside_and_link_only_to_the_site(self) -> None:
        for name in PAGE_IDS:
            for reference in Markup.of(fetch(self.site.page(name)).text).references:
                with self.subTest(page=name, reference=reference):
                    if reference == "data:,":
                        continue
                    target = urllib.parse.urlsplit(reference)
                    self.assertEqual((target.scheme, target.netloc), ("", ""))
                    self.assertEqual(fetch(self.site.page(reference)).status, 200)

    def test_the_index_links_to_every_other_page_a_test_would_open(self) -> None:
        links = set(Markup.of(fetch(self.site.page("index.html")).text).references)
        # The account pages are opened by their address: links to them would move
        # the index's button, which the handoff tests click where it is.
        self.assertEqual(
            set(PAGE_IDS) - links, {"index.html", "iframe-inner.html", *ACCOUNT_PAGES}
        )

    def test_the_readme_lists_every_page_and_every_id(self) -> None:
        readme = fetch(self.site.page("README.md")).text
        for name, ids in {
            **PAGE_IDS,
            "shadow.html": SHADOW_IDS,
            "/echo": ECHO_IDS,
        }.items():
            self.assertIn(f"`{name}`", readme)
            listed = [i for i in ids if not PATTERNED_IDS.fullmatch(i)]
            self.assertEqual([i for i in listed if f"`#{i}`" not in readme], [], name)

    def test_the_events_page_records_and_counts_every_event_type(self) -> None:
        source = fetch(self.site.page("events.html")).text
        self.assertIn("window.__events = events", source)
        for event_type in EVENT_TYPES:
            self.assertIn(f"'{event_type}'", source)
        recorded = "isTrusted timeStamp clientX clientY screenX screenY key code"
        for name in recorded.split():
            self.assertIn(f"event.{name}", source)

    def test_the_list_page_has_twelve_cards_each_with_title_link_and_price(
        self,
    ) -> None:
        classes = Markup.of(fetch(self.site.page("list.html")).text).classes
        for part in ("card", "title", "link", "price"):
            self.assertEqual(classes.count(part), 12, part)

    def test_the_article_carries_the_four_things_a_reader_must_drop(self) -> None:
        source = fetch(self.site.page("article.html")).text
        self.assertEqual(source.count("must-not-be-read"), 4)


class EchoTest(SiteTestCase):
    def echoed(self, response: Response) -> tuple[str, list[tuple[str, str]]]:
        """The method and the fields an echo page shows, read back out of its markup."""
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "text/html; charset=utf-8")
        markup = Markup.of(response.text)
        self.assertEqual([i for i in ECHO_IDS if markup.ids.count(i) != 1], [])
        method = response.text.split('<span id="method">')[1].split("<")[0]
        count = response.text.split('<span id="count">')[1].split("<")[0]
        self.assertEqual(count, str(len(markup.echo_rows)))
        return method, markup.echo_rows

    def test_get_lists_the_query_fields_in_order(self) -> None:
        response = fetch(self.site.page("echo?q=desk+lamp&page=2"))
        self.assertEqual(
            self.echoed(response), ("GET", [("q", "desk lamp"), ("page", "2")])
        )

    def test_post_lists_the_form_fields_in_order(self) -> None:
        form = [
            ("name", "Ada"),
            ("country", "fr"),
            ("subscribe", "yes"),
            ("plan", "pro"),
        ]
        self.assertEqual(
            self.echoed(fetch(self.site.page("echo"), form=form)), ("POST", form)
        )

    def test_blank_values_and_repeated_names_are_kept(self) -> None:
        form = [("message", ""), ("tag", "a"), ("tag", "b")]
        self.assertEqual(
            self.echoed(fetch(self.site.page("echo"), form=form)), ("POST", form)
        )
        get = fetch(self.site.page("echo?message=&tag=a&tag=b"))
        self.assertEqual(self.echoed(get), ("GET", form))

    def test_no_fields_gives_an_empty_list(self) -> None:
        self.assertEqual(self.echoed(fetch(self.site.page("echo"))), ("GET", []))
        self.assertEqual(
            self.echoed(fetch(self.site.page("echo"), form=[])), ("POST", [])
        )

    def test_markup_in_names_and_values_is_escaped(self) -> None:
        value = """<script>alert("x")</script> & 'more'"""
        form = [("<i>name</i>", value), ('a"b', "1 < 2")]
        for response in (
            fetch(self.site.page("echo"), form=form),
            fetch(self.site.page("echo?" + urllib.parse.urlencode(form))),
        ):
            self.assertEqual(self.echoed(response)[1], form)
            self.assertNotIn("<script>", response.text)
            self.assertNotIn("<i>", response.text)
            self.assertIn(
                "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp;", response.text
            )
            self.assertIn('data-name="a&quot;b"', response.text)

    def test_text_outside_ascii_survives(self) -> None:
        form = [("name", "Zoë Núñez"), ("note", "日本語 🙂")]
        self.assertEqual(self.echoed(fetch(self.site.page("echo"), form=form))[1], form)

    def test_a_post_that_is_not_a_form_is_refused(self) -> None:
        response = request(
            self.site,
            "POST",
            "/echo",
            body=b'{"a": 1}',
            content_type="application/json",
        )
        self.assertEqual(response.status, 400)

    def test_a_post_to_a_page_is_refused(self) -> None:
        self.assertEqual(
            fetch(self.site.page("form.html"), form=[("a", "1")]).status, 404
        )


class AccountTest(SiteTestCase):
    def result(self, form: list[tuple[str, str]]) -> str:
        response = fetch(self.site.page("account"), form=form)
        self.assertEqual(response.status, 200)
        return response.text.split('<p id="result">')[1].split("<")[0]

    def test_an_account_is_created_and_logged_in_to(self) -> None:
        signup = [("action", "signup"), ("email", "ada@example.com")]
        self.assertEqual(
            self.result([*signup, ("password", "one"), ("confirm", "two")]),
            "The passwords differ.",
        )
        self.assertEqual(
            self.result([*signup, ("password", "p&ss"), ("confirm", "p&ss")]),
            "Account created for ada@example.com.",
        )
        self.assertEqual(
            self.result([*signup, ("password", "x"), ("confirm", "x")]),
            "There is already an account for ada@example.com.",
        )
        login = [("action", "login"), ("email", "ada@example.com")]
        self.assertEqual(self.result([*login, ("password", "p&ss")]), "Welcome, ada@example.com.")
        self.assertEqual(self.result([*login, ("password", "one")]), "Wrong email or password.")
        self.assertEqual(
            [fields["password"] for fields in self.site.signups if fields["email"] == "ada@example.com"],
            ["one", "p&ss", "x"],
        )
        self.assertIn("No form was sent.", fetch(self.site.page("account")).text)


class ServerTest(SiteTestCase):
    def test_it_listens_on_the_loopback_address_only(self) -> None:
        address = urllib.parse.urlsplit(self.site.url)
        self.assertEqual(
            (address.scheme, address.hostname, address.path), ("http", "127.0.0.1", "")
        )
        self.assertGreater(address.port or 0, 1023)

    def test_an_unknown_page_is_a_404_page(self) -> None:
        response = fetch(self.site.url + "/missing.html")
        self.assertEqual(response.status, 404)
        self.assertEqual(response.content_type, "text/html; charset=utf-8")
        self.assertIn('<h1 id="title">Not Found</h1>', response.text)

    def test_nothing_outside_the_site_folder_can_be_read(self) -> None:
        secret = (SITE_ROOT.parent.parent / "fixture_site.py").read_bytes()[:40]
        paths = (
            "/../../fixture_site.py",
            "/%2e%2e/%2e%2e/fixture_site.py",
            "/..%2f..%2ffixture_site.py",
            "/..%5c..%5cfixture_site.py",
            "/./../../fixture_site.py",
            "/index.html/../../../fixture_site.py",
            "//etc/passwd",
            "/%2fetc%2fpasswd",
            "/etc/passwd",
            "/..",
            "/.",
            "/index.html%00",
            "/%00",
        )
        for path in paths:
            with self.subTest(path=path):
                response = request(self.site, "GET", path)
                self.assertEqual(response.status, 404)
                self.assertNotIn(secret, response.body)
                self.assertNotIn(b"root:", response.body)

    def test_it_writes_nothing_to_stderr(self) -> None:
        # Its own site: leaving the block waits for every request to be dealt
        # with, so nothing can be written after stderr is looked at.
        with contextlib.redirect_stderr(io.StringIO()) as stderr, FixtureSite() as site:
            fetch(site.page("index.html"))
            fetch(site.url + "/missing.html")
            fetch(site.page("echo"), form=[("a", "1")])
            request(site, "POST", "/echo", body=b"x", content_type="text/plain")
            request(site, "DELETE", "/index.html")
            # A client that hangs up in the middle of its request, and one that
            # is still sending its form when the site shuts down.
            with socket.create_connection(address_of(site), timeout=5) as client:
                client.sendall(b"GET /index.html HTTP/1.1\r\nHost: x")
            slow = socket.create_connection(address_of(site), timeout=5)
            self.addCleanup(slow.close)
            slow.sendall(UNFINISHED_POST)
        self.assertEqual(stderr.getvalue(), "")

    def test_requests_made_at_the_same_time_are_all_answered(self) -> None:
        bodies: list[bytes] = []
        threads = [
            threading.Thread(
                target=lambda: bodies.append(fetch(self.site.page("long.html")).body)
            )
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(bodies, [(SITE_ROOT / "long.html").read_bytes()] * 8)

    def test_two_sites_run_side_by_side_on_their_own_ports(self) -> None:
        with FixtureSite() as other:
            self.assertNotEqual(other.url, self.site.url)
            self.assertEqual(fetch(other.page("index.html")).status, 200)
        self.assertEqual(fetch(self.site.page("index.html")).status, 200)

    def test_page_gives_full_urls_and_rejects_names_the_site_does_not_serve(
        self,
    ) -> None:
        self.assertEqual(self.site.page("form.html"), self.site.url + "/form.html")
        self.assertEqual(self.site.page("/form.html"), self.site.url + "/form.html")
        self.assertEqual(
            self.site.page("long.html#target"), self.site.url + "/long.html#target"
        )
        self.assertEqual(self.site.page("echo?q=1"), self.site.url + "/echo?q=1")
        for name in ("missing.html", "../../fixture_site.py", "site/index.html"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.site.page(name)


class ShutdownTest(unittest.TestCase):
    def test_leaving_the_block_closes_the_port_and_ends_every_thread(self) -> None:
        before = set(threading.enumerate())
        with FixtureSite() as site:
            address = address_of(site)
            fetch(site.page("index.html"))
            self.assertIn(
                "fixture-site", [thread.name for thread in threading.enumerate()]
            )
        self.assertEqual(set(threading.enumerate()) - before, set())
        self.assertEqual(site.url, "")
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(address, timeout=2).close()

    def test_connections_a_browser_left_open_do_not_hold_up_shutdown(self) -> None:
        before = set(threading.enumerate())
        site = FixtureSite()
        site.__enter__()
        idle = socket.create_connection(address_of(site), timeout=5)
        half_sent = socket.create_connection(address_of(site), timeout=5)
        no_body = socket.create_connection(address_of(site), timeout=5)
        for client in (idle, half_sent, no_body):
            self.addCleanup(client.close)
        half_sent.sendall(b"GET /index.html HTTP/1.1\r\nHost: x\r\n")
        no_body.sendall(UNFINISHED_POST)
        fetch(site.page("index.html"))

        # In a thread, so a shutdown that hangs fails this test instead of the whole run.
        closing = threading.Thread(
            target=site.__exit__, args=(None, None, None), daemon=True
        )
        closing.start()
        closing.join(5)

        self.assertFalse(closing.is_alive(), "shutdown is still waiting")
        self.assertEqual(set(threading.enumerate()) - before, set())

    def test_leaving_twice_is_harmless_and_the_site_can_be_started_again(self) -> None:
        site = FixtureSite()
        with site:
            first = site.url
        site.__exit__(None, None, None)
        with site:
            self.assertNotEqual(site.url, "")
            self.assertEqual(fetch(site.page("index.html")).status, 200)
        self.assertTrue(first.startswith("http://127.0.0.1:"))

    def test_the_block_ends_cleanly_when_its_body_raises(self) -> None:
        before = set(threading.enumerate())
        with self.assertRaises(KeyError), FixtureSite() as site:
            fetch(site.page("index.html"))
            raise KeyError("from the test body")
        self.assertEqual(set(threading.enumerate()) - before, set())

    def test_a_site_that_is_not_running_says_so(self) -> None:
        site = FixtureSite()
        with self.assertRaises(RuntimeError):
            site.page("index.html")
        with site, self.assertRaises(RuntimeError):
            site.__enter__()
        with self.assertRaises(RuntimeError):
            site.page("index.html")


if __name__ == "__main__":
    unittest.main()
