"""Turn what the person's browser reports into input events for the handed-over page.

The person's pointer, wheel and keys arrive as small JSON messages. Each one
becomes the parameters of exactly one `Input.*` command, unchanged in timing:
a real person is at the controls, so nothing is added and nothing is smoothed.
The messages come from the network, so every field is checked before use.
"""

from __future__ import annotations

import math
from typing import Any

# Longest text one message may insert (a pasted paragraph, not a file).
TEXT_LIMIT_CHARS = 20_000

# CDP's bit for each mouse button in `buttons`, and for each modifier key.
BUTTON_BITS = {"left": 1, "right": 2, "middle": 4}
ALT, CONTROL, META, SHIFT = 1, 2, 4, 8
_ALL_MODIFIERS = ALT | CONTROL | META | SHIFT

# The editing shortcuts the page forwards by meaning instead of by key, so that
# the person's own shortcut (Ctrl+A on Windows, Cmd+A on a Mac) does the same
# thing whatever machine the browser runs on.
EDITING_COMMANDS = ("selectAll", "copy", "cut", "undo", "redo")

_KEY_NAME_LIMIT = 32
_WHEEL_LIMIT = 10_000.0
_COORDINATE_LIMIT = 100_000.0
# `location` of a key on the numeric keypad, as the DOM reports it.
_KEYPAD = 3


class BadInput(ValueError):
    """A message from the person's browser that is not what the page sends."""


def point(message: dict[str, Any], viewport: tuple[int, int]) -> tuple[float, float]:
    """The message's position in the page, kept inside the visible part of it."""
    width, height = viewport
    x = _number(message, "x", _COORDINATE_LIMIT)
    y = _number(message, "y", _COORDINATE_LIMIT)
    return min(max(x, 0.0), max(width - 1, 0)), min(max(y, 0.0), max(height - 1, 0))


def button(message: dict[str, Any]) -> str:
    name = message.get("button")
    if name not in BUTTON_BITS:
        raise BadInput(f"Unknown mouse button {name!r}.")
    return name


def click_count(message: dict[str, Any]) -> int:
    count = message.get("count", 1)
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 3:
        raise BadInput(f"A click count must be 1, 2 or 3, not {count!r}.")
    return count


def modifiers(message: dict[str, Any]) -> int:
    held = message.get("mods", 0)
    if not isinstance(held, int) or isinstance(held, bool) or held & ~_ALL_MODIFIERS:
        raise BadInput(f"Unknown modifier keys {held!r}.")
    return held


def mouse_event(
    kind: str, at: tuple[float, float], *, button: str, held: int, count: int, modifiers: int
) -> dict[str, Any]:
    """Parameters of `Input.dispatchMouseEvent` for a move, a press or a release."""
    return {
        "type": kind,
        "x": at[0],
        "y": at[1],
        "button": button,
        "buttons": held,
        "clickCount": count,
        "modifiers": modifiers,
    }


def held_button(held: int) -> str:
    """The button a move reports while dragging: the first one that is down."""
    return next((name for name, bit in BUTTON_BITS.items() if held & bit), "none")


def wheel_event(message: dict[str, Any], at: tuple[float, float], held: int) -> dict[str, Any]:
    return {
        "type": "mouseWheel",
        "x": at[0],
        "y": at[1],
        "deltaX": _number(message, "dx", _WHEEL_LIMIT),
        "deltaY": _number(message, "dy", _WHEEL_LIMIT),
        "buttons": held,
        "modifiers": modifiers(message),
    }


def key_event(message: dict[str, Any], *, down: bool, mac: bool) -> dict[str, Any]:
    """Parameters of `Input.dispatchKeyEvent` for one key going down or up.

    `mac` says whether the browser being driven runs on macOS, where editing
    shortcuts only work when the command is named: Chrome gets them from the
    system menu there, not from the key event.
    """
    key = _text(message, "key", _KEY_NAME_LIMIT)
    code = _text(message, "code", _KEY_NAME_LIMIT, required=False)
    key_code = message.get("keyCode", 0)
    if not isinstance(key_code, int) or isinstance(key_code, bool) or not 0 <= key_code <= 255:
        raise BadInput(f"A key code must be between 0 and 255, not {key_code!r}.")
    location = message.get("location", 0)
    if location not in (0, 1, 2, 3):
        raise BadInput(f"Unknown key location {location!r}.")
    held = modifiers(message)
    command = message.get("cmd")
    if command is not None and command not in EDITING_COMMANDS:
        raise BadInput(f"Unknown editing command {command!r}.")
    if command is not None:
        # The person's shortcut modifier becomes the one this browser's system uses.
        held = (held & ~(CONTROL | META)) | (META if mac else CONTROL)

    event: dict[str, Any] = {
        "type": "keyUp",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": key_code,
        "nativeVirtualKeyCode": key_code,
        "modifiers": held,
        "location": 0 if location == _KEYPAD else location,
        "isKeypad": location == _KEYPAD,
    }
    if not down:
        return event
    text = "" if command else _typed_text(key, held)
    event["type"] = "keyDown" if text else "rawKeyDown"
    event["autoRepeat"] = message.get("repeat") is True
    if text:
        event["text"] = text
        event["unmodifiedText"] = text
    if command and mac:
        event["commands"] = [command]
    return event


def inserted_text(message: dict[str, Any]) -> str:
    """Text to put into the focused field as a whole: pasted, composed or dictated."""
    return _text(message, "text", TEXT_LIMIT_CHARS)


def _typed_text(key: str, held: int) -> str:
    """What a key press types, if anything: a shortcut such as Ctrl+C types nothing."""
    if held & (CONTROL | META):
        return ""
    if key == "Enter":
        return "\r"
    # `key` is the character itself for anything printable, a name otherwise;
    # a single character outside the Basic Multilingual Plane has length 2.
    return key if len(key) == 1 or (len(key) == 2 and len(key.encode("utf-16-le")) == 4) else ""


def _number(message: dict[str, Any], name: str, limit: float) -> float:
    value = message.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise BadInput(f"{name!r} must be a number, not {value!r}.")
    return min(max(float(value), -limit), limit)


def _text(message: dict[str, Any], name: str, limit: int, *, required: bool = True) -> str:
    value = message.get(name, "" if not required else None)
    if not isinstance(value, str) or (required and not value):
        raise BadInput(f"{name!r} must be text.")
    if len(value) > limit:
        raise BadInput(f"{name!r} is longer than {limit} characters.")
    return value
