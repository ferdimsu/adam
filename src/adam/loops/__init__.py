"""Agent loops: the programs that do the thinking and call Adam's tools.

Adam does not own the agent loop: it runs somebody else's (Claude Code, or OpenAI's Codex CLI in
a container only) and keeps everything of its own outside it. A launcher (`AgentLoop`) turns an
agent home into the command line that starts its loop and owes four things: the loop reads
`<home>/AGENTS.md`, reaches the daemon's MCP server and no other, writes only to `wiki/` and
`workspace/` in the home without ever stopping to ask, and runs Adam's gate at each stop. A
launcher that cannot give one of them refuses to start its loop instead.
"""

from __future__ import annotations

from .base import AgentLoop, Answer, Gate, LoopError, NotYet, StopEvent, WakeError
from .claude_code import ClaudeCode
from .codex import Codex

__all__ = [
    "DEFAULT_LOOP",
    "LOOPS",
    "AgentLoop",
    "Answer",
    "ClaudeCode",
    "Codex",
    "Gate",
    "LoopError",
    "NotYet",
    "StopEvent",
    "WakeError",
]

LOOPS: dict[str, AgentLoop] = {loop.name: loop for loop in (ClaudeCode(), Codex())}
DEFAULT_LOOP = ClaudeCode.name
