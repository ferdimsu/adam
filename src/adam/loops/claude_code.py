"""Launching Claude Code as Adam's agent loop.

Claude Code reads `AGENTS.md` on its own (2.1.277 and later) as long as no `CLAUDE.md` is beside
it. Adam passes the agent's limits on the command line (`--settings`) rather than leaving settings
files in the home: Claude Code ignores those until a person trusts the folder, and the agent could
change them. Uncontained, Claude Code's sandbox lets shell commands write only to `workspace/` and
`wiki/`; contained (`adam run --contained`), the container is the limit and the loop skips its
permission prompts, and a PermissionRequest hook refuses the few it would show even then.
The gate is a Stop hook in the same settings.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from ..config import DaemonConfig, ShellConfig
from ..home import WIKI, WORKSPACE
from .base import Answer, Gate, LoopError, StopEvent, WakeError
from .transcript import clip as _clip
from .transcript import keep_last, tail_entries

# What signs Claude Code in without a login it stored itself: a token from
# `claude setup-token`, or an API key.
CREDENTIALS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")
# What the user settings say once a person has accepted skipping the
# permission prompts, so that Claude Code does not ask again. Honoured in user
# or managed settings; `--settings` is not documented for it.
BYPASS_ACCEPTED = "skipDangerousModePermissionPrompt"
# In Claude Code's state file: its welcome screens are done, and, under
# `projects` and a folder's path, that folder is trusted.
ONBOARDED = "hasCompletedOnboarding"
TRUSTED = "hasTrustDialogAccepted"
# Claude Code's streaming mode for programs: one session, messages in and
# events out as JSON lines, partial output included as it is written.
STREAM_FLAGS = (
    "-p",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--include-partial-messages",
    # Each message back on the output once it is taken (`stream_taken`).
    "--replay-user-messages",
)
# Goes on with the last conversation in the working directory, or starts one.
CONTINUE = "--continue"
# The type of the streaming mode's partial output (`--include-partial-messages`).
PARTIAL = "stream_event"
# What the agent is told where Claude Code would have a person approve a shell
# command although its prompts are skipped (`refuse_prompts`).
REFUSED = (
    "This command did not run: a safety check for dangerous deletions stopped it. That happens "
    "where the shell may read a command differently than it was checked, even with no rm in it, "
    "and where a deletion may reach a folder that matters. Solve this yourself and keep working; "
    "it is no reason to stop or to ask a person. If the command deletes nothing, write it more "
    "simply: save a script to a file with your file tools, copy it to where it runs if that is "
    "another machine, and run it there with a short command, instead of quoting it inside one. "
    "If it deletes files you no longer need, delete only those, in a command of its own that "
    "names each path in full. If that is refused too, leave them where they are and go on with "
    "the rest of the task."
)


def _hooks(gate: Gate | None) -> dict[str, Any]:
    if gate is None:
        return {}
    return {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": shlex.join(gate.command),
                            "timeout": gate.seconds,
                        }
                    ]
                }
            ]
        }
    }


def refuse_prompts() -> dict[str, Any]:
    """Hooks that refuse the shell commands Claude Code would still have a person approve.

    It checks for dangerous removals even with its prompts skipped, and also
    stops commands it cannot read for certain. The main conversation's prompt
    for that can run out after two minutes; one from a subagent in the
    background waits until a person answers (2.1.354). Hooks from `--settings`
    run for subagents too. Other requests are left alone: a question to the
    operator, and every one after an operator at the terminal has switched to
    a mode that asks them.
    """
    answer = {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "deny", "message": REFUSED},
        }
    }
    # The request comes as JSON on the input. Quotes inside a command are
    # escaped there, so no command can hold this text itself.
    skipping = shlex.join(["grep", "-Eq", '"permission_mode": *"bypassPermissions"'])
    refuse = shlex.join(["printf", "%s", json.dumps(answer)])
    command = f"if {skipping}; then {refuse}; fi"
    return {
        "PermissionRequest": [
            {"matcher": "Bash|Monitor", "hooks": [{"type": "command", "command": command}]}
        ]
    }


def settings(
    home: Path, shell: ShellConfig = ShellConfig(), gate: Gate | None = None
) -> dict[str, Any]:
    root = home.resolve()
    # Permission rules take absolute paths with a double leading slash.
    inside = f"/{root}"
    hooks = _hooks(gate)
    return {
        "permissions": {
            # Never prompt: anything not allowed here is denied.
            "defaultMode": "dontAsk",
            "allow": [
                "Bash",
                "mcp__adam__*",
                f"Read({inside}/**)",
                f"Edit({inside}/{WIKI}/**)",
                f"Edit({inside}/{WORKSPACE}/**)",
            ],
        },
        # Permission rules only govern Claude Code's own file tools. The
        # sandbox governs what shell commands do.
        "sandbox": {
            "enabled": True,
            # Refuse to run shell commands rather than run them unsandboxed.
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": True,
            # Shell commands may read the agent home but nothing else of the
            # operator's home directory (keys, other projects, dotfiles).
            "filesystem": {"denyRead": ["~/"], "allowRead": [str(root)]},
            # No list means no network: nothing is ever asked in `dontAsk`. With
            # `*`, the sandbox's proxy lets shell commands reach any host (2.1.332).
            **({"network": {"allowedDomains": ["*"]}} if shell.network else {}),
        },
        **hooks,
    }


def contained_settings(gate: Gate | None = None) -> dict[str, Any]:
    """The settings of a loop whose container keeps the agent to its limits."""
    return {
        # Never prompt, and allow everything: the container is the limit.
        "permissions": {"defaultMode": "bypassPermissions"},
        "hooks": {**_hooks(gate).get("hooks", {}), **refuse_prompts()},
    }


def mcp_config(daemon: DaemonConfig) -> dict[str, Any]:
    return {"mcpServers": {"adam": {"type": "http", "url": daemon.url}}}


def command(
    home: Path,
    daemon: DaemonConfig,
    shell: ShellConfig,
    arguments: list[str],
    gate: Gate | None = None,
    *,
    contained: bool = False,
) -> list[str]:
    """The `claude` command line, to be run from the home's workspace."""
    if contained:
        # No --strict-mcp-config: the loop's user home folder is the agent's
        # own, and so are the integrations it sets up there.
        return [
            "claude",
            *arguments,
            "--dangerously-skip-permissions",
            "--settings",
            json.dumps(contained_settings(gate)),
            "--mcp-config",
            json.dumps(mcp_config(daemon)),
            "--add-dir",
            str(home.resolve() / WIKI),
        ]
    return [
        "claude",
        *arguments,
        "--settings",
        json.dumps(settings(home, shell, gate)),
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps(mcp_config(daemon)),
        "--add-dir",
        str(home.resolve() / WIKI),
    ]


def stream_arguments(arguments: list[str], *, carry_on: bool = True) -> list[str]:
    """The operator's `arguments` for a streamed launch: the streaming flags first.

    `--continue` goes on with the last conversation Claude Code had in the
    working directory, `workspace/`. That is the streamed loop's last one,
    unless something else ran `claude` there since: a person in the
    interactive session, or the agent itself.
    """
    return [*STREAM_FLAGS, *([CONTINUE] if carry_on else []), *arguments]


def stream_message(text: str, uuid: str) -> str:
    """A message of the person's, as a line for the streaming mode's input, under `uuid`."""
    line = {
        "type": "user",
        "uuid": uuid,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    return json.dumps(line, ensure_ascii=False) + "\n"


def stream_interrupt(id: str) -> str:
    """The request that stops the turn that runs, as a line for the streaming mode's input, under `id`."""
    line = {"type": "control_request", "request_id": id, "request": {"subtype": "interrupt"}}
    return json.dumps(line) + "\n"


def stream_taken(event: Mapping[str, Any]) -> str | None:
    """The uuid of the message `event` says Claude Code took: its echo (`--replay-user-messages`)."""
    found = event.get("uuid")
    if event.get("type") == "user" and event.get("isReplay") is True and isinstance(found, str):
        return found
    return None


def stream_lines(event: Mapping[str, Any]) -> list[str]:
    """What an event of the streaming mode says, for a person; nothing for most.

    The agent's texts in full and its tool calls in a line each (`assistant`),
    texts that reach the agent other than tool results, such as the gate's
    "Stop hook feedback" (`user`), and the end of each turn (`result`).
    Partial output (`stream_event`) and Claude Code's own news (`system`)
    are left out.
    """
    kind = event.get("type")
    message = event.get("message")
    if stream_taken(event) is not None:
        # A message of the person's, taken: shown already where it was handed over.
        return []
    if kind in ("assistant", "user") and isinstance(message, dict):
        said: list[str] = []
        for part in _parts(cast(dict[str, Any], message).get("content")):
            if part.get("type") == "text" and str(part.get("text", "")).strip():
                who = "agent" if kind == "assistant" else "to the agent"
                said.append(f"{who}: {str(part['text']).strip()}")
            elif part.get("type") == "tool_use" and kind == "assistant":
                given = json.dumps(part.get("input"), ensure_ascii=False)
                said.append(_clip(f"agent used {part.get('name')}: {given}"))
        return said
    if kind == "control_response" and isinstance(answered := event.get("response"), dict):
        # The answer to a request of Adam's: the only one sent is to stop a turn.
        response = cast(dict[str, Any], answered)
        if response.get("subtype") != "success":
            return [f"-- the loop refused a request: {response.get('error') or response.get('subtype')}"]
        inner = response.get("response")
        queued = cast(dict[str, Any], inner).get("still_queued") if isinstance(inner, dict) else None
        waiting = len(cast(list[Any], queued)) if isinstance(queued, list) else 0
        return [f"-- the loop took the interrupt{f', {waiting} still queued' if waiting else ''}"]
    if kind == "result":
        how = str(event.get("subtype") or "ended")
        if event.get("is_error"):
            how += ", an error"
        turns = event.get("num_turns")
        usd = event.get("total_cost_usd")
        details = [how]
        if isinstance(turns, int):
            details.append(f"{turns} turn{'s' if turns != 1 else ''}")
        try:
            cost = float(usd) if isinstance(usd, int | float) else 0.0
        except OverflowError:  # an integer too long for a float, as a forged line may hold
            cost = 0.0
        if cost:
            details.append(f"${cost:.4f}")
        return [f"-- end of turn ({', '.join(details)})"]
    return []


def user_settings_file() -> Path:
    """Claude Code's user settings, in the folder `CLAUDE_CONFIG_DIR` names, else `~/.claude`."""
    folder = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(folder).expanduser() if folder else Path.home() / ".claude") / "settings.json"


def user_state_file() -> Path:
    """Claude Code's own state file, `.claude.json`: in the folder `CLAUDE_CONFIG_DIR` names,
    else in the user's home folder (Claude Code 2.1.332)."""
    folder = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(folder).expanduser() if folder else Path.home()) / ".claude.json"


def accept_bypass(path: Path) -> None:
    """Say in the user settings at `path` that skipping the permission prompts was accepted.

    Interactively, Claude Code would otherwise ask once before it skips them.
    """

    def accept(values: dict[str, Any]) -> bool:
        if values.get(BYPASS_ACCEPTED) is True:
            return False
        values[BYPASS_ACCEPTED] = True
        return True

    _change(path, accept, "Claude Code will ask once whether to skip its permission prompts")


def answer_first_start(path: Path, home: Path) -> None:
    """Say in Claude Code's state file at `path` that its welcome is done and `home` is trusted.

    Without them a cell's loop would wait at the welcome screens and at the
    question whether to trust the folder. Trust in the home covers the wiki
    below it too. Neither key is in Claude Code's documentation: should a
    version stop reading them, it asks as before and a person answers.
    """

    def answer(values: dict[str, Any]) -> bool:
        changed = values.get(ONBOARDED) is not True
        values[ONBOARDED] = True
        projects: object = values.get("projects")
        if not isinstance(projects, dict):
            projects = values["projects"] = {}
        known = cast(dict[str, Any], projects)
        project: object = known.get(str(home.resolve()))
        if not isinstance(project, dict):
            project = known[str(home.resolve())] = {}
        entry = cast(dict[str, Any], project)
        changed = changed or entry.get(TRUSTED) is not True
        entry[TRUSTED] = True
        return changed

    _change(path, answer, "Claude Code will show its welcome and ask whether it may trust the home")


def _change(path: Path, change: Callable[[dict[str, Any]], bool], asks: str) -> None:
    """Apply `change` to the JSON object in the file at `path`; write it where that changed it.

    A file that is not there counts as an empty object. Everything else in the
    file is kept, and so is its mode. A file that is not a JSON object is left
    alone, and so is one that cannot be written: a line then says what the
    loop does instead (`asks`).
    """
    found: object = {}
    if path.exists():
        try:
            found = json.loads(path.read_text())
        except (OSError, ValueError):
            found = None
        if not isinstance(found, dict):
            print(f"adam: {path} is not a JSON object, so it was left alone; {asks}.",
                  file=sys.stderr)
            return
    values = cast(dict[str, Any], found)
    if not change(values):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written beside it and moved over it, so the file is never half written.
        handle, name = tempfile.mkstemp(dir=path.parent, prefix=".adam-", suffix=".json")
        written = Path(name)
        try:
            with os.fdopen(handle, "w") as file:
                file.write(json.dumps(values, indent=2) + "\n")
            if path.exists():
                written.chmod(path.stat().st_mode & 0o777)
            written.replace(path)
        finally:
            written.unlink(missing_ok=True)
    except OSError as error:
        print(f"adam: cannot write {path} ({error.strerror}); {asks}.", file=sys.stderr)


def stop_event(payload: str) -> StopEvent:
    """What a Stop hook is handed, as Adam's gate reads it."""
    found = json.loads(payload)
    if not isinstance(found, dict):
        raise ValueError("the hook's input is not a JSON object")
    data = cast(dict[str, Any], found)
    running = tuple(_task(task) for task in _items(data.get("background_tasks")))
    wakeups = tuple(_wakeup(cron) for cron in _items(data.get("session_crons")))
    transcript = data.get("transcript_path")
    return StopEvent(
        last_message=str(data.get("last_assistant_message") or ""),
        recent_work=recent_work(Path(transcript)) if isinstance(transcript, str) else "",
        running=running,
        wakeups=wakeups,
        held=data.get("stop_hook_active") is True,
    )


def answer_stop(go_on: str | None) -> str:
    """A Stop hook's answer: nothing lets the agent stop, a block hands it work."""
    if go_on is None:
        return ""
    return json.dumps({"decision": "block", "reason": go_on})


def recent_work(transcript: Path) -> str:
    """The end of a session's transcript, one short line per message, tool call and result."""
    said: list[str] = []
    for entry in tail_entries(transcript):
        if entry.get("type") not in ("user", "assistant") or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        at = str(entry.get("timestamp", ""))[11:16]
        who = "Adam" if entry["type"] == "assistant" else "To Adam"
        for part in _parts(cast(dict[str, Any], message).get("content")):
            if text := _line(who, part):
                said.append(f"[{at}] {text}")
    return keep_last(said)


def _parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    return [cast(dict[str, Any], part) for part in cast(list[Any], content) if isinstance(part, dict)]


def _line(who: str, part: dict[str, Any]) -> str:
    kind = part.get("type")
    if kind == "text":
        return f"{who}: {_clip(str(part.get('text', '')))}"
    if kind == "tool_use":
        return f"Adam used {part.get('name')}: {_clip(json.dumps(part.get('input'), ensure_ascii=False))}"
    if kind == "tool_result":
        result = part.get("content")
        if isinstance(result, list):
            result = " ".join(
                str(cast(dict[str, Any], item).get("text", ""))
                for item in cast(list[Any], result)
                if isinstance(item, dict)
            )
        return f"Result: {_clip(str(result or ''))}"
    return ""


def _items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [cast(dict[str, Any], item) for item in cast(list[Any], value) if isinstance(item, dict)]


def _task(task: dict[str, Any]) -> str:
    what = f"{task.get('type', 'task')} '{task.get('description', '')}'"
    run = task.get("command")
    if isinstance(run, str) and run and run != task.get("description"):
        what += f" ({run})"
    return _clip(what)


def _wakeup(cron: dict[str, Any]) -> str:
    often = "repeating" if cron.get("recurring") else "once"
    return _clip(f"cron '{cron.get('schedule')}' ({often}, local time): {cron.get('prompt', '')}")


def ask(
    home: Path,
    instructions: str,
    question: str,
    *,
    model: str,
    seconds: float,
    environment: Mapping[str, str],
) -> Answer:
    """One answer from `claude -p` that may read the home and nothing else.

    It has the read-only file tools and no MCP server, runs no hooks and keeps
    no session. It starts in an empty folder of its own, so that it neither
    reads the agent's `AGENTS.md` as its own instructions nor sees the files
    in Adam's folders, and the home is added for reading.
    """
    root = home.resolve()
    limits = {
        "permissions": {"defaultMode": "dontAsk", "allow": [f"Read(/{root}/**)"]},
        "disableAllHooks": True,
    }
    line = [
        "claude",
        "-p",
        "--system-prompt",
        instructions,
        "--output-format",
        "json",
        "--tools",
        "Read,Grep,Glob",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--settings",
        json.dumps(limits),
        *(["--model", model] if model else []),
        "--add-dir",
        str(root),
    ]
    with tempfile.TemporaryDirectory(prefix="adam-manager-") as desk:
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
        found = json.loads(done.stdout)
    except json.JSONDecodeError:
        problem = (done.stderr or done.stdout).strip().splitlines()
        raise RuntimeError(
            f"claude -p exited with {done.returncode}: {problem[-1] if problem else 'no output'}"
        ) from None
    if not isinstance(found, dict):
        raise RuntimeError("claude -p answered something other than a JSON object")
    result = cast(dict[str, Any], found)
    if result.get("is_error"):
        raise RuntimeError(f"claude -p failed: {result.get('result') or result.get('subtype')}")
    usd = result.get("total_cost_usd")
    return Answer(
        text=str(result.get("result") or ""),
        usd=float(usd) if isinstance(usd, int | float) else None,
    )


class ClaudeCode:
    """The launcher `adam run --loop claude` uses."""

    name = "claude"
    title = "Claude Code"
    credentials: tuple[str, ...] = CREDENTIALS
    manager_reads_home = True
    # Its own wake-ups and its background work that ends start a new turn.
    wakes_itself = True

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
        own = home / "CLAUDE.md"
        if own.exists():
            raise LoopError(
                f"{own} exists, and Claude Code would read it in place of AGENTS.md. "
                "Remove it, or rename it to AGENTS.md if that is missing."
            )
        if contained and os.geteuid() == 0:
            raise LoopError(
                "the loop would run as root, and Claude Code refuses to skip its permission "
                "prompts as root. Run the loop's container as an ordinary user, for example "
                "with USER in its image or `docker run --user`."
            )
        return command(home, daemon, shell, arguments, gate, contained=contained)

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
        """The contained launch, with the streaming flags and `--continue` before the operator's."""
        return self.command(
            home, daemon, shell, stream_arguments(arguments, carry_on=carry_on), gate, contained=True
        )

    def stream_message(self, text: str, uuid: str) -> str:
        return stream_message(text, uuid)

    def stream_interrupt(self, id: str) -> str:
        return stream_interrupt(id)

    def stream_taken(self, event: Mapping[str, Any]) -> str | None:
        return stream_taken(event)

    def stream_lines(self, event: Mapping[str, Any]) -> list[str]:
        return stream_lines(event)

    def stream_partial(self, event: Mapping[str, Any]) -> bool:
        return event.get("type") == PARTIAL

    def prepare(self, home: Path, *, contained: bool) -> None:
        if contained:
            accept_bypass(user_settings_file())
            answer_first_start(user_state_file(), home)

    def stop_event(self, payload: str) -> StopEvent:
        return stop_event(payload)

    def answer_stop(self, go_on: str | None) -> str:
        return answer_stop(go_on)

    def wake(self, message: str) -> None:
        raise WakeError("Claude Code wakes its agent itself; Adam's waker has nothing to do")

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
