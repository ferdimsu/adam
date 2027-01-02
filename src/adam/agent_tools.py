"""The tools the agent gets: the browser, and asking a person for help.

Tabs have names, so that several agents can each work in their own at the same time; a tab
belongs to a profile, the browser of one identity. Accounts' secrets are typed by name and never
shown (see `vault`). While a person has a tab, the browser tools refuse it, so the agent never
drives a page under their hands. The agent is never told the desk's handoff id, which is the
credential in the person's link: it gets the request's reference instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncGenerator, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeIs, cast

from .chrome.browser import MAIN_TAB, ChromeBrowser, TabClosed, TabLimit
from .chrome.cdp import CDPError
from .chrome.launcher import ChromeError, memory_of_groups
from .chrome.page import Page, PageError
from .chrome.profiles import NAME, NAME_RULE, ProfileError, Profiles
from .chrome.runner import Refused, Runner
from .chrome.steps import STEP_GUIDE, STEPS_SCHEMA, StepError, parse_steps
from .handoff import KINDS, Desk, Handoff, HandoffError
from .handoff.watch import Watched
from .outbox import Outbox
from .tools import Image, Tool, Toolbox, ToolError, ToolResult, parameters
from .vault import (
    CHARACTERS,
    FIELD_RULE,
    GENERATED_LENGTH,
    GENERATED_MAX_LENGTH,
    GENERATED_MIN_LENGTH,
    REFERENCE_PATTERN,
    SYMBOLS,
    Vault,
    VaultError,
)
from .vault import NAME_RULE as VAULT_NAME_RULE

_log = logging.getLogger(__name__)

# Claude Code gives up on a request to an HTTP MCP server that has not begun
# to answer within 60 seconds, unless the operator raises that limit
# (Claude Code's documentation, "Time limits on MCP tool calls").
# A call that waits for a person returns well before that and is resumed.
WAIT_SECONDS = 45.0
DOWNLOADS = "downloads"

_OPEN = ("waiting", "active")
_RESTART_NOTICE = (
    "The browser was restarted since your last call in this tab: the page you had open "
    "is gone, and so are logins that lasted only as long as the browser. Check where "
    "you are before you go on."
)
_OUTCOMES = {
    "done": "The person finished.",
    "failed": "The person could not do it; their note may say why.",
    "expired": "Nobody finished the request before it expired.",
    "cancelled": "The request was withdrawn, for example because the daemon stopped.",
}
_BROWSER_BACK = (
    " The tab is yours again; the page may have changed, so take a snapshot first."
)
_TAB_PARAMETER = {
    "type": "string",
    "description": f'The tab to use, by a name you choose (default "{MAIN_TAB}"; {NAME_RULE}). '
    "A tab is opened the first time its name is used and keeps its page between calls. "
    "A window or tab that a page opens is a tab too, named in the result of the step "
    "that opened it. Work that runs at the same time needs a tab each: tell every "
    "subagent which tab name is its own.",
}
_PROFILE_PARAMETER = {
    "type": "string",
    "description": "The profile whose browser to use; leave it out for the default one. "
    "A profile is one identity: its tabs share cookies and logins, and other profiles "
    "see none of them.",
}

_LOGIN_PARAMETER = {
    "type": "string",
    "description": "The user name or address you log in with; it is not secret.",
}
_ABOUT_PARAMETER = {
    "type": "string",
    "description": "One line on what the account is for.",
}

_RUN_DESCRIPTION = (
    "Run a list of steps in one browser tab and get back what each step did, where the "
    "page ended up, and any screenshots as images. Tabs stay open between calls and "
    "between your sessions, so the open page, cookies and logins carry over. Calls on "
    "different tabs run at the same time; calls on one tab run one after the other.\n\n"
    + STEP_GUIDE
)
_CLOSE_DESCRIPTION = (
    "Close one tab. Its page is gone; cookies and logins saved in the profile remain. "
    "Closing a profile's last tab quits that profile's browser, which frees its memory. "
    "Close tabs you no longer need: the number of open tabs is limited."
)
_TABS_DESCRIPTION = (
    "List the browser profiles and the tabs open in each, with every tab's address and "
    "title and whether a person has it right now. A tab that a page opened, such as a "
    "sign-in window, says which tab that page is in (opened_by). idle_minutes is how long "
    "ago a tool or a person last used the tab. The profile's browser takes roughly memory_mb "
    "megabytes or more, all its tabs together, where that is known. Listing does not touch the pages. "
    "Close only tabs whose work you know is finished: one that looks idle may belong to a "
    "subagent, hold a login or a form, or run a script you left in it. Do not close a "
    "profile's last tab only to save memory: that can end its logins."
)
_CREATE_PROFILE_DESCRIPTION = (
    "Create a new, empty browser profile, with its own cookies and logins, to keep one "
    "set of accounts apart from another. Where your operator has set up proxies, it "
    "also goes out through a proxy of its own, always the same one; there can then be "
    "only as many profiles as there are proxies. Note in the wiki what each profile is for. "
    "You cannot delete a profile; only your operator can."
)
_ACCOUNTS_DESCRIPTION = (
    "List the accounts you have: for each, what it is, its login name, the sites it "
    "belongs to, the names of its secrets, such as github.password, and whether your "
    "operator or you made it. You never see a secret's value. To use one, give its name "
    "as \"secret\" in a type step: it is typed for you, and only into a page of one of the "
    "account's sites. Look here before you ask a person to log in or for a password."
)
_CREATE_ACCOUNT_DESCRIPTION = (
    "Create an account of your own, for a site you sign up to: a name for it, the sites "
    "it belongs to, and if you know them its login name and a line on what it is for. "
    "Then have its password made with secrets_generate. Its secrets are only ever typed "
    "into its sites and their subdomains, and nobody but your operator can change the "
    "sites later, so name the host names the service signs you in on, such as "
    "example.com or accounts.example.com, never a broader one such as com. A name that "
    "is taken is refused. You cannot delete an account; your operator can."
)
_CHANGE_ACCOUNT_DESCRIPTION = (
    "Change the login name or the description of an account you created, for example "
    "once the site has given you a user name. The sites of an account, and anything of "
    "an account your operator set up, only your operator can change: tell them."
)
_GENERATE_DESCRIPTION = (
    "Have a new random secret made and stored, such as the password a site asks you to "
    "choose when you sign up or when it makes you change one. You are told its name, "
    "never its value: type it by name, "
    '{"do": "type", "selector": "#password", "secret": "example.password"}, into the '
    "password field and into the field that asks for it again. It works on any account "
    "accounts_list shows. A secret that exists is never replaced: give the new one "
    "another name, such as example.password_2, so that a form asking for the old and the "
    "new password can be given both, and note in the wiki which one is current. Choose "
    "the length and characters the site's rules allow."
)
_NOT_ALLOWED_TO_ADD = (
    "Only your operator can add accounts and secrets here. Ask them for the account you "
    "need. Where a site asks you to choose a password, a person has to choose and enter "
    "it: ask with human_request."
)
_NOT_ALLOWED_TO_KEEP = (
    "Only your operator can add secrets here, so this value cannot be kept. Ask them to "
    "store it in the vault with `adam account set`, and do not write it down yourself."
)
_REQUEST_DESCRIPTION = (
    "Ask a person to help with a step you cannot do yourself after trying. Try to get "
    "past obstacles on your own first: click through simple challenges, dismiss popups, "
    "retry a different way. Only call this when you are genuinely stuck. With use_browser "
    "(the default) they take over one tab's page from their own device, so first bring "
    "that page to the step you cannot do. Waits about 45 seconds; if the person has not "
    'finished by then, returns status "waiting" with an id: call human_wait with that id '
    "to keep waiting. Otherwise returns status done, failed, expired or cancelled, the "
    "person's note, and with a browser the page's url and title. While a person has a "
    "tab, browser tools on that tab, and on windows it opened or was opened from, fail with "
    "HUMAN_IN_CONTROL; other tabs go on."
)
_WAIT_DESCRIPTION = (
    "Keep waiting for a person to finish a request that human_request or human_wait "
    'returned as "waiting". Answers like human_request: waiting again, or the outcome.'
)


# A tab is known by its profile and its own name.
_Key = tuple[str, str]
# How many of the tabs the agent worked in last are remembered for the watch,
# to go back to when the newest closes.
_RECENT_TABS = 32


@dataclass(frozen=True)
class _Request:
    handoff_id: str
    # The page handed over and its tab, or None for a request that needs no browser.
    page: Page | None
    key: _Key | None
    # The pages whose dialogs and new windows are left to the person: that one,
    # and those of the windows it had opened.
    pages: tuple[Page, ...] = ()


@dataclass
class _TabState:
    """What the tools keep about one tab."""

    # One tab, one action at a time: agents may send calls in parallel.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # The request whose person has the tab right now.
    holder: str | None = None
    # Set when a person gives the page back: they may have left a tab in front of it.
    behind_other_tabs: bool = False
    # The start of the browser this tab's caller last heard from.
    seen_generation: int = 0
    # When the agent or a person last used it, by the monotonic clock.
    used_at: float = field(default_factory=time.monotonic)
    # Whether it was closed since, and how many calls have its lock or wait for it.
    closed: bool = False
    callers: int = 0


class AgentTools:
    """The agent's tools on the browser profiles and one handoff desk."""

    def __init__(
        self,
        profiles: Profiles,
        desk: Desk,
        workspace: Path | None,
        *,
        allow_evaluate: bool = True,
        handoff_timeout_s: float = 900.0,
        wait_seconds: float = WAIT_SECONDS,
        vault: Vault | None = None,
        vault_writes: bool = True,
    ) -> None:
        self.profiles = profiles
        self.desk = desk
        self._vault = vault
        # Whether the agent may add accounts and secrets to the vault.
        self._vault_writes = vault_writes
        # Images reach the model as pictures it cannot write to disk itself,
        # so the tools save files in its working directory for it.
        self._workspace = workspace.resolve() if workspace is not None else None
        # Pages are given copies of workspace files, never the files themselves.
        self._outbox = Outbox(self._workspace) if self._workspace is not None else None
        self._allow_evaluate = allow_evaluate
        self._handoff_timeout_s = handoff_timeout_s
        self._wait_seconds = wait_seconds
        self._tabs: dict[_Key, _TabState] = {}
        # Per profile, the start of its browser that downloads were set up for.
        self._prepared: dict[str, int] = {}
        self._requests: dict[str, _Request] = {}
        # The tabs the agent worked in, and those pages opened, the newest last.
        self._recent: list[_Key] = []
        profiles.on_opened = self._worked_in
        desk.on_ended = self._person_finished
        self._toolbox = Toolbox(
            [
                Tool(
                    "browser_run",
                    _RUN_DESCRIPTION,
                    parameters(
                        {
                            "steps": STEPS_SCHEMA,
                            "tab": _TAB_PARAMETER,
                            "profile": _PROFILE_PARAMETER,
                            "save_files_to": {
                                "type": "string",
                                "description": "A folder inside your workspace, relative to "
                                "it. Screenshots are also saved there as PNG files. Without "
                                "it you only see them.",
                            },
                        },
                        required=["steps"],
                    ),
                    self._run,
                ),
                Tool(
                    "browser_close",
                    _CLOSE_DESCRIPTION,
                    parameters({"tab": _TAB_PARAMETER, "profile": _PROFILE_PARAMETER}),
                    self._close,
                ),
                Tool("browser_tabs", _TABS_DESCRIPTION, parameters({}), self._list),
                Tool(
                    "browser_create_profile",
                    _CREATE_PROFILE_DESCRIPTION,
                    parameters(
                        {
                            "name": {
                                "type": "string",
                                "description": f"What to call it: {NAME_RULE}.",
                            }
                        },
                        required=["name"],
                    ),
                    self._create_profile,
                ),
                Tool("accounts_list", _ACCOUNTS_DESCRIPTION, parameters({}), self._accounts),
                Tool(
                    "accounts_create",
                    _CREATE_ACCOUNT_DESCRIPTION,
                    parameters(
                        {
                            "name": {
                                "type": "string",
                                "description": f"What to call the account, such as "
                                f"example: {VAULT_NAME_RULE}. Its secrets are named after "
                                "it, as example.password.",
                            },
                            "sites": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                                "description": "The host names its secrets may be typed "
                                "into, such as example.com; each covers its subdomains.",
                            },
                            "login": _LOGIN_PARAMETER,
                            "about": _ABOUT_PARAMETER,
                        },
                        required=["name", "sites"],
                    ),
                    self._create_account,
                ),
                Tool(
                    "accounts_change",
                    _CHANGE_ACCOUNT_DESCRIPTION,
                    parameters(
                        {
                            "name": {
                                "type": "string",
                                "description": "The account, as accounts_list names it.",
                            },
                            "login": _LOGIN_PARAMETER,
                            "about": _ABOUT_PARAMETER,
                        },
                        required=["name"],
                    ),
                    self._change_account,
                ),
                Tool(
                    "secrets_generate",
                    _GENERATE_DESCRIPTION,
                    parameters(
                        {
                            "secret": {
                                "type": "string",
                                "pattern": REFERENCE_PATTERN,
                                "description": "The new secret's name, as account.secret, "
                                f"such as example.password; the secret is {FIELD_RULE}.",
                            },
                            "length": {
                                "type": "integer",
                                "minimum": GENERATED_MIN_LENGTH,
                                "maximum": GENERATED_MAX_LENGTH,
                                "description": f"How many characters. Default "
                                f"{GENERATED_LENGTH}.",
                            },
                            "characters": {
                                "type": "string",
                                "enum": list(CHARACTERS),
                                "description": "letters_digits: upper- and lower-case "
                                "letters and digits. letters_digits_symbols (the default): "
                                f"also the symbols {SYMBOLS}. At least one of each kind is "
                                "in it.",
                            },
                        },
                        required=["secret"],
                    ),
                    self._generate,
                ),
                Tool(
                    "human_request",
                    _REQUEST_DESCRIPTION,
                    parameters(
                        {
                            "kind": {
                                "type": "string",
                                "enum": list(KINDS),
                                "description": "authenticate: log in. captcha: a "
                                "challenge you tried and cannot get past. identify: an "
                                "identity check or document. "
                                "approve: yes or no, for example to a purchase (done means "
                                "approved, failed declined). decide: answer a question "
                                "(the answer is in note). other: anything else.",
                            },
                            "instructions": {
                                "type": "string",
                                "description": "Exactly what the person must do: the site, "
                                "the account, what to enter or choose, and when to press "
                                "Done. They read it next to the live page.",
                            },
                            "use_browser": {
                                "type": "boolean",
                                "description": "Hand over a tab's current page. "
                                "Default true; false for approve or decide without a page.",
                            },
                            "tab": _TAB_PARAMETER,
                            "profile": _PROFILE_PARAMETER,
                        },
                        required=["kind", "instructions"],
                    ),
                    self._request,
                ),
                Tool(
                    "human_wait",
                    _WAIT_DESCRIPTION,
                    parameters(
                        {
                            "id": {
                                "type": "string",
                                "description": "The id human_request returned.",
                            }
                        },
                        required=["id"],
                    ),
                    self._wait,
                ),
            ]
        )

    @property
    def tools(self) -> list[Tool]:
        return self._toolbox.tools

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        return self._without_secrets(await self._toolbox.call(name, arguments))

    @property
    def browser(self) -> ChromeBrowser:
        """The default profile's browser."""
        return self.profiles.browser()

    def watched(self) -> Watched | None:
        """The page the agent is working on; None where none of the tabs it used is open.

        That is the tab it acted in last, or one a page opened since then,
        such as a sign-in window, until it closes; then the one before it.
        No browser is started and no tab opened to answer.
        """
        running = self.profiles.running
        for profile, tab in reversed(self._recent):
            browser = running.get(profile)
            page = browser.tabs.get(tab) if browser is not None else None
            if page is not None:
                session = page.session
                return Watched(session.connection, session.target_id, profile, tab)
        return None

    def _worked_in(self, profile: str, tab: str) -> None:
        key = (profile, tab)
        if key in self._recent:
            self._recent.remove(key)
        self._recent.append(key)
        del self._recent[:-_RECENT_TABS]
        state = self._state(key)
        state.used_at, state.closed = time.monotonic(), False
        self._forget_unused()

    def _forget_unused(self) -> None:
        """Forget tabs that pages opened and that closed again before any call used them."""
        running = self.profiles.running
        for (profile, tab), state in tuple(self._tabs.items()):
            used = state.callers or state.holder is not None or state.seen_generation
            if not used and (profile not in running or tab not in running[profile].tabs):
                del self._tabs[profile, tab]

    async def close(self) -> None:
        """Withdraw every open request, then quit every browser."""
        try:
            await self.desk.close()
        finally:
            for state in self._tabs.values():
                if state.holder is not None:
                    self._release(state.holder)
            try:
                await self.profiles.close()
            finally:
                if self._outbox is not None:
                    self._outbox.close()

    # The browser.

    async def _run(
        self, steps: Any, tab: Any = None, profile: Any = None, save_files_to: Any = None
    ) -> ToolResult:
        key = self._key(profile, tab)
        self._refuse_if_held(key)
        try:
            parsed = parse_steps(steps)
        except StepError as problem:
            raise ToolError("INVALID_STEPS", str(problem)) from None
        if save_files_to is not None and not isinstance(save_files_to, str):
            raise ToolError("INVALID_ARGUMENTS", "save_files_to must be a folder name.")
        folder = self._workspace_folder(save_files_to) if save_files_to is not None else None
        async with self._holding(key) as state:
            self._refuse_if_held(key)
            page = await self._page(key)
            opener = self._browser(key[0]).opened_by(key[1])
            save: Callable[[str, bytes], str] | None = (
                (lambda name, data: self._save(folder, name, data)) if folder else None
            )
            files = self._outbox.take if self._outbox is not None else None
            secrets: Callable[[str, str], str] | None = (
                (lambda name, host: self._secret(key, name, host)) if self._vault else None
            )
            gone = self._closed_note(key, opener) if opener is not None else None
            runner = Runner(
                page,
                allow_evaluate=self._allow_evaluate,
                save=save,
                files=files,
                secrets=secrets,
                gone=gone,
                keep=lambda name, host, value: self._keep(key, name, host, value),
            )
            try:
                result = await runner.run(parsed)
            finally:
                state.used_at = time.monotonic()
            data = result.data
            if gone is not None and page.session.closed:
                data = {**data, "tab_closed": gone}
            images = tuple(Image(data, mime) for data, mime in result.images)
            return self._with_restart_notice(key, ToolResult(data, images))

    def _closed_note(self, key: _Key, opener: str, *, restarted: bool = False) -> str:
        """What to do once a tab that a page opened has closed: carry on in its opener."""
        profile, tab = key
        note = f'The tab "{tab}" was a window that the page in "{opener}" opened'
        if restarted:
            note += ", and the browser was restarted since, which closed it. "
        else:
            note += (
                ", and it has closed: windows such as sign-ins close themselves when they "
                "are done. "
            )
        if opener in self._browser(profile).tabs:
            return note + (
                f'Carry on in "{opener}": pass "tab": "{opener}", and take a snapshot first, '
                "since its page may have changed."
            )
        return note + (
            f'"{opener}" is closed as well; browser_tabs lists the tabs that are open.'
        )

    def _secret(self, key: _Key, name: str, host: str) -> str:
        """The value of a stored secret, for typing into a page of `host` in one tab."""
        assert self._vault is not None
        try:
            value = self._vault.reveal(name, host)
        except VaultError as problem:
            _log.warning("Secret %s refused on %s: %s", name, host or "no site", problem.code)
            raise Refused(problem.code, str(problem)) from None
        _log.info("Secret %s typed on %s (profile %s, tab %s).", name, host, *key)
        return value

    def _keep(self, key: _Key, name: str, host: str, value: str) -> int:
        """Store what an element of a page of `host` holds as the new secret `name`."""
        if self._vault is None or not self._vault_writes:
            raise Refused("NOT_ALLOWED", _NOT_ALLOWED_TO_KEEP)
        try:
            length = self._vault.agent_keep(name, value, host)
        except VaultError as problem:
            _log.warning("Secret %s not kept from %s: %s", name, host or "no site", problem.code)
            raise Refused(problem.code, str(problem)) from None
        _log.info("Secret %s kept from %s (profile %s, tab %s).", name, host, *key)
        return length

    async def _accounts(self) -> ToolResult:
        if self._vault is None:
            return ToolResult({"accounts": []})
        try:
            accounts = [account.public() for account in self._vault.accounts()]
        except VaultError as problem:
            raise ToolError(problem.code, str(problem)) from None
        return ToolResult({"accounts": accounts})

    async def _create_account(
        self, name: Any, sites: Any, login: Any = "", about: Any = ""
    ) -> ToolResult:
        vault = self._writable_vault()
        if not isinstance(name, str):
            raise ToolError("INVALID_ARGUMENTS", f"name is {VAULT_NAME_RULE}.")
        if not _texts(sites) or not sites:
            raise ToolError(
                "INVALID_ARGUMENTS", "sites is a list of host names, such as example.com."
            )
        if not isinstance(login, str) or not isinstance(about, str):
            raise ToolError("INVALID_ARGUMENTS", "login and about are text.")
        try:
            account = vault.agent_create(name, sites, login.strip(), about.strip())
        except VaultError as problem:
            raise ToolError(problem.code, str(problem)) from None
        _log.info("The agent created the account %s for %s.", name, ", ".join(account.sites))
        return ToolResult(
            {
                "created": account.public(),
                "message": f"Have its password made with secrets_generate, as {name}.password, "
                "and type it by name. Note in the wiki what the account is and which profile "
                "it lives in. Its sites cannot be changed by you.",
            }
        )

    async def _change_account(self, name: Any, login: Any = None, about: Any = None) -> ToolResult:
        vault = self._writable_vault()
        if not isinstance(name, str):
            raise ToolError("INVALID_ARGUMENTS", "name is the account, as accounts_list names it.")
        if login is None and about is None:
            raise ToolError("INVALID_ARGUMENTS", "Give login, about, or both.")
        for text in (login, about):
            if text is not None and not isinstance(text, str):
                raise ToolError("INVALID_ARGUMENTS", "login and about are text.")
        try:
            account = vault.agent_change(
                name,
                login=login.strip() if isinstance(login, str) else None,
                about=about.strip() if isinstance(about, str) else None,
            )
        except VaultError as problem:
            raise ToolError(problem.code, str(problem)) from None
        _log.info("The agent changed the account %s.", name)
        return ToolResult({"changed": account.public()})

    async def _generate(
        self, secret: Any, length: Any = GENERATED_LENGTH, characters: Any = None
    ) -> ToolResult:
        vault = self._writable_vault()
        if not isinstance(secret, str):
            raise ToolError("INVALID_ARGUMENTS", "secret is a name such as example.password.")
        if not isinstance(length, int) or isinstance(length, bool):
            raise ToolError("INVALID_ARGUMENTS", "length is a whole number of characters.")
        characters = "letters_digits_symbols" if characters is None else characters
        if not isinstance(characters, str):
            raise ToolError("INVALID_ARGUMENTS", f"characters is one of {', '.join(CHARACTERS)}.")
        try:
            vault.agent_generate(secret, length=length, characters=characters)
        except VaultError as problem:
            raise ToolError(problem.code, str(problem)) from None
        _log.info("The agent had the secret %s generated.", secret)
        return ToolResult(
            {
                "secret": secret,
                "length": length,
                "characters": characters,
                "message": f"Type it by name: {{\"do\": \"type\", \"selector\": ..., \"secret\": "
                f"\"{secret}\"}}, also into a field that asks for it again. It is only typed "
                "into the account's own sites. Note in the wiki that it is the current one; "
                "never try to find out its value.",
            }
        )

    def _writable_vault(self) -> Vault:
        """The vault, if the agent may add to it."""
        if self._vault is None or not self._vault_writes:
            raise ToolError("NOT_ALLOWED", _NOT_ALLOWED_TO_ADD)
        return self._vault

    def _without_secrets(self, result: ToolResult) -> ToolResult:
        """A tool's answer with any secret's value that came back in it replaced by its name."""
        if self._vault is None:
            return result
        try:
            data, text = self._vault.scrub(result.data), self._vault.scrub(result.text)
        except VaultError as problem:
            # Nothing can be checked against a vault that cannot be read, and
            # nothing was typed from it either.
            _log.warning("The vault could not be read to check an answer: %s", problem)
            return result
        return ToolResult(data, result.images, text)

    async def _close(self, tab: Any = None, profile: Any = None) -> ToolResult:
        key = self._key(profile, tab)
        self._refuse_if_held(key)
        browser = self._browser(key[0])
        async with self._holding(key) as state:
            self._refuse_if_held(key)
            closed = await browser.close_tab(key[1])
            state.behind_other_tabs, state.seen_generation = False, 0
            state.closed = True
        return ToolResult(
            {"closed": closed, "profile": key[0], "tab": key[1], "browser_running": browser.is_open}
        )

    async def _list(self) -> ToolResult:
        browsers = list(self.profiles.running.values())
        addresses: dict[Page, dict[str, str]] = {}
        for found in await asyncio.gather(*(browser.addresses() for browser in browsers)):
            addresses |= found
        groups = {browser.process_group for browser in browsers} - {None}
        # Not on the event loop, which times the pointer and the keys in other tabs.
        memory = await asyncio.to_thread(memory_of_groups, cast(set[int], groups))
        # From here on nothing is waited for, so what is listed is true at one moment.
        running = self.profiles.running
        now = time.monotonic()
        handed = {
            self._requests[state.holder].page
            for state in self._tabs.values()
            if state.holder is not None and self._person_holds(state.holder)
        }
        listed: list[dict[str, Any]] = []
        for name in self.profiles.names:
            browser = running.get(name)
            tabs: list[dict[str, Any]] = []
            for tab, page in sorted(browser.tabs.items()) if browser is not None else []:
                listed_tab: dict[str, Any] = {
                    "name": tab,
                    # Blank for one opened while the browser was asked.
                    **addresses.get(page, {"url": "", "title": ""}),
                    "person_has_it": self._person_has((name, tab)),
                    "idle_minutes": int(self._idle((name, tab), page, handed, now) / 60),
                }
                if browser is not None and (opener := browser.opened_by(tab)) is not None:
                    listed_tab["opened_by"] = opener
                tabs.append(listed_tab)
            entry: dict[str, Any] = {
                "name": name,
                "default": name == self.profiles.default,
                "running": browser is not None,
                "tabs": tabs,
            }
            if browser is not None and browser.process_group in memory:
                entry["memory_mb"] = memory[browser.process_group]
            if (proxy := self.profiles.proxy_name(name)) is not None:
                entry["proxy"] = proxy
            listed.append(entry)
        return ToolResult({"profiles": listed})

    def _idle(self, key: _Key, page: Page, handed: set[Page | None], now: float) -> float:
        """For how many seconds neither a tool nor a person has used an open tab.

        `handed` are the pages people have. Whoever has a page works in the
        windows it opened too.
        """
        state = self._state(key)
        if state.lock.locked() or not handed.isdisjoint(self._browser(key[0]).openers(page)):
            return 0.0
        return now - state.used_at

    def _person_has(self, key: _Key) -> bool:
        """Whether a person has the tab now, or one it shares the focus with.

        It only looks: a request that ended while nobody waited is left as it
        is until the tab is used again, since taking the tab back changes how
        its page's dialogs and windows are handled.
        """
        return any(self._person_holds(reference) for _, reference in self._holders(key))

    def _person_holds(self, reference: str) -> bool:
        """Whether a request still has its tab."""
        handoff = self.desk.get(self._requests[reference].handoff_id)
        return handoff is not None and self.desk.holds(handoff.id)

    def _family(self, key: _Key) -> list[_Key]:
        """The tab, and the open ones it is worked in one at a time with, in a fixed order."""
        profile, tab = key
        browser = self.profiles.running.get(profile)
        page = browser.tabs.get(tab) if browser is not None else None
        if browser is None or page is None:
            return [key]
        return sorted((profile, name) for name in browser.family(page))

    def _holders(self, key: _Key) -> list[tuple[_Key, str]]:
        """The requests that have the tab or one of its family, each with the tab it was made for.

        Also where the page handed over has closed since, and only windows it
        opened are left.
        """
        browser = self.profiles.running.get(key[0])
        page = browser.tabs.get(key[1]) if browser is not None else None

        def shared(held: Page | None) -> bool:
            return (
                browser is not None
                and page is not None
                and held is not None
                and browser.openers(held)[-1] is browser.openers(page)[-1]
            )

        return [
            (member, state.holder)
            for member, state in self._tabs.items()
            if state.holder is not None
            and (member == key or shared(self._requests[state.holder].page))
        ]

    def _person_finished(self, handoff: Handoff) -> None:
        """A request ended: its tab, and the windows its page opened, were in use until now."""
        request = self._requests.get(handoff.reference)
        if request is None or request.key is None:
            return
        profile = request.key[0]
        browser = self.profiles.running.get(profile)
        for tab, page in browser.tabs.items() if browser is not None else ():
            if browser is not None and request.page in browser.openers(page):
                self._state((profile, tab)).used_at = time.monotonic()

    async def _create_profile(self, name: Any) -> ToolResult:
        try:
            self.profiles.create(name)
        except ProfileError as problem:
            raise ToolError(problem.code, str(problem)) from None
        except OSError as problem:
            raise ToolError("PROFILE_FAILED", f"The profile could not be created: {problem}") from None
        message = f'Pass profile "{name}" to browser_run to use it. It starts empty: '
        message += "nothing is logged in."
        created: dict[str, Any] = {"created": name}
        if (proxy := self.profiles.proxy_name(name)) is not None:
            created["proxy"] = proxy
            message += (
                " It goes out through a proxy of its own, so sites see it coming from "
                "another address than your other profiles."
            )
        return ToolResult({**created, "message": message})

    def _key(self, profile: Any, tab: Any) -> _Key:
        """The tab a call names, with the defaults filled in."""
        if profile is None:
            profile = self.profiles.default
        elif not isinstance(profile, str) or profile not in self.profiles.names:
            raise ToolError(
                "UNKNOWN_PROFILE",
                f"There is no profile named {profile!r}. The profiles are: "
                f"{', '.join(self.profiles.names)}. browser_create_profile makes a new one.",
            )
        if tab is None:
            tab = MAIN_TAB
        elif not isinstance(tab, str) or not NAME.fullmatch(tab):
            raise ToolError("INVALID_ARGUMENTS", f"A tab name is {NAME_RULE}.")
        return profile, tab

    def _state(self, key: _Key) -> _TabState:
        return self._tabs.setdefault(key, _TabState())

    @contextlib.asynccontextmanager
    async def _holding(self, key: _Key) -> AsyncGenerator[_TabState]:
        """The tab's state, locked for one action.

        The state of a tab that was closed is forgotten only once no call waits
        for it: one that does opens the tab again, under the same lock.
        """
        state = self._state(key)
        state.callers += 1
        try:
            async with state.lock:
                yield state
        finally:
            state.callers -= 1
            if state.closed and not state.callers and self._tabs.get(key) is state:
                del self._tabs[key]

    @contextlib.asynccontextmanager
    async def _holding_family(self, key: _Key) -> AsyncGenerator[_TabState]:
        """The state of a tab, with it and its whole family locked, so that nothing runs in any.

        A window can join the family while the locks are waited for, so it is
        looked at again once they are held. The order keeps two callers from
        each holding what the other waits for.
        """
        while True:
            family = self._family(key)
            async with contextlib.AsyncExitStack() as held:
                for member in family:
                    await held.enter_async_context(self._holding(member))
                if set(self._family(key)) <= set(family):
                    yield self._state(key)
                    return

    def _browser(self, profile: str) -> ChromeBrowser:
        try:
            return self.profiles.browser(profile)
        except ProfileError as problem:
            raise ToolError(problem.code, str(problem)) from None

    async def _page(self, key: _Key, *, forward: bool = True) -> Page:
        """The page of a tab, with downloads set up whenever its browser is new.

        It is brought in front of what may cover it, unless `forward` is off.
        """
        profile, tab = key
        browser = self._browser(profile)
        try:
            page = await self.profiles.page(profile, tab)
            if browser.generation != self._prepared.get(profile):
                await self._direct_downloads(page)
                self._prepared[profile] = browser.generation
            state = self._state(key)
            if forward and state.behind_other_tabs:
                # A tab the person opened and left may be in front of this one.
                await page.session.send("Page.bringToFront")
                state.behind_other_tabs = False
            if forward:
                # A window it opened may be in front of it, or it in front of that window.
                await browser.bring_forward(tab)
            self._worked_in(profile, tab)
        except ProfileError as problem:
            raise ToolError(problem.code, str(problem)) from None
        except TabLimit as problem:
            raise ToolError(
                "TOO_MANY_TABS", f"{problem}. Close one with browser_close first."
            ) from None
        except TabClosed as closed:
            note = self._closed_note(key, closed.opener, restarted=closed.restarted)
            raise ToolError("TAB_CLOSED", note) from None
        except ChromeError as problem:
            raise ToolError(
                "BROWSER_UNAVAILABLE", f"The browser could not be started: {problem}"
            ) from None
        except (CDPError, TimeoutError) as problem:
            await self._drop(browser, tab)
            raise ToolError(
                "BROWSER_UNAVAILABLE",
                f"The tab did not respond ({problem}). The next call opens it again.",
            ) from None
        return page

    async def _drop(self, browser: ChromeBrowser, tab: str) -> None:
        """Get rid of a tab that does not answer, and of the browser if that does not either."""
        try:
            await asyncio.wait_for(browser.close_tab(tab), 10)
        except (CDPError, TimeoutError):
            await browser.close()

    async def _direct_downloads(self, page: Page) -> None:
        """Send downloads to the workspace, never to the user's own Downloads folder."""
        folder = self._downloads_folder()
        behavior: dict[str, Any] = (
            {"behavior": "allow", "downloadPath": str(folder)}
            if folder is not None
            else {"behavior": "deny"}
        )
        await page.session.connection.send("Browser.setDownloadBehavior", behavior)

    def _downloads_folder(self) -> Path | None:
        if self._workspace is None:
            return None
        folder = self._workspace / DOWNLOADS
        if folder.is_symlink():
            _log.warning("%s is a symbolic link; downloads are refused.", folder)
            return None
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _with_restart_notice(self, key: _Key, result: ToolResult) -> ToolResult:
        state, generation = self._state(key), self._browser(key[0]).generation
        previous, state.seen_generation = state.seen_generation, generation
        if previous in (0, generation):
            return result
        return ToolResult({"notice": _RESTART_NOTICE, **result.data}, result.images, result.text)

    def _workspace_folder(self, relative: str) -> Path:
        """Resolve a folder the agent named, refusing anything outside the workspace."""
        if self._workspace is None:
            raise ToolError("NO_WORKSPACE", "This daemon has no workspace to save files in.")
        folder = (self._workspace / relative).resolve()
        if not _inside(folder, self._workspace):
            raise ToolError(
                "INVALID_PATH", f"{relative!r} is not a folder inside your workspace."
            )
        return folder

    def _save(self, folder: Path, name: str, data: bytes) -> str:
        assert self._workspace is not None
        target = folder / re.sub(r"[^\w.-]", "_", name)
        folder.mkdir(parents=True, exist_ok=True)
        # The agent may have put a link there since the folder was checked.
        if target.is_symlink() or not _inside(target.resolve(), self._workspace):
            raise OSError("that file name leads outside your workspace")
        target.write_bytes(data)
        return str(target.relative_to(self._workspace))

    # Asking a person.

    async def _request(
        self,
        kind: Any,
        instructions: Any,
        use_browser: Any = True,
        tab: Any = None,
        profile: Any = None,
    ) -> ToolResult:
        if kind not in KINDS:
            raise ToolError("INVALID_ARGUMENTS", f"kind must be one of {', '.join(KINDS)}.")
        if not isinstance(instructions, str) or not instructions.strip():
            raise ToolError("INVALID_ARGUMENTS", "instructions must say what the person should do.")
        if not isinstance(use_browser, bool):
            raise ToolError("INVALID_ARGUMENTS", "use_browser must be true or false.")
        if not use_browser:
            handoff = await self._open(None, None, kind, instructions)
            return await self._outcome(self._remember(handoff, None, None))
        key = self._key(profile, tab)
        while True:
            async with self._holding_family(key) as state:
                held = set(self._family(key))
                self._refuse_if_held(key)
                page = await self._page(key, forward=False)
                try:
                    # Such as the sign-in window that opened just after the last click.
                    # One that cannot be taken up stays: the desk follows it all the same.
                    await page.take_up_late_tabs(leave=True)
                except (CDPError, TimeoutError):
                    pass  # The desk finds out what is wrong with the page.
                if not set(self._family(key)) <= held:
                    # Another call can already be working in the window that came in.
                    continue
                # The desk follows the person into the windows this page opened, and
                # only into those: the dialogs of any other stay the driver's.
                browser = self._browser(key[0])
                pages = tuple(tab for tab in browser.tabs.values() if page in browser.openers(tab))
                # The desk brings forward the window it shows, where there is one.
                if len(pages) == 1 and await self._page(key) is not page:
                    continue
                _hand(pages, to_person=True)
                try:
                    handoff = await self._open(page, key, kind, instructions)
                except BaseException:
                    _hand(pages, to_person=False)
                    raise
                reference = state.holder = self._remember(handoff, page, key, pages)
                break
        opened = page.take_new_tabs()
        outcome = await self._outcome(reference)
        return ToolResult({**outcome.data, **opened}, outcome.images, outcome.text)

    async def _wait(self, id: Any) -> ToolResult:
        request = self._requests.get(id) if isinstance(id, str) else None
        if request is None:
            raise ToolError("NOT_FOUND", f"There is no request with the id {id!r}.")
        return await self._outcome(id)

    async def _open(
        self, page: Page | None, key: _Key | None, kind: str, instructions: str
    ) -> Handoff:
        try:
            return await self.desk.open(
                page.session if page is not None else None,
                kind=kind,
                instructions=instructions,
                timeout_s=self._handoff_timeout_s,
                profile=key[0] if key is not None else None,
                tab=key[1] if key is not None else None,
            )
        except HandoffError as problem:
            raise ToolError("HANDOFF_FAILED", str(problem)) from None

    def _remember(
        self,
        handoff: Handoff,
        page: Page | None,
        key: _Key | None,
        pages: tuple[Page, ...] = (),
    ) -> str:
        self._requests[handoff.reference] = _Request(handoff.id, page, key, pages)
        return handoff.reference

    async def _outcome(self, reference: str) -> ToolResult:
        """Wait a while for the person, then say how the request stands."""
        request = self._requests[reference]
        try:
            handoff = await asyncio.wait_for(
                self.desk.wait(request.handoff_id), self._wait_seconds
            )
        except LookupError:
            raise ToolError(
                "NOT_FOUND", f"The request {reference} ended long ago and is forgotten."
            ) from None
        except TimeoutError:
            handoff = self.desk.get(request.handoff_id)
            if handoff is not None and self.desk.holds(handoff.id):
                standing = "The person has not finished yet."
                if handoff.status == "active":
                    standing += " They have the page open now."
                elif handoff.status not in _OPEN:
                    standing = "The request has ended, and its tab is just being given back."
                return ToolResult(
                    {
                        "id": reference,
                        "status": "waiting",
                        "message": f"{standing} Call human_wait with id {reference!r} "
                        "to keep waiting.",
                    }
                )
            if handoff is None:
                raise ToolError(
                    "NOT_FOUND", f"The request {reference} ended long ago and is forgotten."
                ) from None
        return await self._finished(reference, handoff)

    async def _finished(self, reference: str, handoff: Handoff) -> ToolResult:
        request = self._requests[reference]
        data: dict[str, Any] = {"id": reference, "status": handoff.status, "note": handoff.note}
        message = _OUTCOMES.get(handoff.status, "")
        if request.page is not None and request.key is not None:
            self._release(reference)
            opener = self._browser(request.key[0]).opened_by(request.key[1])
            if opener is not None and request.page.session.closed:
                # A sign-in window closes itself once the person is through.
                message += " " + self._closed_note(request.key, opener)
            else:
                message += _BROWSER_BACK
            async with self._holding(request.key) as state:
                try:
                    # Unless a newer request has the page, or a window opened from it.
                    if not self._person_has(request.key):
                        await request.page.session.send("Page.bringToFront")
                        state.behind_other_tabs = False
                    data |= await request.page.location()
                except (PageError, CDPError, TimeoutError):
                    data |= {"url": "", "title": ""}
            data |= {"profile": request.key[0], "tab": request.key[1]}
        data["message"] = message
        return ToolResult(data)

    def _refuse_if_held(self, key: _Key) -> None:
        for held, reference in self._holders(key):
            if not self._person_holds(reference):
                # It ended while nobody was waiting for it.
                self._release(reference)
                continue
            if held == key:
                whose = f"this tab for request {reference}. Do not use it"
            else:
                # Working in one of them takes the focus from the others.
                whose = (
                    f'the tab "{held[1]}" for request {reference}, and that one and this one '
                    "are windows opened from one another. Do not use either"
                )
            raise ToolError(
                "HUMAN_IN_CONTROL",
                f"A person has {whose} until they finish: call human_wait with id "
                f"{reference!r}. Other tabs are free.",
            )

    def _release(self, reference: str) -> None:
        request = self._requests[reference]
        state = self._tabs.get(request.key) if request.key is not None else None
        if state is None or state.holder != reference:
            return
        state.holder = None
        _hand(request.pages, to_person=False)
        state.behind_other_tabs = True


def _hand(pages: Iterable[Page], *, to_person: bool) -> None:
    """While a person has the pages, they answer their dialogs and the tabs they open stay."""
    for page in pages:
        page.accept_dialogs = page.close_new_tabs = not to_person


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _texts(value: object) -> TypeIs[list[str]]:
    """Whether an argument is a list of text: the agent's JSON may hold anything."""
    if not isinstance(value, list):
        return False
    return all(isinstance(item, str) for item in cast(list[Any], value))
