#!/usr/bin/env python3
"""The host's Adam command. Python 3.11+ and Docker, no Python packages.

The operator owns DIR/adam.toml. Never take Docker arguments, image names
or host paths from the agent home. Its adam.toml is a derived copy with
only the settings the loop and daemon need.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple, TextIO

CELL = Path(__file__).resolve().parent / "cell" / "cell.sh"
DEFAULT = Path("/srv/agents") if os.getuid() == 0 else Path.home() / ".local/share/adam/agents"
NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?")
BROWSERS = "chromium, /path/to/linux-bundle/chrome, or image:REPOSITORY:TAG (trusted Adam base)"
LOOPS = ("claude", "codex")
# The settings an agent ran with, kept beside its home while a restart or an
# update is not confirmed. As long as this file is there, the containers that
# were set aside are the ones to trust.
BEFORE = "before-update.toml"
# The lock of the agent that is being changed (see `alone`), and the commands
# of cell.sh that hold it too: they may outlive a command that is killed.
held: list[int] = []
CHANGES = ("adam", "up", "down", "restore", "forget")


class Error(Exception):
    pass


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="adam", description="Run Claude Code or Codex on this machine with Docker.",
        epilog=f"ADAM_AGENTS_DIR sets the agents folder (default: {DEFAULT}).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser(
        "create", help="configure, check and start an agent",
        description="With just a name on a terminal, ask about the loop, browser and proxies. "
        "With options or piped input, use defaults for omitted settings.",
    )
    create.add_argument("name")
    create.add_argument("--loop", choices=LOOPS, help="default: claude")
    create.add_argument("--browser", help=BROWSERS)
    create.add_argument("--port", type=int, help="desk port (default: first unused from 8766)")
    create.add_argument("--proxies", type=Path, help="read proxies from this file")
    create.add_argument("--no-start", action="store_true", help="leave the new agent stopped")
    create.add_argument("--defaults", action="store_true", help="skip the interactive questions")
    for command, help_text in (
        ("start", "start with the saved settings"),
        ("stop", "stop the agent and keep its files"),
        ("restart", "check settings, then stop and start"),
        ("attach", "open the terminal (Ctrl+B then D to leave it running)"),
        ("logs", "show daemon logs, including private links"),
        ("requests", "show open requests for a person and their private links"),
        ("status", "show one agent or all agents"),
        ("doctor", "check Docker, and optionally an agent's browser offline"),
        ("update", "move one running agent, or all of them, to this checkout's version"),
    ):
        sub = commands.add_parser(command, help=help_text, description=help_text)
        sub.add_argument("name", nargs="?" if command in ("status", "doctor", "update") else None)
        if command in ("logs", "requests"):
            sub.add_argument("--follow", action="store_true")
    browser = commands.add_parser("browser", help="check and save a browser for the next start")
    browser.add_argument("action", choices=["set"])
    browser.add_argument("name")
    browser.add_argument("browser", help=BROWSERS)
    for command, actions, help_text in (
        ("account", ["set", "list", "remove"],
         "account set NAME github --site github.com --secret password"),
        ("proxy", ["add", "list", "remove", "assign", "release"], "proxy add NAME < proxies.txt"),
    ):
        sub = commands.add_parser(command, help=help_text, epilog=f"Example: adam {help_text}")
        sub.add_argument("action", choices=actions)
        sub.add_argument("name")
        sub.add_argument("args", nargs=argparse.REMAINDER)
    return parser.parse_args()


def write(path: Path, content: str | bytes, mode: int = 0o600) -> None:
    # Through the open file: whoever can write to the folder could put a link
    # in place of its name, and this may run as root.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content.encode() if isinstance(content, str) else content)
            os.fchmod(file.fileno(), mode)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read(path: Path) -> bytes:
    """A settings file in the agent's home, which the daemon's container can write to."""
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(file, "rb") as opened:
        content = opened.read(2**20 + 1) if stat.S_ISREG(os.fstat(file).st_mode) else None
    if content is None or len(content) > 2**20:
        raise Error(f"{path} is not a settings file.")
    return content


@contextlib.contextmanager
def alone(directory: Path) -> Iterator[None]:
    """One command at a time takes an agent's containers down or up."""
    file = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(file)
        yield
    except BlockingIOError:
        raise Error(f"Another adam command is changing {directory.name}. Wait for it to end.") from None
    finally:
        held.clear()
        os.close(file)


def settled() -> dict[str, str]:
    """The environment without what would choose images or waits for cell.sh:
    a managed agent has those from its settings."""
    return {key: value for key, value in os.environ.items() if not key.startswith("ADAM_")}


def run(*words: str, env: dict[str, str] | None = None, stdin: TextIO | int | None = None,
        capture: bool = False) -> str:
    result = subprocess.run(
        words, check=True, env=env or settled(), stdin=stdin, text=True, capture_output=capture,
        pass_fds=held if words[0] == str(CELL) and words[1] in CHANGES else (),
    )
    return result.stdout or ""


def validate_browser(browser: str) -> None:
    if browser == "chromium":
        return
    if browser.startswith("image:") and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", browser[6:]):
        return
    if not Path(browser).is_absolute():
        raise Error(f"Choose {BROWSERS}.")
    if not Path(browser).is_file() or not os.access(browser, os.X_OK) or Path(browser).is_symlink():
        raise Error("Choose an executable file in a dedicated Linux browser directory.")


def tables(text: str) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(text)
    if not all(isinstance(value, dict) for value in data.values()):
        raise Error("Use named tables in adam.toml.")
    return data


class Agent:
    def __init__(self, directory: Path, text: str):
        self.directory = directory
        self.name = directory.name
        config = tables(text)
        settings = config.pop("agent", {})
        if unknown := settings.keys() - {"loop", "browser", "seccomp"}:
            raise Error(f"Unknown [agent] keys: {', '.join(sorted(unknown))}.")
        self.loop: str = settings.get("loop", "")
        source = settings.get("browser")
        if self.loop not in LOOPS or not isinstance(source, str):
            raise Error("Set [agent] loop to claude or codex and browser to a string.")
        self.browser = source
        validate_browser(self.browser)
        if source.startswith("/"):
            bundle = Path(source).resolve().parent
            if directory.is_relative_to(bundle) or bundle.is_relative_to(directory.parent):
                raise Error("Keep the dedicated browser bundle separate from the agents folder.")
        self.options: list[str] = []
        if "seccomp" in settings:
            path = settings["seccomp"]
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise Error("[agent] seccomp needs an absolute file path.")
            if Path(path).resolve().is_relative_to(directory.parent):
                raise Error("Keep the system-call filter outside the agents folder.")
            self.options = ["--seccomp", path]

        # A browser switch never opens the previous browser's cookie store.
        # The full reference matters: two registries can have the same tag.
        key = hashlib.sha256(self.browser.encode()).hexdigest()[:20]
        browser = config.setdefault("browser", {})
        if "executable" in browser or "profiles_dir" in browser:
            raise Error("Use [agent] browser. Adam selects its executable and profiles directory.")
        browser["profiles_dir"] = f"~/.adam/profiles/{key}"
        self.runtime = runtime_config(config)
        self.env = settled()
        if self.browser.startswith("image:"):
            self.env["ADAM_BASE_IMAGE"] = self.browser[6:]
        elif self.browser != "chromium":
            self.env["ADAM_BROWSER_EXECUTABLE"] = self.browser

    def cell(self, *args: str, stdin: TextIO | int | None = None, capture: bool = False) -> str:
        return run(str(CELL), *args, env=self.env, stdin=stdin, capture=capture)

    def adam(self, *args: str, stdin: TextIO | None = None) -> None:
        self.cell("adam", "--cell", str(self.directory), *args, stdin=stdin)

    def init(self, *, started: bool = False) -> None:
        """Create what the home lacks, as after a create that stopped half way."""
        home = self.directory / "home"
        if started and not (home / "adam.toml").exists():
            # New ones would pass for what the containers ran on.
            raise Error(f"The settings the containers of {self.name} were started with are gone (home/adam.toml). "
                        f"adam stop {self.name} and then adam start {self.name} start it on those in "
                        f"{self.directory / 'adam.toml'}.")
        if all((home / item).exists() for item in ("adam.toml", "AGENTS.md", "wiki", "workspace")):
            return
        if (home / "wiki").exists() and not (home / "AGENTS.md").exists():
            print(f"{home / 'AGENTS.md'} was missing. It gets the text Adam ships with: "
                  "put your own instructions back.", file=sys.stderr)
        # The input can be the proxies or secrets for the command after this one.
        self.cell("adam", "--cell", str(self.directory), "init", "--contained",
                  stdin=subprocess.DEVNULL, capture=True)

    def prepare(self, *, build: bool = False, offline: bool = False) -> None:
        if not build:
            try:
                self.cell("built", capture=True)
            except subprocess.CalledProcessError:
                if offline:
                    raise Error(f"Missing images. adam restart {self.name} builds them, or adam start "
                                f"{self.name} if it is stopped.") from None
                build = True
        if build:
            print("Preparing Adam. The first build can take a few minutes…", flush=True)
            self.cell("build", capture=True)

    def current(self) -> bool:
        """Whether both containers run on the images this checkout builds."""
        def ids(kind: str, *names: str) -> list[str]:
            field = "{{.Id}}" if kind == "image" else "{{.Image}}"
            return run("docker", kind, "inspect", "--format", field, *names, capture=True).split()
        names = self.cell("images", capture=True).split()
        return ids("image", *names) == ids("container", f"{self.name}-daemon", f"{self.name}-loop")

    def check(self, *, build: bool, offline: bool = False) -> None:
        self.prepare(build=build, offline=offline)
        # A failed check must leave the running agent and its files alone.
        with tempfile.TemporaryDirectory(dir=self.directory.parent) as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            write(home / "adam.toml", self.runtime, 0o644)
            options = self.directory / "daemon-options"
            if options.is_file():
                (Path(tmp) / "daemon-options").symlink_to(options)
            output = self.cell("check", "--cell", tmp, *self.options, capture=True)
            try:
                result = json.loads(output)
            except json.JSONDecodeError:
                raise Error("The browser image did not return Adam's check result.") from None
            match result:
                case {"completed": True, "title": "ok"}:
                    pass
                case _:
                    raise Error("The browser did not read the test page.")
        print(f"Browser check passed ({self.browser}).", flush=True)

    def rehearse(self, states: dict[str, Container]) -> None:
        """Find what would keep the agent from starting again, before it is taken down."""
        with tempfile.TemporaryDirectory(dir=self.directory.parent) as tmp:
            settings = Path(tmp) / "adam.toml"
            write(settings, self.runtime, 0o644)
            self.cell("up", "--cell", str(self.directory), "--name", self.name,
                      "--loop", self.loop, *self.options,
                      "--dry-run", "--settings", str(settings), capture=True)
        host, port = desk(self.runtime)
        if "daemon" in states and states["daemon"].state in ("running", "restarting", "paused"):
            # The daemon itself holds the port it was started with.
            if port == desk(read(self.directory / "home/adam.toml").decode())[1]:
                return
        if reason := unavailable(host, port):
            raise Error(f"Cannot use {host}:{port} for the desk: {reason}. "
                        "Change [handoff] in adam.toml.")

    def configure(self) -> None:
        write(self.directory / "home/adam.toml", self.runtime, 0o644)

    def start(self) -> None:
        self.configure()
        # Adam's part of the instructions, as the version that starts has it.
        said = self.cell("adam", "--cell", str(self.directory), "init", "--instructions",
                         stdin=subprocess.DEVNULL, capture=True)
        print("".join(f"{line}\n" for line in said.splitlines() if line.startswith("kept ")), end="")
        self.cell("up", "--cell", str(self.directory), "--name", self.name,
                  "--loop", self.loop, *self.options, capture=True)
        print(f"Waiting for {self.name} to come up…", flush=True)
        self.cell("ready", "--name", self.name, capture=True)
        print(f"Started {self.name} with {self.loop}. Open it with adam attach {self.name}.")

    def replace(self) -> None:
        """Start the agent anew, and go back to what it had if that fails."""
        before = self.directory / BEFORE
        # Left by a replacement that was confirmed.
        self.cell("forget", "--name", self.name, capture=True)
        write(before, read(self.directory / "home/adam.toml"))
        try:
            self.cell("down", "--keep", "--name", self.name, capture=True)
            self.start()
        except BaseException:
            print(f"{self.name} did not start.", file=sys.stderr)
            try:
                go_back(self.directory)
            except Error as error:
                print(error, file=sys.stderr)
            raise
        before.unlink()
        try:
            self.cell("forget", "--name", self.name, capture=True)
        except subprocess.CalledProcessError as error:
            print(f"{error.stderr}The old containers of {self.name} are still there. "
                  "The next restart removes them.", file=sys.stderr)


def put_back_settings(directory: Path) -> None:
    before, now = read(directory / BEFORE), directory / "home/adam.toml"
    try:
        write(now, before, 0o644)
    except OSError:
        # No obstacle, as on a full disk, where they did not change, as in most updates.
        if read(now) != before:
            raise


def go_back(directory: Path) -> None:
    """Bring back what the agent ran before a start that was not confirmed.
    Can be repeated until it works."""
    name = directory.name

    def cell(*args: str) -> None:
        run(str(CELL), *args, stdin=subprocess.DEVNULL, capture=True)

    print(f"Going back to what {name} ran before…", file=sys.stderr, flush=True)
    problem = ""
    try:
        # The new daemon goes first: until then it can write to the home.
        cell("restore", "--name", name, "--stopped")
        try:
            put_back_settings(directory)
        except (Error, OSError) as error:
            # With the newer ones the old browser could open the profile of
            # another browser, or go out through another proxy.
            raise Error(f"Could not put back the settings of {name}: {error}\n"
                        "Its old containers are back but stay stopped, so that they do not run on "
                        f"the newer settings. Once this is solved, adam start {name} starts them.") from None
        try:
            cell("adam", "--cell", str(directory), "init", "--instructions")
        except subprocess.CalledProcessError as error:
            # No later try would do better where the version does not know the
            # option, as 0.1.0, or its image lost its name, which had no
            # version in it then.
            if re.search("unrecognized arguments: --instructions|can no longer be started", error.stderr):
                print(f"The version {name} goes back to cannot put back its own part of AGENTS.md, "
                      "so that part may be the newer version's.", file=sys.stderr)
            else:
                problem = f"Could not put back the instructions of {name}: {error.stderr}"
        cell("restore", "--name", name)
    except subprocess.CalledProcessError as error:
        raise Error(f"{error.stderr}Could not start what {name} ran before. adam restart {name} tries "
                    f"again. adam stop {name} and then adam start {name} start afresh with "
                    "the agent's files.") from None
    if problem:
        raise Error(f"{problem}\nIts old containers were started again. adam restart {name} tries the rest again.")
    (directory / BEFORE).unlink()
    try:
        cell("ready", "--name", name)
    except subprocess.CalledProcessError as error:
        raise Error(f"{error.stderr}The old containers of {name} are back, but the agent does "
                    f"not work. See adam attach {name}.") from None
    print(f"{name} runs again as before.", file=sys.stderr)


def runtime_config(config: dict[str, dict[str, Any]]) -> str:
    """The runtime accepts flat tables of scalar values and lists of scalars."""
    lines = ["# Generated by adam. Edit the operator's adam.toml one directory above."]
    for table, fields in config.items():
        lines.append(f"[{json.dumps(table)}]")
        for key, value in fields.items():
            lines.append(f"{json.dumps(key)} = {json.dumps(value, ensure_ascii=False)}")
    text = "\n".join(lines) + "\n"
    if tables(text) != config:
        raise Error("Unsupported settings in adam.toml.")
    return text


def initial_config(loop: str, browser: str, port: int) -> str:
    return f"""# Edit here and run adam restart. Keep secrets in the vault.
[agent]
loop = {json.dumps(loop)}
# {BROWSERS}. A switch keeps each browser's profiles separate.
browser = {json.dumps(browser, ensure_ascii=False)}
# seccomp = "/absolute/path/to/custom-filter.json"

[daemon]
host = "daemon"
allow_remote = true

[handoff]
port = {port}

[manager]
enabled = true
goal = ""

[browser]
"""


def switch(text: str, browser: str) -> str:
    """Change one line without dropping the operator's comments or other settings."""
    validate_browser(browser)
    expected = tables(text)
    if "agent" not in expected:
        raise Error("Missing [agent] in adam.toml.")
    expected["agent"]["browser"] = browser
    changed = re.sub(r"(?m)^([ \t]*browser[ \t]*=[ \t]*).*$",
                     lambda m: m[1] + json.dumps(browser, ensure_ascii=False), text, count=1)
    if tables(changed) != expected:
        raise Error("Edit [agent] browser in adam.toml directly, then restart.")
    return changed


def agents(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(d for d in root.iterdir() if NAME.fullmatch(d.name)
                  and not d.is_symlink() and (d / "adam.toml").is_file())


def choose_port(root: Path) -> int:
    used = {tables((d / "adam.toml").read_text()).get("handoff", {}).get("port", 8766)
            for d in agents(root)}
    port = 8766
    while port <= 65535:
        if port not in used:
            try:
                with socket.socket() as test:
                    test.bind(("127.0.0.1", port))
                return port
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
        port += 1
    raise Error("No desk port available.")


def desk(text: str) -> tuple[str, int]:
    handoff = tables(text).get("handoff", {})
    return handoff.get("host", "127.0.0.1"), handoff.get("port", 8766)


def unavailable(host: str, port: int) -> str | None:
    """Why nothing can listen there. Other errors are left for Docker to judge."""
    try:
        family, _, _, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
        with socket.socket(family) as test:
            # Connections that just ended do not count, only another listener.
            test.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            test.bind(address)
    except OSError as error:
        if error.errno in (errno.EADDRINUSE, errno.EADDRNOTAVAIL):
            return error.strerror
    return None


class Container(NamedTuple):
    state: str
    image: str


def version(image: str) -> str:
    return image.rpartition(":")[2]


def containers(directory: Path) -> dict[str, Container]:
    # Docker names are global. Never attach to or take down another folder's agent.
    name = directory.name
    rows = run("docker", "ps", "-a", "--filter", f"name=^/{name}-(daemon|loop)(-previous)?$",
               "--format", '{{.Names}} {{.State}} {{.Image}} {{.Label "adam.folder"}}', capture=True)
    states: dict[str, Container] = {}
    for row in rows.splitlines():
        container, state, image, folder = row.split(" ", 3)
        if folder != str(directory):
            raise Error(f"Another installation owns {container}. Choose a different name.")
        if not container.endswith("-previous"):
            states[container.removeprefix(name + "-")] = Container(state, image)
    return states


def create(args: argparse.Namespace, directory: Path) -> None:
    if directory.exists() or directory.is_symlink() or containers(directory):
        raise Error(f"{directory.name} already exists. Choose another name or use adam start.")
    if sys.stdin.isatty() and not any((args.loop, args.browser, args.port, args.proxies,
                                     args.no_start, args.defaults)):
        args.loop = input("Loop (claude/codex) [claude]: ").strip() or "claude"
        args.browser = input(f"Browser ({BROWSERS}) [chromium]: ").strip() or "chromium"
        path = input("Proxies file (Enter to skip): ").strip()
        if path:
            args.proxies = Path(path).expanduser()
    port = args.port if args.port is not None else choose_port(directory.parent)
    if not 1 <= port <= 65535 or port == 8765:
        raise Error("Choose a desk port from 1 to 65535 other than 8765.")
    if args.proxies and not args.proxies.is_file():
        raise Error("Choose a readable proxies file.")
    text = initial_config(args.loop or "claude", args.browser or "chromium", port)
    agent = Agent(directory, text)
    directory.parent.mkdir(parents=True, exist_ok=True)
    agent.check(build=True)
    # The folder appears with its settings and, until they are imported, the
    # mark for its proxies: the other commands can finish what stops after this.
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        new = Path(tmp) / "agent"
        new.mkdir(mode=0o700)
        write(new / "adam.toml", text)
        if args.proxies:
            (new / ".proxies-pending").touch()
        new.rename(directory)
    agent.init()
    agent.configure()
    if args.proxies:
        try:
            with args.proxies.open() as proxies:
                agent.adam("proxy", "add", stdin=proxies)
        except (OSError, subprocess.CalledProcessError):
            raise Error(
                f"Import failed. Before starting, run adam proxy add {directory.name} < FILE."
            ) from None
        (directory / ".proxies-pending").unlink()
    print(f"Settings: {directory / 'adam.toml'}")
    if not args.no_start:
        with alone(directory):
            agent.start()


def manage(args: argparse.Namespace, directory: Path) -> None:
    name = directory.name
    if directory.is_symlink() or not (directory / "adam.toml").is_file():
        raise Error(f"No managed agent {name} here. Use adam create {name} for a new agent.")
    changes = args.command in ("start", "stop", "restart", "update")
    with alone(directory) if changes else contextlib.nullcontext():
        perform(args, directory)


def perform(args: argparse.Namespace, directory: Path) -> None:
    name = directory.name
    command = args.command
    config = directory / "adam.toml"
    states = containers(directory)
    if command == "stop":
        run(str(CELL), "down", "--name", name, capture=True)
        # Fails where one of those that were set aside stays.
        run(str(CELL), "forget", "--name", name, capture=True)
        # With no container left there is nothing to go back to.
        (directory / BEFORE).unlink(missing_ok=True)
        print(f"Stopped {name}.")
        return
    if command in ("attach", "logs"):
        action = "links" if command == "logs" else "attach"
        flags = ["--follow"] if command == "logs" and args.follow else []
        run(str(CELL), action, "--name", name, *flags)
        return
    if command == "status":
        loop, daemon = (states[part].state if part in states else "stopped" for part in ("loop", "daemon"))
        line = f"{name}   loop: {loop}   daemon: {daemon}"
        if "loop" in states:
            line += f"   version: {version(states['loop'].image)}"
            newest = version(run(str(CELL), "images", capture=True).split()[1])
            if version(states["loop"].image) != newest:
                command = "update" if "running" in (loop, daemon) else "restart"
                line += f" (adam {command} {name} moves it to {newest})"
        if (directory / BEFORE).exists():
            line += f"   (its last restart or update is not finished; if none runs: adam restart {name})"
        print(line)
        return
    if any((directory / item).is_symlink()
           for item in ("home", "state", "loop", "adam.toml", "daemon-options")):
        raise Error("Managed folders and settings must not be symlinks.")
    if command in ("start", "restart", "update") and (directory / BEFORE).exists():
        # Before anything about the new version or the new settings can fail.
        print(f"The last restart or update of {name} was cut off.", file=sys.stderr)
        go_back(directory)
        if command == "start":
            return
        states = containers(directory)
    if command == "start" and states:
        raise Error(f"Use adam restart {name} to replace its existing containers.")
    if command == "update" and "running" not in [container.state for container in states.values()]:
        print(f"{name} is stopped. adam {'restart' if states else 'start'} {name} starts it on this version.")
        return
    if (directory / "daemon-options").is_dir():
        raise Error("daemon-options must be a regular file.")
    if (directory / "daemon-image").exists():
        raise Error("Use [agent] browser in adam.toml instead of daemon-image.")
    text = config.read_text()
    if command == "browser":
        text = switch(text, args.browser)
    agent = Agent(directory, text)
    pending = directory / ".proxies-pending"
    if command in ("account", "proxy", "requests") and "daemon" not in states:
        agent.prepare()
    if command in ("account", "proxy"):
        if command == "proxy" and args.action == "add" and args.args:
            raise Error("Pass proxies on standard input: adam proxy add NAME < proxies.txt")
        agent.init(started=bool(states))
        agent.adam(command, args.action, *args.args)
        if command == "proxy" and args.action == "add":
            pending.unlink(missing_ok=True)
    elif command == "requests":
        agent.adam("requests", *(["--follow"] if args.follow else []))
    else:
        if pending.exists() and command in ("start", "restart", "update"):
            raise Error(f"Proxy import incomplete. Run adam proxy add {name} < FILE first.")
        running = [container.state for container in states.values()] == ["running", "running"]
        agent.check(build=command == "update", offline=command == "doctor")
        if command == "doctor":
            return
        if command == "browser":
            write(config, text)
            print(f"Saved. Run adam restart {name} to switch. Previous browser profiles are kept.")
            return
        if command == "update" and running and agent.current():
            print(f"{name} runs this version already. If you changed its settings, adam restart {name} applies them.")
            return
        agent.init(started=bool(states))
        if states:
            agent.rehearse(states)
        if len(states) == 2:
            agent.replace()
        else:
            # Half an agent is nothing to go back to.
            if states:
                agent.cell("down", "--name", name, capture=True)
            agent.start()
        if command == "update":
            print(f"Updated {name}. Send it a message to go on with its work.")


def main() -> None:
    args = arguments()
    root = Path(os.environ.get("ADAM_AGENTS_DIR", DEFAULT)).expanduser().resolve()
    if args.name is not None and not NAME.fullmatch(args.name):
        raise Error("Use a name of 1–42 lowercase letters, digits or internal hyphens.")
    if args.name is None:
        run("docker", "info", capture=True)
        if args.command == "doctor":
            print(f"Docker is available. Agents folder: {root}")
        else:
            failed = False
            for directory in agents(root):
                try:
                    manage(args, directory)
                except (Error, OSError) as error:
                    print(f"{directory.name}   {error}", file=sys.stderr)
                    failed = True
                except subprocess.CalledProcessError:
                    if args.command != "update":
                        raise
                    print(f"Stopped at {directory.name}. Agents after it were not updated.",
                          file=sys.stderr)
                    raise
                if failed and args.command == "update":
                    sys.exit(f"adam: stopped at {directory.name}. Agents after it were not updated.")
            if failed:
                sys.exit(1)
        return
    directory = root / args.name
    if args.command == "create":
        create(args, directory)
    else:
        manage(args, directory)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr[-3000:].strip(), file=sys.stderr)
        sys.exit(error.returncode)
    except (Error, OSError, ValueError, TypeError) as error:
        sys.exit(f"adam: {error}")
    except (EOFError, KeyboardInterrupt):
        sys.exit(130)
