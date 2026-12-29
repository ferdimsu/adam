"""Find, start and stop the browser with one profile directory per identity.

The browser is an unmodified Chromium-family build (Google Chrome by default)
started with as few flags as possible, so it behaves like the one a person
opens. Adam talks to it over a DevTools port on this machine that Adam picks:
Chrome sets `navigator.webdriver` when it is given a debugging pipe, and also
when it is asked to pick the port (`--remote-debugging-port=0`).
POSIX only (macOS, Linux).
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import resource
import shlex
import shutil
import signal
import socket
import sys
import zoneinfo
from collections import deque
from collections.abc import Collection
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import cdp
from .cdp import CDPError, Connection, ConnectionClosed, Session
from .display import park_pointer

CHROME_VARIABLE = "ADAM_CHROME"

_STARTUP_SECONDS = 30.0
# How long each way of stopping gets before the next, harsher one.
_QUIT_SECONDS = 10.0
_TERMINATE_SECONDS = 5.0
_HELPERS_SECONDS = 3.0
_ENDPOINT = re.compile(r"DevTools listening on (ws://\S+)")
_PROXY_SCHEMES = ("http", "https", "socks4", "socks5")


class ChromeError(Exception):
    """Chrome could not be found, started or reached; the message says why."""


HEADLESS_WARNING = (
    "headless = true: Chrome then calls itself HeadlessChrome in its user agent, so every "
    "site can tell that nobody sits in front of it. Use it for tests and development only. "
    "On a server without a screen, run Chrome with its window on a virtual display instead "
    "(for example Xvfb)."
)


@dataclass(frozen=True)
class ChromeOptions:
    """How to start the browser.

    `headless` is for tests and development: a headless Chrome says so in its
    user agent, which every site sees. Where there is no screen, give the
    browser a virtual display instead.
    """

    profile_dir: Path
    executable: Path | None = None
    headless: bool = False
    proxy: str | None = None
    timezone: str | None = None
    locale: str | None = None
    window_size: tuple[int, int] = (1280, 800)
    extra_args: tuple[str, ...] = ()


def find_chrome() -> Path:
    """The browser to run: `ADAM_CHROME` if set, else an installed Chrome or Chromium."""
    if named := os.environ.get(CHROME_VARIABLE):
        path = Path(named).expanduser()
        if not _is_executable(path):
            raise ChromeError(
                f"{CHROME_VARIABLE} is set to {path}, which is not an executable file."
            )
        return path
    for path in _installed_browsers():
        if _is_executable(path):
            return path
    raise ChromeError(
        f"Google Chrome was not found. Install it, or set {CHROME_VARIABLE} to the "
        "executable of a Chromium-family browser."
    )


def memory_of_groups(groups: Collection[int], processes: Path = Path("/proc")) -> dict[int, int]:
    """Roughly the memory of each process group in megabytes; nothing without Linux's /proc.

    From the counters Linux keeps anyway: the browser and its pages are not
    asked, and `status` is read rather than `smaps`, which would hold up a
    process that is changing its memory. It is the sum of what each process
    holds that no file is behind (`RssAnon`). The program itself and memory
    made to be shared are left out; the little that processes still share with
    the one they were forked from counts for each. For a browser the sum is
    less than it takes (Chromium 156: 934 MB of 1,133). It reads files of
    every process, so call it off the event loop.
    """
    kilobytes: dict[int, int] = {}
    for folder in processes.glob("[0-9]*") if groups else ():
        try:
            # After the name, which may hold spaces and brackets: state, parent, group.
            group = int((folder / "stat").read_text().rpartition(")")[2].split()[2])
            if group not in groups:
                continue
            for line in (folder / "status").read_text().splitlines():
                if line.startswith("RssAnon:"):
                    kilobytes[group] = kilobytes.get(group, 0) + int(line.split()[1])
        except (OSError, ValueError, IndexError):
            continue  # It ended meanwhile.
    return {group: size // 1024 for group, size in kilobytes.items()}


class Chrome:
    """A running browser and the connection to it."""

    def __init__(self, options: ChromeOptions, connection: Connection, process: _Process) -> None:
        self.options = options
        self.connection = connection
        self._process = process
        self._page: Session | None = None
        # The tabs whose page crashed, until they are gone (see `give_up`).
        self._crashed: set[str] = set()
        self._closing: asyncio.Task[None] | None = None

    @classmethod
    async def launch(cls, options: ChromeOptions) -> Chrome:
        executable = options.executable or find_chrome()
        if not _is_executable(executable):
            raise ChromeError(f"{executable} is not an executable file.")
        profile_dir = options.profile_dir.expanduser().resolve()
        arguments = _arguments(options, profile_dir, _free_port())
        environment = _environment(options, profile_dir)
        _prepare_profile(profile_dir, behind_proxy=bool(options.proxy))
        if not options.headless:
            # Out of the way of the windows about to open (see `display`).
            park_pointer()
        process = await _Process.start(executable, arguments, environment)
        try:
            url = await process.endpoint()
            connection = await _connect(url)
        except BaseException:
            await process.stop()
            raise
        chrome = cls(options, connection, process)
        try:
            await chrome._size_window()
        except BaseException:
            await chrome.close()
            raise
        return chrome

    async def _size_window(self) -> None:
        """Give the browser's first window the configured size.

        Not with `--window-size`, which Chrome gives every window it opens, one
        a page opens with a size of its own as well (Chrome 158). A window that
        comes back maximized has to be made normal to be sized.
        """
        page = await self.page()
        window = await self.connection.send(
            "Browser.getWindowForTarget", {"targetId": page.target_id}
        )
        width, height = self.options.window_size
        changes: list[dict[str, Any]] = [{"width": width, "height": height}]
        if window["bounds"].get("windowState", "normal") != "normal":
            changes.insert(0, {"windowState": "normal"})
        for bounds in changes:
            await self.connection.send(
                "Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": bounds}
            )

    async def page(self) -> Session:
        """The page the browser started with, attached; a new one once that has gone.

        Never another tab that is open by then: it may be one a person opened.
        """
        if self._page is None and (tabs := await self._tabs()):
            self._page = await self.connection.attach(tabs[0])
        elif self._page is None or self._page.closed:
            self._page = await self.new_page()
        return self._page

    async def _tabs(self) -> list[str]:
        targets = (await self.connection.send("Target.getTargets"))["targetInfos"]
        return [target["targetId"] for target in targets if target["type"] == "page"]

    async def new_page(self) -> Session:
        """One more tab in the browser's window, attached."""
        created = await self.connection.send("Target.createTarget", {"url": "about:blank"})
        return await self.connection.attach(created["targetId"])

    def give_up(self, crashed: Session) -> None:
        """Have `close_crashed` close the tab of a crashed page."""
        self._crashed.add(crashed.target_id)

    async def close_crashed(self) -> None:
        """Close the tabs given up, unless there is no other: without a tab the browser quits."""
        if not self._crashed:
            return
        try:
            tabs = set(await self._tabs())
        except ConnectionClosed:
            raise
        except (CDPError, TimeoutError):
            return  # No reason to fail a call that is about another tab.
        self._crashed &= tabs
        if tabs == self._crashed:
            return
        for tab in self._crashed:
            try:
                await self.connection.send("Target.closeTarget", {"targetId": tab}, timeout=2.0)
            except ConnectionClosed:
                raise
            except (CDPError, TimeoutError):
                # It closed by itself meanwhile, or is tried again the next time.
                pass

    @property
    def running(self) -> bool:
        """Whether the browser can be used: its process lives and the connection is open."""
        return self._process.alive and not self.connection.closed

    @property
    def process_group(self) -> int:
        """The process group the browser and its helpers run in."""
        return self._process.pid

    async def close(self) -> None:
        """Quit the browser and wait until it and its helper processes are gone.

        Whoever calls this meanwhile waits for the same end. A caller that is
        cancelled waits for it too, a few seconds at most: until then the
        profile is in use, and nobody else would see to it.
        """
        if self._closing is None:
            self._closing = asyncio.create_task(self._quit())
        await _to_its_end(self._closing)

    async def _quit(self) -> None:
        asked = False
        try:
            # Quitting from inside lets Chrome write the profile out and mark the
            # exit as clean, so the next start shows no "restore pages" prompt.
            asked = await self._ask_to_quit()
        finally:
            try:
                await self._process.stop(asked_to_quit=asked)
            finally:
                await self.connection.close()

    async def _ask_to_quit(self) -> bool:
        if not self.running:
            return False
        with suppress(CDPError, TimeoutError):
            await self.connection.send("Browser.close", timeout=5.0)
        return True


async def _to_its_end(task: asyncio.Task[None]) -> None:
    """Wait for a task that others may wait for too, and be cancelled only once it is done."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        raise cancelled
    task.result()


def _take_no_core_dumps() -> None:
    """Run in the browser's process before it starts: no core dump of it or its children.

    Chrome reports a crashed page only once the page's process is gone, and
    Linux holds a crashed process for as long as its core dump is taken, which
    a program such as systemd-coredump can make long.
    """
    with suppress(OSError, ValueError):
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        # 1, not 0: with 1 Linux neither writes the file nor hands the dump to a
        # program; with 0 the program still gets it.
        if hard == resource.RLIM_INFINITY or hard >= 1:
            resource.setrlimit(resource.RLIMIT_CORE, (1, hard))


class _Process:
    """The browser's process tree, and its log for as long as it runs."""

    def __init__(self, process: asyncio.subprocess.Process, name: str) -> None:
        assert process.stderr is not None
        self._process = process
        self._name = name
        self._endpoint: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._last_lines: deque[str] = deque(maxlen=8)
        # Chrome logs all the time; unread, the pipe would fill up and block it.
        self._log = asyncio.create_task(self._read_log(process.stderr))
        self._at_exit = partial(_terminate_at_exit, process.pid)
        atexit.register(self._at_exit)

    @classmethod
    async def start(
        cls, executable: Path, arguments: list[str], environment: dict[str, str]
    ) -> _Process:
        try:
            process = await asyncio.create_subprocess_exec(
                executable,
                *arguments,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
                # Its own process group: helpers can be found and stopped as one,
                # and Ctrl+C in the terminal does not cut Chrome off mid-write.
                start_new_session=True,
                preexec_fn=_take_no_core_dumps if sys.platform == "linux" else None,
            )
        except OSError as error:
            raise ChromeError(f"{executable} could not be started: {error}") from error
        return cls(process, executable.name)

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def alive(self) -> bool:
        return self._process.returncode is None

    async def endpoint(self) -> str:
        """The DevTools address, once Chrome has announced it in its log."""
        exited = asyncio.ensure_future(self._process.wait())
        try:
            await asyncio.wait(
                {self._endpoint, exited},
                timeout=_STARTUP_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            exited.cancel()
        if self._endpoint.done():
            return self._endpoint.result()
        if self.alive:
            raise ChromeError(
                f"{self._name} did not open its DevTools port within "
                f"{_STARTUP_SECONDS:g} seconds.{self._last_output()}"
            )
        # The log may still hold the reason; the reader ends when the pipe closes.
        await asyncio.wait({self._log}, timeout=1.0)
        raise ChromeError(
            f"{self._name} exited with status {self._process.returncode} "
            f"before opening its DevTools port.{self._last_output()}"
        )

    async def stop(self, *, asked_to_quit: bool = False) -> None:
        """Wait for the browser to go, pushing harder each time it does not."""
        try:
            # A browser that went away earlier is left alone: by now its process
            # group number may belong to other processes.
            if self.alive:
                await self._end(asked_to_quit)
        finally:
            self._log.cancel()
            atexit.unregister(self._at_exit)

    async def _end(self, asked_to_quit: bool) -> None:
        group = self._process.pid
        try:
            if not (asked_to_quit and await self._exits_within(_QUIT_SECONDS)):
                for signal_number in (signal.SIGTERM, signal.SIGKILL):
                    if not self.alive:
                        break
                    with suppress(ProcessLookupError):
                        self._process.send_signal(signal_number)
                    await self._exits_within(_TERMINATE_SECONDS)
            if not await self._helpers_exit_within(_HELPERS_SECONDS):
                _signal_group(group, signal.SIGKILL)
                await self._helpers_exit_within(_HELPERS_SECONDS)
        except BaseException:
            # Cancelled while waiting: there is no time left to be gentle.
            _signal_group(group, signal.SIGKILL)
            raise

    async def _exits_within(self, seconds: float) -> bool:
        try:
            async with asyncio.timeout(seconds):
                await self._process.wait()
        except TimeoutError:
            return False
        return True

    async def _helpers_exit_within(self, seconds: float) -> bool:
        """Renderers and other helpers follow the browser within moments; none may stay."""
        deadline = asyncio.get_running_loop().time() + seconds
        while _signal_group(self._process.pid, 0):
            if asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    async def _read_log(self, stream: asyncio.StreamReader) -> None:
        while True:
            try:
                raw = await stream.readline()
            except ValueError:
                continue  # A line longer than the reader's buffer; it has been dropped.
            if not raw:
                return
            line = raw.decode(errors="replace").strip()
            if (found := _ENDPOINT.search(line)) and not self._endpoint.done():
                self._endpoint.set_result(found[1])
            elif line:
                self._last_lines.append(line)

    def _last_output(self) -> str:
        if not self._last_lines:
            return ""
        return " Its last output:\n" + "\n".join(self._last_lines)


def _arguments(options: ChromeOptions, profile_dir: Path, port: int) -> list[str]:
    # No --window-size: the first window is sized once Chrome is up (see `Chrome._size_window`).
    arguments = [
        # The identity: cookies, storage and settings live here.
        f"--user-data-dir={profile_dir}",
        # DevTools on a port Adam chooses, which Chrome binds to this machine
        # only. Port 0 and --remote-debugging-pipe both set navigator.webdriver.
        f"--remote-debugging-port={port}",
        # A new profile would otherwise open a welcome page and sign-in prompts.
        "--no-first-run",
        # No "Chrome isn't your default browser" bar across the top of the page.
        "--no-default-browser-check",
    ]
    if options.headless:
        # The full browser without a window, not the separate old headless shell.
        arguments.append("--headless=new")
    if options.proxy:
        arguments.append(f"--proxy-server={_checked_proxy(options.proxy)}")
    if options.locale:
        arguments += _language_arguments(options.locale)
    # Last, so a caller's flag wins over these; then the page to open instead of
    # the new tab page, which would load remote content on every start.
    return [*arguments, *options.extra_args, "about:blank"]


def _language_arguments(locale: str) -> list[str]:
    language = locale.split("-")[0]
    accepted = locale if language == locale else f"{locale},{language}"
    return [
        # The interface and Intl language. Ignored on macOS, where Chrome follows the system.
        f"--lang={locale}",
        # navigator.language(s) and the Accept-Language header, on every platform.
        f"--accept-lang={accepted}",
    ]


def _checked_proxy(proxy: str) -> str:
    if "@" in proxy:
        raise ChromeError(
            "A proxy that needs a user name and password is not supported yet: "
            "Chrome takes no proxy credentials on its command line."
        )
    try:
        parts = urlsplit(proxy)
        valid = parts.scheme in _PROXY_SCHEMES and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        raise ChromeError(
            f"The proxy must look like http://host:port or socks5://host:port, not {proxy!r}."
        )
    return proxy


def _environment(options: ChromeOptions, profile_dir: Path) -> dict[str, str]:
    environment = dict(os.environ)
    if sys.platform == "linux":
        # Chrome finds Adam's xdg-settings before the system's (see `_drop_app_links`).
        path = environment.get("PATH", os.defpath)
        environment["PATH"] = f"{_programs_folder(profile_dir)}{os.pathsep}{path}"
    if options.timezone:
        try:
            zoneinfo.ZoneInfo(options.timezone)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            # Chrome would silently fall back to UTC.
            raise ChromeError(
                f"{options.timezone!r} is not a known time zone. "
                "Use an IANA name such as America/New_York."
            ) from None
        environment["TZ"] = options.timezone
    return environment


def _prepare_profile(profile_dir: Path, *, behind_proxy: bool) -> None:
    try:
        profile_dir.mkdir(parents=True, exist_ok=True)
        _refuse_profile_in_use(profile_dir)
        if behind_proxy:
            _keep_webrtc_behind_proxy(profile_dir)
        if sys.platform == "linux":
            _drop_app_links(_programs_folder(profile_dir), os.environ.get("PATH", os.defpath))
    except OSError as error:
        raise ChromeError(f"The profile {profile_dir} cannot be used: {error}") from error


def _refuse_profile_in_use(profile_dir: Path) -> None:
    """Fail now if a browser already runs on this profile.

    A second Chrome on a profile either hands its job to the first and exits,
    or aborts; neither gives Adam a browser. Chrome marks a profile in use with a
    socket it listens on. The lock file next to it can be stale after a crash,
    so only a socket that answers counts.
    """
    try:
        address = os.readlink(profile_dir / "SingletonSocket")
    except OSError:
        return
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2.0)
        try:
            probe.connect(str(profile_dir / address))
        except OSError:
            return
    raise ChromeError(
        f"The profile {profile_dir} is in use by another running browser"
        f"{_lock_owner(profile_dir)}. Close that browser first, or use a different "
        "profile directory."
    )


def _lock_owner(profile_dir: Path) -> str:
    try:
        host, _, pid = os.readlink(profile_dir / "SingletonLock").rpartition("-")
    except OSError:
        return ""
    return f" (process {pid} on {host})"


def _keep_webrtc_behind_proxy(profile_dir: Path) -> None:
    """Stop WebRTC from sending UDP around the proxy, which would show the real address.

    Chrome takes this only from the profile's preferences or from enterprise
    policy: its `--force-webrtc-ip-handling-policy` flag is overridden by the
    preference (Chrome 158).
    """
    path = profile_dir / "Default" / "Preferences"
    preferences: dict[str, Any]
    try:
        preferences = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        preferences = {}
    except ValueError as error:
        raise ChromeError(
            f"{path} is not valid JSON, so WebRTC cannot be kept behind the proxy: {error}"
        ) from error
    webrtc: dict[str, Any] = preferences.setdefault("webrtc", {})
    if webrtc.get("ip_handling_policy") == "disable_non_proxied_udp":
        return
    webrtc["ip_handling_policy"] = "disable_non_proxied_udp"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(preferences, separators=(",", ":")), encoding="utf-8")


_SCHEME_HANDLER_ANSWER = """#!/bin/sh
# Written by Adam each time it starts the browser on this profile.
# Chrome asks this whether it is itself the program for a link's scheme;
# yes makes it drop the link instead of offering to open another program.
if [ "$1" = check ] && [ "$2" = default-url-scheme-handler ]; then
  echo yes
  exit 0
fi
PATH={path}
export PATH
exec xdg-settings "$@"
"""


def _programs_folder(profile_dir: Path) -> Path:
    """Where the programs Chrome is to find first on its PATH are kept."""
    return profile_dir / "adam-bin"


def _drop_app_links(folder: Path, path: str) -> None:
    """Make Chrome on Linux drop links to other programs (slack:, zoommtg:) without asking.

    For such a link Chrome on Linux asks "Open xdg-open?" in a dialog that
    blocks the tab's input, from DevTools too, and that nothing can close
    (Chromium 158). Before it asks, it runs `xdg-settings check
    default-url-scheme-handler SCHEME` and drops the link on a yes: the
    xdg-settings in `folder` answers yes to that question alone and hands every
    other to the system's, found on `path`. `mailto:` links are dropped too,
    where Chrome would start the mail program.
    """
    script = folder / "xdg-settings"
    text = _SCHEME_HANDLER_ANSWER.replace("{path}", shlex.quote(path))
    folder.mkdir(exist_ok=True)
    with suppress(FileNotFoundError):
        if script.read_text(encoding="utf-8") == text:
            return
    script.write_text(text, encoding="utf-8")
    script.chmod(0o755)


async def _connect(url: str) -> Connection:
    try:
        return await cdp.connect(url)
    except Exception as error:
        raise ChromeError(
            f"Chrome started, but its DevTools port at {url} could not be reached: {error}"
        ) from error


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _signal_group(group: int, signal_number: int) -> bool:
    """Signal the browser and its helpers; False when none of them is left."""
    try:
        os.killpg(group, signal_number)
    except ProcessLookupError:
        return False
    except PermissionError:
        # What macOS answers when only processes that have already exited remain.
        return False
    return True


def _terminate_at_exit(pid: int) -> None:
    """For an interpreter that ends without `close()`: do not leave a browser behind."""
    with suppress(OSError):
        # Only while it is still a running child of this process: once it has
        # gone, its process number can belong to something else.
        if os.waitpid(pid, os.WNOHANG) == (0, 0):
            os.kill(pid, signal.SIGTERM)


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _installed_browsers() -> list[Path]:
    if sys.platform == "darwin":
        bundles = (
            "Google Chrome.app/Contents/MacOS/Google Chrome",
            "Chromium.app/Contents/MacOS/Chromium",
        )
        folders = (Path("/Applications"), Path.home() / "Applications")
        return [folder / bundle for bundle in bundles for folder in folders]
    names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
    return [Path(found) for name in names if (found := shutil.which(name))]
