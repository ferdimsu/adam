"""The Adam daemon: a long-running local MCP server.

It outlives any single agent run, so the browser it holds (the open page,
cookies, logins) is still there when the next run connects.

It listens in two places. The agent's tools are at `/mcp` on `[daemon]
host:port`, which asks for no password and so stays on this machine. The
handoff desk, where a person takes over the browser through a link, has
`[handoff] host:port` to itself: that one can be opened to a private network
without the tools coming along. With `[handoff] watch`, the desk also serves
the view-only watch of the agent's browser (`adam.handoff.watch`).
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import signal
import sys
import textwrap
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import mcp_types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from .agent_tools import WAIT_SECONDS, AgentTools
from .chrome.launcher import HEADLESS_WARNING
from .chrome.profiles import Profiles
from .config import Config, ConfigError, is_every_address, is_loopback
from .handoff import Desk, Handoff, Notify, protect_uvicorn_logs
from .handoff.record import Record
from .handoff.watch import WatchError, WatchKey
from .home import WORKSPACE
from .proxies import Proxies
from .terminal import shown
from .tools import ToolResult
from .vault import Vault

INSTRUCTIONS = """\
These tools drive a Chrome browser and let you ask a person for help. The
browser stays open between calls and between your sessions, so open pages,
cookies and logins carry over until you close a tab with browser_close or the
daemon stops; logins saved in the browser profile survive even that.

The browser has tabs, each with a name you choose. Leave "tab" out and you
work in the one called "main". Calls on different tabs run at the same time,
so when you hand work to subagents, give each one a tab name of its own and
tell it to pass that name on every call; two agents in one tab would navigate
each other away. Close a tab when its work is done: the number of open tabs is
limited, and each takes memory. browser_tabs shows what is open, how long each
tab has been idle and roughly how much memory each profile's browser takes. Leave a
profile's last tab open unless you are done with the profile: closing it quits
the browser, which can end logins.

A profile is one identity. All tabs of a profile share its cookies and
logins; another profile shares nothing with it. Use the default profile
unless you need a second identity, such as another account on the same site:
then make one with browser_create_profile and pass "profile" on every call
for it. Only a few profiles can run at once. Where your operator has set up
proxies, each profile goes out through one of its own, always the same, so a
site sees each profile coming from a different address.

You act in the browser with browser_run: a list of steps (go to a page, click,
type, read, extract, take a screenshot) run in order. Work in a loop: go to a
page and end with a snapshot step, which lists what you can interact with and
a CSS selector for each; then act in your next call with selectors from that
snapshot. Take a new snapshot whenever the page changes, because old
selectors go stale. When you already know the steps, put them in one call and
end with read or snapshot to see where you are. Use "if" and "optional" for
things that may or may not appear, such as cookie banners.

Many pages keep fields inside frames: payment forms, sign-in boxes, embedded
widgets. A snapshot lists what is inside frames too, with selectors of the
form "frame >> element"; use them as they are. Pages built from web components
are listed the same way, an element inside a component as "component >>
element". To give a page a file, put the
file in your workspace and use the upload step on the file field or on the
button that asks for it. To move something on a page, use the drag step.

Each step reports ok, or an error with a code and a message, and a failed step
stops the run: read the message and change what caused it. A "notice" about a
restart means the page you had open is gone.

Screenshots come back as images you can see but not keep: pass save_files_to
to save them in your workspace too. Files the browser downloads land in
workspace/downloads/.

accounts_list shows the accounts you have been given, without their
passwords. To log in with one, type its secret by name: {"do": "type",
"selector": ..., "secret": "github.password"}. The value is typed for you and
never shown, and only into the account's own sites. Never ask for a password
in the conversation, and never write one down. When a site asks you to choose
a password, have one made with secrets_generate (on a new account from
accounts_create when you sign up) and type it by name; note in the wiki which
secret is current, never its value. A key or code a page shows you once, keep
in the vault with a keep step instead of writing it down.

When something needs a human (a login only a person can do, a challenge, an
identity check, a purchase approval, a decision only your operator can make),
call human_request. First bring the page to the exact step you cannot do, then
write instructions the person can follow without guessing. If it returns
"waiting", call human_wait with its id until the request ends. The person
gets one tab, the one you name. While they have it, browser tools on that tab,
and on windows it opened or was opened from, fail with HUMAN_IN_CONTROL: wait
for them, or work in another tab meanwhile.
Afterwards take a snapshot, since the person may have changed the page.
"""


def build_tools(
    config: Config,
    *,
    notify: Notify | None = None,
    wait_seconds: float = WAIT_SECONDS,
) -> AgentTools:
    """The browser, the desk and the agent's tools on them, as `config` describes.

    The desk records every request for a person in `config.requests_file`,
    and runs `[handoff] notify` with each line, if it names a command. With
    `[handoff] watch`, it serves the watch too, with the key in
    `config.watch_key_file`, made here where there is none yet.
    """
    profiles = Profiles(
        config.profiles_folder,
        config.browser.chrome_options,
        default=config.browser.profile,
        human_speed=config.browser.human_speed,
        max_tabs=config.browser.max_tabs,
        max_profiles=config.browser.max_profiles,
        max_running=config.browser.max_running_profiles,
        proxies=Proxies(config.proxies_file),
    )
    desk = Desk(
        base_url=config.handoff_base_url,
        notify=notify or tell_operator,
        record=Record(config.requests_file, command=config.handoff.notify_command),
    )
    tools = AgentTools(
        profiles,
        desk,
        config.home / WORKSPACE,
        allow_evaluate=config.browser.allow_evaluate,
        handoff_timeout_s=config.handoff.timeout_minutes * 60,
        wait_seconds=wait_seconds,
        vault=Vault(
            config.vault_file,
            agent_accounts=config.vault.max_agent_accounts,
            agent_secrets=config.vault.max_agent_secrets,
        ),
        vault_writes=config.vault.agent_writes,
    )
    if config.handoff.watch:
        key = WatchKey(config.watch_key_file)
        try:
            key.ensure()
        except WatchError as error:
            raise ConfigError(f"[handoff] watch is on, but {error}") from None
        desk.add_watch(key, tools.watched)
    return tools


def build_server(tools: AgentTools) -> Server[Any]:
    async def list_tools(_context: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool.name,
                    description=tool.description,
                    input_schema=tool.parameters,
                )
                for tool in tools.tools
            ]
        )

    async def call_tool(
        _context: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return _to_mcp(await tools.call(params.name, params.arguments))

    @asynccontextmanager
    async def lifespan(_server: Server[Any]) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            # The desk first: a person must not be left working a page that is closing.
            await tools.close()

    return Server(
        "adam",
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def build_app(tools: AgentTools, host: str) -> Starlette:
    """The agent's side: the MCP endpoint at `/mcp` and nothing else.

    Stopping it withdraws every open request and quits the browser.
    """
    return build_server(tools).streamable_http_app(host=host, transport_security=addressed_to(host))


def addressed_to(host: str) -> TransportSecuritySettings | None:
    """Which requests the tools answer: those addressed to where they are reached.

    A page in the agent's own browser can send requests to this machine under
    a name of its own, so a request must name `host`, and a page that sent it
    (an Origin header) must have come from `host` too. The MCP library checks
    this only for 127.0.0.1. None where `host` means every address.
    """
    if is_every_address(host):
        return None
    names = [_bracketed(host)]
    if is_loopback(host):
        # Whichever loopback name or address was configured, and the usual three.
        names = sorted({*names, "127.0.0.1", "localhost", "[::1]"})
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{name}:*" for name in names],
        allowed_origins=[f"http://{name}:*" for name in names],
    )


def _is_name(host: str) -> bool:
    """Whether `host` is a name other machines know this one by, not an address."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return not is_loopback(host)
    return False


def _bracketed(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def build_desk_app(tools: AgentTools) -> Starlette:
    """The person's side: the pages of the handoff desk and nothing else."""
    return Starlette(routes=tools.desk.routes())


class _Listener(uvicorn.Server):
    """A server that leaves the process's signals alone, so `_serve` can stop two in order."""

    @contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def build_servers(
    tools: AgentTools,
    config: Config,
    *,
    listen: str | None = None,
    log_level: str | None = None,
) -> tuple[uvicorn.Server, uvicorn.Server]:
    """The two listeners of the daemon: the agent's tools, and the handoff desk.

    `listen` binds both to that address instead of the hosts the configuration
    names, which then only say where the listeners are reached. A container
    needs it: nothing outside reaches the container's own 127.0.0.1, so the
    daemon listens on every address there and the ports are published to the
    host's 127.0.0.1.
    """
    agent = _Listener(
        uvicorn.Config(
            # The address the tools are reached at, not the one bound: the
            # app refuses requests whose Host header names another.
            build_app(tools, config.daemon.host),
            host=listen or config.daemon.host,
            port=config.daemon.port,
            log_level=log_level,
        )
    )
    desk = _Listener(
        uvicorn.Config(
            build_desk_app(tools),
            host=listen or config.handoff.host,
            port=config.handoff.port,
            log_level=log_level,
            # The desk has nothing to start or stop; the tools' side closes it.
            lifespan="off",
        )
    )
    return agent, desk


def serve(config: Config, *, listen: str | None = None) -> None:
    protect_uvicorn_logs()
    for note in startup_notes(config, listen=listen):
        print(f"adam: {note}", file=sys.stderr, flush=True)
    asyncio.run(_serve(*build_servers(build_tools(config), config, listen=listen)))


async def _serve(agent: uvicorn.Server, desk: uvicorn.Server) -> None:
    """Run both listeners until the process is told to stop (or one of them ends).

    The agent's side stops first: that withdraws the open requests, which ends
    the desk's live connections, so the desk has nothing left to wait for.
    """
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for number in signals:
        # A second Ctrl+C makes uvicorn stop without waiting for open connections.
        loop.add_signal_handler(number, _stop, agent, desk, number)
    serving_agent, serving_desk = (loop.create_task(server.serve()) for server in (agent, desk))
    try:
        await asyncio.wait({serving_agent, serving_desk}, return_when=asyncio.FIRST_COMPLETED)
        agent.should_exit = True
        await serving_agent
        desk.should_exit = True
        await serving_desk
    finally:
        for number in signals:
            loop.remove_signal_handler(number)


def _stop(agent: uvicorn.Server, desk: uvicorn.Server, number: int) -> None:
    agent.handle_exit(number, None)
    desk.force_exit = agent.force_exit


def startup_notes(config: Config, *, listen: str | None = None) -> list[str]:
    """What the operator should know when the daemon starts."""
    notes = [
        f"the agent's tools are at {config.daemon.url}",
        f"links for a person start with {config.handoff_base_url} "
        f"(the desk listens on {listen or config.handoff.host}, port {config.handoff.port})",
    ]
    if listen is not None and not is_loopback(listen) and _is_name(config.daemon.host):
        notes.append(
            f"warning: --listen binds the tools and the handoff desk to {listen}, and the "
            f"tools answer under the name {config.daemon.host} only. Whoever shares a network "
            f"with this container can drive the browser with all its logins on port "
            f"{config.daemon.port}; no password is asked. Keep that port unpublished, and the "
            "network to this container and its agent loop (a cell)."
        )
    elif listen is not None and not is_loopback(listen):
        notes.append(
            f"warning: --listen binds the tools and the handoff desk to {listen}, whatever "
            f"adam.toml says. Whoever can reach port {config.daemon.port} there can drive the "
            "browser with all its logins; no password is asked. In a container, publish both "
            "ports to the host's 127.0.0.1 only."
        )
    elif listen is None and not is_loopback(config.daemon.host):
        notes.append(
            f"warning: allow_remote is set and the tools listen on {config.daemon.host}. "
            f"Whoever can reach port {config.daemon.port} there can drive the browser with "
            "all its logins; no password is asked."
        )
    if config.handoff.watch:
        notes.append(
            "the view-only watch of the browser is on; `adam watch` prints its link, and "
            "whoever has it sees what the browser shows"
        )
    if config.browser.headless:
        notes.append(f"warning: {HEADLESS_WARNING}")
    return notes


async def tell_operator(handoff: Handoff, link: str) -> None:
    """Tell the person through this process's terminal.

    The link is the credential for the request, so it goes to the terminal,
    never into a file or a tool result the agent could read. Other programs
    learn of it from the desk's record, a file beside the vault that only
    its owner may read (`adam.handoff.record`). The agent wrote the
    instructions: their control characters are written out, so that they
    cannot erase or redraw what the person reads, the link among it.
    """
    expires = time.strftime("%H:%M", time.localtime(handoff.expires_at))
    instructions = "\n".join(
        textwrap.fill(line, 72, initial_indent="  ", subsequent_indent="  ") if line else ""
        for line in shown(handoff.instructions).splitlines()
    )
    rule = "=" * 72
    print(
        f"\n{rule}\nAdam needs a person: {handoff.kind} (open until {expires})\n\n"
        f"{instructions}\n\nOpen this link to take over:\n  {link}\n{rule}\n",
        file=sys.stderr,
        flush=True,
    )


def _whole(text: str) -> str:
    """The text with every half of a character pair, which cannot be sent, replaced."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _to_mcp(result: ToolResult) -> types.CallToolResult:
    # Without escapes, which make text in most languages several times longer.
    text = _whole(result.text or json.dumps(result.data, ensure_ascii=False))
    content: list[Any] = [types.TextContent(type="text", text=text)]
    content += [
        types.ImageContent(
            type="image",
            data=base64.b64encode(image.data).decode(),
            mime_type=image.mime,
        )
        for image in result.images
    ]
    return types.CallToolResult(content=content, is_error=result.failed)
