"""The `adam` command."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import json
import os
import shlex
import socket
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from . import stream, wakeups
from .chrome.browser import ChromeBrowser
from .chrome.launcher import HEADLESS_WARNING, ChromeError
from .chrome.page import Page
from .chrome.runner import Runner
from .chrome.steps import StepError, parse_steps
from .config import (
    OWN_FOLDER,
    Config,
    ConfigError,
    DaemonConfig,
    ManagerConfig,
    is_loopback,
    load_config,
    load_daemon_config,
    load_manager_config,
    load_shell_config,
    own_folder,
)
from .home import INSTRUCTIONS, WORKSPACE, init_home, refresh_instructions, uncontained
from .loops import DEFAULT_LOOP, LOOPS, AgentLoop, Gate, LoopError
from .manager import gate as gate_stop
from .manager import keep_sign_in
from .proxies import Proxies, Proxy, ProxyError
from .stream import StreamError
from .vault import FIELD, FIELD_RULE, Account, Vault, VaultError
from .wakeups import WakeupError

if TYPE_CHECKING:
    from .handoff.record import Request


# A proxy that is not there, for a browser that must reach nothing beyond this machine.
_NOWHERE = "http://127.0.0.1:9"
# Left to itself, Chrome goes around a proxy for link-local addresses as well.
_ONLY_THIS_MACHINE = (
    "--proxy-bypass-list=<-loopback>;localhost;*.localhost;127.0.0.0/8;[::1]"
)


class CommandError(Exception):
    """A command that cannot go on; the message says why."""


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="adam")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create an agent home, or bring Adam's part of its AGENTS.md up to date")
    init.add_argument("home", type=Path, nargs="?", default=Path("."))
    init.add_argument(
        "--contained",
        action="store_true",
        help="write a home for a cell, where the loop runs in a container of its own: it "
        "reaches the tools under the name daemon on the cell's private network, and the "
        "agent's instructions describe the container its shell runs in",
    )
    init.add_argument(
        "--instructions",
        action="store_true",
        help="only bring Adam's part of an existing home's AGENTS.md up to date",
    )

    serve = commands.add_parser("serve", help="run the daemon for an agent home")
    serve.add_argument("--home", type=Path, default=Path("."))
    serve.add_argument(
        "--listen",
        metavar="ADDRESS",
        type=_ip_address,
        help="bind the tools and the handoff desk to this address instead of the hosts "
        "in adam.toml, which then only say where the two are reached. For a container, "
        "whose own 127.0.0.1 nothing outside it reaches: listen on 0.0.0.0 there and "
        "publish both ports to the host's 127.0.0.1",
    )

    run = commands.add_parser(
        "run",
        help="start the agent loop, limited to the wiki and workspace",
        description="Arguments adam does not know are passed to the loop's own "
        'program, for example: adam run -p "check the inbox"',
    )
    run.add_argument("--home", type=Path, default=Path("."))
    run.add_argument(
        "--loop",
        choices=sorted(LOOPS),
        default=DEFAULT_LOOP,
        help=f"which agent loop to start (default: {DEFAULT_LOOP})",
    )
    run.add_argument(
        "--contained",
        action="store_true",
        help="the loop runs in a container of its own (a cell) that keeps the agent to its "
        "limits, so start it with none of its own and never asking. Refused unless, as seen "
        "from here, the home is read-only apart from wiki/ and workspace/, and the vault, "
        "the proxies and the browser profiles are not there at all",
    )
    run.add_argument(
        "--stream",
        action="store_true",
        help="with --contained: run the loop in its streaming mode for programs instead of "
        "on a terminal, and stay beside it, so that other processes talk to the agent with "
        "`adam say` and `adam replies`. It goes on with the loop's last conversation in the "
        "workspace, where there is one. Claude Code only",
    )
    run.add_argument(
        "--fresh",
        action="store_true",
        help="with --stream: start a new conversation instead of going on with the last one",
    )

    gate = commands.add_parser(
        "gate",
        help="what the agent loop runs when the agent wants to stop (not for people)",
        description="Reads what the loop says about the stop on its input, has the "
        "manager decide whether the agent goes on and with what, records the decision in "
        "the manager's folder, and writes the loop's answer on its output. Whatever goes "
        "wrong, the agent may stop.",
    )
    gate.add_argument("--home", type=Path, default=Path("."))
    gate.add_argument("--loop", choices=sorted(LOOPS), default=DEFAULT_LOOP)

    wake = commands.add_parser(
        "wake",
        help="set a wake-up for the agent, where its loop cannot wake it itself",
        description="For the agent, in its shell. When the time comes, Adam's waker hands "
        f"the agent a message that starts with {wakeups.TAG}, with the note. Adam starts a waker "
        "with a loop that cannot wake the agent itself (Codex); with one that can (Claude "
        "Code), use the loop's own wake-ups. Wake-ups are kept in "
        f"{OWN_FOLDER}/{wakeups.FILE} of the user this runs as, so there is no --home.",
    )
    wake.add_argument(
        "--in",
        dest="after",
        metavar="TIME",
        help="how long from now, in minutes or hours, such as 45m, 2h or 1h30m; from 1m to 24h",
    )
    wake.add_argument(
        "--list", action="store_true", help="show the wake-ups that are set, soonest first"
    )
    wake.add_argument("note", nargs="*", help="what to do when it comes, in a sentence")

    waker = commands.add_parser(
        "waker",
        help="hand the agent its wake-ups when they come (not for people)",
        description="Runs until it is stopped, and ends at once where another waker runs. "
        "`adam run` starts one in the background for a loop that cannot wake the agent "
        f"itself. What it does is in {OWN_FOLDER}/waker.log.",
    )
    waker.add_argument("--loop", choices=sorted(LOOPS), default=DEFAULT_LOOP)

    asked = commands.add_parser(
        "requests",
        help="show the requests for a person that are open, with their links",
        description="Reads the daemon's record of requests for a person, a file beside the "
        "vault that only its owner may read: the agent's instructions, the link that hands "
        "the browser over, and how each request ended. Oldest first. The links are "
        "credentials: whoever opens one works the browser until the request ends.",
    )
    asked.add_argument("--home", type=Path, default=Path("."))
    asked.add_argument(
        "--all", action="store_true", help="also the requests that have ended, and how"
    )
    asked.add_argument(
        "--json",
        action="store_true",
        help="print the record's lines as they are, one JSON object each, for a program: "
        "the line of each open request, or with --all every line",
    )
    asked.add_argument(
        "--follow",
        action="store_true",
        help="then keep printing what is added, until stopped with Ctrl+C",
    )

    say = commands.add_parser(
        "say",
        help="hand the agent of a streamed loop a message (adam run --contained --stream)",
        description="Puts the message into the inbox in "
        f"{OWN_FOLDER}/{stream.INBOX} of the user this runs as; the streamed loop's "
        "supervisor hands it to the agent, after the ones before it. A message that comes "
        "while the agent works is taken into its turn at its next tool call, or waits for "
        "the turn to end. Prints the message's id. Fails, and keeps nothing, where no "
        "streamed loop runs for this user. The inbox is not authenticated: the agent runs as "
        "this user and can put messages there too, so nothing in it is the person's word, "
        "and approvals that matter go through the desk (requests for a person).",
    )
    say.add_argument(
        "--id",
        metavar="ID",
        help="keep the message under this id instead of one made here: 20 digits, a hyphen and "
        "6 lower-case hexadecimal digits, as the ids printed are (nanoseconds since 1970 and "
        "random digits, such as 01796381199317582085-71a874). Where a message with this id "
        f"waits in the inbox or in {stream.INBOX}/{stream.HANDED}/, or is noted as said in "
        f"{stream.EVENTS}, nothing is kept and the id is printed all the same: a program that "
        "did not hear the answer may say the same message again under the same id, and it "
        "is handed over once. The loop is given the message under the uuid "
        f"uuid5({stream.MESSAGE_NAMESPACE}, ID + '.json') (stream.message_uuid), which a "
        "program can work out beforehand; Claude Code echoes it when it takes the message. "
        "The id printed means kept, or known already, not delivered: the inbox and the events "
        "are files the agent can write too. Where something other than a message file has "
        "that id's name, nothing is kept and the command fails",
    )
    say.add_argument(
        "text", nargs="*", help="the message; without it, the message is read from the input"
    )

    commands.add_parser(
        "interrupt",
        help="stop the turn the agent of a streamed loop is working on (adam run --contained "
        "--stream)",
        description="Asks the streamed loop's supervisor to stop the agent's turn, as Esc does "
        "in the loop's own window: the running tool call is cancelled and the turn ends, and "
        "the agent waits for the next message in the same conversation. Where no turn runs, "
        "nothing happens. It goes in among the messages said with `adam say`, in the order "
        "they were given: the messages before it that the loop has not taken into its turn "
        "yet are not withdrawn, and are answered after it, in a turn of their own. To change "
        "course, interrupt, then say what to do instead. Prints the request's id; the "
        f"supervisor notes it in {OWN_FOLDER}/{stream.EVENTS} once sent ({OWN_FOLDER}/"
        f"{stream.INTERRUPTS} holds it until then). Fails, and keeps nothing, where no streamed "
        "loop runs for this user, or where its loop has no way to stop a turn. It is no "
        "emergency stop: which loop runs is read from the events file, and the requests lie "
        "in the loop user's folder, both of which the agent can write, so an agent that set "
        "out to could keep its turns from being stopped. Against such an agent, stop its "
        "container.",
    )

    replies = commands.add_parser(
        "replies",
        help="show what the agent of a streamed loop said (adam run --contained --stream)",
        description="Reads the events the streamed loop's supervisor keeps in "
        f"{OWN_FOLDER}/{stream.EVENTS} (and {stream.OLD_EVENTS}) of the user this runs as. "
        "Each line starts with its running number, which --since takes. The file is not "
        "authenticated: the agent runs as this user and can write it, and its inbox, so a "
        '"you:" line is not proof that the person said it. A program that shows the '
        "conversation keeps its own record of what the person said and never takes a line "
        "here as the person's approval: approvals that matter go through the desk (requests "
        "for a person), in the daemon's container.",
    )
    replies.add_argument(
        "--follow", action="store_true", help="keep printing as the agent goes on, until stopped"
    )
    replies.add_argument(
        "--json",
        action="store_true",
        help="print the lines as they are kept, JSON with the running number (n), the time "
        "(at) and the loop's own event (event) or the supervisor's note (adam), for a program",
    )
    replies.add_argument(
        "--partial",
        action="store_true",
        help="with --json: also the loop's partial output, as the agent writes",
    )
    replies.add_argument(
        "--since",
        metavar="N",
        type=_count,
        default=0,
        help="start after the line numbered N, to go on where a reader left off",
    )

    watch = commands.add_parser(
        "watch",
        help="print the link of the view-only watch of the agent's browser ([handoff] watch)",
        description="The watch is a page on the handoff desk that shows, live, the page the "
        "agent is working on, and follows it from tab to tab; nothing done there reaches the "
        "browser. Whoever has the link may watch, up to 4 at once, and sees what the browser "
        "shows: a password field shows dots, but a key or code a page shows in clear is seen. "
        "The link's key is kept in the vault's folder, in a file only its owner may read; the "
        "daemon makes it when it starts with [handoff] watch = true in adam.toml. The link "
        "starts with [handoff] base_url, as the links for a person do.",
    )
    watch.add_argument("--home", type=Path, default=Path("."))
    watch.add_argument(
        "--json",
        action="store_true",
        help='print one JSON object for a program instead: {"link": the link}',
    )
    watch.add_argument(
        "--new",
        action="store_true",
        help="replace the key first, and print the new link: whoever has the old one is "
        "cut off within a second, also while the daemon runs",
    )

    check = commands.add_parser(
        "check",
        help="start the configured browser on a temporary profile and read one page",
    )
    check.add_argument("--home", type=Path, default=Path("."))
    check.add_argument(
        "--handoff",
        action="store_true",
        help="then hand the page to a person through a link, to try the human flow",
    )
    check.add_argument("url", nargs="?", default="https://example.com")

    account = commands.add_parser(
        "account",
        help="manage the accounts the agent may use, and their passwords",
        description="Accounts live in the vault, a file outside the agent home. The agent "
        "sees an account's name, login and sites, never its secrets: it names a secret "
        "and the daemon types it, only into the account's own sites.",
    )
    actions = account.add_subparsers(dest="action", required=True)
    put = actions.add_parser(
        "set",
        help="add an account, or change one",
        description="Adds the account if it is new, otherwise changes what you give and "
        "keeps the rest, what the agent added included. You are asked for each secret's "
        "value; it is not shown as you type. Where the input is not a terminal, as when a "
        "program pipes the values in, they are read from it instead, one per line, in the "
        "order the --secret names are given, and nothing is asked or shown.",
    )
    put.add_argument("name", help="what the agent calls the account, such as github")
    put.add_argument("--home", type=Path, default=Path("."))
    put.add_argument("--login", help="the user name or address to log in with (not secret)")
    put.add_argument(
        "--site",
        action="append",
        default=[],
        metavar="HOST",
        help="a site the secrets may be typed into, such as github.com; it covers its "
        "subdomains. Repeat for more. Replaces the sites the account had.",
    )
    put.add_argument("--about", help="a line telling the agent what the account is for")
    put.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="NAME",
        help="a secret to store, such as password or card_number. Repeat for more. Its "
        "value is asked for, or read as one line of the input where that is not a terminal.",
    )
    put.add_argument(
        "--remove-secret",
        action="append",
        default=[],
        metavar="NAME",
        help="a secret to delete, such as one the agent added that is no longer needed. "
        "Repeat for more.",
    )
    listing = actions.add_parser(
        "list",
        help="show the accounts, without their secrets",
        description="Shows each account's name, what it is for, its login, its sites and "
        "the names of its secrets, and what of it the agent made. Never a secret's value.",
    )
    listing.add_argument("--home", type=Path, default=Path("."))
    listing.add_argument(
        "--json",
        action="store_true",
        help='print one JSON document for a program instead: {"accounts": [...]}, in the '
        'order the vault keeps them, each {"name", "about", "login", "sites": [host, ...], "made_by_agent": '
        'when the agent made it (such as "2030-01-01T10:15:02Z", UTC) or null for one you '
        'made, "secrets": [{"name": the secret\'s name, such as "password", "secret": how '
        'the agent names it, such as "github.password", "added_by_agent": when, or null}, '
        "...]}. Values are never in it. Fields may be added later; none of these changes "
        "its meaning.",
    )
    removal = actions.add_parser("remove", help="delete an account and its secrets")
    removal.add_argument("name")
    removal.add_argument("--home", type=Path, default=Path("."))

    proxy = commands.add_parser(
        "proxy",
        help="manage the pool of proxies the browser profiles go out through",
        description="The pool lives in a file outside the agent home, because proxies "
        "come with passwords. Each profile is given a free proxy the first time it is "
        "used and keeps it for good, so there can be as many profiles as proxies.",
    )
    proxy_actions = proxy.add_subparsers(dest="action", required=True)
    adding = proxy_actions.add_parser(
        "add",
        help="add proxies to the pool",
        description="Write each proxy as http://user:password@host:port (or https, "
        "socks5, or socks4 without a login), or as host:port:user:password, which is "
        "taken as http. With none given here, they are read from the input, one per "
        "line, so a provider's list can be piped in and the passwords stay out of the "
        "shell's history.",
    )
    adding.add_argument("proxies", nargs="*", metavar="PROXY")
    adding.add_argument(
        "--name", help="what to call the proxy, when adding one (otherwise p1, p2 and so on)"
    )
    adding.add_argument("--home", type=Path, default=Path("."))
    proxy_listing = proxy_actions.add_parser(
        "list", help="show the proxies and the profile each is bound to, without passwords"
    )
    proxy_listing.add_argument("--home", type=Path, default=Path("."))
    proxy_removal = proxy_actions.add_parser(
        "remove", help="take a proxy that no profile is bound to out of the pool"
    )
    proxy_removal.add_argument("name")
    proxy_removal.add_argument("--home", type=Path, default=Path("."))
    binding = proxy_actions.add_parser(
        "assign",
        help="bind a profile to the proxy you choose, in place of the one it had",
        description="The profile's accounts are seen from the new address from the next "
        "time its browser starts. Sites may take a change of address for a stranger.",
    )
    binding.add_argument("profile")
    binding.add_argument("name", help="the proxy, as `adam proxy list` names it")
    binding.add_argument("--home", type=Path, default=Path("."))
    releasing = proxy_actions.add_parser(
        "release",
        help="unbind a profile from its proxy, such as one whose folder you deleted",
        description="The proxy is free again. Should the profile be used again, it is "
        "given the first free proxy, and is seen from a new address.",
    )
    releasing.add_argument("profile")
    releasing.add_argument("--home", type=Path, default=Path("."))

    args, unknown = parser.parse_known_args(argv)
    if unknown and args.command != "run":
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    try:
        if args.command == "init":
            _init(args.home, contained=args.contained, instructions=args.instructions)
        elif args.command == "serve":
            from .daemon import serve as run_daemon

            run_daemon(load_config(args.home), listen=args.listen)
        elif args.command == "run":
            _run(
                args.home,
                LOOPS[args.loop],
                unknown,
                contained=args.contained,
                streamed=args.stream,
                fresh=args.fresh,
            )
        elif args.command == "say":
            _say(args.text, args.id)
        elif args.command == "interrupt":
            _interrupt()
        elif args.command == "replies":
            _replies(follow=args.follow, raw=args.json, partial=args.partial, since=args.since)
        elif args.command == "gate":
            _gate(args.home, LOOPS[args.loop])
        elif args.command == "wake":
            _wake(args.after, " ".join(args.note), listing=args.list)
        elif args.command == "waker":
            _waker(LOOPS[args.loop])
        elif args.command == "watch":
            _watch(load_config(args.home), as_json=args.json, new=args.new)
        elif args.command == "check":
            asyncio.run(_check(load_config(args.home), args.url, handoff=args.handoff))
        elif args.command == "account":
            config = load_config(args.home)
            vault = Vault(
                config.vault_file,
                agent_accounts=config.vault.max_agent_accounts,
                agent_secrets=config.vault.max_agent_secrets,
            )
            _account(vault, args)
        elif args.command == "proxy":
            _proxy(Proxies(load_config(args.home).proxies_file), args)
        elif args.command == "requests":
            _requests(
                load_config(args.home).requests_file,
                ended=args.all,
                as_json=args.json,
                follow=args.follow,
            )
    except (
        ConfigError,
        CommandError,
        LoopError,
        ProxyError,
        StreamError,
        VaultError,
        WakeupError,
    ) as error:
        sys.exit(f"adam: {error}")
    except KeyboardInterrupt:
        sys.exit(130)


def _count(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError(f"{value!r} is not a running number, such as 0 or 17")
    return number


def _ip_address(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not an IP address, such as 0.0.0.0 or 127.0.0.1"
        ) from None


def _init(home: Path, *, contained: bool, instructions: bool) -> None:
    if instructions and not (home / INSTRUCTIONS).exists():
        sys.exit(f"adam: {home} has no {INSTRUCTIONS}. adam init creates one.")
    created = [] if instructions else init_home(home, contained=contained)
    for path in created:
        print(f"created {path}")
    refreshed = refresh_instructions(home)
    if refreshed:
        print(f"updated Adam's part of {home / INSTRUCTIONS}")
    elif refreshed is False:
        print(
            f"kept {home / INSTRUCTIONS} as it is: Adam's part of it is not as Adam wrote it, "
            "so it does not follow new versions of Adam"
        )
    if instructions:
        return
    if not created:
        print(f"{home} is already an agent home; nothing to create.")
    elif not contained:
        # A contained home is started by whatever makes its cell (deploy/cell/cell.sh up).
        named = shlex.quote(str(home))
        print(
            "\nNext, in two terminals:\n"
            f"  adam serve --home {named}   # the browser, the vault and the desk for a person\n"
            f"  adam run --home {named}     # the agent, in Claude Code"
        )


def _account(vault: Vault, args: argparse.Namespace) -> None:
    if args.action == "list":
        if args.json:
            # ASCII: what the agent wrote cannot reach a terminal as control codes.
            print(json.dumps(accounts_document(vault), indent=2))
        else:
            _list_accounts(vault)
    elif args.action == "remove":
        if not vault.remove(args.name):
            raise CommandError(f"there is no account named {args.name}.")
        print(f"removed {args.name}")
    else:
        _set_account(vault, args)


def _list_accounts(vault: Vault) -> None:
    accounts = vault.accounts()
    for account in accounts:
        print(f"{account.name}: {account.about}" if account.about else account.name)
        if account.made_by_agent:
            print(f"  made by the agent on {_when(account.made_by_agent)}")
        print(f"  login:   {account.login or '(none)'}")
        print(f"  sites:   {', '.join(account.sites)}")
        secrets: list[str] = []
        for name in sorted(account.secrets):
            when = account.agent_secrets.get(name)
            added = f" (added by the agent on {_when(when)})" if when else ""
            secrets.append(f"{account.name}.{name}{added}")
        print(f"  secrets: {', '.join(secrets) or '(none)'}")
    if not accounts:
        print(f"No accounts in {vault.path} yet. Add one with `adam account set`.")
        return
    made = sum(1 for account in accounts if account.made_by_agent)
    added = sum(len(account.agent_secrets) for account in accounts)
    if made or added:
        print(
            f"The agent made {made} of the {vault.agent_accounts} accounts and added {added} "
            f"of the {vault.agent_secrets} secrets it may. Only you can remove them."
        )


def accounts_document(vault: Vault) -> dict[str, list[dict[str, object]]]:
    """What `adam account list --json` prints: what the text listing says, never a value.

    The field names stay as they are; fields may be added. A time is as the
    vault keeps it, in UTC (`2030-01-01T10:15:02Z`), and null where the
    operator made the account or stored the secret.
    """
    return {
        "accounts": [
            {
                "name": account.name,
                "about": account.about,
                "login": account.login,
                "sites": list(account.sites),
                "made_by_agent": account.made_by_agent or None,
                "secrets": [
                    {
                        "name": name,
                        "secret": f"{account.name}.{name}",
                        "added_by_agent": account.agent_secrets.get(name) or None,
                    }
                    for name in sorted(account.secrets)
                ],
            }
            for account in vault.accounts()
        ]
    }


def _when(stamp: str) -> str:
    """A time the vault holds, as the operator reads it."""
    return stamp.replace("T", " ").replace("Z", " UTC")


def _set_account(vault: Vault, args: argparse.Namespace) -> None:
    for name in [*args.secret, *args.remove_secret]:
        if not FIELD.fullmatch(name):
            raise CommandError(f"a secret's name is {FIELD_RULE}, not {name!r}.")
    if both := sorted(set(args.secret) & set(args.remove_secret)):
        raise CommandError(f"{both[0]} is both to be stored and removed; give it once.")
    if vault.get(args.name) is None and not args.site:
        raise CommandError(
            f"{args.name} is a new account, so it needs --site: its secrets are only "
            "typed into the sites it names."
        )
    # Asked for before the vault is locked, so that the daemon is not kept
    # waiting while the operator types.
    values = {name: _ask_secret(f"{args.name}.{name}") for name in args.secret}
    found: list[Account | None] = []

    def changed(known: Account | None) -> Account:
        # The account as it is now: the agent may have added to it while the
        # operator was typing, and that is kept.
        found.append(known)
        if known is None and not args.site:
            raise CommandError(
                f"{args.name} was removed meanwhile, so it needs --site again: its secrets "
                "are only typed into the sites it names."
            )
        if known is None:
            known = Account(name=args.name, sites=())
        if missing := [name for name in args.remove_secret if name not in known.secrets]:
            raise CommandError(
                f"{args.name} has no secret {missing[0]}, so it cannot be removed; nothing "
                "was changed. `adam account list` shows the secrets there are."
            )
        # A value the operator gave is no longer the one the agent added.
        replaced = {*values, *args.remove_secret}
        return Account(
            name=args.name,
            sites=tuple(args.site) or known.sites,
            login=args.login if args.login is not None else known.login,
            about=args.about if args.about is not None else known.about,
            secrets={
                name: value
                for name, value in {**known.secrets, **values}.items()
                if name not in args.remove_secret
            },
            made_by_agent=known.made_by_agent,
            agent_secrets={
                name: when for name, when in known.agent_secrets.items() if name not in replaced
            },
        )

    vault.change(args.name, changed)
    print(f"{'changed' if found[-1] else 'added'} {args.name} in {vault.path}")


def _ask_secret(name: str) -> str:
    """A secret's value from the person at the terminal, unseen, or from a pipe."""
    if sys.stdin.isatty():
        value = getpass.getpass(f"Value of {name} (not shown): ")
    else:
        value = sys.stdin.readline().rstrip("\r\n")
    if not value:
        raise CommandError(f"no value was given for {name}; nothing was changed.")
    return value


def _proxy(pool: Proxies, args: argparse.Namespace) -> None:
    if args.action == "add":
        texts: list[str] = args.proxies or _read_proxies()
        for added in pool.add(texts, args.name):
            print(f"added {_shown(added)}")
        _print_free(pool)
    elif args.action == "list":
        _list_proxies(pool)
    elif args.action == "remove":
        pool.remove(args.name)
        print(f"removed {args.name}")
    elif args.action == "assign":
        chosen = pool.move(args.profile, args.name)
        print(f"{args.profile} goes out through {_shown(chosen)}")
    else:
        bound = pool.assignments().get(args.profile)
        if not pool.release(args.profile):
            raise CommandError(f"the profile {args.profile} is bound to no proxy.")
        print(
            f"released {bound} from {args.profile}. Should the profile be used again, it "
            "is given the first free proxy."
        )


def _read_proxies() -> list[str]:
    """The proxies piped in, or pasted, one per line: so no password is in a command line."""
    if sys.stdin.isatty():
        print("Paste the proxies, one per line, then press Ctrl+D:", file=sys.stderr)
    texts = [line.strip() for line in sys.stdin.read().splitlines() if line.strip()]
    if not texts:
        raise CommandError("no proxies were given; nothing was added.")
    return texts


def _list_proxies(pool: Proxies) -> None:
    proxies, bound = pool.all(), pool.assignments()
    if not proxies:
        print(
            f"No proxies in {pool.path} yet. Add them with `adam proxy add`; until then "
            "every profile goes out through [browser] proxy if it is set, else directly."
        )
    owners = {name: profile for profile, name in bound.items()}
    rows = [
        (
            proxy.name,
            proxy.address,
            proxy.username or "(no login)",
            f"profile {owners[proxy.name]}" if proxy.name in owners else "free",
        )
        for proxy in proxies
    ]
    widths = [max((len(row[column]) for row in rows), default=0) for column in range(3)]
    for name, address, user, profile in rows:
        print(f"{name:<{widths[0]}}  {address:<{widths[1]}}  {user:<{widths[2]}}  {profile}")
    known = {proxy.name for proxy in proxies}
    for profile, name in sorted(bound.items()):
        if name not in known:
            print(
                f"The profile {profile} is bound to {name}, which is not in the pool: "
                f"give it another with `adam proxy assign {profile} NAME`."
            )
    if proxies:
        _print_free(pool)


def _print_free(pool: Proxies) -> None:
    proxies, taken = pool.all(), set(pool.assignments().values())
    free = sum(proxy.name not in taken for proxy in proxies)
    print(f"{free} of {len(proxies)} {'proxy' if len(proxies) == 1 else 'proxies'} free.")


def _shown(proxy: Proxy) -> str:
    """A proxy as the operator may see it: never its password."""
    user = f" as {proxy.username}" if proxy.username else ""
    return f"{proxy.name}: {proxy.address}{user}"


def _requests(path: Path, *, ended: bool, as_json: bool, follow: bool) -> None:
    """Print the requests for a person from the daemon's record, and with `follow` what comes."""
    # Here, not at the top: the handoff package brings the web server with it.
    from .handoff import record

    follower = record.Follower(path)
    try:
        lines = follower.start()
    except OSError as error:
        raise CommandError(f"cannot read {path}: {error.strerror or error}") from None
    now = datetime.now(UTC)
    shown = [
        request for request in record.requests(lines) if ended or request.is_open(now)
    ]
    if as_json:
        chosen = lines if ended else [request.line for request in shown]
        sys.stdout.write("".join(chosen))
    else:
        for request in shown:
            print(_request_text(request, now))
        if not shown:
            print(
                "No request for a person has been recorded."
                if ended
                else "No request for a person is open."
            )
    if not follow:
        return
    print("Waiting for what is added (Ctrl+C stops).", file=sys.stderr, flush=True)
    sys.stdout.flush()
    try:
        for line in follower.lines():
            sys.stdout.write(line if as_json else _event_text(line))
            sys.stdout.flush()
    except OSError as error:
        raise CommandError(f"cannot read {path}: {error.strerror or error}") from None


def _request_text(request: Request, now: datetime) -> str:
    """A request as the operator reads it, ending in a newline.

    Everything in it came from the record, and the instructions from the
    agent: control characters in them are written out (`adam.terminal`), so
    that they cannot erase, hide or draw lines on the operator's terminal,
    such as a link of the agent's own in place of the request's.
    """
    from .terminal import shown

    reference, kind = shown(request.id, keep=""), shown(request.kind, keep="")
    head = f"{reference}  {kind}  asked {_utc(request.opened_at)}, "
    if request.outcome is not None and request.ended_at is not None:
        head += f"ended {_utc(request.ended_at)}: {shown(request.outcome, keep='')}"
    elif request.is_open(now):
        head += f"open until {_utc(request.expires_at)}"
    else:
        head += (
            f"past its time ({_utc(request.expires_at)}) with no end recorded: the daemon "
            "was probably stopped before it could end it"
        )
    lines = [head]
    if request.profile is not None or request.tab is not None:
        profile, tab = (shown(name or "?", keep="") for name in (request.profile, request.tab))
        lines.append(f"  profile {profile}, tab {tab}")
    lines += [f"  {line}" if line else "" for line in shown(request.instructions).splitlines()]
    if request.is_open(now):
        lines.append(f"  {shown(request.link, keep='')}")
    return "\n".join(lines) + "\n"


def _event_text(line: str) -> str:
    """A line added to the record, as the operator reads it, with a blank line after it."""
    from .handoff import record
    from .terminal import shown

    fields = record.parse(line)
    found = record.requests([line]) if fields and fields.get("event") == "opened" else []
    if found:
        return _request_text(found[0], datetime.now(UTC)) + "\n"
    if fields and fields.get("event") == "ended":
        at = str(fields.get("at", "")).replace("T", " ")[:16]
        said = f"{fields.get('id')}  ended {at} UTC: {fields.get('outcome')}"
        return shown(said, keep="") + "\n\n"
    return shown(line.rstrip("\n"), keep="") + "\n"


def _watch(config: Config, *, as_json: bool, new: bool) -> None:
    """Print the watch's link, with a new key first where asked."""
    # Here, not at the top: the handoff package brings the web server with it.
    from .handoff.page import origin
    from .handoff.watch import PATH, WatchError, WatchKey

    if not config.handoff.watch:
        raise CommandError(
            "the watch is off. Set watch = true under [handoff] in "
            f"{config.home / 'adam.toml'} and start the daemon again; it makes the link's key."
        )
    key_file = WatchKey(config.watch_key_file)
    try:
        key = key_file.make() if new else key_file.read()
    except WatchError as error:
        raise CommandError(str(error)) from None
    if key is None:
        raise CommandError(
            f"there is no key in {key_file.path} yet: the daemon makes it when it starts with "
            "the watch on. Start it (`adam serve`), or make one with `adam watch --new`."
        )
    base = config.handoff_base_url.rstrip("/")
    if origin(base) is None:
        raise CommandError(f"[handoff] base_url is not an http or https address: {base!r}.")
    link = f"{base}{PATH}/{key}"
    if as_json:
        print(json.dumps({"link": link}))
    else:
        print(link)
    if new:
        print(
            "adam: the key was replaced; whoever had the old link is cut off within a second.",
            file=sys.stderr,
        )


def _utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _run(
    home: Path,
    loop: AgentLoop,
    arguments: list[str],
    *,
    contained: bool = False,
    streamed: bool = False,
    fresh: bool = False,
) -> None:
    if fresh and not streamed:
        raise CommandError("--fresh is for a streamed loop (--stream): it starts a new "
                           "conversation where the loop would go on with its last one.")
    if streamed and not contained:
        raise CommandError(
            "--stream runs the loop in its streaming mode for programs, which never asks, so "
            "Adam starts it only where a container keeps the agent to its limits: "
            "`adam run --contained --stream`, in a cell."
        )
    if contained and (problems := uncontained(load_config(home))):
        raise CommandError(
            "--contained means that the place the loop runs in, such as a cell's container, "
            "keeps the agent to its limits, so the loop is started with none of its own. "
            "Here that does not hold:\n" + "\n".join(f"- {problem}" for problem in problems)
        )
    daemon = load_daemon_config(home)
    manager = load_manager_config(home)
    gate = None
    if manager.enabled:
        gate = Gate(
            command=(
                sys.executable,
                # Without the folder it is started in on Python's module path:
                # the loop runs it from workspace/, where the agent writes, and
                # a folder `adam` there would be run in Adam's place, outside
                # the loop's sandbox and as the operator.
                "-P",
                "-m",
                "adam",
                "gate",
                "--home",
                str(home.resolve()),
                "--loop",
                loop.name,
            ),
            # The manager's own limit, and a minute for everything around it.
            seconds=round(manager.timeout_minutes * 60) + 60,
        )
    shell = load_shell_config(home)
    if streamed:
        command = loop.stream_command(home, daemon, shell, arguments, gate, carry_on=not fresh)
    else:
        command = loop.command(home, daemon, shell, arguments, gate, contained=contained)
    if not (home / INSTRUCTIONS).is_file():
        raise CommandError(
            f"{home} has no {INSTRUCTIONS}, so the agent would start without "
            f"instructions. Create it with `adam init {home}`."
        )
    if not _is_listening(daemon):
        print(
            f"adam: no daemon at {daemon.url}; the agent will have no browser "
            "tools. Start it with `adam serve`.",
            file=sys.stderr,
        )
    if streamed:
        _stream(home, loop, command, manager)
        return
    if manager.enabled:
        keep_sign_in(manager, loop, os.environ)
    loop.prepare(home, contained=contained)
    os.chdir(home / WORKSPACE)
    try:
        os.execvp(command[0], command)
    except FileNotFoundError:
        raise CommandError(
            f"{loop.title}'s program, `{command[0]}`, was not found on PATH. Adam starts the "
            f"loop but does not bring it: install {loop.title}, sign in with it once, then run "
            "this again."
        ) from None


def _stream(home: Path, loop: AgentLoop, command: list[str], manager: ManagerConfig) -> None:
    """Be the supervisor of a streamed loop (`adam.stream`) until it ends; exit with its status.

    Everything before the start is as for the loop on a terminal: the sign-in
    is kept for the manager and the loop is prepared, both only once this
    supervisor holds the folder.
    """
    folder = own_folder()
    try:
        lock = stream.hold_lock(folder)
    except OSError as error:
        # Such as something other than a file in the lock's place in /tmp,
        # which the agent can write.
        raise CommandError(
            f"cannot take the lock of a streamed loop for {folder} ({error.strerror or error})."
        ) from None
    if lock is None:
        raise CommandError(
            f"a streamed loop runs for this user already (it holds {folder}); stop it first."
        )
    with lock:
        if manager.enabled:
            keep_sign_in(manager, loop, os.environ)
        loop.prepare(home, contained=True)
        supervisor = stream.Supervisor(
            folder, command, home / WORKSPACE, loop.stream_message, loop.stream_taken,
            interrupt=_interrupt_line(loop), loop=loop.name,
        )
        status = stream.supervise(supervisor)
    sys.exit(status)


def _say(words: list[str], id: str | None = None) -> None:
    """Hand the streamed loop's agent a message, from the words given or the input; print its id."""
    folder = own_folder()
    if not stream.running(folder):
        raise CommandError(
            "no streamed loop runs for this user, so the message was not kept. Start one with "
            "`adam run --contained --stream`."
        )
    if words:
        text = " ".join(words)
    else:
        if sys.stdin.isatty():
            print("Write the message, then press Ctrl+D:", file=sys.stderr)
        text = sys.stdin.read().rstrip("\n")
    print(stream.say(folder, text, id=id))


def _interrupt() -> None:
    """Ask the streamed loop's supervisor to stop the agent's turn."""
    folder = own_folder()
    if not stream.running(folder):
        raise CommandError(
            "no streamed loop runs for this user, so there is no turn to stop; nothing was "
            "kept. Start one with `adam run --contained --stream`."
        )
    # The loop the supervisor said it started; the request is its to make.
    loop = LOOPS.get(stream.newest_loop(folder) or DEFAULT_LOOP, LOOPS[DEFAULT_LOOP])
    try:
        loop.stream_interrupt("")
    except LoopError as error:
        raise CommandError(f"{error} Nothing was kept.") from None
    print(stream.interrupt(folder))


def _interrupt_line(loop: AgentLoop) -> Callable[[str], str]:
    """The loop's request to stop a turn, raising ValueError where the loop has none (`stream.Supervisor`)."""

    def line(id: str) -> str:
        try:
            return loop.stream_interrupt(id)
        except LoopError as error:
            raise ValueError(str(error)) from None

    return line


def _replies(*, follow: bool, raw: bool, partial: bool, since: int) -> None:
    """Print what the streamed loop's agent said: readably, or as the lines kept."""
    folder = own_folder()
    if partial and not raw:
        raise CommandError("--partial is for --json: the readable form leaves partial output out.")
    if not follow and not (folder / stream.EVENTS).exists() and not (folder / stream.OLD_EVENTS).exists():
        print(f"adam: nothing kept in {folder / stream.EVENTS} yet.", file=sys.stderr)
        return
    # What cannot be written in the output's encoding is escaped, not a crash.
    reconfigure: object = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="backslashreplace")
    found = stream.follow(folder, since) if follow else stream.records(folder, since)
    loop = LOOPS[DEFAULT_LOOP]
    try:
        for record in found:
            started = record.data.get("loop")
            if record.data.get("adam") == "started" and isinstance(started, str) and started in LOOPS:
                loop = LOOPS[started]
            if raw:
                event = record.event
                if partial or event is None or not loop.stream_partial(event):
                    print(record.line, flush=True)
            else:
                for line in stream.readable(record, loop.stream_lines):
                    print(line, flush=True)
    except BrokenPipeError:
        # The reader went away, as `| head` does: nothing more to print, and
        # nothing to complain about when the output is flushed at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _gate(home: Path, loop: AgentLoop) -> None:
    """Answer one stop. Nothing written on the output lets the agent stop."""
    payload = sys.stdin.read()
    try:
        manager = load_manager_config(home)
    except ConfigError as error:
        print(f"adam gate: {error}", file=sys.stderr)
        return
    if not manager.enabled:
        return
    try:
        answer = gate_stop(home, manager, loop, payload)
    except Exception as error:  # noqa: BLE001 - a broken gate must not trap the agent
        print(f"adam gate: {error}", file=sys.stderr)
        return
    sys.stdout.write(answer)


def _wake(after: str | None, note: str, *, listing: bool) -> None:
    """Set a wake-up, or show the ones set."""
    folder = own_folder()
    if listing:
        if after is not None or note:
            raise CommandError("--list takes nothing else.")
        found = wakeups.load(folder)
        if found is None:
            raise CommandError(
                f"{folder / wakeups.FILE} cannot be read. The next wake-up you set moves it "
                "aside and starts a new one."
            )
        now = datetime.now(UTC)
        for wakeup in found:
            print(wakeup.described(now))
        if not found:
            print("No wake-ups are set.")
    elif after is None:
        raise CommandError(f"say when it comes with --in, such as: {wakeups.EXAMPLE}")
    else:
        wakeup, moved = wakeups.add(folder, wakeups.duration(after), note)
        if moved is not None:
            print(
                f"adam: {folder / wakeups.FILE} could not be read, so it was moved to "
                f"{moved} and a new one started.",
                file=sys.stderr,
            )
        print(
            f"Wake-up set for {wakeup.described(wakeup.set_at)}. It comes as a message "
            f"that starts with {wakeups.TAG}."
        )
    if not wakeups.waker_running(folder):
        print(
            "adam: no waker is running here, so a wake-up comes only once one runs. Adam "
            "starts one with a loop that cannot wake the agent itself (Codex); where your "
            "loop has wake-ups of its own, use those instead.",
            file=sys.stderr,
        )


def _waker(loop: AgentLoop) -> None:
    if loop.wakes_itself:
        raise CommandError(f"the loop {loop.name} wakes the agent itself; it needs no waker.")
    wakeups.serve(own_folder(), loop.wake)


def _is_listening(daemon: DaemonConfig) -> bool:
    try:
        with socket.create_connection((daemon.host, daemon.port), timeout=1):
            return True
    except OSError:
        return False


async def _check(config: Config, url: str, *, handoff: bool) -> None:
    """Read one page in the configured browser, on a profile of its own.

    A temporary profile leaves the identity's profile alone, so this works
    while the daemon holds it.
    """
    try:
        steps = parse_steps(
            [
                {"do": "goto", "url": url},
                {"do": "read", "max_chars": 2000},
                {"do": "snapshot", "max_elements": 15},
            ]
        )
    except StepError as error:
        raise CommandError(str(error)) from None
    options = config.browser.chrome_options(Path())
    proxies = Proxies(config.proxies_file)
    if proxies.all() or proxies.assignments():
        # The proxies belong to the profiles, and this browser has none.
        if not _stays_here(url):
            raise CommandError(
                "this home has proxies, and check goes through none of them: the site would see "
                "this machine's own address. Ask the agent to open the page instead."
            )
        # Nor may that page lead anywhere else: all but this machine itself is
        # looked for at a proxy that is not there.
        options = replace(
            options, proxy=_NOWHERE, extra_args=(*options.extra_args, _ONLY_THIS_MACHINE)
        )
    _warn_if_headless(config)
    with tempfile.TemporaryDirectory(prefix="adam-check-") as folder:
        browser = ChromeBrowser(
            replace(options, profile_dir=Path(folder) / "profile"),
            human_speed=config.browser.human_speed,
        )
        try:
            page = await browser.page()
            result = await Runner(page, allow_evaluate=False).run(steps)
            print(json.dumps(result.data, indent=2, ensure_ascii=False))
            if not result.data["completed"]:
                raise CommandError(f"could not read {url}.")
            if handoff:
                await _try_handoff(config, page)
        except ChromeError as error:
            raise CommandError(str(error)) from None
        finally:
            await browser.close()


def _stays_here(url: str) -> bool:
    """Whether an address is one of this machine's own, or needs no connection."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme in ("data", "about"):
        return True
    return host is not None and is_loopback(host)


async def _try_handoff(config: Config, page: Page) -> None:
    """Hand the page to a person through the desk, served where the daemon would serve it."""
    import uvicorn
    from starlette.applications import Starlette

    from .daemon import tell_operator
    from .handoff import Desk, protect_uvicorn_logs

    host, port = config.handoff.host, config.handoff.port
    if not _port_is_free(host, port):
        raise CommandError(
            f"{host}:{port}, where [handoff] puts the desk, is taken, probably by the "
            "daemon. Stop it first: the handoff link must reach this command instead."
        )
    desk = Desk(base_url=config.handoff_base_url, notify=tell_operator)
    protect_uvicorn_logs()
    server = uvicorn.Server(
        uvicorn.Config(Starlette(routes=desk.routes()), host=host, port=port, log_level="warning")
    )
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if serving.done():
                raise CommandError(f"could not serve the handoff page on {host}:{port}.")
            await asyncio.sleep(0.05)
        # The person answers the page's dialogs, and the tabs they open stay.
        page.accept_dialogs = page.close_new_tabs = False
        handoff = await desk.open(
            page.session,
            kind="other",
            instructions="This is a test of the handoff. Look around the page, try it with "
            "your mouse and keyboard, then press Done and write a short note.",
            timeout_s=config.handoff.timeout_minutes * 60,
        )
        print("Waiting for the person to finish (Ctrl+C stops).", file=sys.stderr)
        waiting = asyncio.create_task(desk.wait(handoff.id))
        await asyncio.wait({waiting, serving}, return_when=asyncio.FIRST_COMPLETED)
        if not waiting.done():
            waiting.cancel()
            raise CommandError("the handoff server stopped before the person finished.")
        finished = waiting.result()
        page.accept_dialogs = page.close_new_tabs = True
        outcome = {"status": finished.status, "note": finished.note, **await page.location()}
        print(json.dumps(outcome, indent=2, ensure_ascii=False))
    finally:
        await desk.close()
        server.should_exit = True
        await asyncio.gather(serving, return_exceptions=True)


def _warn_if_headless(config: Config) -> None:
    if config.browser.headless:
        print(f"adam: warning: {HEADLESS_WARNING}", file=sys.stderr, flush=True)


def _port_is_free(host: str, port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True
