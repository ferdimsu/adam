"""The step language: the JSON list of browser actions an agent sends.

This module defines the language, checks a step list against it and documents
it; it runs nothing. One table of actions (`_ACTIONS`) produces the validator,
the JSON Schema of the tool argument and the reference text, so the three
cannot drift apart. The schema is deliberately loose (one flat object per
step), which a model fills in most reliably; the validator is the strict part.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeIs
from urllib.parse import urlsplit

MAX_STEPS = 50

_URL_SCHEMES = ("http", "https", "about", "data")
_TIMEOUT_LIMIT_MS = 120_000
_PAUSE_LIMIT_MS = 30_000
# What an `extract` field reads: the text, the HTML, or one attribute.
_FIELD_GET_PATTERN = r"^(text|html|@[^\s@]+)$"
# A stored secret: the account, a dot, the name of one of its secrets.
_SECRET_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}\.[a-z][a-z0-9_]{0,31}$"
_FILE_NAME_PATTERN = r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}$"
# Between the selector of a frame and a selector inside that frame.
FRAME_SEPARATOR = ">>"
_FRAME_EXAMPLE = 'iframe[title="Card number"] >> input[name=number]'
MAX_UPLOAD_FILES = 10
_DRAG_LIMIT_PX = 5_000
_STEP_KEYS = ("do", "if", "optional")
_CONDITIONS = {
    "exists": "CSS selector that matches an element right now.",
    "missing": "CSS selector that matches nothing right now.",
    "url_contains": "Text the page address contains right now.",
    "text": "Text the page shows right now.",
}
_CONDITION_EXAMPLE = '{"exists": "#cookie-banner"}'
_STEP_EXAMPLE = '{"do": "click", "selector": "#buy"}'
_FIELDS_EXAMPLE = (
    '{"title": "text", "link": "@href", "price": {"selector": ".price", "get": "text"}}'
)


class StepError(Exception):
    """A step list that is not valid; says which step and what is wrong.

    `index` is the zero-based position of the first bad step, or None when the
    list itself is the problem. The message counts steps from 1 and has one
    line for every bad step.
    """

    def __init__(self, message: str, index: int | None = None) -> None:
        self.index = index
        super().__init__(message)


@dataclass(frozen=True)
class Condition:
    kind: str
    value: str


@dataclass(frozen=True)
class Step:
    """One validated step.

    `index` is zero-based. `args` holds every argument of the action: the given
    value, else the default, else None.
    """

    index: int
    do: str
    args: dict[str, Any]
    condition: Condition | None = None
    optional: bool = False


class _Problem(Exception):
    """What is wrong with one step, phrased to follow "Step N (action): "."""


@dataclass(frozen=True)
class _Arg:
    name: str
    kind: str  # a JSON Schema type
    about: str
    required: bool = False
    default: Any = None
    choices: tuple[Any, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    # Whether "" means something. Otherwise an empty string is a mistake.
    blank: bool = False
    # The argument this one belongs to; without it, this one is refused.
    needs: str | None = None
    # A further check on the value; returns the problem, phrased to follow the name.
    check: Callable[[Any], str | None] | None = None
    extra_schema: Mapping[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class _Action:
    name: str
    args: tuple[_Arg, ...] = ()
    # Exactly one of these arguments must be given.
    one_of: tuple[str, ...] = ()
    note: str = ""
    # A further check on the arguments given together; returns the problem.
    rule: Callable[[dict[str, Any]], str | None] | None = None


def _check_url(value: str) -> str | None:
    rule = "must be a full address starting with http://, https://, about: or data:"
    try:
        parts = urlsplit(value)
    except ValueError:
        return f"{rule}, but got {_show(value)}."
    scheme = parts.scheme.lower()
    if scheme not in _URL_SCHEMES:
        hint = "" if "://" in value else f" Did you mean {_quote('https://' + value)}?"
        return f"{rule}, but got {_show(value)}.{hint}"
    if scheme in ("http", "https") and not parts.hostname:
        return f"has no host: {_show(value)}. Write it like https://example.com/page."
    return None


def split_frames(selector: str) -> list[str]:
    """The parts of a selector that reaches into frames: each frame's, then the element's.

    `>>` inside quotes, brackets or parentheses belongs to the CSS around it.
    """
    parts: list[str] = []
    start = depth = 0
    quote = ""
    index = 0
    while index < len(selector):
        char = selector[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "\\":
            index += 1
        elif char in "[(":
            depth += 1
        elif char in "])":
            depth = max(depth - 1, 0)
        elif depth == 0 and selector.startswith(FRAME_SEPARATOR, index):
            parts.append(selector[start:index].strip())
            index += len(FRAME_SEPARATOR)
            start = index
            continue
        index += 1
    parts.append(selector[start:].strip())
    return parts


def join_frames(parts: list[str]) -> str:
    return f" {FRAME_SEPARATOR} ".join(parts)


def _check_selector(value: str) -> str | None:
    if all(split_frames(value)):
        return None
    return (
        f'has nothing on one side of "{FRAME_SEPARATOR}": {_show(value)}. Write the '
        f"selector of a frame or of another element, then {FRAME_SEPARATOR}, then the "
        f"selector inside it, for example {_quote(_FRAME_EXAMPLE)}."
    )


def _check_files(value: list[Any]) -> str | None:
    shape = 'must be a list of file paths inside your workspace, for example ["invoice.pdf"]'
    if not value:
        return f"{shape}, but it is empty."
    if len(value) > MAX_UPLOAD_FILES:
        return f"may name at most {MAX_UPLOAD_FILES} files, but has {len(value)}."
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return f"{shape}, but it holds {_show(item)}."
    return None


def _drag_rule(given: dict[str, Any]) -> str | None:
    by = [name for name in ("dx", "dy") if name in given]
    if "onto" in given and by:
        return (
            f'has both "onto" and {_names(by)}. Keep "onto" to drop on an element, or '
            '"dx" and "dy" to move by a distance.'
        )
    if "onto" not in given and not by:
        return (
            'needs to know where to drop: add "onto" (the selector of the element to '
            'drop on), or "dx" and/or "dy" (pixels to the right and down).'
        )
    if by and not any(given[name] for name in by):
        return "would not move: dx and dy are both 0."
    return None


def _check_secret(value: str) -> str | None:
    if re.search(_SECRET_PATTERN, value):
        return None
    return (
        "must name a stored secret as account.secret, for example "
        f'"github.password", but got {_show(value)}. It is a name, never the value itself.'
    )


def _check_file_name(value: str) -> str | None:
    if re.search(_FILE_NAME_PATTERN, value):
        return None
    return (
        'must be a file base name of letters, digits, "-", "_" and "." with no '
        f'folder, for example "checkout", but got {_show(value)}.'
    )


def _check_fields(value: dict[str, Any]) -> str | None:
    if not value:
        return f"must name at least one field, for example {_FIELDS_EXAMPLE}."
    for name, spec in value.items():
        if not _is_field_spec(spec):
            return (
                f"has an invalid spec for field {_quote(name)}: {_show(spec)}. A spec "
                'is "text", "html" or "@attribute" (for example "@href") to read '
                'from the row itself, or {"selector": sub_selector, "get": one of '
                "those} to read from an element inside the row."
            )
    return None


def _is_field_spec(spec: object) -> bool:
    if _is_object(spec):
        selector = spec.get("selector")
        return (
            set(spec) == {"selector", "get"}
            and isinstance(selector, str)
            and bool(selector.strip())
            and _is_field_get(spec["get"])
        )
    return _is_field_get(spec)


def _is_field_get(value: object) -> bool:
    return isinstance(value, str) and re.search(_FIELD_GET_PATTERN, value) is not None


_FIELD_GET_SCHEMA = {"type": "string", "pattern": _FIELD_GET_PATTERN}
_FIELDS_SCHEMA = {
    "minProperties": 1,
    "additionalProperties": {
        "anyOf": [
            _FIELD_GET_SCHEMA,
            {
                "type": "object",
                "properties": {
                    "selector": {"type": "string"},
                    "get": _FIELD_GET_SCHEMA,
                },
                "required": ["selector", "get"],
                "additionalProperties": False,
            },
        ]
    },
}


def _selector(about: str = "CSS selector of the element.", **options: Any) -> _Arg:
    return _Arg("selector", "string", about, check=_check_selector, **options)


def _distance(name: str, about: str) -> _Arg:
    return _Arg(name, "number", about, minimum=-_DRAG_LIMIT_PX, maximum=_DRAG_LIMIT_PX)


def _timeout(about: str, default: int) -> _Arg:
    return _Arg(
        "timeout_ms",
        "integer",
        about,
        default=default,
        minimum=1,
        maximum=_TIMEOUT_LIMIT_MS,
    )


_ACTIONS: tuple[_Action, ...] = (
    _Action(
        "goto",
        (
            _Arg(
                "url",
                "string",
                "Address to open: http://, https://, about: or data:.",
                required=True,
                check=_check_url,
            ),
            _Arg(
                "wait_until",
                "string",
                "How far the page must have loaded.",
                default="load",
                choices=("load", "domcontentloaded", "networkidle"),
            ),
            _timeout("Longest to wait for the page.", 30_000),
        ),
    ),
    _Action("back"),
    _Action("reload"),
    _Action(
        "click",
        (
            _selector(required=True),
            _Arg(
                "button",
                "string",
                "Mouse button.",
                default="left",
                choices=("left", "right", "middle"),
            ),
            _Arg("count", "integer", "2 is a double click.", default=1, choices=(1, 2)),
        ),
    ),
    _Action("hover", (_selector(required=True),)),
    _Action(
        "type",
        (
            _selector(required=True),
            _Arg("text", "string", "Text to type.", blank=True),
            _Arg(
                "secret",
                "string",
                "Name of a stored secret to type in place of text, as account.secret.",
                check=_check_secret,
                extra_schema={"pattern": _SECRET_PATTERN},
            ),
            _Arg("clear", "boolean", "Empty the field first.", default=False),
            _Arg("submit", "boolean", "Press Enter afterwards.", default=False),
        ),
        one_of=("text", "secret"),
        note="secret names a stored secret such as github.password, typed without "
        "showing it to you; submit presses Enter after",
    ),
    _Action(
        "press",
        (
            _Arg(
                "key",
                "string",
                "Key or chord, for example Enter, Tab, Control+A.",
                required=True,
            ),
        ),
        note="e.g. Enter, Tab, Control+A",
    ),
    _Action(
        "select",
        (
            _selector("CSS selector of the <select> element.", required=True),
            _Arg(
                "value",
                "string",
                "The option's value or its visible label.",
                required=True,
                blank=True,
            ),
        ),
        note="by option value or visible label",
    ),
    _Action(
        "upload",
        (
            _selector(
                "CSS selector of the file field, or of the button that asks for a file.",
                required=True,
            ),
            _Arg(
                "files",
                "array",
                "Paths of the files to give, inside your workspace.",
                required=True,
                check=_check_files,
                extra_schema={
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": MAX_UPLOAD_FILES,
                },
            ),
        ),
        note="files are paths in your workspace; selector is the file field or the "
        "button that asks for a file",
    ),
    _Action(
        "drag",
        (
            _selector("CSS selector of the element to pick up.", required=True),
            _Arg(
                "onto",
                "string",
                "CSS selector of the element to drop it on.",
                check=_check_selector,
            ),
            _distance("dx", "Pixels to carry it to the right; negative is left."),
            _distance("dy", "Pixels to carry it down; negative is up."),
        ),
        note="drop on the element onto, or carry by dx, dy pixels; both ends "
        "must be on screen",
        rule=_drag_rule,
    ),
    _Action(
        "scroll",
        (
            _selector("CSS selector of an element to bring into view."),
            _Arg("direction", "string", "Which way to scroll.", choices=("up", "down")),
            _Arg(
                "amount",
                "number",
                "How far, in screens.",
                default=1,
                minimum=0.1,
                maximum=20,
                needs="direction",
            ),
            _Arg(
                "to", "string", "End of the page to jump to.", choices=("top", "bottom")
            ),
        ),
        one_of=("selector", "direction", "to"),
        note="amount in screens",
    ),
    _Action(
        "wait",
        (
            _selector("CSS selector to wait for."),
            _Arg(
                "state",
                "string",
                "What the selector's element must become.",
                default="visible",
                choices=("visible", "hidden", "attached"),
                needs="selector",
            ),
            _Arg("text", "string", "Text that must appear on the page."),
            _Arg("url_contains", "string", "Text the page address must contain."),
            _Arg(
                "ms",
                "integer",
                f"A fixed pause in milliseconds, at most {_PAUSE_LIMIT_MS}.",
                minimum=1,
                maximum=_PAUSE_LIMIT_MS,
            ),
            _timeout("Longest to wait for the condition.", 10_000),
        ),
        one_of=("selector", "text", "url_contains", "ms"),
        note=f"ms is a fixed pause, at most {_PAUSE_LIMIT_MS}",
    ),
    _Action(
        "read",
        (
            _selector("CSS selector of the part to read; without it, the whole page."),
            _Arg(
                "format",
                "string",
                "Form of the content.",
                default="markdown",
                choices=("markdown", "text", "html"),
            ),
            _Arg(
                "max_chars",
                "integer",
                "Longest content to return.",
                default=20_000,
                minimum=1,
                maximum=100_000,
            ),
        ),
        note="the whole page without selector",
    ),
    _Action(
        "extract",
        (
            _selector(
                "CSS selector of the rows; each match is one row.", required=True
            ),
            _Arg(
                "fields",
                "object",
                'Maps each field name to what to read from the row: "text", "html", '
                '"@attribute" such as "@href", or {"selector": sub_selector, "get": '
                "one of those} to read from an element inside the row.",
                required=True,
                check=_check_fields,
                extra_schema=_FIELDS_SCHEMA,
            ),
            _Arg(
                "limit",
                "integer",
                "Most rows to return.",
                default=50,
                minimum=1,
                maximum=500,
            ),
        ),
        note='one row per match; fields maps names to "text", "html", "@attribute", '
        'or {"selector": sub_selector, "get": one of those}',
    ),
    _Action(
        "keep",
        (
            _selector(
                "CSS selector of the element that shows the value: a field, or any "
                "element whose text it is.",
                required=True,
            ),
            _Arg(
                "secret",
                "string",
                "Name of the new secret to keep it as, as account.secret.",
                required=True,
                check=_check_secret,
                extra_schema={"pattern": _SECRET_PATTERN},
            ),
        ),
        note="stores a key or code the element shows as a new secret",
    ),
    _Action(
        "screenshot",
        (
            _Arg(
                "full_page",
                "boolean",
                "Capture the whole page, not only the visible part.",
                default=False,
            ),
            _selector("CSS selector of an element to capture on its own."),
            _Arg(
                "name",
                "string",
                "File base name to save under, without folder or extension.",
                check=_check_file_name,
            ),
        ),
        note="name is a file base name",
    ),
    _Action(
        "snapshot",
        (
            _Arg(
                "max_elements",
                "integer",
                "Most elements to list.",
                default=100,
                minimum=1,
                maximum=500,
            ),
        ),
        note="lists interactive elements with their selectors",
    ),
    _Action(
        "evaluate",
        (
            _Arg(
                "expression",
                "string",
                "JavaScript expression to evaluate.",
                required=True,
            ),
        ),
        note="JavaScript; returns its value",
    ),
)
_BY_NAME = {action.name: action for action in _ACTIONS}
_ACTION_LIST = ", ".join(_BY_NAME)

_KINDS: dict[str, str] = {
    "string": "a string",
    "integer": "a whole number",
    "number": "a number",
    "boolean": "true or false",
    "object": "an object",
    "array": "a list",
}


def parse_steps(raw: object) -> list[Step]:
    """Check a step list and return its steps with every default filled in.

    Raises `StepError` when anything is wrong, reporting every bad step at once
    so the list can be corrected in one go.
    """
    steps: list[Step] = []
    problems: list[tuple[int, str]] = []
    for index, item in enumerate(_as_list(raw)):
        try:
            steps.append(_parse_step(index, item))
        except _Problem as problem:
            problems.append((index, f"{_label(index, item)}: {problem}"))
    if problems:
        raise StepError("\n".join(text for _, text in problems), problems[0][0])
    return steps


def _as_list(raw: object) -> list[object]:
    shape = f"steps must be a JSON array of step objects, for example [{_STEP_EXAMPLE}]"
    if isinstance(raw, str):
        raise StepError(
            f"{shape}, but got a string. Pass the array itself, not JSON text "
            "in quotes."
        )
    if not _is_array(raw):
        raise StepError(f"{shape}, but got {_show(raw)}.")
    if not raw:
        raise StepError(
            f"steps is empty. Give at least one step, for example [{_STEP_EXAMPLE}]."
        )
    if len(raw) > MAX_STEPS:
        raise StepError(
            f"steps has {len(raw)} steps; the most allowed is {MAX_STEPS}. Send the "
            f"first {MAX_STEPS} or fewer now and the rest in another call."
        )
    return raw


def _label(index: int, item: object) -> str:
    name = item.get("do") if _is_object(item) else None
    if isinstance(name, str) and name in _BY_NAME:
        return f"Step {index + 1} ({name})"
    return f"Step {index + 1}"


def _parse_step(index: int, item: object) -> Step:
    if not _is_object(item):
        raise _Problem(
            f"must be an object such as {_STEP_EXAMPLE}, but got {_show(item)}."
        )
    if "do" not in item:
        raise _Problem(f'has no "do". Add "do" set to one of: {_ACTION_LIST}.')
    action = _find_action(item["do"])
    given = {key: value for key, value in item.items() if key not in _STEP_KEYS}
    args = _check_arguments(action, given)
    condition = _parse_condition(item["if"]) if "if" in item else None
    optional = item.get("optional", False)
    if not isinstance(optional, bool):
        raise _Problem(
            f'"optional" must be true or false, but got {_show(optional)}. Use true '
            "to let the run continue when this step fails, or leave it out."
        )
    return Step(index, action.name, args, condition, optional)


def _find_action(name: object) -> _Action:
    if not isinstance(name, str):
        raise _Problem(
            f'"do" must be the name of an action, but got {_show(name)}. '
            f"The actions are: {_ACTION_LIST}."
        )
    if name not in _BY_NAME:
        raise _Problem(
            f"unknown action {_quote(name)}.{_suggest(name, _BY_NAME)} "
            f"The actions are: {_ACTION_LIST}."
        )
    return _BY_NAME[name]


def _check_arguments(action: _Action, given: dict[str, Any]) -> dict[str, Any]:
    known = {arg.name: arg for arg in action.args}
    for name in given:
        if name not in known:
            raise _Problem(
                f"unknown argument {_quote(str(name))}.{_suggest(str(name), known)} "
                f"{_takes(action)}"
            )
    for arg in action.args:
        if arg.required and arg.name not in given:
            raise _Problem(
                f'is missing the required argument "{arg.name}" '
                f"({arg.about.rstrip('.')}). {_takes(action)}"
            )
    _check_one_of(action, given)
    if action.rule and (problem := action.rule(given)):
        raise _Problem(problem)
    for arg in action.args:
        if arg.needs and arg.name in given and arg.needs not in given:
            raise _Problem(
                f'"{arg.name}" only applies together with "{arg.needs}", which this '
                f'step does not have. Remove "{arg.name}".'
            )
    return {arg.name: _fill(arg, given) for arg in action.args}


def _check_one_of(action: _Action, given: dict[str, Any]) -> None:
    if not action.one_of:
        return
    present = [name for name in action.one_of if name in given]
    if len(present) == 1:
        return
    group = _names(action.one_of)
    if not present:
        raise _Problem(f"needs exactly one of {group}, but has none. Add one of them.")
    raise _Problem(
        f"needs exactly one of {group}, but has {len(present)}: {_names(present)}. "
        f"Keep one and remove the rest; use a separate {action.name} step for each."
    )


def _fill(arg: _Arg, given: dict[str, Any]) -> Any:
    if arg.name in given:
        return _check_value(arg, given[arg.name])
    if arg.needs and arg.needs not in given:
        return None
    return arg.default


def _check_value(arg: _Arg, value: Any) -> Any:
    name = f'"{arg.name}"'
    raw, value = value, _as_kind(arg.kind, value)
    if value is None:
        raise _Problem(f"{name} must be {_KINDS[arg.kind]}, but got {_wrong(arg, raw)}")
    if arg.choices and value not in arg.choices:
        options = ", ".join(json.dumps(choice) for choice in arg.choices)
        raise _Problem(f"{name} must be one of {options}, but got {_show(value)}.")
    if not _in_range(arg, value):
        raise _Problem(
            f"{name} must be between {arg.minimum} and {arg.maximum}, but got {value}."
        )
    if arg.kind == "string" and not arg.blank and not value.strip():
        raise _Problem(f"{name} must not be empty.")
    if arg.check and (problem := arg.check(value)):
        raise _Problem(f"{name} {problem}")
    return value


def _wrong(arg: _Arg, value: Any) -> str:
    if value is None and not arg.required:
        return f'null. Leave "{arg.name}" out instead.'
    return f"{_show(value)}."


def _as_kind(kind: str, value: Any) -> Any:
    """The value as the Python type for a JSON Schema type, or None if it is not one."""
    if kind == "string":
        return value if isinstance(value, str) else None
    if kind == "boolean":
        return value if isinstance(value, bool) else None
    if kind == "object":
        return value if _is_object(value) else None
    if kind == "array":
        return value if _is_array(value) else None
    # bool is a subclass of int, but true is not a number in JSON.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if kind == "integer":
        # JSON does not tell 2 from 2.0, and JSON Schema calls both integers.
        return int(value) if float(value).is_integer() else None
    return value if value == value and abs(value) != float("inf") else None


def _in_range(arg: _Arg, value: Any) -> bool:
    if arg.minimum is not None and value < arg.minimum:
        return False
    return arg.maximum is None or value <= arg.maximum


def _parse_condition(raw: object) -> Condition:
    kinds = _names(_CONDITIONS)
    shape = (
        f'"if" must be an object with exactly one of {kinds}, '
        f"for example {_CONDITION_EXAMPLE}"
    )
    if not _is_object(raw):
        raise _Problem(f"{shape}, but got {_show(raw)}.")
    if len(raw) != 1:
        raise _Problem(
            f'{shape}, but it has {len(raw)} keys. Give exactly one, or leave "if" out.'
        )
    ((kind, value),) = raw.items()
    if kind not in _CONDITIONS:
        raise _Problem(
            f"{shape}, but got the key {_quote(str(kind))}."
            f"{_suggest(str(kind), _CONDITIONS)}"
        )
    if not isinstance(value, str) or not value.strip():
        raise _Problem(
            f'the "{kind}" of "if" must be a string that is not empty, '
            f"but got {_show(value)}."
        )
    if kind in ("exists", "missing") and (problem := _check_selector(value)):
        raise _Problem(f'the "{kind}" of "if" {problem}')
    return Condition(kind, value)


def _takes(action: _Action) -> str:
    if not action.args:
        return f'{action.name} takes no arguments (only "if" and "optional").'
    return f"{action.name} takes: {', '.join(arg.name for arg in action.args)}."


def _suggest(name: str, known: Mapping[str, Any]) -> str:
    close = difflib.get_close_matches(name, known, n=1)
    return f' Did you mean "{close[0]}"?' if close else ""


def _names(names: Any) -> str:
    return ", ".join(f'"{name}"' for name in names)


def _quote(text: str) -> str:
    return json.dumps(text if len(text) <= 60 else text[:60] + "…", ensure_ascii=False)


def _is_object(value: object) -> TypeIs[dict[str, Any]]:
    # Steps come from JSON, where the keys of an object are always strings.
    return isinstance(value, dict)


def _is_array(value: object) -> TypeIs[list[Any]]:
    return isinstance(value, list)


def _show(value: object) -> str:
    """A value as the model wrote it, with its JSON type when that is the point."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"the number {value}"
    if isinstance(value, str):
        return f"the string {_quote(value)}"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return f"a {type(value).__name__}"


def _argument_schema(arg: _Arg) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": arg.kind}
    if arg.choices:
        schema["enum"] = list(arg.choices)
    if arg.minimum is not None:
        schema["minimum"] = arg.minimum
    if arg.maximum is not None:
        schema["maximum"] = arg.maximum
    return {**schema, **arg.extra_schema}


def _argument_about(arg: _Arg) -> str:
    if arg.default is None:
        return arg.about
    return f"{arg.about} Default {json.dumps(arg.default)}."


def _merged_arguments() -> dict[str, dict[str, Any]]:
    """One schema property per argument name, across all the actions using it.

    The step schema is flat, so an argument that several actions share must
    have the same type and limits in each; only its description may differ.
    """
    schemas: dict[str, dict[str, Any]] = {}
    abouts: dict[str, dict[str, list[str]]] = {}
    for action in _ACTIONS:
        for arg in action.args:
            schema = _argument_schema(arg)
            if schemas.setdefault(arg.name, schema) != schema:
                raise ValueError(
                    f"{action.name}.{arg.name} differs from the same argument "
                    "of an earlier action; the flat step schema cannot say both."
                )
            abouts.setdefault(arg.name, {}).setdefault(_argument_about(arg), []).append(
                action.name
            )
    return {
        name: {
            **schema,
            "description": " ".join(
                f"{', '.join(actions)}: {about}"
                for about, actions in abouts[name].items()
            ),
        }
        for name, schema in schemas.items()
    }


def _build_schema() -> dict[str, Any]:
    properties: dict[str, Any] = {
        "do": {
            "type": "string",
            "enum": list(_BY_NAME),
            "description": "The action. It decides which other keys apply.",
        },
        **_merged_arguments(),
        "if": {
            "type": "object",
            "description": "Run this step only when the condition holds right "
            "now; otherwise skip it. Exactly one key.",
            "properties": {
                kind: {"type": "string", "description": about}
                for kind, about in _CONDITIONS.items()
            },
            "additionalProperties": False,
            "minProperties": 1,
            "maxProperties": 1,
        },
        "optional": {
            "type": "boolean",
            "description": "true: a failure of this step does not stop the run.",
        },
    }
    return {
        "type": "array",
        "description": "The steps to run, in order.",
        "minItems": 1,
        "maxItems": MAX_STEPS,
        "items": {
            "type": "object",
            "properties": properties,
            "required": ["do"],
            "additionalProperties": False,
        },
    }


def _plain(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _optional_signature(arg: _Arg) -> str:
    if arg.choices:
        return f"[{arg.name}={'|'.join(map(_plain, arg.choices))}]"
    if arg.default is not None:
        return f"[{arg.name}={_plain(arg.default)}]"
    return f"[{arg.name}]"


def _signature(action: _Action) -> str:
    """One line of the guide: the action, its arguments, and a note."""
    by_name = {arg.name: arg for arg in action.args}

    def alternative(name: str) -> str:
        arg = by_name[name]
        head = f"{name}={'|'.join(map(_plain, arg.choices))}" if arg.choices else name
        extras = [
            _optional_signature(other) for other in action.args if other.needs == name
        ]
        return " ".join([head, *extras])

    parts = [action.name]
    for arg in action.args:
        if arg.needs:
            continue
        if arg.name in action.one_of:
            if arg.name == action.one_of[0]:
                parts.append(f"({' | '.join(map(alternative, action.one_of))})")
        elif arg.required:
            parts.append(arg.name)
        else:
            parts.append(_optional_signature(arg))
    line = " ".join(parts)
    return f"{line}: {action.note}" if action.note else line


_EXAMPLES: tuple[list[dict[str, Any]], ...] = (
    [
        {"do": "goto", "url": "https://shop.example"},
        {
            "do": "type",
            "selector": "input[name=q]",
            "text": "desk lamp",
            "submit": True,
        },
        {"do": "wait", "selector": ".result"},
        {
            "do": "extract",
            "selector": ".result",
            "fields": {"title": {"selector": "h2", "get": "text"}, "link": "@href"},
        },
    ],
    [
        {
            "do": "click",
            "selector": "#dismiss",
            "if": {"exists": "#dismiss"},
        },
        {"do": "click", "selector": "#close-popup", "optional": True},
        {"do": "read", "selector": "main"},
    ],
)


def _build_guide() -> str:
    signatures = "\n".join(_signature(action) for action in _ACTIONS)
    examples = "\n".join(json.dumps(example) for example in _EXAMPLES)
    return (
        f"`steps` is a JSON array of 1 to {MAX_STEPS} steps, run in order; a failing "
        'step stops the run. Each step is an object: "do" names the action, the other '
        "keys are its arguments. Selectors are CSS.\n"
        "\n"
        f"Frames: reach inside an <iframe>, or any other element, with its selector, "
        f"{FRAME_SEPARATOR}, then the selector inside it: {_FRAME_EXAMPLE}. It works "
        "wherever a selector does and through frames inside frames; snapshot lists "
        "such selectors. read without a selector, evaluate and text conditions see "
        "the outer page only.\n"
        "\n"
        "Actions. Bare arguments are required; [bracketed] ones are optional, shown "
        "with their default (the first value where several are listed); (a | b) means "
        "exactly one of them.\n"
        f"{signatures}\n"
        "\n"
        'Any step may add "if" to run only when a condition holds right now: '
        f'{_condition_forms()}. Any step may add "optional": true so its failure '
        "does not stop the run.\n"
        "\n"
        "Examples:\n"
        f"{examples}\n"
    )


def _condition_forms() -> str:
    values = {"exists": "selector", "missing": "selector"}
    forms = [f'{{"{kind}": {values.get(kind, "text")}}}' for kind in _CONDITIONS]
    return f"{', '.join(forms[:-1])} or {forms[-1]}"


STEPS_SCHEMA: dict[str, Any] = _build_schema()
STEP_GUIDE: str = _build_guide()
