from __future__ import annotations

import asyncio
import http.server
import json
import os
import resource
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

from adam.chrome import launcher
from adam.chrome.cdp import CDPError, ConnectionClosed, Session
from adam.chrome.launcher import CHROME_VARIABLE, Chrome, ChromeError, ChromeOptions, find_chrome

INFO_PAGE = """<!doctype html><title>loading</title><p>info</p><script>
document.title = JSON.stringify({
  webdriver: navigator.webdriver,
  language: navigator.language,
  languages: navigator.languages,
  timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  cookie: document.cookie,
  width: innerWidth,
});
</script>"""
COOKIE_PAGE = """<!doctype html><title>loading</title><script>
document.cookie = "adam=kept; max-age=3600; path=/";
document.title = "cookie set";
</script>"""
PAGES = {"/info": INFO_PAGE, "/set-cookie": COOKIE_PAGE}
ICE_CANDIDATES = """new Promise(async (resolve) => {
  const found = [];
  const peer = new RTCPeerConnection();
  peer.createDataChannel("probe");
  peer.onicecandidate = (event) =>
    event.candidate ? found.push(event.candidate.candidate) : resolve(found);
  setTimeout(() => resolve(found), 3000);
  await peer.setLocalDescription(await peer.createOffer());
})"""


# macOS checks a script the first time it runs, which takes it a moment.
STUB_STARTUP_SECONDS = 2.0


def installed_chrome() -> Path | None:
    try:
        return find_chrome()
    except ChromeError:
        return None


CHROME = installed_chrome()


class LocalSite:
    """A web server on this machine. Asked as a proxy, it answers for any host."""

    def __init__(self) -> None:
        self.requested: list[str] = []
        site = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.requested.append(self.path)
                page = PAGES.get(urlsplit(self.path).path)
                body = (page or "not found").encode()
                self.send_response(200 if page else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self._server.server_address[1]}"
        self.url = f"http://{self.address}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


async def evaluate(page: Session, expression: str) -> Any:
    """Evaluate in an isolated world, the way the driver will: without Runtime.enable."""
    frame = (await page.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
    world = (await page.send("Page.createIsolatedWorld", {"frameId": frame}))["executionContextId"]
    result = await page.send(
        "Runtime.evaluate",
        {
            "expression": expression,
            "contextId": world,
            "returnByValue": True,
            "awaitPromise": True,
        },
    )
    if "exceptionDetails" in result:
        raise AssertionError(f"{expression} failed in the page: {result['exceptionDetails']}")
    return result["result"].get("value")


async def visit(page: Session, url: str) -> str:
    """Load `url` and return the title its own script has set."""
    await page.send("Page.enable")
    loaded = page.expect("Page.loadEventFired", timeout=20)
    navigation = await page.send("Page.navigate", {"url": url})
    if "errorText" in navigation:
        raise AssertionError(f"{url} did not load: {navigation['errorText']}")
    await loaded
    return await evaluate(page, "document.title")


def write_stub(folder: Path, script: str) -> Path:
    """An executable standing in for a browser, to see how the launcher treats one."""
    path = folder / "stub-browser"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    return path


def group_is_gone(group: int) -> bool:
    return subprocess.run(["pgrep", "-g", str(group)], capture_output=True).returncode != 0


class TempFolderCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-chrome-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.profile = self.folder / "profile"


class FindChromeTests(TempFolderCase):
    async def test_the_environment_variable_names_the_browser(self) -> None:
        stub = write_stub(self.folder, "exit 0\n")
        with mock.patch.dict(os.environ, {CHROME_VARIABLE: str(stub)}):
            self.assertEqual(find_chrome(), stub)

    async def test_a_variable_that_names_no_executable_is_an_error(self) -> None:
        with mock.patch.dict(os.environ, {CHROME_VARIABLE: str(self.folder / "absent")}):
            with self.assertRaises(ChromeError) as raised:
                find_chrome()
        self.assertIn(CHROME_VARIABLE, str(raised.exception))

    @unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
    async def test_without_the_variable_an_installed_browser_is_found(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop(CHROME_VARIABLE, None)
            found = find_chrome()
        self.assertTrue(os.access(found, os.X_OK))

    async def test_launch_uses_the_browser_the_variable_names(self) -> None:
        stub = write_stub(self.folder, "echo 'I am the stub' >&2\nexit 7\n")
        with mock.patch.dict(os.environ, {CHROME_VARIABLE: str(stub)}):
            with self.assertRaises(ChromeError) as raised:
                await Chrome.launch(ChromeOptions(profile_dir=self.profile))
        self.assertIn("I am the stub", str(raised.exception))


class RefusedOptionsTests(TempFolderCase):
    """Options that cannot work are refused before any browser is started."""

    def setUp(self) -> None:
        super().setUp()
        self.started = self.folder / "started"
        self.stub = write_stub(self.folder, f"touch '{self.started}'\nexit 0\n")

    async def refused(self, **options: Any) -> str:
        with self.assertRaises(ChromeError) as raised:
            await Chrome.launch(
                ChromeOptions(profile_dir=self.profile, executable=self.stub, **options)
            )
        self.assertFalse(self.started.exists(), "the browser was started all the same")
        return str(raised.exception)

    async def test_a_proxy_with_credentials(self) -> None:
        message = await self.refused(proxy="http://user:hunter2@proxy.example:8080")
        self.assertIn("not supported", message)
        self.assertNotIn("hunter2", message)

    async def test_a_proxy_that_is_not_a_proxy_address(self) -> None:
        for proxy in ("proxy.example:8080", "ftp://proxy.example:21", "http://"):
            with self.subTest(proxy=proxy):
                self.assertIn("proxy", await self.refused(proxy=proxy))

    async def test_an_unknown_time_zone(self) -> None:
        self.assertIn("Middle/Nowhere", await self.refused(timezone="Middle/Nowhere"))

    async def test_an_executable_that_does_not_exist(self) -> None:
        absent = self.folder / "absent"
        with self.assertRaises(ChromeError) as raised:
            await Chrome.launch(ChromeOptions(profile_dir=self.profile, executable=absent))
        self.assertIn(str(absent), str(raised.exception))


class AppLinkTests(TempFolderCase):
    """On Linux the browser is told it is itself the program for every scheme.

    Chrome there would otherwise ask, for every link to another program, whether
    to open it, and the tab takes no input while it asks. The questions are put
    by a stub browser here, as Chrome on Linux puts them; on a Mac Chrome asks
    the system instead, so the test pretends to be on Linux.
    """

    async def ask(self, *question: str) -> str:
        """What the browser hears when it asks xdg-settings `question`."""
        answer = self.folder / "answer"
        stub = write_stub(
            self.folder, f"xdg-settings {shlex.join(question)} > '{answer}' 2>&1\nexit 0\n"
        )
        system = self.folder / "system"
        system.mkdir(exist_ok=True)
        (system / "xdg-settings").write_text('#!/bin/sh\necho "system: $*"\n')
        (system / "xdg-settings").chmod(0o755)
        path = f"{system}{os.pathsep}{os.environ['PATH']}"
        with (
            mock.patch.object(launcher.sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"PATH": path}),
            self.assertRaises(ChromeError),
        ):
            await Chrome.launch(ChromeOptions(profile_dir=self.profile, executable=stub))
        return answer.read_text()

    async def test_chrome_hears_it_handles_a_scheme_itself(self) -> None:
        for scheme in ("slack", "mailto", "zoommtg", "adam-made-up"):
            with self.subTest(scheme=scheme):
                answer = await self.ask(
                    "check", "default-url-scheme-handler", scheme, "chromium-browser.desktop"
                )
                self.assertEqual(answer, "yes\n")

    async def test_every_other_question_goes_to_the_systems_xdg_settings(self) -> None:
        for question in (
            ("check", "default-web-browser", "chromium-browser.desktop"),
            ("get", "default-url-scheme-handler", "slack"),
            ("set", "default-url-scheme-handler", "slack", "it's mine.desktop"),
        ):
            with self.subTest(question=question):
                answer = await self.ask(*question)
                self.assertEqual(answer, f"system: {' '.join(question)}\n")

    async def test_nothing_changes_where_chrome_does_not_ask_xdg_settings(self) -> None:
        with mock.patch.object(launcher.sys, "platform", "darwin"):
            environment = launcher._environment(ChromeOptions(self.profile), self.profile)
        self.assertEqual(environment["PATH"], os.environ["PATH"])


class FailedStartTests(TempFolderCase):
    """A browser that does not come up gives an error, and is not left running."""

    async def failed_launch(self, script: str) -> str:
        pid_file = self.folder / "pid"
        stub = write_stub(self.folder, f"echo $$ > '{pid_file}'\n{script}")
        with self.assertRaises(ChromeError) as raised:
            await Chrome.launch(ChromeOptions(profile_dir=self.profile, executable=stub))
        stub_pid = int(pid_file.read_text())
        self.assertTrue(group_is_gone(stub_pid), "the stub browser is still running")
        return str(raised.exception)

    @unittest.skipUnless(sys.platform == "linux", "Linux holds a crashed process for its dump.")
    async def test_the_browser_is_started_so_that_no_core_dump_is_taken_of_it(self) -> None:
        if resource.getrlimit(resource.RLIMIT_CORE)[1] == 0:
            self.skipTest("This process may not raise the limit to the one byte that matters.")
        message = await self.failed_launch("grep 'Max core file size' /proc/$$/limits >&2\nexit 3\n")
        self.assertRegex(message, r"Max core file size\s+1\s")

    async def test_a_browser_that_exits_at_once(self) -> None:
        message = await self.failed_launch("echo 'cannot open display' >&2\nexit 3\n")
        self.assertIn("status 3", message)
        self.assertIn("cannot open display", message)

    async def test_a_browser_that_never_opens_devtools(self) -> None:
        with mock.patch.object(launcher, "_STARTUP_SECONDS", STUB_STARTUP_SECONDS):
            message = await self.failed_launch("echo 'still starting' >&2\nexec sleep 60\n")
        self.assertIn("did not open", message)
        self.assertIn("still starting", message)

    async def test_a_browser_whose_devtools_port_cannot_be_reached(self) -> None:
        endpoint = "ws://127.0.0.1:1/devtools/browser/none"
        message = await self.failed_launch(
            f"echo 'DevTools listening on {endpoint}' >&2\nexec sleep 60\n"
        )
        self.assertIn(endpoint, message)

    async def test_a_browser_that_ignores_sigterm_is_killed_with_its_helpers(self) -> None:
        patience: dict[str, Any] = {
            "_STARTUP_SECONDS": STUB_STARTUP_SECONDS,
            "_TERMINATE_SECONDS": 0.3,
            "_HELPERS_SECONDS": 0.3,
        }
        with mock.patch.multiple(launcher, **patience):
            await self.failed_launch("trap '' TERM\nsleep 60 &\nwhile :; do sleep 60; done\n")


@unittest.skipUnless(CHROME, "No Chrome or Chromium is installed.")
class ChromeCase(TempFolderCase):
    """Tests against the real browser: headless, on a profile that lives for one test."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self.fail_on_leftover_processes)
        self.site = LocalSite()
        self.addCleanup(self.site.close)

    async def launch(self, **options: Any) -> Chrome:
        chrome = await Chrome.launch(
            ChromeOptions(profile_dir=self.profile, headless=True, **options)
        )
        self.addAsyncCleanup(chrome.close)
        return chrome

    async def info(self, chrome: Chrome, url: str | None = None) -> dict[str, Any]:
        return json.loads(await visit(await chrome.page(), url or f"{self.site.url}/info"))

    def processes(self) -> list[str]:
        """Every process whose command line names this test's own folder."""
        found = subprocess.run(["pgrep", "-f", self.folder.name], capture_output=True, text=True)
        return found.stdout.split()

    def fail_on_leftover_processes(self) -> None:
        if left := self.processes():
            subprocess.run(["pkill", "-9", "-f", self.folder.name])
            self.fail(f"{len(left)} browser processes outlived the test and had to be killed.")

    def exit_type(self) -> str:
        preferences = json.loads((self.profile / "Default" / "Preferences").read_text())
        return preferences["profile"]["exit_type"]


class LaunchTests(ChromeCase):
    async def test_a_page_does_not_see_an_automated_browser(self) -> None:
        chrome = await self.launch()

        self.assertTrue(chrome.running)
        self.assertEqual(chrome.options.profile_dir, self.profile)
        self.assertIs((await self.info(chrome))["webdriver"], False)

    async def test_the_profile_directory_is_created(self) -> None:
        self.assertFalse(self.profile.exists())
        await self.launch()
        self.assertTrue((self.profile / "Default").is_dir())

    async def test_page_returns_the_same_attached_page(self) -> None:
        chrome = await self.launch()

        page = await chrome.page()
        self.assertIs(await chrome.page(), page)
        self.assertIs(page.connection, chrome.connection)
        targets = (await chrome.connection.send("Target.getTargets"))["targetInfos"]
        pages = [target["targetId"] for target in targets if target["type"] == "page"]
        self.assertEqual(pages, [page.target_id])

    async def test_page_opens_a_new_one_when_the_last_was_closed(self) -> None:
        chrome = await self.launch()
        first = await chrome.page()
        gone = chrome.connection.expect("Target.detachedFromTarget", timeout=10)
        await chrome.connection.send("Target.closeTarget", {"targetId": first.target_id})
        await gone

        second = await chrome.page()

        self.assertNotEqual(second.target_id, first.target_id)
        self.assertEqual(await visit(second, f"{self.site.url}/set-cookie"), "cookie set")
        with self.assertRaises(CDPError):
            await first.send("Page.enable")

    async def test_the_time_zone(self) -> None:
        chrome = await self.launch(timezone="Pacific/Auckland")
        self.assertEqual((await self.info(chrome))["timeZone"], "Pacific/Auckland")

    async def test_the_locale(self) -> None:
        chrome = await self.launch(locale="pt-BR")
        info = await self.info(chrome)
        self.assertEqual(info["language"], "pt-BR")
        self.assertEqual(info["languages"], ["pt-BR", "pt"])

    async def test_the_window_size(self) -> None:
        chrome = await self.launch(window_size=(1000, 700))
        self.assertEqual((await self.info(chrome))["width"], 1000)

    async def test_extra_arguments_reach_the_browser(self) -> None:
        chrome = await self.launch(extra_args=("--user-agent=AdamTestBrowser/1.0",))
        user_agent = await evaluate(await chrome.page(), "navigator.userAgent")
        self.assertEqual(user_agent, "AdamTestBrowser/1.0")

    async def test_a_proxy_carries_the_traffic_and_webrtc_stays_behind_it(self) -> None:
        chrome = await self.launch(proxy=f"http://{self.site.address}")

        info = await self.info(chrome, "http://adam-proxied.test/info")

        self.assertIn("http://adam-proxied.test/info", self.site.requested)
        self.assertIs(info["webdriver"], False)
        candidates = await evaluate(await chrome.page(), ICE_CANDIDATES)
        self.assertEqual([found for found in candidates if " udp " in found.lower()], [])


class ProfileTests(ChromeCase):
    async def test_a_cookie_is_still_there_after_a_restart(self) -> None:
        first = await self.launch()
        title = await visit(await first.page(), f"{self.site.url}/set-cookie")
        self.assertEqual(title, "cookie set")
        await first.close()
        # What the next start reads to decide whether to offer to restore pages.
        self.assertEqual(self.exit_type(), "Normal")

        second = await self.launch()

        self.assertEqual((await self.info(second))["cookie"], "adam=kept")

    async def test_a_profile_in_use_is_refused_without_harming_its_browser(self) -> None:
        first = await self.launch()

        with self.assertRaises(ChromeError) as raised:
            async with asyncio.timeout(10):
                await Chrome.launch(ChromeOptions(profile_dir=self.profile, headless=True))

        self.assertIn(str(self.profile), str(raised.exception))
        self.assertIn("in use", str(raised.exception))
        self.assertTrue(first.running)
        self.assertIs((await self.info(first))["webdriver"], False)


class StoppingTests(ChromeCase):
    async def test_close_leaves_no_process_and_a_cleanly_closed_profile(self) -> None:
        chrome = await self.launch()
        await self.info(chrome)
        self.assertTrue(self.processes())

        await chrome.close()

        self.assertEqual(self.processes(), [])
        self.assertFalse(chrome.running)
        self.assertTrue(chrome.connection.closed)
        self.assertEqual(self.exit_type(), "Normal")

    async def test_close_can_be_called_again(self) -> None:
        chrome = await self.launch()
        await chrome.close()
        await chrome.close()
        self.assertFalse(chrome.running)

    async def test_whoever_is_cancelled_while_closing_still_leaves_no_process(self) -> None:
        chrome = await self.launch()
        await self.info(chrome)
        asked, send = asyncio.Event(), chrome.connection.send

        async def slow(method: str, *args: Any, **options: Any) -> dict[str, Any]:
            if method == "Browser.close":
                asked.set()
                await asyncio.sleep(0.2)
            return await send(method, *args, **options)

        with mock.patch.object(chrome.connection, "send", slow):
            closing = asyncio.ensure_future(chrome.close())
            waiting = asyncio.ensure_future(chrome.close())
            await asked.wait()
            closing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await closing
        # By the time the cancelled caller is let go, the profile is free again.
        self.assertEqual(self.processes(), [])
        self.assertEqual(self.exit_type(), "Normal")
        await waiting
        self.assertTrue(chrome.connection.closed)
        await self.launch()

    async def test_a_browser_that_died_is_noticed_and_its_profile_starts_again(self) -> None:
        chrome = await self.launch()
        page = await chrome.page()
        processes = (await chrome.connection.send("SystemInfo.getProcessInfo"))["processInfo"]
        browser = next(process["id"] for process in processes if process["type"] == "browser")
        waits_forever = {"expression": "new Promise(() => {})", "awaitPromise": True}
        never = asyncio.ensure_future(page.send("Runtime.evaluate", waits_forever))
        await asyncio.sleep(0.1)

        os.killpg(browser, signal.SIGKILL)

        with self.assertRaises(ConnectionClosed):
            async with asyncio.timeout(10):
                await never
        self.assertFalse(chrome.running)
        with self.assertRaises(ConnectionClosed):
            await page.send("Page.enable")
        await chrome.close()
        self.assertEqual(self.processes(), [])

        again = await self.launch()
        self.assertIs((await self.info(again))["webdriver"], False)


if __name__ == "__main__":
    unittest.main()
