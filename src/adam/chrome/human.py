"""Pointer, keyboard and wheel input shaped like a person's, sent through CDP.

This module turns "click there" and "type this" into the event stream a hand
produces: a curved, accelerating and settling pointer path, a press held for a
moment, keys with an uneven rhythm. The geometry and timing are pure functions
of a `random.Random`; `HumanInput` plays them out through a `send` callable
with the shape of `Session.send`, so nothing here needs Chrome.
"""

from __future__ import annotations

import asyncio
import math
import random
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

# The numbers below are estimates of how a person moves and types.

# Pointer movement. A move lasts base + per_bit * log2(1 + distance / width)
# seconds (Fitts's law), times a random spread.
_MOVE_BASE_S = 0.09
_MOVE_PER_BIT_S = 0.11
_MOVE_TARGET_WIDTH_PX = 30.0
_MOVE_DURATION_SPREAD = (0.85, 1.25)
# Time between pointer samples: 12 ms is about 83 Hz, jittered to 67-111 Hz.
_POINTER_INTERVAL_S = 0.012
_POINTER_INTERVAL_JITTER = 0.25
# How far the path bows away from the straight line, as a share of its length.
_BEND_FRACTION = (0.05, 0.16)
_BEND_MAX_PX = 110.0
# Below 1 the top speed comes before the halfway point, as in a real reach.
_PEAK_SHIFT_EXPONENT = (0.82, 0.97)
_TREMOR_PX = (0.3, 1.0)
_TREMOR_HZ = (6.0, 11.0)
_OVERSHOOT_MIN_DISTANCE_PX = 350.0
_OVERSHOOT_PROBABILITY = 0.3
_OVERSHOOT_FRACTION = (0.02, 0.05)
_OVERSHOOT_LIMITS_PX = (4.0, 16.0)
_OVERSHOOT_SIDE_PX = 4.0
_CORRECTION_PAUSE_S = (0.06, 0.14)
# The share of the viewport, on each axis, the pointer may start in.
_START_AREA = (0.2, 0.8)

# Clicks. The spread is the standard deviation as a share of the box's side.
_CLICK_SPREAD = 0.15
_CLICK_MARGIN_PX = 4.0
_CLICK_MARGIN_FRACTION = 0.2
_CLICK_SETTLE_S = (0.04, 0.14)
_CLICK_HOLD_S = (0.05, 0.16)
_CLICK_HOLD_MODE_S = 0.085
_DOUBLE_CLICK_GAP_S = (0.07, 0.15)
_MAX_CLICK_COUNT = 3

# Drags. The hand closes on the thing before it moves, and steadies before it lets go.
_DRAG_GRIP_S = (0.08, 0.2)
_DRAG_DROP_S = (0.08, 0.25)

# Typing. The pause before a key inside a word is log-normal around the median.
_KEY_INTERVAL_MEDIAN_S = 0.085
_KEY_INTERVAL_SIGMA = 0.35
_KEY_INTERVAL_LIMITS_S = (0.03, 0.45)
_KEY_HOLD_S = (0.045, 0.11)
_WORD_START_FACTOR = 1.5
_REPEATED_KEY_FACTOR = 0.75
# Capitals, digits and symbols need a reach or a second finger.
_AWKWARD_KEY_FACTOR = 1.35
_CLAUSE_PAUSE_S = (0.08, 0.25)
_SENTENCE_PAUSE_S = (0.25, 0.7)
_THINK_PROBABILITY = 0.03
_THINK_PAUSE_S = (0.3, 1.0)
# Between a modifier going down and the key it modifies, and back.
_MODIFIER_LEAD_S = (0.03, 0.09)

# Wheel. Chrome reports every wheel event it is given through CDP as one notch
# (`wheelDeltaY` of 120, `deltaMode` 0), whatever distance the event carries
# (Chrome 158). A real notch comes with one distance per platform:
# 40 px on macOS (one line), 100 px on Windows (three lines), 120 px elsewhere.
# Any other distance contradicts the 120 beside it, so each event is one notch.
_WHEEL_NOTCH_PX = {"darwin": 40, "win32": 100}
_WHEEL_NOTCH_ELSEWHERE_PX = 120
_WHEEL_TICK_PAUSE_S = (0.03, 0.09)
# After this many ticks the finger lifts and comes back.
_WHEEL_BURST_TICKS = (3, 6)
_WHEEL_BURST_PAUSE_S = (0.15, 0.4)

# CDP's modifier bits.
_ALT, _CONTROL, _META, _SHIFT = 1, 2, 4, 8
_BUTTON_BITS = {"left": 1, "right": 2, "middle": 4}


@dataclass(frozen=True)
class Point:
    x: float
    y: float


@dataclass(frozen=True)
class Box:
    """A rectangle in viewport CSS pixels."""

    x: float
    y: float
    width: float
    height: float


Send = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
Viewport = tuple[int, int]
_Curve = tuple[Point, Point, Point, Point]


def pointer_path(
    start: Point, end: Point, rng: random.Random, *, viewport: Viewport | None = None
) -> list[tuple[Point, float]]:
    """The points of one human-looking move, each with the pause in seconds before it.

    The last point is exactly `end`; the others are whole pixels, kept inside
    `viewport` when one is given. A move that goes nowhere has no points.
    """
    if start == end:
        return []
    samples: list[tuple[Point, float]] = []
    origin = start
    for target in _aims(start, end, rng, viewport):
        stroke = _stroke(origin, target, rng, viewport)
        if samples:
            point, pause = stroke[0]
            stroke[0] = (point, pause + rng.uniform(*_CORRECTION_PAUSE_S))
        samples += stroke
        origin = target
    return _whole_pixels(start, samples, end, viewport)


def point_in(box: Box, rng: random.Random) -> Point:
    """Where a person would click in `box`: near the middle, never exactly on it."""
    if box.width <= 0 or box.height <= 0:
        raise ValueError(f"Cannot click in a box without area: {box}.")
    x = _click_coordinate(box.x, box.width, rng)
    y = _click_coordinate(box.y, box.height, rng)
    if (x, y) == (box.x + box.width / 2, box.y + box.height / 2):
        x += rng.choice((-1.0, 1.0)) * min(1.0, box.width / 4)
    return Point(x, y)


def keystroke_delays(text: str, rng: random.Random) -> list[float]:
    """The pause in seconds before each character of `text`."""
    delays: list[float] = []
    previous = ""
    for char in text:
        delays.append(_keystroke_delay(previous, char, rng))
        previous = char
    return delays


class HumanInput:
    """Plays human-shaped input into one page.

    `speed` multiplies every pause: 1.0 is a person's pace, 2.0 twice as slow,
    0 does not wait at all. A target outside `viewport` is refused rather than
    moved. `position` may be outside the viewport, for a pointer over another
    window; the next move then comes in from there.
    """

    position: Point
    viewport: Viewport
    # How far one notch of the wheel scrolls, in pixels.
    wheel_notch: int

    def __init__(
        self,
        send: Send,
        *,
        rng: random.Random | None = None,
        speed: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        viewport: Viewport = (1280, 800),
        platform: str = sys.platform,
    ) -> None:
        if speed < 0:
            raise ValueError("speed cannot be negative.")
        self._send = send
        self._rng = rng if rng is not None else random.Random()
        self._speed = speed
        self._sleep = sleep
        # Chrome on macOS takes its editing shortcuts from the system, which
        # CDP key events never reach, so they need the command spelled out.
        self._mac = platform == "darwin"
        self.wheel_notch = _WHEEL_NOTCH_PX.get(platform, _WHEEL_NOTCH_ELSEWHERE_PX)
        self.viewport = viewport
        # The buttons held down right now, as CDP's bits: set while something is dragged.
        self._held = 0
        self.position = Point(
            float(round(viewport[0] * self._rng.uniform(*_START_AREA))),
            float(round(viewport[1] * self._rng.uniform(*_START_AREA))),
        )

    async def move(self, to: Point) -> None:
        """Move the pointer; while something is dragged, it is carried along."""
        self._require_in_viewport(to)
        # Every move names the button as well as the buttons held, as a real
        # mouse does. Without it Chrome takes the button for released: the
        # element loses the pointer and no drag starts.
        button = "left" if self._held else "none"
        # From over another window the path is the screen's, not this window's.
        elsewhere = not self.inside(self.position)
        viewport = None if elsewhere else self.viewport
        waited = 0.0
        for point, pause in pointer_path(self.position, to, self._rng, viewport=viewport):
            waited += pause
            if elsewhere and not self.inside(point):
                continue
            await self._pause(waited)
            waited = 0.0
            await self._mouse("mouseMoved", point, button=button, buttons=self._held)
            self.position = point

    async def drag(
        self,
        start: Point,
        end: Point,
        *,
        before_drop: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Press the left button at `start`, carry it to `end`, and let go there.

        `before_drop` is awaited with the button still down at `end`; it may move
        the pointer further. Chrome turns these events into a drag of its own when
        the element under `start` is one the page marked draggable (Chrome 158).
        """
        self._require_in_viewport(end)
        await self.move(start)
        await self._wait(_CLICK_SETTLE_S)
        await self._mouse("mousePressed", start, button="left", buttons=1, clickCount=1)
        self._held = _BUTTON_BITS["left"]
        try:
            await self._wait(_DRAG_GRIP_S)
            await self.move(end)
            await self._wait(_DRAG_DROP_S)
            if before_drop is not None:
                await before_drop()
        finally:
            # A button left down would turn every later move into a drag.
            self._held = 0
            await self._mouse(
                "mouseReleased", self.position, button="left", buttons=0, clickCount=1
            )

    async def click(self, at: Point, *, button: str = "left", count: int = 1) -> None:
        if button not in _BUTTON_BITS:
            raise ValueError(f"Unknown mouse button {button!r}: use left, right or middle.")
        if not 1 <= count <= _MAX_CLICK_COUNT:
            raise ValueError(f"A click count must be 1 to {_MAX_CLICK_COUNT}, not {count}.")
        await self.move(at)
        await self._wait(_CLICK_SETTLE_S)
        for click in range(1, count + 1):
            if click > 1:
                await self._wait(_DOUBLE_CLICK_GAP_S)
            await self._mouse(
                "mousePressed", at, button=button, buttons=_BUTTON_BITS[button], clickCount=click
            )
            await self._pause(self._rng.triangular(*_CLICK_HOLD_S, _CLICK_HOLD_MODE_S))
            await self._mouse("mouseReleased", at, button=button, buttons=0, clickCount=click)

    async def type(self, text: str) -> None:
        """Type into whatever has focus. A newline is the Enter key, a tab the Tab key."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        shift_down = False
        for char, delay in zip(text, keystroke_delays(text, self._rng)):
            await self._pause(delay)
            key = _CHAR_KEYS.get(char)
            # Shift stays down across a run of capitals, as a finger would hold it.
            if shift_down and not (key and key.shift):
                await self._release(_SHIFT_KEY, 0)
                shift_down = False
            if key is None:
                await self._send("Input.insertText", {"text": char})
                continue
            if key.shift and not shift_down:
                await self._hold(_SHIFT_KEY, _SHIFT)
                shift_down = True
            await self._tap(key, _SHIFT if shift_down else 0)
        if shift_down:
            await self._release(_SHIFT_KEY, 0)

    async def press(
        self, key: str, *, before_release: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Press one key or a chord: "Enter", "Control+A", "ControlOrMeta+C", "Shift+Tab".

        `before_release` is awaited while the key is down, before it is let
        go, for a caller that must have something done before the key comes up.
        """
        modifiers, target = _parse_chord(key, self._mac)
        held = 0
        for modifier in modifiers:
            held |= modifier.modifier
            await self._hold(modifier, held)
        await self._tap(target, held, before_release)
        for modifier in reversed(modifiers):
            held &= ~modifier.modifier
            await self._release(modifier, held)

    async def scroll(self, delta_y: float, *, at: Point | None = None) -> None:
        """Turn the wheel about `delta_y` pixels (down is positive), over `at` if given.

        A wheel turns in whole notches of `wheel_notch` pixels: the nearest
        number of them is sent, and at least one.
        """
        if at is not None:
            await self.move(at)
        if delta_y == 0:
            return
        notch = math.copysign(self.wheel_notch, delta_y)
        burst = self._rng.randint(*_WHEEL_BURST_TICKS)
        for index in range(max(1, round(abs(delta_y) / self.wheel_notch))):
            if index:
                await self._wait(_WHEEL_TICK_PAUSE_S)
            if index and index % burst == 0:
                await self._wait(_WHEEL_BURST_PAUSE_S)
            await self._mouse("mouseWheel", self.position, deltaX=0, deltaY=notch)

    async def _mouse(
        self, kind: str, at: Point, *, button: str = "none", buttons: int = 0, **extra: Any
    ) -> None:
        params = {"type": kind, "x": at.x, "y": at.y, "button": button, "buttons": buttons}
        await self._send("Input.dispatchMouseEvent", params | extra)

    async def _hold(self, modifier: _Key, held: int) -> None:
        await self._send("Input.dispatchKeyEvent", _key_event("rawKeyDown", modifier, held))
        await self._wait(_MODIFIER_LEAD_S)

    async def _release(self, modifier: _Key, held: int) -> None:
        await self._wait(_MODIFIER_LEAD_S)
        await self._send("Input.dispatchKeyEvent", _key_event("keyUp", modifier, held))

    async def _tap(
        self,
        key: _Key,
        held: int,
        before_release: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        down = held | key.modifier
        # With Control, Alt or Meta down a key is a shortcut and types nothing.
        text = "" if down & ~_SHIFT else key.text
        commands = _MAC_COMMANDS.get((down, key.code), ()) if self._mac else ()
        event = _key_event("keyDown" if text else "rawKeyDown", key, down, text, commands)
        await self._send("Input.dispatchKeyEvent", event)
        await self._wait(_KEY_HOLD_S)
        if before_release is not None:
            await before_release()
        await self._send("Input.dispatchKeyEvent", _key_event("keyUp", key, held))

    async def _wait(self, between: tuple[float, float]) -> None:
        await self._pause(self._rng.uniform(*between))

    async def _pause(self, seconds: float) -> None:
        if self._speed > 0 and seconds > 0:
            await self._sleep(seconds * self._speed)

    def inside(self, point: Point) -> bool:
        """Whether a point is in the viewport."""
        width, height = self.viewport
        return 0 <= point.x < width and 0 <= point.y < height

    def _require_in_viewport(self, point: Point) -> None:
        width, height = self.viewport
        if not self.inside(point):
            raise ValueError(
                f"({point.x:g}, {point.y:g}) is outside the {width}x{height} viewport: "
                "scroll the target into view first."
            )


def _aims(start: Point, end: Point, rng: random.Random, viewport: Viewport | None) -> list[Point]:
    """Where each stroke of a move heads: past the target first when it overshoots."""
    distance = math.dist((start.x, start.y), (end.x, end.y))
    if distance < _OVERSHOOT_MIN_DISTANCE_PX or rng.random() >= _OVERSHOOT_PROBABILITY:
        return [end]
    low, high = _OVERSHOOT_LIMITS_PX
    beyond = min(max(distance * rng.uniform(*_OVERSHOOT_FRACTION), low), high)
    side = rng.uniform(-_OVERSHOOT_SIDE_PX, _OVERSHOOT_SIDE_PX)
    along_x, along_y = (end.x - start.x) / distance, (end.y - start.y) / distance
    past_x = end.x + along_x * beyond - along_y * side
    past_y = end.y + along_y * beyond + along_x * side
    past = _pixel(Point(past_x, past_y), viewport)
    return [end] if past == end else [past, end]


def _stroke(
    start: Point, end: Point, rng: random.Random, viewport: Viewport | None
) -> list[tuple[Point, float]]:
    """One reach from `start` to `end`, sampled at a pointer's reporting rate."""
    distance = math.dist((start.x, start.y), (end.x, end.y))
    duration = _move_duration(distance, rng)
    count = max(2, round(duration / _POINTER_INTERVAL_S))
    curve = _curve(start, end, rng, viewport)
    exponent = rng.uniform(*_PEAK_SHIFT_EXPONENT)
    tremor = rng.uniform(*_TREMOR_PX)
    cycles = rng.uniform(*_TREMOR_HZ) * duration
    phase = rng.uniform(0, math.tau)
    normal_x, normal_y = _normal(start, end)
    samples: list[tuple[Point, float]] = []
    for index in range(1, count + 1):
        time = index / count
        on_curve = _bezier(curve, _ease(time**exponent))
        # The tremor fades to nothing at both ends, where the hand is at rest.
        sway = tremor * math.sin(math.tau * cycles * time + phase) * math.sin(math.pi * time)
        point = Point(on_curve.x + normal_x * sway, on_curve.y + normal_y * sway)
        jitter = rng.uniform(1 - _POINTER_INTERVAL_JITTER, 1 + _POINTER_INTERVAL_JITTER)
        samples.append((point, _POINTER_INTERVAL_S * jitter))
    samples[-1] = (end, samples[-1][1])
    return samples


def _move_duration(distance: float, rng: random.Random) -> float:
    difficulty = math.log2(1 + distance / _MOVE_TARGET_WIDTH_PX)
    return (_MOVE_BASE_S + _MOVE_PER_BIT_S * difficulty) * rng.uniform(*_MOVE_DURATION_SPREAD)


def _curve(start: Point, end: Point, rng: random.Random, viewport: Viewport | None) -> _Curve:
    """A cubic Bezier from `start` to `end`, bowed to one side, more so early on."""
    distance = math.dist((start.x, start.y), (end.x, end.y))
    bend = min(distance * rng.uniform(*_BEND_FRACTION), _BEND_MAX_PX) * rng.choice((-1, 1))
    early, late = rng.uniform(0.6, 1.4), rng.uniform(0.3, 1.1)
    curve = _bowed(start, end, bend * early, bend * late)
    # A Bezier stays within its control points, so these tell if it leaves the viewport.
    if viewport and not all(_inside(control, viewport) for control in curve):
        curve = _bowed(start, end, -bend * early, -bend * late)
    return curve


def _bowed(start: Point, end: Point, early: float, late: float) -> _Curve:
    normal_x, normal_y = _normal(start, end)
    span_x, span_y = end.x - start.x, end.y - start.y
    first = Point(start.x + span_x / 3 + normal_x * early, start.y + span_y / 3 + normal_y * early)
    second = Point(
        start.x + span_x * 2 / 3 + normal_x * late, start.y + span_y * 2 / 3 + normal_y * late
    )
    return start, first, second, end


def _normal(start: Point, end: Point) -> tuple[float, float]:
    distance = math.dist((start.x, start.y), (end.x, end.y))
    if distance == 0:
        return 0.0, 0.0
    return -(end.y - start.y) / distance, (end.x - start.x) / distance


def _bezier(curve: _Curve, at: float) -> Point:
    rest = 1 - at
    weights = (rest**3, 3 * rest**2 * at, 3 * rest * at**2, at**3)
    return Point(
        sum(weight * point.x for weight, point in zip(weights, curve)),
        sum(weight * point.y for weight, point in zip(weights, curve)),
    )


def _ease(time: float) -> float:
    """The share of a minimum-jerk reach covered by `time`: slow, fast, slow."""
    return 10 * time**3 - 15 * time**4 + 6 * time**5


def _whole_pixels(
    start: Point, samples: list[tuple[Point, float]], end: Point, viewport: Viewport | None
) -> list[tuple[Point, float]]:
    """Round to the pixels a mouse reports, which is silent while it has not moved one."""
    path: list[tuple[Point, float]] = []
    previous, waited = start, 0.0
    for index, (point, pause) in enumerate(samples):
        waited += pause
        point = end if index == len(samples) - 1 else _pixel(point, viewport)
        if point == previous:
            continue
        path.append((point, waited))
        previous, waited = point, 0.0
    return path


def _pixel(point: Point, viewport: Viewport | None) -> Point:
    x, y = float(round(point.x)), float(round(point.y))
    if viewport:
        x, y = min(max(x, 0.0), viewport[0] - 1.0), min(max(y, 0.0), viewport[1] - 1.0)
    return Point(x, y)


def _inside(point: Point, viewport: Viewport) -> bool:
    return 0 <= point.x <= viewport[0] - 1 and 0 <= point.y <= viewport[1] - 1


def _click_coordinate(origin: float, side: float, rng: random.Random) -> float:
    margin = min(_CLICK_MARGIN_PX, side * _CLICK_MARGIN_FRACTION)
    low, high = origin + margin, origin + side - margin
    value = origin + side / 2
    for _ in range(8):
        value = rng.gauss(origin + side / 2, side * _CLICK_SPREAD)
        if low <= value <= high:
            break
    value = min(max(value, low), high)
    # A whole pixel when one fits between the margins, as a real pointer reports.
    return float(round(value)) if low <= round(value) <= high else value


def _keystroke_delay(previous: str, char: str, rng: random.Random) -> float:
    low, high = _KEY_INTERVAL_LIMITS_S
    delay = rng.lognormvariate(math.log(_KEY_INTERVAL_MEDIAN_S), _KEY_INTERVAL_SIGMA)
    if previous.isspace():
        delay *= _WORD_START_FACTOR
    elif char == previous:
        delay *= _REPEATED_KEY_FACTOR
    if not (char.islower() or char.isspace() or char in ",."):
        delay *= _AWKWARD_KEY_FACTOR
    delay = min(max(delay, low), high)
    if previous and previous in ".!?\n":
        delay += rng.uniform(*_SENTENCE_PAUSE_S)
    elif previous and previous in ",;:":
        delay += rng.uniform(*_CLAUSE_PAUSE_S)
    if rng.random() < _THINK_PROBABILITY:
        delay += rng.uniform(*_THINK_PAUSE_S)
    return delay


@dataclass(frozen=True)
class _Key:
    key: str
    code: str
    virtual_key: int
    text: str = ""
    # Needs Shift on a US keyboard.
    shift: bool = False
    # The bit this key sets while held, for a modifier key.
    modifier: int = 0


def _key_event(
    kind: str, key: _Key, modifiers: int, text: str = "", commands: tuple[str, ...] = ()
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": kind,
        "key": key.key,
        "code": key.code,
        "windowsVirtualKeyCode": key.virtual_key,
        "modifiers": modifiers,
    }
    if key.modifier:
        event["location"] = 1  # the left one of the pair
    if text:
        event["text"] = text
        event["unmodifiedText"] = text
    if commands:
        event["commands"] = list(commands)
    return event


def _us_layout() -> dict[str, tuple[_Key, _Key]]:
    """Each character key of a US keyboard by `code`: its plain and its shifted form."""
    rows = [
        (f"Key{letter.upper()}", ord(letter.upper()), letter, letter.upper())
        for letter in "abcdefghijklmnopqrstuvwxyz"
    ]
    rows += [
        (f"Digit{digit}", ord(digit), digit, shifted)
        for digit, shifted in zip("0123456789", ")!@#$%^&*(")
    ]
    rows += [
        ("Backquote", 192, "`", "~"),
        ("Minus", 189, "-", "_"),
        ("Equal", 187, "=", "+"),
        ("BracketLeft", 219, "[", "{"),
        ("BracketRight", 221, "]", "}"),
        ("Backslash", 220, "\\", "|"),
        ("Semicolon", 186, ";", ":"),
        ("Quote", 222, "'", '"'),
        ("Comma", 188, ",", "<"),
        ("Period", 190, ".", ">"),
        ("Slash", 191, "/", "?"),
    ]
    return {
        code: (
            _Key(plain, code, virtual_key, plain),
            _Key(shifted, code, virtual_key, shifted, shift=True),
        )
        for code, virtual_key, plain, shifted in rows
    }


_LAYOUT = _us_layout()
_SHIFT_KEY = _Key("Shift", "ShiftLeft", 16, modifier=_SHIFT)
_ENTER_KEY = _Key("Enter", "Enter", 13, "\r")
_TAB_KEY = _Key("Tab", "Tab", 9)
_SPACE_KEY = _Key(" ", "Space", 32, " ")

_CHAR_KEYS: dict[str, _Key] = {
    **{key.key: key for pair in _LAYOUT.values() for key in pair},
    " ": _SPACE_KEY,
    "\n": _ENTER_KEY,
    "\t": _TAB_KEY,
}

# Looked up in lower case.
_NAMED_KEYS: dict[str, _Key] = {
    "shift": _SHIFT_KEY,
    "control": _Key("Control", "ControlLeft", 17, modifier=_CONTROL),
    "alt": _Key("Alt", "AltLeft", 18, modifier=_ALT),
    "meta": _Key("Meta", "MetaLeft", 91, modifier=_META),
    "enter": _ENTER_KEY,
    "tab": _TAB_KEY,
    "space": _SPACE_KEY,
    "backspace": _Key("Backspace", "Backspace", 8),
    "delete": _Key("Delete", "Delete", 46),
    "escape": _Key("Escape", "Escape", 27),
    "insert": _Key("Insert", "Insert", 45),
    "pageup": _Key("PageUp", "PageUp", 33),
    "pagedown": _Key("PageDown", "PageDown", 34),
    "end": _Key("End", "End", 35),
    "home": _Key("Home", "Home", 36),
    "arrowleft": _Key("ArrowLeft", "ArrowLeft", 37),
    "arrowup": _Key("ArrowUp", "ArrowUp", 38),
    "arrowright": _Key("ArrowRight", "ArrowRight", 39),
    "arrowdown": _Key("ArrowDown", "ArrowDown", 40),
    **{f"f{number}": _Key(f"F{number}", f"F{number}", 111 + number) for number in range(1, 13)},
}
_KEY_ALIASES = {
    "ctrl": "control",
    "cmd": "meta",
    "command": "meta",
    "option": "alt",
    "esc": "escape",
    "return": "enter",
    "del": "delete",
    "left": "arrowleft",
    "up": "arrowup",
    "right": "arrowright",
    "down": "arrowdown",
}
# The platform's shortcut modifier: Meta on macOS, Control everywhere else.
_PLATFORM_MODIFIER = "controlormeta"

# The editing commands macOS would attach to a shortcut, by modifiers and `code`.
_MAC_COMMANDS: dict[tuple[int, str], tuple[str, ...]] = {
    (_META, "KeyA"): ("selectAll",),
    (_META, "KeyC"): ("copy",),
    (_META, "KeyX"): ("cut",),
    (_META, "KeyV"): ("paste",),
    (_META, "KeyZ"): ("undo",),
    (_META | _SHIFT, "KeyZ"): ("redo",),
}


def _parse_chord(chord: str, mac: bool) -> tuple[list[_Key], _Key]:
    """The modifiers to hold, in order, and the key to press, for a string like "Control+A"."""
    *modifier_names, name = _split_chord(chord)
    modifiers = [_named_key(modifier, chord, mac) for modifier in modifier_names]
    if not all(modifier.modifier for modifier in modifiers):
        raise ValueError(f"In {chord!r} only the last key may be something else than a modifier.")
    held = 0
    for modifier in modifiers:
        held |= modifier.modifier
    if len(name) != 1:
        return modifiers, _named_key(name, chord, mac)
    plain = _CHAR_KEYS.get(name)
    if plain is None:
        raise ValueError(f"No key for {name!r} in {chord!r}: type it as text instead.")
    if plain.code not in _LAYOUT:
        return modifiers, plain
    # "Control+A" means the A key, not a capital: a letter in a shortcut is
    # shifted only when the chord says so. A symbol like "?" always needs Shift.
    shortcut_letter = name.isalpha() and bool(held & ~_SHIFT)
    shifted = bool(held & _SHIFT) or (plain.shift and not shortcut_letter)
    if shifted and not held & _SHIFT:
        modifiers.append(_SHIFT_KEY)
    return modifiers, _LAYOUT[plain.code][shifted]


def _split_chord(chord: str) -> list[str]:
    if chord == "+":
        return ["+"]
    parts = [*chord[:-2].split("+"), "+"] if chord.endswith("++") else chord.split("+")
    if not all(parts):
        raise ValueError(f"Cannot read the key {chord!r}: write it like 'Enter' or 'Control+A'.")
    return parts


def _named_key(name: str, chord: str, mac: bool) -> _Key:
    lowered = name.lower()
    if lowered == _PLATFORM_MODIFIER:
        lowered = "meta" if mac else "control"
    key = _NAMED_KEYS.get(_KEY_ALIASES.get(lowered, lowered))
    if key is None:
        raise ValueError(f"Unknown key {name!r} in {chord!r}.")
    return key
