"""Tools an agent is given, independent of any model provider.

A tool is a name, a description, a JSON Schema for its arguments and an async
handler, so it can be handed to any tool-calling API. `Toolbox.call` checks a
call against the schema's known and required arguments, runs it, and always
returns a result the model can read: failures come back as
`{"error": {"code", "message"}}`, never as exceptions.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

_log = logging.getLogger(__name__)


class ToolError(Exception):
    """A tool call that cannot be carried out; reported to the model, not raised."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Image:
    data: bytes
    mime: str


@dataclass(frozen=True)
class ToolResult:
    data: dict[str, Any]
    images: tuple[Image, ...] = ()
    # Prose for the model to read as is, sent instead of `data` when set.
    text: str = ""

    @property
    def failed(self) -> bool:
        return "error" in self.data


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Awaitable[ToolResult]]


def parameters(properties: dict[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    """The JSON Schema of a tool's arguments: an object with exactly these properties."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def error(code: str, message: str) -> ToolResult:
    return ToolResult({"error": {"code": code, "message": message}})


class Toolbox:
    """A set of tools, called by name."""

    def __init__(self, tools: Iterable[Tool]) -> None:
        self.tools = list(tools)
        self._by_name = {tool.name: tool for tool in self.tools}

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        arguments = arguments or {}
        tool = self._by_name.get(name)
        if tool is None:
            return error("UNKNOWN_TOOL", f"No tool named {name!r}.")
        if problem := _check_arguments(tool, arguments):
            return error("INVALID_ARGUMENTS", problem)
        try:
            return await tool.handler(**arguments)
        except ToolError as failure:
            return error(failure.code, str(failure))
        except Exception as failure:
            _log.exception("Tool %s failed.", name)
            return error("INTERNAL", f"{name} failed unexpectedly: {failure}")


def _check_arguments(tool: Tool, arguments: dict[str, Any]) -> str | None:
    schema = tool.parameters
    if unknown := sorted(set(arguments) - set(schema["properties"])):
        return f"Unknown arguments for {tool.name}: {', '.join(unknown)}."
    if missing := [key for key in schema["required"] if key not in arguments]:
        return f"Missing arguments for {tool.name}: {', '.join(missing)}."
    return None
