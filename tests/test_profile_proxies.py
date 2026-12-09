"""Each profile behind a proxy of its own, against a real Chrome.

The proxies are fakes on this machine that stand in for the whole internet:
whatever site is asked for, the proxy answers itself and says its name. So a
page's `#via` tells which proxy the browser went out through, with no site
and no name lookup involved.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from proxy_site import FakeProxy
from test_chrome_page import CHROME, browsers_on

from adam.agent_tools import AgentTools
from adam.chrome.forward import Forwarder
from adam.chrome.launcher import ChromeOptions
from adam.chrome.page import Page, PageError
from adam.chrome.profiles import ProfileError, Profiles
from adam.config import load_config
from adam.daemon import build_tools
from adam.home import init_home
from adam.proxies import Proxies, parse
from adam.tools import ToolError

SITE = "http://shop.test/"


class PoolCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="adam-proxies-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.folder = self.root / "profiles"
        self.pool = Proxies(self.root / "proxies.json")

    def proxy(self, name: str, **options: str) -> FakeProxy:
        fake = FakeProxy(name, **options)
        self.addCleanup(fake.close)
        return fake

    def profiles(self, *, max_profiles: int = 10) -> Profiles:
        profiles = Profiles(
            self.folder,
            lambda folder: ChromeOptions(profile_dir=folder, headless=True),
            human_speed=0,
            max_profiles=max_profiles,
            proxies=self.pool,
        )
        self.addAsyncCleanup(profiles.close)
        return profiles

    def asked(self, proxy: FakeProxy) -> set[tuple[str, str | None, bool]]:
        """How a proxy was asked for the site: the way, the login given, and its answer."""
        return {
            (entry["how"], entry["login"], entry["ok"])
            for entry in proxy.seen
            if entry["target"] == "shop.test:80"
        }

    async def via(self, page: Page) -> str:
        """The name of the proxy that answered for the site."""
        await page.goto(SITE)
        return (await page.read(selector="#via", format="text"))["content"]


class BindingTest(PoolCase):
    """Which profile gets which proxy; no browser is started for these."""

    def test_a_new_profile_takes_the_next_free_proxy(self) -> None:
        self.pool.add(["http://one.example:8080", "http://two.example:8080"])
        profiles = self.profiles()
        self.assertIsNone(profiles.proxy_name("default"))
        profiles.create("second")
        # The default profile is never created, so it takes its own first.
        self.assertEqual(self.pool.assignments(), {"default": "p1", "second": "p2"})
        self.assertEqual(profiles.proxy_name("second"), "p2")

    def test_there_are_as_many_profiles_as_proxies(self) -> None:
        self.pool.add(["http://one.example:8080", "http://two.example:8080"])
        profiles = self.profiles()
        profiles.create("second")
        with self.assertRaises(ProfileError) as refused:
            profiles.create("third")
        self.assertEqual(refused.exception.code, "NO_FREE_PROXY")
        self.assertIn("default, second", str(refused.exception))
        self.assertIn("operator", str(refused.exception))
        self.assertEqual(profiles.names, ["default", "second"])
        self.assertFalse((self.folder / "third").exists())
        # Once the operator adds a proxy there is room again.
        self.pool.add(["http://three.example:8080"])
        profiles.create("third")
        self.assertEqual(profiles.proxy_name("third"), "p3")

    def test_the_last_proxy_is_kept_for_the_default_profile(self) -> None:
        self.pool.add(["http://one.example:8080"])
        with self.assertRaises(ProfileError) as refused:
            self.profiles().create("second")
        self.assertEqual(refused.exception.code, "NO_FREE_PROXY")
        self.assertEqual(self.pool.assignments(), {"default": "p1"})

    def test_a_profile_keeps_its_proxy_across_restarts_of_the_daemon(self) -> None:
        self.pool.add(["http://one.example:8080", "http://two.example:8080"])
        self.profiles().create("second")
        again = Profiles(
            self.folder,
            lambda folder: ChromeOptions(profile_dir=folder, headless=True),
            proxies=Proxies(self.pool.path),
        )
        self.assertEqual(again.proxy_name("second"), "p2")
        with self.assertRaises(ProfileError):
            again.create("third")

    def test_without_proxies_profiles_are_made_as_before(self) -> None:
        profiles = self.profiles(max_profiles=2)
        profiles.create("second")
        self.assertIsNone(profiles.proxy_name("second"))
        self.assertFalse(self.pool.path.exists())
        with self.assertRaises(ProfileError) as refused:
            profiles.create("third")
        self.assertEqual(refused.exception.code, "TOO_MANY_PROFILES")

    def test_a_pool_that_cannot_be_read_makes_no_profile(self) -> None:
        self.pool.path.write_text("not json")
        self.pool.path.chmod(0o600)
        with self.assertRaises(ProfileError) as refused:
            self.profiles().create("second")
        self.assertEqual(refused.exception.code, "PROXY_FAILED")
        self.assertFalse((self.folder / "second").exists())


@unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
class RoutingTest(PoolCase):
    def setUp(self) -> None:
        super().setUp()
        # A page asks for more than itself, and each such failure is reported.
        quiet = logging.getLogger("adam.chrome.forward")
        level = quiet.level
        quiet.setLevel(logging.CRITICAL)
        self.addCleanup(quiet.setLevel, level)

    async def test_each_profile_goes_out_through_its_own_proxy(self) -> None:
        # One that asks for a login, one that speaks SOCKS and asks for one, one that asks for none.
        one = self.proxy("one", username="ada", password="s3cret-one")
        two = self.proxy("two", kind="socks5", username="bob", password="s3cret-two")
        three = self.proxy("three")
        self.pool.add([one.url, two.url, three.url])
        profiles = self.profiles()
        profiles.create("second")
        profiles.create("third")

        self.assertEqual(await self.via(await profiles.page()), "one")
        self.assertEqual(await self.via(await profiles.page("second")), "two")
        self.assertEqual(await self.via(await profiles.page("third")), "three")
        # Another tab of a profile goes the same way.
        self.assertEqual(await self.via(await profiles.page("second", tab="other")), "two")

        # Each proxy was given its login, and the site's name to look up, not an address.
        # (Chrome asks for things of its own too, which go the same way.)
        self.assertEqual(self.asked(one), {("plain", "ada:s3cret-one", True)})
        self.assertEqual(self.asked(two), {("socks", "bob:s3cret-two", True)})
        self.assertEqual(self.asked(three), {("plain", None, True)})
        # Chrome was pointed at this machine for the two with a login, never given one.
        for name, own in (("default", "127.0.0.1"), ("second", "127.0.0.1")):
            address = profiles.browser(name).options.proxy
            assert address is not None
            self.assertTrue(address.startswith(f"http://{own}:"), address)
        self.assertEqual(profiles.browser("third").options.proxy, f"http://127.0.0.1:{three.port}")

    async def test_a_browser_that_starts_again_is_behind_the_same_proxy(self) -> None:
        one = self.proxy("one", username="ada", password="s3cret-one")
        two = self.proxy("two", username="bob", password="s3cret-two")
        self.pool.add([one.url, two.url])
        profiles = self.profiles()
        profiles.create("second")
        self.assertEqual(await self.via(await profiles.page("second")), "two")
        await profiles.browser("second").close_tab("main")
        self.assertEqual(browsers_on(self.folder / "second"), [])
        self.assertEqual(await self.via(await profiles.page("second")), "two")

    async def test_the_operator_gives_a_profile_another_proxy(self) -> None:
        one = self.proxy("one", username="ada", password="s3cret-one")
        two = self.proxy("two", username="bob", password="s3cret-two")
        self.pool.add([one.url, two.url])
        profiles = self.profiles()
        self.assertEqual(await self.via(await profiles.page()), "one")
        Proxies(self.pool.path).move("default", "p2")
        # The running browser stays where it is; the next one starts behind the new proxy.
        self.assertEqual(await self.via(await profiles.page()), "one")
        await profiles.browser().close_tab("main")
        self.assertEqual(await self.via(await profiles.page()), "two")

    async def test_a_proxy_that_is_down_is_not_gone_around(self) -> None:
        one = self.proxy("one", username="ada", password="s3cret-one")
        two = self.proxy("two")
        self.pool.add([one.url, two.url])
        profiles = self.profiles()
        profiles.create("second")
        first, second = await profiles.page(), await profiles.page("second")
        self.assertEqual(await self.via(first), "one")
        self.assertEqual(await self.via(second), "two")
        one.close()
        two.close()
        # Behind Adam's forwarder the page is an error that says so.
        with self.assertLogs("adam.chrome.forward", "WARNING") as logged:
            answer = await first.goto(SITE)
        self.assertEqual(answer["status"], 502)
        self.assertNotIn("s3cret-one", "".join(logged.output))
        shown = (await first.read(format="text"))["content"]
        self.assertIn("proxy", shown)
        self.assertNotIn("s3cret-one", shown)
        # Chrome itself reports a proxy it cannot reach, and loads nothing.
        with self.assertRaises(PageError) as failed:
            await second.goto(SITE)
        self.assertEqual(failed.exception.code, "NAVIGATION_FAILED")
        self.assertIn("PROXY", str(failed.exception))

    async def test_a_profile_without_a_proxy_does_not_start_while_others_have_one(self) -> None:
        one = self.proxy("one")
        self.pool.add([one.url])
        # A profile from before there were proxies, and the one proxy is the default's.
        (self.folder / "old").mkdir(parents=True)
        profiles = self.profiles()
        self.assertEqual(await self.via(await profiles.page()), "one")
        with self.assertRaises(ProfileError) as refused:
            await profiles.page("old")
        self.assertEqual(refused.exception.code, "NO_FREE_PROXY")
        self.assertEqual(browsers_on(self.folder / "old"), [])

    async def test_without_proxies_the_browser_goes_out_as_configured(self) -> None:
        profiles = self.profiles()
        await profiles.page()
        self.assertIsNone(profiles.browser().options.proxy)


class Origin:
    """A site on this machine that counts how often it is reached."""

    def __init__(self) -> None:
        self.hits = 0
        origin = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                origin.hits += 1
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class NoOtherRoadTest(unittest.IsolatedAsyncioTestCase):
    """The forwarder has no road to a site but its proxy, even to one it could reach."""

    async def ask(self, forwarder: Forwarder, request: str) -> bytes:
        port = int(forwarder.address.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode())
        await writer.drain()
        answer = await asyncio.wait_for(reader.read(), 10)
        writer.close()
        await writer.wait_closed()
        return answer

    async def test_a_site_this_machine_could_reach_is_not_reached_without_the_proxy(self) -> None:
        origin = Origin()
        self.addCleanup(origin.close)
        fake = FakeProxy("one", username="ada", password="s3cret-one")
        forwarder = Forwarder(parse(fake.url, "p1"))
        await forwarder.start()
        self.addAsyncCleanup(forwarder.close)
        fake.close()
        target = f"127.0.0.1:{origin.port}"
        with self.assertLogs("adam.chrome.forward", "WARNING"):
            plain = await self.ask(
                forwarder, f"GET http://{target}/ HTTP/1.1\r\nHost: {target}\r\n\r\n"
            )
            tunnel = await self.ask(
                forwarder, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n"
            )
        for answer in (plain, tunnel):
            self.assertTrue(answer.startswith(b"HTTP/1.1 502 "), answer[:80])
            self.assertNotIn(b"s3cret-one", answer)
        self.assertEqual(origin.hits, 0)


class ToolsTest(unittest.IsolatedAsyncioTestCase):
    """What the agent is told about its profiles' proxies; no browser is started."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="adam-proxies-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        home = self.root / "home"
        init_home(home)
        (home / "adam.toml").write_text(
            f'[vault]\nfile = "{self.root / "vault.json"}"\n'
            f'[proxies]\nfile = "{self.root / "proxies.json"}"\n'
            f'[browser]\nprofiles_dir = "{self.root / "profiles"}"\nheadless = true\n'
        )
        config = load_config(home)
        self.pool = Proxies(config.proxies_file)
        self.tools: AgentTools = build_tools(config)
        self.addAsyncCleanup(self.tools.close)

    async def listed(self) -> list[dict[str, Any]]:
        return (await self.tools._list()).data["profiles"]

    async def test_a_new_profile_is_said_to_have_a_proxy_of_its_own(self) -> None:
        self.pool.add(["http://ada:s3cret-one@one.example:8080", "http://two.example:8080"])
        made = (await self.tools._create_profile("second")).data
        self.assertEqual(made["proxy"], "p2")
        self.assertIn("a proxy of its own", made["message"])
        self.assertEqual(
            [(entry["name"], entry.get("proxy")) for entry in await self.listed()],
            [("default", "p1"), ("second", "p2")],
        )
        with self.assertRaises(ToolError) as refused:
            await self.tools._create_profile("third")
        self.assertEqual(refused.exception.code, "NO_FREE_PROXY")
        # Nothing the agent is told holds the address or the login.
        told = str(made) + str(await self.listed()) + str(refused.exception)
        for secret in ("s3cret-one", "one.example", "ada"):
            self.assertNotIn(secret, told)

    async def test_without_proxies_nothing_is_said_of_them(self) -> None:
        made = (await self.tools._create_profile("second")).data
        self.assertNotIn("proxy", made)
        self.assertNotIn("proxy", made["message"])
        self.assertNotIn("proxy", (await self.listed())[0])


if __name__ == "__main__":
    unittest.main()
