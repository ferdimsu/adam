"""The step language: what parses, what is refused and how, and that the schema agrees.

The schema is checked with a small checker for the JSON Schema keywords it uses,
so the comparison needs no dependency.
"""

from __future__ import annotations

import copy
import json
import re
import unittest
from typing import Any, cast

from adam.chrome.steps import (
    MAX_STEPS,
    MAX_UPLOAD_FILES,
    STEP_GUIDE,
    STEPS_SCHEMA,
    Condition,
    Step,
    StepError,
    join_frames,
    parse_steps,
    split_frames,
)

FIELDS = {
    "title": "text",
    "body": "html",
    "link": "@href",
    "price": {"selector": ".price", "get": "text"},
    "image": {"selector": "img", "get": "@src"},
}

# Each action in its shortest forms, with the complete arguments it must become.
SHORTEST: list[tuple[dict[str, Any], dict[str, Any]]] = [
    (
        {"do": "goto", "url": "https://example.com/a?b=1"},
        {"url": "https://example.com/a?b=1", "wait_until": "load", "timeout_ms": 30000},
    ),
    ({"do": "back"}, {}),
    ({"do": "reload"}, {}),
    (
        {"do": "click", "selector": "#buy"},
        {"selector": "#buy", "button": "left", "count": 1},
    ),
    ({"do": "hover", "selector": "#menu"}, {"selector": "#menu"}),
    (
        {"do": "type", "selector": "#q", "text": "lamp"},
        {"selector": "#q", "text": "lamp", "secret": None, "clear": False, "submit": False},
    ),
    (
        {"do": "type", "selector": "#password", "secret": "github.password"},
        {
            "selector": "#password",
            "text": None,
            "secret": "github.password",
            "clear": False,
            "submit": False,
        },
    ),
    (
        {"do": "keep", "selector": "#api-key", "secret": "github.api_key"},
        {"selector": "#api-key", "secret": "github.api_key"},
    ),
    ({"do": "press", "key": "Control+A"}, {"key": "Control+A"}),
    (
        {"do": "select", "selector": "#color", "value": "Red"},
        {"selector": "#color", "value": "Red"},
    ),
    (
        {"do": "upload", "selector": "#attachment", "files": ["scans/invoice.pdf"]},
        {"selector": "#attachment", "files": ["scans/invoice.pdf"]},
    ),
    (
        {"do": "drag", "selector": "#card", "onto": "#done"},
        {"selector": "#card", "onto": "#done", "dx": None, "dy": None},
    ),
    (
        {"do": "drag", "selector": "#knob", "dx": 120},
        {"selector": "#knob", "onto": None, "dx": 120, "dy": None},
    ),
    (
        {"do": "scroll", "selector": "#footer"},
        {"selector": "#footer", "direction": None, "amount": None, "to": None},
    ),
    (
        {"do": "scroll", "direction": "down"},
        {"selector": None, "direction": "down", "amount": 1, "to": None},
    ),
    (
        {"do": "scroll", "to": "bottom"},
        {"selector": None, "direction": None, "amount": None, "to": "bottom"},
    ),
    (
        {"do": "wait", "selector": "#done"},
        {
            "selector": "#done",
            "state": "visible",
            "text": None,
            "url_contains": None,
            "ms": None,
            "timeout_ms": 10000,
        },
    ),
    (
        {"do": "wait", "text": "Thank you"},
        {
            "selector": None,
            "state": None,
            "text": "Thank you",
            "url_contains": None,
            "ms": None,
            "timeout_ms": 10000,
        },
    ),
    (
        {"do": "wait", "url_contains": "/account"},
        {
            "selector": None,
            "state": None,
            "text": None,
            "url_contains": "/account",
            "ms": None,
            "timeout_ms": 10000,
        },
    ),
    (
        {"do": "wait", "ms": 500},
        {
            "selector": None,
            "state": None,
            "text": None,
            "url_contains": None,
            "ms": 500,
            "timeout_ms": 10000,
        },
    ),
    ({"do": "read"}, {"selector": None, "format": "markdown", "max_chars": 20000}),
    (
        {"do": "extract", "selector": ".card", "fields": {"title": "text"}},
        {"selector": ".card", "fields": {"title": "text"}, "limit": 50},
    ),
    ({"do": "screenshot"}, {"full_page": False, "selector": None, "name": None}),
    ({"do": "snapshot"}, {"max_elements": 100}),
    (
        {"do": "evaluate", "expression": "document.title"},
        {"expression": "document.title"},
    ),
]

# Steps that set arguments which have defaults; they must come back as given.
EXPLICIT: list[dict[str, Any]] = [
    {
        "do": "goto",
        "url": "http://127.0.0.1:8000/",
        "wait_until": "networkidle",
        "timeout_ms": 5000,
    },
    {"do": "click", "selector": "a.more", "button": "right", "count": 2},
    {"do": "type", "selector": "#q", "text": "", "clear": True, "submit": True},
    {"do": "select", "selector": "#color", "value": ""},
    {"do": "upload", "selector": "iframe#upload >> #file", "files": ["a.png", "b.png"]},
    {"do": "drag", "selector": "#knob", "dx": -40.5, "dy": 12},
    {"do": "scroll", "direction": "up", "amount": 2.5},
    {"do": "wait", "selector": "#spinner", "state": "hidden", "timeout_ms": 2000},
    {"do": "read", "selector": "main", "format": "text", "max_chars": 500},
    {"do": "extract", "selector": ".card", "fields": FIELDS, "limit": 12},
    {"do": "screenshot", "full_page": True, "name": "checkout-1"},
    {"do": "screenshot", "selector": "#chart", "name": "chart.v2"},
    {"do": "snapshot", "max_elements": 20},
]

VALID: list[dict[str, Any]] = [given for given, _ in SHORTEST] + EXPLICIT
STEP_KEYS = {"do", "if", "optional"}


def refusal(raw: object) -> StepError | None:
    try:
        parse_steps(raw)
    except StepError as error:
        return error
    return None


class ParseTest(unittest.TestCase):
    def refused(self, raw: object, pattern: str, index: int | None = 0) -> StepError:
        with self.assertRaisesRegex(StepError, pattern) as caught:
            parse_steps(raw)
        self.assertEqual(caught.exception.index, index)
        return caught.exception

    def test_every_action_parses_with_its_defaults_filled_in(self) -> None:
        for given, complete in SHORTEST:
            with self.subTest(step=given):
                (step,) = parse_steps([given])
                self.assertEqual(step, Step(0, given["do"], complete))

    def test_arguments_that_are_given_replace_the_defaults(self) -> None:
        for given in EXPLICIT:
            with self.subTest(step=given):
                (step,) = parse_steps([given])
                wanted = {key: value for key, value in given.items() if key != "do"}
                self.assertEqual({key: step.args[key] for key in wanted}, wanted)

    def test_steps_keep_their_order_and_position(self) -> None:
        steps = parse_steps([given for given, _ in SHORTEST])
        self.assertEqual([step.index for step in steps], list(range(len(SHORTEST))))
        self.assertEqual(
            [step.do for step in steps], [given["do"] for given, _ in SHORTEST]
        )

    def test_the_input_is_left_untouched(self) -> None:
        raw = [{"do": "click", "selector": "#buy", "if": {"exists": "#buy"}}]
        before = copy.deepcopy(raw)
        parse_steps(raw)
        self.assertEqual(raw, before)

    def test_a_whole_number_written_as_a_float_is_an_integer(self) -> None:
        (step,) = parse_steps([{"do": "wait", "ms": 500.0}])
        self.assertEqual(step.args["ms"], 500)
        self.assertIsInstance(step.args["ms"], int)

    def test_the_list_itself_must_be_a_list_of_steps(self) -> None:
        self.refused(None, "steps must be a JSON array.*null", None)
        self.refused({"do": "back"}, "steps must be a JSON array.*an object", None)
        self.refused('[{"do": "back"}]', "not JSON text in quotes", None)
        self.refused([], "steps is empty", None)
        self.refused(["back"], r'Step 1: must be an object.*the string "back"')
        self.refused([{"do": "back"}, 7], "Step 2: must be an object.*the number 7", 1)
        self.refused([[{"do": "back"}]], "Step 1: must be an object.*an array")

    def test_a_selector_names_the_frames_it_goes_through(self) -> None:
        self.assertEqual(split_frames("#buy"), ["#buy"])
        self.assertEqual(
            split_frames('iframe[title="Card"]>>input[name=number]'),
            ['iframe[title="Card"]', "input[name=number]"],
        )
        self.assertEqual(split_frames("#a >> #b >> #c"), ["#a", "#b", "#c"])
        # Inside quotes and brackets it is part of the CSS, not a way into a frame.
        for whole in ('a[title=">> next"]', "a[title='it\\'s >> x']", "a:is(b, [x='>>'])"):
            with self.subTest(selector=whole):
                self.assertEqual(split_frames(whole), [whole])
        self.assertEqual(join_frames(["#a", "#b"]), "#a >> #b")
        self.refused(
            [{"do": "click", "selector": "iframe >>"}],
            r'Step 1 \(click\): "selector" has nothing on one side of ">>"',
        )
        self.refused(
            [{"do": "drag", "selector": "#a", "onto": " >> #b"}],
            r'"onto" has nothing on one side of ">>"',
        )
        self.refused(
            [{"do": "back", "if": {"exists": "#f >> "}}],
            r'the "exists" of "if" has nothing on one side',
        )

    def test_a_secret_is_typed_by_its_name_in_place_of_text(self) -> None:
        self.refused(
            [{"do": "type", "selector": "#p"}], 'needs exactly one of "text", "secret"'
        )
        self.refused(
            [{"do": "type", "selector": "#p", "text": "x", "secret": "github.password"}],
            'needs exactly one of "text", "secret", but has 2',
        )
        for value in ("hunter2", "github.", ".password", "GitHub.password", "a.b.c", "a b.c"):
            with self.subTest(value=value):
                self.refused(
                    [{"do": "type", "selector": "#p", "secret": value}],
                    '"secret" must name a stored secret as account.secret.*never the value',
                )

    def test_an_upload_names_its_files(self) -> None:
        self.refused(
            [{"do": "upload", "selector": "#f", "files": "a.pdf"}],
            r'"files" must be a list, but got the string "a.pdf"',
        )
        self.refused([{"do": "upload", "selector": "#f", "files": list[str]()}], "but it is empty")
        self.refused([{"do": "upload", "selector": "#f", "files": ["a", 3]}], "the number 3")
        self.refused(
            [{"do": "upload", "selector": "#f", "files": ["x"] * (MAX_UPLOAD_FILES + 1)}],
            f"at most {MAX_UPLOAD_FILES} files, but has {MAX_UPLOAD_FILES + 1}",
        )

    def test_a_drag_says_where_to(self) -> None:
        self.refused([{"do": "drag", "selector": "#a"}], 'add "onto".*or "dx" and/or "dy"')
        self.refused(
            [{"do": "drag", "selector": "#a", "onto": "#b", "dy": 3}], 'has both "onto" and "dy"'
        )
        self.refused([{"do": "drag", "selector": "#a", "dx": 0}], "would not move")
        self.refused(
            [{"do": "drag", "selector": "#a", "dx": 6000}], '"dx" must be between -5000 and 5000'
        )
        (step,) = parse_steps([{"do": "drag", "selector": "#a", "dy": -8}])
        self.assertEqual(step.args, {"selector": "#a", "onto": None, "dx": None, "dy": -8})

    def test_the_step_limit(self) -> None:
        self.assertEqual(len(parse_steps([{"do": "back"}] * MAX_STEPS)), MAX_STEPS)
        self.refused(
            [{"do": "back"}] * (MAX_STEPS + 1),
            f"has {MAX_STEPS + 1} steps; the most allowed is {MAX_STEPS}",
            None,
        )

    def test_a_step_needs_a_known_action(self) -> None:
        self.refused([{"selector": "#buy"}], 'Step 1: has no "do".*goto, back, reload')
        self.refused(
            [{"do": 3}], r'Step 1: "do" must be the name of an action.*number 3'
        )
        self.refused(
            [{"do": "navigate", "url": "https://example.com"}], "goto, back, reload"
        )
        error = self.refused(
            [{"do": "back"}, {"do": "clik", "selector": "a"}],
            'Step 2: unknown action "clik". Did you mean "click"',
            1,
        )
        self.assertIn("evaluate", str(error))

    def test_unknown_arguments_are_refused_with_what_the_action_takes(self) -> None:
        self.refused(
            [{"do": "click", "selektor": "#buy"}],
            r'Step 1 \(click\): unknown argument "selektor". Did you mean "selector"\? '
            "click takes: selector, button, count",
        )
        self.refused(
            [{"do": "click", "selector": "#buy", "text": "Buy"}],
            r'Step 1 \(click\): unknown argument "text"',
        )
        self.refused(
            [{"do": "back", "timeout_ms": 5}],
            r"Step 1 \(back\): unknown argument.*back takes no arguments",
        )

    def test_required_arguments_must_be_there(self) -> None:
        required = {
            "goto": ["url"],
            "click": ["selector"],
            "hover": ["selector"],
            "type": ["selector"],
            "keep": ["selector", "secret"],
            "press": ["key"],
            "select": ["selector", "value"],
            "upload": ["selector", "files"],
            "drag": ["selector"],
            "extract": ["selector", "fields"],
            "evaluate": ["expression"],
        }
        complete = {given["do"]: given for given, _ in SHORTEST}
        for action, names in required.items():
            for name in names:
                with self.subTest(action=action, missing=name):
                    step = {
                        key: value
                        for key, value in complete[action].items()
                        if key != name
                    }
                    self.refused(
                        [step],
                        rf"Step 1 \({action}\): is missing the required "
                        rf'argument "{name}"',
                    )

    def test_values_of_the_wrong_type_are_refused(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            (
                {"do": "click", "selector": 5},
                '"selector" must be a string.*the number 5',
            ),
            (
                {"do": "click", "selector": "a", "count": "2"},
                '"count" must be a whole number, but got the string "2"',
            ),
            (
                {"do": "click", "selector": "a", "count": True},
                '"count" must be a whole number',
            ),
            ({"do": "wait", "ms": 1.5}, '"ms" must be a whole number.*1.5'),
            ({"do": "wait", "ms": True}, '"ms" must be a whole number.*true'),
            (
                {"do": "scroll", "direction": "down", "amount": "2"},
                '"amount" must be a number',
            ),
            (
                {"do": "type", "selector": "a", "text": "x", "clear": "true"},
                '"clear" must be true or false, but got the string "true"',
            ),
            (
                {"do": "type", "selector": "a", "text": ["x"]},
                '"text" must be a string.*an array',
            ),
            ({"do": "screenshot", "full_page": 1}, '"full_page" must be true or false'),
            (
                {"do": "extract", "selector": "a", "fields": ["title"]},
                '"fields" must be an object, but got an array',
            ),
            (
                {"do": "evaluate", "expression": {"js": "1"}},
                '"expression" must be a string',
            ),
        ]
        for step, pattern in cases:
            with self.subTest(step=step):
                self.refused([step], rf"Step 1 \({step['do']}\): {pattern}")

    def test_null_is_not_a_way_to_leave_an_argument_out(self) -> None:
        self.refused(
            [{"do": "read", "selector": None}],
            '"selector" must be a string, but got null. Leave "selector" out',
        )

    def test_values_outside_an_enumeration_are_refused_with_the_choices(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            (
                {"do": "goto", "url": "https://example.com", "wait_until": "complete"},
                '"wait_until" must be one of "load", "domcontentloaded", '
                '"networkidle", '
                'but got the string "complete"',
            ),
            (
                {"do": "click", "selector": "a", "button": "center"},
                '"button" must be one of "left", "right", "middle"',
            ),
            (
                {"do": "click", "selector": "a", "count": 3},
                '"count" must be one of 1, 2, but got the number 3',
            ),
            (
                {"do": "scroll", "direction": "left"},
                '"direction" must be one of "up", "down"',
            ),
            ({"do": "scroll", "to": "end"}, '"to" must be one of "top", "bottom"'),
            (
                {"do": "wait", "selector": "a", "state": "gone"},
                '"state" must be one of "visible", "hidden", "attached"',
            ),
            (
                {"do": "read", "format": "json"},
                '"format" must be one of "markdown", "text"',
            ),
        ]
        for step, pattern in cases:
            with self.subTest(step=step):
                self.refused([step], rf"Step 1 \({step['do']}\): {pattern}")

    def test_numbers_must_be_within_their_limits(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            (
                {"do": "wait", "ms": 30001},
                '"ms" must be between 1 and 30000, but got 30001',
            ),
            ({"do": "wait", "ms": 0}, '"ms" must be between 1 and 30000'),
            (
                {"do": "wait", "text": "x", "timeout_ms": 0},
                '"timeout_ms" must be between 1',
            ),
            (
                {"do": "goto", "url": "about:blank", "timeout_ms": 10**7},
                '"timeout_ms" must be between',
            ),
            (
                {"do": "scroll", "direction": "down", "amount": 0},
                '"amount" must be between',
            ),
            (
                {"do": "scroll", "direction": "down", "amount": -1},
                '"amount" must be between',
            ),
            ({"do": "read", "max_chars": 0}, '"max_chars" must be between'),
            (
                {"do": "extract", "selector": "a", "fields": FIELDS, "limit": 0},
                '"limit" must be',
            ),
            ({"do": "snapshot", "max_elements": -5}, '"max_elements" must be between'),
        ]
        for step, pattern in cases:
            with self.subTest(step=step):
                self.refused([step], rf"Step 1 \({step['do']}\): {pattern}")
        (longest,) = parse_steps([{"do": "wait", "ms": 30000}])
        self.assertEqual(longest.args["ms"], 30000)

    def test_text_that_must_say_something_cannot_be_empty(self) -> None:
        for step in (
            {"do": "click", "selector": ""},
            {"do": "click", "selector": "   "},
            {"do": "press", "key": ""},
            {"do": "wait", "text": ""},
            {"do": "wait", "url_contains": ""},
            {"do": "evaluate", "expression": " "},
        ):
            with self.subTest(step=step):
                self.refused([step], "must not be empty")

    def test_goto_takes_only_addresses_a_browser_tab_should_open(self) -> None:
        for url in (
            "http://127.0.0.1:8000/form.html",
            "https://example.com",
            "HTTPS://EXAMPLE.COM/A",
            "about:blank",
            "data:text/html,<h1>Hello</h1>",
        ):
            with self.subTest(url=url):
                (step,) = parse_steps([{"do": "goto", "url": url}])
                self.assertEqual(step.args["url"], url)
        self.refused(
            [{"do": "goto", "url": "example.com/shop"}],
            r'Step 1 \(goto\): "url" must be a full address starting with http://.*'
            'Did you mean "https://example.com/shop"',
        )
        for url in (
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ftp://example.com/a",
            "chrome://settings",
            "localhost:8000/a",
            "/relative/path",
        ):
            with self.subTest(url=url):
                self.refused(
                    [{"do": "goto", "url": url}], '"url" must be a full address'
                )
        self.refused([{"do": "goto", "url": "https://"}], '"url" has no host')
        self.refused([{"do": "goto", "url": ""}], '"url" must not be empty')

    def test_a_screenshot_name_is_a_plain_file_name(self) -> None:
        for name in ("../secrets", "shots/home", ".hidden", "home page", "a" * 101):
            with self.subTest(name=name):
                self.refused(
                    [{"do": "screenshot", "name": name}],
                    '"name" must be a file base name',
                )

    def test_scroll_takes_exactly_one_target(self) -> None:
        group = '"selector", "direction", "to"'
        self.refused(
            [{"do": "scroll"}],
            rf"Step 1 \(scroll\): needs exactly one of {group}, but has none",
        )
        self.refused(
            [{"do": "scroll", "selector": "#a", "to": "top"}],
            rf'needs exactly one of {group}, but has 2: "selector", "to"',
        )
        self.refused(
            [{"do": "scroll", "selector": "#a", "direction": "down", "to": "top"}],
            "but has 3",
        )
        self.refused(
            [{"do": "scroll", "to": "bottom", "amount": 2}],
            r'Step 1 \(scroll\): "amount" only applies together with "direction".*'
            'Remove "amount"',
        )
        self.refused([{"do": "scroll", "amount": 2}], "needs exactly one of")

    def test_wait_takes_exactly_one_thing_to_wait_for(self) -> None:
        group = '"selector", "text", "url_contains", "ms"'
        self.refused(
            [{"do": "wait"}],
            rf"Step 1 \(wait\): needs exactly one of {group}, but has none",
        )
        self.refused([{"do": "wait", "timeout_ms": 500}], "needs exactly one of")
        alternatives = {
            "selector": "#a",
            "text": "Done",
            "url_contains": "/ok",
            "ms": 100,
        }
        names = list(alternatives)
        for first in names:
            for second in names[names.index(first) + 1 :]:
                with self.subTest(pair=(first, second)):
                    step = {
                        "do": "wait",
                        first: alternatives[first],
                        second: alternatives[second],
                    }
                    self.refused(
                        [step],
                        rf"needs exactly one of {group}, but has 2: "
                        rf'"{first}", "{second}"',
                    )
        self.refused(
            [{"do": "wait", "text": "Done", "state": "hidden"}],
            r'Step 1 \(wait\): "state" only applies together with "selector"',
        )

    def test_a_condition_is_one_of_four_kinds(self) -> None:
        for kind, value in (
            ("exists", "#banner"),
            ("missing", ".spinner"),
            ("url_contains", "/login"),
            ("text", "Accept all"),
        ):
            with self.subTest(kind=kind):
                (step,) = parse_steps(
                    [{"do": "click", "selector": "#ok", "if": {kind: value}}]
                )
                self.assertEqual(step.condition, Condition(kind, value))
                self.assertEqual(
                    step.args, {"selector": "#ok", "button": "left", "count": 1}
                )
        (plain,) = parse_steps([{"do": "back"}])
        self.assertIsNone(plain.condition)

    def test_a_condition_that_is_not_one_of_them_is_refused(self) -> None:
        shape = (
            r'Step 1 \(back\): "if" must be an object with exactly one of '
            r'"exists", "missing"'
        )
        self.refused([{"do": "back", "if": "#banner"}], shape + ".*the string")
        self.refused([{"do": "back", "if": None}], shape + ".*null")
        self.refused([{"do": "back", "if": dict[str, Any]()}], shape + ".*it has 0 keys")
        self.refused(
            [{"do": "back", "if": {"exists": "#a", "missing": "#b"}}],
            shape + ".*it has 2 keys",
        )
        self.refused(
            [{"do": "back", "if": {"exist": "#a"}}],
            shape + '.*but got the key "exist". Did you mean "exists"',
        )
        self.refused(
            [{"do": "back", "if": {"visible": "#a"}}],
            shape + '.*but got the key "visible"',
        )
        self.refused(
            [{"do": "back", "if": {"exists": 3}}],
            'the "exists" of "if" must be a string',
        )
        self.refused(
            [{"do": "back", "if": {"text": ""}}], 'the "text" of "if" must be a string'
        )

    def test_optional_marks_a_step_whose_failure_is_tolerated(self) -> None:
        steps = parse_steps(
            [
                {"do": "click", "selector": "#close", "optional": True},
                {"do": "click", "selector": "#close", "optional": False},
                {"do": "click", "selector": "#close"},
            ]
        )
        self.assertEqual([step.optional for step in steps], [True, False, False])
        self.assertNotIn("optional", steps[0].args)
        self.refused(
            [{"do": "back", "optional": "yes"}],
            r'Step 1 \(back\): "optional" must be true or false, '
            r'but got the string "yes"',
        )

    def test_extract_fields_come_in_three_forms(self) -> None:
        (step,) = parse_steps(
            [{"do": "extract", "selector": ".card", "fields": FIELDS}]
        )
        self.assertEqual(step.args["fields"], FIELDS)
        for attribute in ("@href", "@data-id", "@aria-label"):
            parse_steps(
                [{"do": "extract", "selector": "a", "fields": {"x": attribute}}]
            )

    def test_extract_fields_that_are_not_one_of_them_are_refused(self) -> None:
        bad_specs: list[Any] = [
            "href",
            ".price",
            "@",
            "@data id",
            "",
            5,
            None,
            ["text"],
            {},
            {"selector": ".price"},
            {"get": "text"},
            {"selector": ".price", "get": "innerText"},
            {"selector": "", "get": "text"},
            {"selector": 4, "get": "text"},
            {"selector": ".price", "get": "text", "trim": True},
            {"selector": ".price", "get": {"selector": "b", "get": "text"}},
        ]
        for spec in bad_specs:
            with self.subTest(spec=spec):
                self.refused(
                    [{"do": "extract", "selector": ".card", "fields": {"price": spec}}],
                    r'Step 1 \(extract\): "fields" has an invalid spec for field '
                    r'"price".*'
                    r'"@href".*"selector": sub_selector',
                )
        self.refused(
            [{"do": "extract", "selector": ".card", "fields": dict[str, Any]()}],
            '"fields" must name at least one field',
        )

    def test_every_bad_step_is_reported_at_once(self) -> None:
        error = self.refused(
            [
                {"do": "goto", "url": "https://example.com"},
                {"do": "click"},
                {"do": "wait", "ms": 100},
                {"do": "scroll"},
                {"do": "press", "key": 13},
            ],
            "Step 2",
            1,
        )
        self.assertEqual(
            [line.split(":")[0] for line in str(error).splitlines()],
            ["Step 2 (click)", "Step 4 (scroll)", "Step 5 (press)"],
        )


SUPPORTED_KEYWORDS = {
    "type",
    "description",
    "enum",
    "minimum",
    "maximum",
    "pattern",
    "minItems",
    "maxItems",
    "items",
    "properties",
    "required",
    "additionalProperties",
    "minProperties",
    "maxProperties",
    "anyOf",
}


def is_type(kind: str, value: Any) -> bool:
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    match kind:
        case "string":
            return isinstance(value, str)
        case "boolean":
            return isinstance(value, bool)
        case "integer":
            return number and float(value).is_integer()
        case "number":
            return number
        case "object":
            return isinstance(value, dict)
        case "array":
            return isinstance(value, list)
        case _:
            raise AssertionError(f"type {kind!r} is not supported by this checker")


def violations(schema: dict[str, Any], value: Any, where: str = "steps") -> list[str]:
    """Check a value against the part of JSON Schema that STEPS_SCHEMA uses."""
    if unsupported := set(schema) - SUPPORTED_KEYWORDS:
        raise AssertionError(f"this checker does not know {sorted(unsupported)}")
    if "type" in schema and not is_type(schema["type"], value):
        return [f"{where}: not {schema['type']}"]
    found: list[str] = []
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{where}: not in enum")
    if "minimum" in schema and value < schema["minimum"]:
        found.append(f"{where}: below minimum")
    if "maximum" in schema and value > schema["maximum"]:
        found.append(f"{where}: above maximum")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        found.append(f"{where}: does not match pattern")
    if "anyOf" in schema and all(
        violations(option, value, where) for option in schema["anyOf"]
    ):
        found.append(f"{where}: matches none of anyOf")
    if isinstance(value, list):
        # isinstance only says it is a list, not of what; JSON holds anything.
        items = cast(list[Any], value)
        if len(items) < schema.get("minItems", 0):
            found.append(f"{where}: too few items")
        if len(items) > schema.get("maxItems", len(items)):
            found.append(f"{where}: too many items")
        for position, item in enumerate(items):
            found += violations(schema.get("items", {}), item, f"{where}[{position}]")
    if isinstance(value, dict):
        fields = cast(dict[str, Any], value)  # JSON objects have string keys
        found += object_violations(schema, fields, where)
    return found


def object_violations(
    schema: dict[str, Any], value: dict[str, Any], where: str
) -> list[str]:
    found: list[str] = []
    properties: dict[str, Any] = schema.get("properties", {})
    extra: bool | dict[str, Any] = schema.get("additionalProperties", True)
    if len(value) < schema.get("minProperties", 0):
        found.append(f"{where}: too few properties")
    if len(value) > schema.get("maxProperties", len(value)):
        found.append(f"{where}: too many properties")
    for name in schema.get("required", []):
        if name not in value:
            found.append(f"{where}: {name} is required")
    for name, item in value.items():
        if name in properties:
            found += violations(properties[name], item, f"{where}.{name}")
        elif extra is False:
            found.append(f"{where}: {name} is not allowed")
        elif isinstance(extra, dict):
            found += violations(extra, item, f"{where}.{name}")
    return found


def subschemas(schema: dict[str, Any]) -> list[dict[str, Any]]:
    found = [schema]
    children: list[bool | dict[str, Any]] = list(schema.get("properties", {}).values()) + list(
        schema.get("anyOf", [])
    )
    children += [
        schema[key] for key in ("items", "additionalProperties") if key in schema
    ]
    for child in children:
        if isinstance(child, dict):
            found += subschemas(child)
    return found


def just_outside(schema: dict[str, Any]) -> list[float]:
    below = [schema["minimum"] - 1] if "minimum" in schema else []
    above = [schema["maximum"] + 1] if "maximum" in schema else []
    return below + above


# Lists that are wrong in a way the schema can say; both must refuse them.
MALFORMED: list[Any] = [
    [],
    [{"do": "back"}] * (MAX_STEPS + 1),
    {"do": "back"},
    '[{"do": "back"}]',
    None,
    ["back"],
    [None],
    [{}],
    [{"selector": "#buy"}],
    [{"do": "navigate", "url": "https://example.com"}],
    [{"do": 1}],
    [{"do": "click", "selector": "#buy", "force": True}],
    [{"do": "click", "selector": "#buy", "button": "center"}],
    [{"do": "click", "selector": "#buy", "count": 3}],
    [{"do": "click", "selector": 5}],
    [{"do": "wait", "ms": "500"}],
    [{"do": "wait", "ms": 30001}],
    [{"do": "back", "optional": "yes"}],
    [{"do": "back", "if": {}}],
    [{"do": "back", "if": {"exists": "#a", "missing": "#b"}}],
    [{"do": "back", "if": {"visible": "#a"}}],
    [{"do": "back", "if": {"exists": 3}}],
    [{"do": "extract", "selector": ".card", "fields": {}}],
    [{"do": "extract", "selector": ".card", "fields": {"price": "href"}}],
    [
        {
            "do": "extract",
            "selector": ".card",
            "fields": {"price": {"selector": ".price"}},
        }
    ],
]

# Lists that break a rule the flat schema leaves to the validator: which
# arguments belong to which action, and what a value means.
AGAINST_THE_RULES: list[list[dict[str, Any]]] = [
    [{"do": "click"}],
    [{"do": "type", "selector": "#q"}],
    [{"do": "click", "selector": "#buy", "url": "https://example.com"}],
    [{"do": "back", "timeout_ms": 1000}],
    [{"do": "scroll"}],
    [{"do": "scroll", "selector": "#a", "to": "top"}],
    [{"do": "scroll", "to": "top", "amount": 2}],
    [{"do": "wait"}],
    [{"do": "wait", "text": "Done", "ms": 100}],
    [{"do": "wait", "text": "Done", "state": "hidden"}],
    [{"do": "goto", "url": "example.com"}],
    [{"do": "goto", "url": "file:///etc/passwd"}],
    [{"do": "click", "selector": ""}],
    [{"do": "screenshot", "name": "../secrets"}],
    [{"do": "back", "if": {"exists": ""}}],
    [{"do": "click", "selector": "iframe >> "}],
    [{"do": "back", "if": {"missing": ">> #a"}}],
    [{"do": "upload", "selector": "#f", "files": [""]}],
    [{"do": "drag", "selector": "#a"}],
    [{"do": "drag", "selector": "#a", "onto": "#b", "dx": 5}],
    [{"do": "drag", "selector": "#a", "dx": 0, "dy": 0}],
    [{"do": "type", "selector": "#q", "text": "a", "secret": "github.password"}],
]

# Stand-ins for an argument's value; most are wrong for any one argument.
PROBES: list[Any] = [
    None,
    True,
    0,
    -1,
    1.5,
    10**9,
    "",
    "nonsense",
    [],
    ["text"],
    {},
    {"a": 1},
    {"a": "href"},
    {"exists": 1},
    {"exists": "#a", "text": "b"},
    {"a": {"selector": "b"}},
    {"a": {"selector": "b", "get": "text", "extra": 1}},
]


class SchemaTest(unittest.TestCase):
    step_schema: dict[str, Any] = STEPS_SCHEMA["items"]
    properties: dict[str, Any] = STEPS_SCHEMA["items"]["properties"]

    def test_it_is_plain_self_contained_json_schema(self) -> None:
        self.assertEqual(json.loads(json.dumps(STEPS_SCHEMA)), STEPS_SCHEMA)
        self.assertEqual(STEPS_SCHEMA["type"], "array")
        self.assertEqual(self.step_schema["type"], "object")
        for schema in subschemas(STEPS_SCHEMA):
            self.assertLessEqual(set(schema), SUPPORTED_KEYWORDS)
        for name, schema in self.properties.items():
            with self.subTest(argument=name):
                self.assertTrue(schema.get("description"))

    def test_every_valid_list_passes_the_schema_and_the_validator(self) -> None:
        extras: list[dict[str, Any]] = [
            {},
            {"optional": True},
            {"if": {"exists": "#a"}},
            {"if": {"text": "Accept"}, "optional": False},
        ]
        for step in VALID:
            for extra in extras:
                with self.subTest(step=step, extra=extra):
                    steps = [{**step, **extra}]
                    self.assertEqual(violations(STEPS_SCHEMA, steps), [])
                    parse_steps(steps)
        everything = [*VALID, *VALID][:MAX_STEPS]
        self.assertEqual(violations(STEPS_SCHEMA, everything), [])
        self.assertEqual(len(parse_steps(everything)), len(everything))

    def test_malformed_lists_fail_the_schema_and_the_validator(self) -> None:
        for raw in MALFORMED:
            with self.subTest(steps=str(raw)[:80]):
                self.assertNotEqual(violations(STEPS_SCHEMA, raw), [])
                self.assertIsNotNone(refusal(raw))

    def test_the_rules_the_schema_leaves_out_are_enforced_by_the_validator(
        self,
    ) -> None:
        for raw in AGAINST_THE_RULES:
            with self.subTest(steps=raw):
                self.assertEqual(violations(STEPS_SCHEMA, raw), [])
                self.assertIsNotNone(refusal(raw))

    def test_both_know_the_same_actions(self) -> None:
        self.assertEqual(
            set(self.properties["do"]["enum"]), {step["do"] for step in VALID}
        )
        self.assertEqual(self.step_schema["required"], ["do"])

    def test_both_know_the_same_arguments(self) -> None:
        used = {key for step in VALID for key in step}
        self.assertEqual(set(self.properties), used | STEP_KEYS)
        self.assertIs(self.step_schema["additionalProperties"], False)

    def test_every_listed_choice_and_limit_is_accepted_by_both(self) -> None:
        for step in VALID:
            for name in step.keys() - STEP_KEYS:
                schema = self.properties[name]
                edges = [schema[key] for key in ("minimum", "maximum") if key in schema]
                for value in [*schema.get("enum", []), *edges]:
                    with self.subTest(step=step, argument=name, value=value):
                        changed = [{**step, name: value}]
                        self.assertEqual(violations(STEPS_SCHEMA, changed), [])
                        (parsed,) = parse_steps(changed)
                        self.assertEqual(parsed.args[name], value)

    def test_whatever_the_schema_refuses_the_validator_refuses(self) -> None:
        refused_by_schema = 0
        for step in VALID:
            for name in [*(step.keys() - {"do"}), "if", "optional"]:
                schema = self.properties[name]
                for value in [*PROBES, *just_outside(schema)]:
                    changed = [{**step, name: value}]
                    if not violations(STEPS_SCHEMA, changed):
                        continue
                    refused_by_schema += 1
                    with self.subTest(step=step, argument=name, value=value):
                        self.assertIsNotNone(refusal(changed))
        self.assertGreater(refused_by_schema, 300)


class GuideTest(unittest.TestCase):
    def test_it_covers_every_action_and_argument(self) -> None:
        properties = STEPS_SCHEMA["items"]["properties"]
        lines = STEP_GUIDE.splitlines()
        for action in properties["do"]["enum"]:
            with self.subTest(action=action):
                self.assertTrue(
                    any(re.match(rf"{action}( |$)", line) for line in lines),
                    f"no line for {action}",
                )
        for name in properties:
            with self.subTest(argument=name):
                self.assertRegex(STEP_GUIDE, rf"\b{name}\b")
        self.assertIn(str(MAX_STEPS), STEP_GUIDE)

    def test_it_shows_the_defaults_the_validator_fills_in(self) -> None:
        for given, complete in SHORTEST:
            for name, value in complete.items():
                if name in given or value is None:
                    continue
                with self.subTest(action=given["do"], argument=name):
                    shown = value if isinstance(value, str) else json.dumps(value)
                    self.assertIn(f"[{name}={shown}", STEP_GUIDE)

    def test_its_examples_are_valid_steps(self) -> None:
        examples = [
            json.loads(line)
            for line in STEP_GUIDE.splitlines()
            if line.startswith("[{")
        ]
        self.assertEqual(len(examples), 2)
        for example in examples:
            self.assertEqual(violations(STEPS_SCHEMA, example), [])
            parse_steps(example)
        self.assertGreater(len(examples[0]), 2)
        self.assertTrue(any("if" in step for step in examples[1]))

    def test_it_is_short_enough_to_send_with_every_session(self) -> None:
        self.assertLessEqual(len(STEP_GUIDE.split()), 395)


if __name__ == "__main__":
    unittest.main()
