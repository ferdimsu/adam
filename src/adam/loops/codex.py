"""Launching OpenAI's Codex CLI as Adam's agent loop, in a container only.

Adam does not yet hold Codex to the home's limits with Codex's own permissions and sandbox, so it
starts Codex only where a container holds them, with `--dangerously-bypass-approvals-and-sandbox`.
Everything else travels as `-c` settings in TOML on the command line (`overrides`), the gate among
them as a Stop hook. Codex cannot wake its agent by itself, so Adam's waker hands it each wake-up
with `codex queue` (`wake`, `adam.wakeups`). What this launch relies on is Codex 0.173.0's.
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ..config import CONFIG_FILE, DaemonConfig, ShellConfig, own_folder
from ..wakeups import pending, start_waker, waker_running
from .base import Answer, Gate, LoopError, NotYet, StopEvent, WakeError
from .transcript import clip, keep_last, tail_entries

# What signs Codex in without a login it stored itself: an API key, or an
# access token (`OPENAI_API_KEY` does not, in 0.173.0).
CREDENTIALS = ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
# How long Codex waits for the daemon's MCP server to start, and for one tool
# call. A tool call may wait for a person for up to `WAIT_SECONDS` (in
# `agent_tools`) before it returns and is resumed, and a browser step takes
# time of its own besides, so the limit for one call stays well above that.
STARTUP_SECONDS = 30
TOOL_SECONDS = 120
# A file Codex reads in place of AGENTS.md in the same folder.
OVERRIDE = "AGENTS.override.md"
# In Adam's own folder: the session the gate was handed last, for the waker.
THREAD_FILE = "codex-thread.json"
# How long `codex queue` may take; it normally ends at once.
QUEUE_SECONDS = 60
# Why `adam run --stream` refuses Codex. Its `codex exec --json` writes JSON
# lines for one task and ends, and its `app-server` is marked experimental in
# `codex --help` (0.173.0); Adam speaks neither as a session that stays open.
NO_STREAM = (
    "Adam has no streamed mode for Codex: `codex exec --json` runs one task and ends, and "
    "Adam does not speak Codex's experimental app server. Run Codex in its tmux session "
    "(without --stream), or stream with --loop claude."
)


def toml_string(text: str) -> str:
    """`text` as a TOML basic string: for a value, or for a key in a table header."""
    escaped: list[str] = []
    for character in text:
        if character in '"\\':
            escaped.append("\\" + character)
        elif character != "\t" and (character < " " or character == "\x7f"):
            escaped.append(f"\\u{ord(character):04X}")
        else:
            escaped.append(character)
    return '"' + "".join(escaped) + '"'


def _stop_hook(gate: Gate) -> str:
    handler = (
        f"{{type = {toml_string('command')}, command = {toml_string(shlex.join(gate.command))}, "
        f"timeout = {gate.seconds}}}"
    )
    return f"[{{hooks = [{handler}]}}]"


def overrides(daemon: DaemonConfig, gate: Gate | None = None) -> list[str]:
    """The `-c key=value` settings of a contained launch, each value in TOML."""
    # Both time limits are set: Codex's documentation and its source disagree about the defaults.
    server = (
        f"{{url = {toml_string(daemon.url)}, "
        f"startup_timeout_sec = {float(STARTUP_SECONDS)}, "
        f"tool_timeout_sec = {float(TOOL_SECONDS)}}}"
    )
    settings = [
        f"mcp_servers.adam={server}",
        # The home is the project root, so its AGENTS.md is read from workspace/.
        f"project_root_markers=[{toml_string(CONFIG_FILE)}]",
        "check_for_update_on_startup=false",
    ]
    if gate is not None:
        settings.append(f"hooks.Stop={_stop_hook(gate)}")
    return settings


def command(
    home: Path,
    daemon: DaemonConfig,
    arguments: list[str],
    gate: Gate | None = None,
) -> list[str]:
    """The `codex` command line of a contained launch, to be run from the home's workspace.

    Codex's own options come first, so that the operator's arguments may
    start with a subcommand such as `resume --last`, which takes them over.
    """
    # --no-daemon keeps Codex off the shared background server, which updates itself.
    line = ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"]
    for setting in overrides(daemon, gate):
        line += ["-c", setting]
    if gate is not None:
        # The hook comes from the command line, not from a file the agent could change.
        # Without this flag, a hook from anywhere but the system's configuration waits
        # for a person to review it.
        line.append("--dangerously-bypass-hook-trust")
    return [*line, *arguments]


def codex_home() -> Path:
    """Codex's own folder: the one `CODEX_HOME` names, else `~/.codex`."""
    folder = os.environ.get("CODEX_HOME")
    return Path(folder).expanduser() if folder else Path.home() / ".codex"


def user_config_file() -> Path:
    """Codex's user configuration, in its own folder (`codex_home`)."""
    return codex_home() / "config.toml"


def trust(path: Path, home: Path) -> None:
    """Say in the user configuration at `path` that the agent home is a trusted project.

    Codex would otherwise ask once, on a screen of its own, whether to trust
    the folder. The rest of the file is kept as it is: the table is appended.
    A file that already decides about the home, or that is not TOML, is left
    alone, and then Codex asks.
    """
    root = str(home.resolve())
    asks = f"Codex will ask whether to trust {root}"
    table = f"[projects.{toml_string(root)}]\ntrust_level = {toml_string('trusted')}\n"
    written = table
    if path.exists():
        try:
            text = path.read_text()
            entry = _project(tomllib.loads(text), root)
        except (OSError, ValueError):  # TOMLDecodeError and UnicodeDecodeError among them
            print(f"adam: {path} is not TOML, so it was left alone; {asks}.", file=sys.stderr)
            return
        if entry is not None:
            level = _trust_level(entry)
            if level == "trusted":
                return
            said = f" as {level}" if isinstance(level, str) else ""
            print(f"adam: {path} already lists {root}{said}, so it was left alone; {asks}.",
                  file=sys.stderr)
            return
        separator = "" if not text else "\n" if text.endswith("\n") else "\n\n"
        written = text + separator + table
        try:
            if _trust_level(_project(tomllib.loads(written), root)) != "trusted":
                raise ValueError(root)
        except ValueError:
            # Such as `projects = {...}` on one line, which no later table may add to.
            print(f"adam: {path} cannot take a table for {root} at its end, so it was left "
                  f"alone; {asks}.", file=sys.stderr)
            return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written beside it and moved over it, so the file is never half written.
        handle, name = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".toml")
        temporary = Path(name)
        try:
            with os.fdopen(handle, "w") as file:
                file.write(written)
            if path.exists():
                temporary.chmod(path.stat().st_mode & 0o777)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as error:
        print(f"adam: cannot write {path} ({error.strerror}); {asks}.", file=sys.stderr)


def _project(config: dict[str, Any], root: str) -> object:
    """What the configuration lists for the project at `root`, or None."""
    projects = config.get("projects")
    return cast(dict[str, object], projects).get(root) if isinstance(projects, dict) else None


def _trust_level(entry: object) -> object:
    return cast(dict[str, object], entry).get("trust_level") if isinstance(entry, dict) else None


def stop_event(payload: str, folder: Path | None = None, now: datetime | None = None) -> StopEvent:
    """What a Stop hook is handed, as Adam's gate reads it.

    Nothing Codex runs wakes the agent again: background work that ends
    starts no turn, so there is none to report. Adam's waker does wake it,
    from the wake-ups in `folder`, Adam's own folder: with it, the session is
    remembered there for the waker (`remember_thread`), the wake-ups the agent
    set are reported, and the agent can be woken where a waker runs. Without
    it, nothing will wake the agent, and the event says so.
    """
    found = json.loads(payload)
    if not isinstance(found, dict):
        raise ValueError("the hook's input is not a JSON object")
    data = cast(dict[str, Any], found)
    rollout = data.get("transcript_path")
    last_message = str(data.get("last_assistant_message") or "")
    work = recent_work(Path(rollout)) if isinstance(rollout, str) and rollout else ""
    held = data.get("stop_hook_active") is True
    if folder is None:
        return StopEvent(last_message=last_message, recent_work=work, can_wake=False, held=held)
    session = data.get("session_id")
    if isinstance(session, str) and session:
        remember_thread(folder, session)
    now = now or datetime.now(UTC)
    return StopEvent(
        last_message=last_message,
        recent_work=work,
        wakeups=tuple(clip(wakeup.described(now)) for wakeup in pending(folder)),
        can_wake=waker_running(folder),
        held=held,
    )


def remember_thread(folder: Path, thread: str) -> None:
    """Keep `thread` as the session the waker hands wake-ups to, with when the loop started.

    The gate calls it at each stop with the session it was handed. Never
    raises: a stop must not fail for it, and the waker has a way to find the
    session without it (`thread`).
    """
    _write_thread(folder, {**_thread_record(folder), "thread": thread})


def forget_thread(folder: Path, now: datetime | None = None) -> None:
    """Forget the session the gate was handed, and note when the loop starts.

    `prepare` calls it: a loop started again may start a new session, and a
    wake-up handed to the old one would wait until that is resumed.
    """
    _write_thread(folder, {"since": (now or datetime.now(UTC)).isoformat()})


def thread(folder: Path, sessions: Path | None = None) -> str | None:
    """The session wake-ups are handed to: the one the gate was handed last, else the newest one.

    The newest is the interactive session whose rollout file was written last
    since the loop started (`forget_thread`), so that one the agent ran itself
    with `codex exec`, or an earlier one, is not taken for it. Before the
    loop's session has had a turn, Codex has no rollout file for it, and there
    is none.
    """
    record = _thread_record(folder)
    recorded = record.get("thread")
    if isinstance(recorded, str) and recorded:
        return recorded
    since: float | None = None
    try:
        since = datetime.fromisoformat(str(record["since"])).timestamp()
    except (KeyError, ValueError):
        pass
    return newest_session(sessions or codex_home() / "sessions", since)


def newest_session(sessions: Path, since: float | None = None, most: int = 50) -> str | None:
    """The id of the interactive session written last, from the first lines of its rollout file.

    A rollout file's first line is its `session_meta`, whose `source` is "cli"
    for Codex's interactive screen and "exec" for `codex exec` (read in the
    source at rust-v0.173.0, `SessionSource`; a subagent's is an object).
    Only files written since `since` count, and only the `most` newest are
    looked at.
    """
    files: list[tuple[float, Path]] = []
    # Sessions left alone long enough are compressed to `.jsonl.zst`, which is not read.
    for path in sessions.glob("*/*/*/rollout-*.jsonl"):
        try:
            written = path.stat().st_mtime
        except OSError:
            continue
        if since is None or written >= since:
            files.append((written, path))
    for _, path in sorted(files, reverse=True)[:most]:
        meta = _session_meta(path)
        if meta.get("source") == "cli" and isinstance(meta.get("id"), str) and meta["id"]:
            return str(meta["id"])
    return None


def _session_meta(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as file:
            first = file.readline(4_000_000)
        entry = json.loads(first)
    except (OSError, ValueError):
        return {}
    if not isinstance(entry, dict):
        return {}
    payload = cast(dict[str, Any], entry).get("payload")
    if cast(dict[str, Any], entry).get("type") != "session_meta" or not isinstance(payload, dict):
        return {}
    return cast(dict[str, Any], payload)


def _thread_record(folder: Path) -> dict[str, Any]:
    try:
        found = json.loads((folder / THREAD_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return cast(dict[str, Any], found) if isinstance(found, dict) else {}


def _write_thread(folder: Path, record: dict[str, Any]) -> None:
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=folder, prefix=".codex-thread-", suffix=".json")
        temporary = Path(name)
        try:
            with os.fdopen(handle, "w") as file:
                file.write(json.dumps(record) + "\n")
            temporary.replace(folder / THREAD_FILE)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as error:
        print(f"adam: cannot write {folder / THREAD_FILE} ({error.strerror})", file=sys.stderr)


def wake(message: str, folder: Path) -> None:
    """Queue `message` for the loop's session with `codex queue`; it starts a turn of its own.

    Without `--no-daemon`, which `codex queue` refuses, and without `-c`:
    where no shared Codex server runs, as in a cell, it starts one inside its
    own process for the moment and ends (read in the source). Codex's open
    session reads the queue every ten seconds and starts a turn with the
    message as the person's, once the turn it is in, if any, has ended; a
    session that is not open takes it when it is resumed.
    """
    session = thread(folder)
    if session is None:
        raise NotYet("the loop's session has had no turn yet")
    # `codex queue` takes at most 100 queued messages per session and a million characters
    # per message, and has no command that lists or removes them (0.173.0).
    try:
        done = subprocess.run(
            ["codex", "queue", "--thread", session, "--message", message],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=QUEUE_SECONDS,
            cwd=Path.home(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WakeError(f"codex queue did not run: {error}") from None
    if done.returncode == 0:
        return
    problem = (done.stderr or done.stdout).strip().splitlines()
    said = problem[-1] if problem else "no output"
    if "no rollout found" in said:
        # A session without a turn yet: Codex writes its rollout file with the first.
        raise NotYet(f"codex queue: {said}")
    raise WakeError(f"codex queue exited with {done.returncode}: {said}")


def answer_stop(go_on: str | None) -> str:
    """A Stop hook's answer: nothing lets the agent stop, a block hands it work."""
    if go_on is None:
        return ""
    return json.dumps({"decision": "block", "reason": go_on})


def recent_work(rollout: Path) -> str:
    """The end of a session's rollout file, one short line per message, tool call and result.

    Each line of the file is `{"timestamp", "type", "payload"}`; what the
    model saw and did is in the `response_item` lines, whose payload is one
    item of the Responses API. Codex calls the format unstable, so anything
    unexpected is skipped rather than read.
    """
    said: list[str] = []
    for entry in tail_entries(rollout):
        item = entry.get("payload")
        if entry.get("type") != "response_item" or not isinstance(item, dict):
            continue
        at = str(entry.get("timestamp", ""))[11:16]
        for text in _lines(cast(dict[str, Any], item)):
            said.append(f"[{at}] {text}")
    return keep_last(said)


# Context Codex puts in the conversation as if the person had written it: the
# instructions it read, the environment, notices. Not anything said to Adam.
_CONTEXT = re.compile(r"\A\s*<([A-Za-z_][\w-]*)[^>]*>.*</\1>\s*\Z", re.DOTALL)
_HOOK_PROMPT = re.compile(r"\A\s*<hook_prompt\b[^>]*>(.*)</hook_prompt>\s*\Z", re.DOTALL)


def _lines(item: dict[str, Any]) -> list[str]:
    kind = item.get("type")
    if kind == "message":
        who = {"assistant": "Adam", "user": "To Adam"}.get(str(item.get("role")))
        if who is None:
            return []
        said: list[str] = []
        for part in _parts(item.get("content")):
            text = str(part.get("text") or "")
            if who == "To Adam":
                if (prompt := _HOOK_PROMPT.match(text)) is not None:
                    # What the gate answered: Codex hands it on as the next message.
                    text = html.unescape(prompt.group(1))
                elif text.startswith("# AGENTS.md instructions") or _CONTEXT.match(text):
                    continue
            if text.strip():
                said.append(f"{who}: {clip(text)}")
        return said
    if kind in ("function_call", "custom_tool_call"):
        given = item.get("arguments") if kind == "function_call" else item.get("input")
        return [f"Adam used {_tool(item)}: {clip(_arguments(given))}"]
    if kind == "local_shell_call":
        action = item.get("action")
        run = cast(dict[str, Any], action).get("command") if isinstance(action, dict) else None
        return [f"Adam used shell: {clip(json.dumps(run, ensure_ascii=False))}"]
    if kind == "web_search_call":
        return [f"Adam used web_search: {clip(json.dumps(item.get('action'), ensure_ascii=False))}"]
    if kind in ("function_call_output", "custom_tool_call_output"):
        output = item.get("output")
        if isinstance(output, list):
            output = " ".join(str(part.get("text") or "") for part in _parts(output))
        return [f"Result: {clip(str(output or ''))}"]
    return []


def _parts(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    return [cast(dict[str, Any], part) for part in cast(list[Any], content) if isinstance(part, dict)]


def _tool(item: dict[str, Any]) -> str:
    name, namespace = str(item.get("name") or "a tool"), item.get("namespace")
    if isinstance(namespace, str) and namespace and not name.startswith(namespace):
        return f"{namespace}.{name}"
    return name


def _arguments(given: Any) -> str:
    """A tool call's arguments as Claude Code's are shown: JSON where they are JSON."""
    if not isinstance(given, str):
        return json.dumps(given, ensure_ascii=False)
    try:
        return json.dumps(json.loads(given), ensure_ascii=False)
    except json.JSONDecodeError:
        return given


def ask(
    home: Path,
    instructions: str,
    question: str,
    *,
    model: str,
    seconds: float,
    environment: Mapping[str, str],
) -> Answer:
    """One answer from `codex exec` in its read-only sandbox.

    The sandbox holds it to reading; it loads no user configuration, runs no
    hooks, keeps no session and starts in an empty folder of its own. Where
    the sandbox cannot be set up, as in a cell's loop container, its commands
    fail rather than run unsandboxed, and the manager answers from what it was
    handed alone (`manager_reads_home`).
    """
    with tempfile.TemporaryDirectory(prefix="adam-manager-") as desk:
        answer = Path(desk) / ".answer"
        line = [
            "codex",
            "exec",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "--disable",
            "hooks",
            "--disable",
            "apps",
            "--color",
            "never",
            "-c",
            # Added to Codex's own instructions; they do not replace them.
            f"developer_instructions={toml_string(instructions)}",
            *(["--model", model] if model else []),
            "--output-last-message",
            str(answer),
            "-",
        ]
        done = subprocess.run(
            line,
            input=question,
            cwd=desk,
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            timeout=seconds,
        )
        try:
            text = answer.read_text() if done.returncode == 0 else None
        except OSError:
            text = None
    if text is None:
        problem = (done.stderr or done.stdout).strip().splitlines()
        raise RuntimeError(
            f"codex exec exited with {done.returncode}: {problem[-1] if problem else 'no output'}"
        )
    # Codex does not say what an answer cost.
    return Answer(text=text)


class Codex:
    """The launcher `adam run --loop codex` uses; it starts Codex contained only."""

    name = "codex"
    title = "Codex"
    credentials: tuple[str, ...] = CREDENTIALS
    # Its read-only sandbox does not start in a cell's loop container (see `ask`).
    manager_reads_home = False
    # Adam's waker wakes its agent (`adam.wakeups`).
    wakes_itself = False

    def command(
        self,
        home: Path,
        daemon: DaemonConfig,
        shell: ShellConfig,
        arguments: list[str],
        gate: Gate | None = None,
        *,
        contained: bool = False,
    ) -> list[str]:
        if not contained:
            raise LoopError(
                "Adam cannot yet hold Codex to the home's limits with Codex's own permissions "
                "and sandbox, so it starts Codex only in a container that holds them. Run it "
                "contained (`adam run --contained`, in a cell), or use --loop claude."
            )
        override = home / OVERRIDE
        if override.exists():
            raise LoopError(
                f"{override} exists, and Codex would read it in place of AGENTS.md. "
                "Remove it, or rename it to AGENTS.md if that is missing."
            )
        return command(home, daemon, arguments, gate)

    def stream_command(
        self,
        home: Path,
        daemon: DaemonConfig,
        shell: ShellConfig,
        arguments: list[str],
        gate: Gate | None = None,
        *,
        carry_on: bool = True,
    ) -> list[str]:
        """Refused: Adam has no streamed mode for Codex (see `NO_STREAM`)."""
        raise LoopError(NO_STREAM)

    def stream_message(self, text: str, uuid: str) -> str:
        raise LoopError(NO_STREAM)

    def stream_interrupt(self, id: str) -> str:
        raise LoopError(NO_STREAM)

    def stream_taken(self, event: Mapping[str, Any]) -> str | None:
        return None

    def stream_lines(self, event: Mapping[str, Any]) -> list[str]:
        return []

    def stream_partial(self, event: Mapping[str, Any]) -> bool:
        return False

    def prepare(self, home: Path, *, contained: bool) -> None:
        """Trust the home, and start the waker unless one runs (`adam.wakeups`).

        Started here, it runs from the first start of the loop on, and a loop
        started again from the tmux session's shell (`adam-loop`) finds it
        running. The session the gate was handed is forgotten: this start may
        begin a new one.
        """
        if contained:
            trust(user_config_file(), home)
            folder = own_folder()
            forget_thread(folder)
            start_waker(self.name, folder)

    def stop_event(self, payload: str) -> StopEvent:
        return stop_event(payload, own_folder())

    def answer_stop(self, go_on: str | None) -> str:
        return answer_stop(go_on)

    def wake(self, message: str) -> None:
        wake(message, own_folder())

    def ask(
        self,
        home: Path,
        instructions: str,
        question: str,
        *,
        model: str,
        seconds: float,
        environment: Mapping[str, str],
    ) -> Answer:
        return ask(
            home, instructions, question, model=model, seconds=seconds, environment=environment
        )
