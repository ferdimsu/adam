"""Browser profiles: one folder, and one running browser, per identity.

A profile holds an identity's cookies, logins and settings; two profiles share
nothing. Where the operator has set up a pool of proxies, each profile is bound
to one of them for good, and a profile that cannot have a proxy while others do
does not start at all: it must never go out from this machine's own address.
Profiles are created here and never deleted here, which is the operator's call.
"""

from __future__ import annotations

import asyncio
import functools
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ..proxies import Proxies, Proxy, ProxyError
from .browser import MAIN_TAB, ChromeBrowser
from .forward import Forwarder
from .launcher import ChromeOptions
from .page import Page

# Also what a tab may be called.
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
NAME_RULE = "1 to 32 lower-case letters, digits or hyphens, not starting with a hyphen"


class ProfileError(Exception):
    """A profile cannot be created or used as asked."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Profiles:
    """The profiles in one folder, and the browsers running on them."""

    def __init__(
        self,
        folder: Path,
        options: Callable[[Path], ChromeOptions],
        *,
        default: str = "default",
        human_speed: float = 1.0,
        max_tabs: int | None = 8,
        max_profiles: int = 10,
        max_running: int = 3,
        proxies: Proxies | None = None,
    ) -> None:
        self.folder = folder
        self.default = default
        self._options = options
        self._proxies = proxies
        # The forwarder of each profile whose proxy needs a login.
        self._forwarders: dict[str, Forwarder] = {}
        self._human_speed = human_speed
        self._max_tabs = max_tabs
        self._max_profiles = max_profiles
        self._max_running = max_running
        self._browsers: dict[str, ChromeBrowser] = {}
        # Two callers must not start the browser that goes over the limit.
        self._starting = asyncio.Lock()
        # Told the profile and the name of each tab a page opened, once it is taken up.
        self.on_opened: Callable[[str, str], None] | None = None

    @property
    def names(self) -> list[str]:
        """Every profile that exists, the default one first."""
        found: set[str] = set()
        if self.folder.is_dir():
            found = {
                entry.name
                for entry in self.folder.iterdir()
                if entry.is_dir() and not entry.is_symlink() and NAME.fullmatch(entry.name)
            }
        return [self.default, *sorted(found - {self.default})]

    @property
    def running(self) -> dict[str, ChromeBrowser]:
        return {name: browser for name, browser in self._browsers.items() if browser.is_open}

    def create(self, name: object) -> None:
        """Make a new, empty profile."""
        # The name comes straight from the agent's JSON, so it may not be a string.
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ProfileError("INVALID_NAME", f"A profile name is {NAME_RULE}.")
        names = self.names
        if name in names:
            raise ProfileError("PROFILE_EXISTS", f"There already is a profile named {name!r}.")
        if len(names) >= self._max_profiles:
            raise ProfileError(
                "TOO_MANY_PROFILES",
                f"{len(names)} profiles exist, which is the most allowed: {', '.join(names)}. "
                "Only your operator can remove one.",
            )
        # The default profile is never created, so it takes its proxy here,
        # before another profile can take the last one.
        self._bind(self.default)
        self._bind(name)
        (self.folder / name).mkdir(parents=True)

    def proxy_name(self, name: str) -> str | None:
        """What the proxy a profile is bound to is called; None if it has none."""
        if self._proxies is None:
            return None
        try:
            return self._proxies.assignments().get(name)
        except ProxyError:
            return None

    def browser(self, name: str | None = None) -> ChromeBrowser:
        """The browser of a profile, not started yet if it was never used."""
        name = self.default if name is None else name
        if name not in self._browsers:
            if name not in self.names:
                raise ProfileError(
                    "UNKNOWN_PROFILE",
                    f"There is no profile named {name!r}. The profiles are: "
                    f"{', '.join(self.names)}.",
                )
            self._browsers[name] = ChromeBrowser(
                self._options(self.folder / name),
                human_speed=self._human_speed,
                max_tabs=self._max_tabs,
                on_opened=functools.partial(self._opened, name),
            )
        return self._browsers[name]

    async def page(self, profile: str | None = None, tab: str = MAIN_TAB) -> Page:
        """The page of a tab in a profile's browser, starting the browser when needed."""
        browser = self.browser(profile)
        if browser.is_open:
            return await browser.page(tab)
        async with self._starting:
            running = self.running
            if not browser.is_open and len(running) >= self._max_running:
                raise ProfileError(
                    "TOO_MANY_BROWSERS",
                    f"{len(running)} profiles have a browser running, which is the most "
                    f"allowed at once: {', '.join(sorted(running))}. Close the tabs of one "
                    "you no longer need.",
                )
            if not browser.is_open:
                await self._route(self.default if profile is None else profile, browser)
            return await browser.page(tab)

    def _opened(self, profile: str, tab: str) -> None:
        if self.on_opened is not None:
            self.on_opened(profile, tab)

    async def close(self) -> None:
        """Quit every browser."""
        browsers, self._browsers = self._browsers, {}
        await asyncio.gather(*(browser.close() for browser in browsers.values()))
        forwarders, self._forwarders = self._forwarders, {}
        await asyncio.gather(*(forwarder.close() for forwarder in forwarders.values()))

    def _bind(self, name: str) -> Proxy | None:
        """The proxy a profile goes out through, giving it a free one if it has none.

        None when no proxies are set up at all: every profile then goes out
        the one way the configuration says.
        """
        if self._proxies is None:
            return None
        try:
            return self._proxies.assign(name)
        except ProxyError as problem:
            if problem.code != "NO_FREE_PROXY":
                raise ProfileError(
                    "PROXY_FAILED",
                    f"The proxy of the profile {name!r} cannot be used: {problem} Only your "
                    "operator can fix this.",
                ) from None
        try:
            taken = sorted(self._proxies.assignments())
        except ProxyError:
            taken = []
        raise ProfileError(
            "NO_FREE_PROXY",
            f"Every profile goes out through a proxy of its own, and there is none left for "
            f"{name!r}: the {len(taken)} there are belong to the profiles "
            f"{', '.join(taken)}. Only your operator can add proxies.",
        )

    async def _route(self, name: str, browser: ChromeBrowser) -> None:
        """Point a browser that is about to start at its profile's proxy.

        Chrome cannot be given a proxy's user name and password, so a proxy
        that needs them is reached through a forwarder on this machine, which
        logs in for it.
        """
        options = self._options(self.folder / name)
        proxy = self._bind(name)
        forwarder = self._forwarders.pop(name, None)
        if proxy is not None and proxy.needs_login:
            if forwarder is None or forwarder.upstream != proxy or not forwarder.running:
                if forwarder is not None:
                    await forwarder.close()
                forwarder = Forwarder(proxy)
                try:
                    await forwarder.start()
                except OSError as problem:
                    raise ProfileError(
                        "PROXY_FAILED",
                        f"The way to the proxy of the profile {name!r} could not be set up: "
                        f"{problem}.",
                    ) from None
            self._forwarders[name] = forwarder
            options = replace(options, proxy=forwarder.address)
        else:
            if forwarder is not None:
                await forwarder.close()
            if proxy is not None:
                options = replace(options, proxy=proxy.address)
        browser.options = options
