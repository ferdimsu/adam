"""What every launcher for an agent loop has in common."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..config import DaemonConfig, ShellConfig
from ..wakeups import NotYet, WakeError

__all__ = [
    "AgentLoop",
    "Answer",
    "Gate",
    "LoopError",
    "NotYet",
    "StopEvent",
    "WakeError",
]


class LoopError(Exception):
    """A loop cannot be started on this home with everything Adam owes the agent."""


@dataclass(frozen=True)
class Gate:
    """What the loop runs each time the agent wants to end a turn.

    The command reads what the loop reports about the stop on its input and
    writes the loop's answer on its output (`adam gate`).
    """

    command: tuple[str, ...]
    # How long the loop must let it run before giving up on it.
    seconds: int


@dataclass(frozen=True)
class StopEvent:
    """The agent wants to end its turn: what its loop says about that moment."""

    # The text of the agent's last reply; empty when it ended on tool calls alone.
    last_message: str
    # The agent's latest work, oldest first, in a few thousand characters.
    recent_work: str
    # Background work that wakes the agent again when it reports back.
    running: tuple[str, ...] = ()
    # Wake-ups the agent set for itself, with when they come.
    wakeups: tuple[str, ...] = ()
    # Whether anything can wake the agent again at all: its loop, or Adam's
    # waker for a loop that cannot (`AgentLoop.wakes_itself`). Where nothing
    # can, it stays stopped until a person writes to it, whatever it starts or
    # sets.
    can_wake: bool = True
    # Whether the gate kept the agent from stopping at its last attempt: it was
    # handed a message there, and this is the stop that follows.
    held: bool = False

    @property
    def will_wake(self) -> bool:
        """Whether anything will wake the agent once it stops."""
        return bool(self.running or self.wakeups)


@dataclass(frozen=True)
class Answer:
    """What the loop's model answered to a question of the manager's."""

    text: str
    # What it cost, where the loop says so.
    usd: float | None = None


class AgentLoop(Protocol):
    """What Adam needs from a launcher for one agent loop."""

    name: str
    """What `adam run --loop` calls it."""

    title: str
    """What people call it, for messages."""

    credentials: tuple[str, ...]
    """Environment variables that sign the loop in.

    `adam run` keeps the ones it is started with for the manager, outside the
    agent home, because a loop may hide them from the commands it runs.
    """

    manager_reads_home: bool
    """Whether the model `ask` runs reads the agent home itself with its own tools.

    Where it cannot, Adam reads the home's main files and hands them over in
    the question instead (see `adam.manager`).
    """

    wakes_itself: bool
    """Whether the loop starts a new turn by itself: for a wake-up the agent set with
    the loop's own tools, or for background work that ends.

    Where it does not, Adam wakes the agent: it sets a wake-up with `adam wake`,
    and Adam's waker hands it over through `wake` when it comes (`adam.wakeups`).
    """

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
        """The command line that starts the loop, to be run from the home's workspace.

        `arguments` are the operator's own. With a `gate`, the loop runs it
        each time the agent wants to end a turn. `contained` says a container
        keeps the agent to its limits: the launcher then adds none of its own,
        and the limits in `shell` are not its to hold. Raises `LoopError` where
        the loop would start without its instructions, its tools, its limits
        or its gate.
        """
        ...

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
        """The command line of the loop's streaming mode for programs, contained only.

        The loop takes the agent's messages as lines on its input
        (`stream_message`) and writes JSON lines on its output for as long as
        its input stays open (`adam.stream`). With `carry_on`, it goes on with
        the last conversation it had in the home's workspace. Raises
        `LoopError` where the loop has no such mode, and where `command` would.
        """
        ...

    def stream_message(self, text: str, uuid: str) -> str:
        """`text` as one line for the input of the loop's streaming mode, with its newline.

        `uuid` names the message, so that the loop can say when it took it
        (`stream_taken`).
        """
        ...

    def stream_interrupt(self, id: str) -> str:
        """The line for the input of the loop's streaming mode that stops the turn it runs, with its newline.

        `id` names the request, for the loop's answer to it. Where no turn
        runs, the line must change nothing. Raises `LoopError`, saying so,
        where the loop has no such request.
        """
        ...

    def stream_taken(self, event: Mapping[str, Any]) -> str | None:
        """The uuid of the message `event` says the loop took into the conversation; None for others.

        Only then is a message safe from a loop that ends: one written to its
        input and not taken yet is lost with it (`adam.stream`).
        """
        ...

    def stream_lines(self, event: Mapping[str, Any]) -> list[str]:
        """What one event of the loop's streaming mode says, as lines a person reads.

        What the agent wrote, in full; each tool call on a line of its own;
        the end of a turn. Nothing for an event a person need not read.
        """
        ...

    def stream_partial(self, event: Mapping[str, Any]) -> bool:
        """Whether `event` is partial output, which a complete event repeats later."""
        ...

    def prepare(self, home: Path, *, contained: bool) -> None:
        """What the loop needs in place before it starts and cannot be told on its command line.

        `adam run` calls it last, after every check, right before it starts
        the loop. A loop that needs nothing does nothing.
        """
        ...

    def stop_event(self, payload: str) -> StopEvent:
        """What the loop handed the gate on its input, read as a `StopEvent`."""
        ...

    def answer_stop(self, go_on: str | None) -> str:
        """What the gate writes back: let the agent stop (None), or go on with `go_on`."""
        ...

    def wake(self, message: str) -> None:
        """Hand the agent `message` as a turn of its own, for Adam's waker.

        Returns once the loop has taken it. Raises `NotYet` where the loop has
        no session to hand it to yet, and `WakeError` where it fails
        otherwise; the waker then keeps it and tries again later. A loop that
        wakes the agent itself (`wakes_itself`) raises `WakeError`.
        """
        ...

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
        """One answer from the loop's model, which may read `home` and change nothing.

        `instructions` say who answers and how, `question` is the situation,
        with the home's main files in it where `manager_reads_home` is false.
        An empty `model` is the loop's default. `environment` is added to the
        model's environment, for its sign-in. Raises on failure or after
        `seconds`.
        """
        ...
