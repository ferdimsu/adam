from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from test_chrome_page import PNG_SIGNATURE, BrowserCase, SlowSite, data_page

from adam.chrome.page import PageError
from adam.chrome.runner import Refused, Runner, RunResult
from adam.chrome.steps import parse_steps


class RunnerCase(BrowserCase):
    async def run_steps(self, steps: list[dict[str, Any]], **options: Any) -> RunResult:
        result = await Runner(self.page, **options).run(parse_steps(steps))
        # Whatever happened, the result must be something a tool can hand to a model.
        json.dumps(result.data)
        return result

    def goto(self, name: str) -> dict[str, Any]:
        return {"do": "goto", "url": self.url(name)}


class ResultTests(RunnerCase):
    async def test_one_entry_per_step_in_order(self) -> None:
        result = await self.run_steps(
            [
                self.goto("form.html"),
                {"do": "type", "selector": "#name", "text": "Ada"},
                {"do": "select", "selector": "#country", "value": "France"},
                {"do": "click", "selector": "#subscribe"},
                {"do": "hover", "selector": "#submit"},
                {"do": "press", "key": "Tab"},
                {"do": "scroll", "to": "bottom"},
                {"do": "wait", "selector": "#live"},
                {"do": "read", "selector": "#live-name", "format": "text"},
                {"do": "click", "selector": "#submit"},
                {
                    "do": "extract",
                    "selector": ".field",
                    "fields": {
                        "name": "@data-name",
                        "value": {"selector": ".value", "get": "text"},
                    },
                    "limit": 2,
                },
                {"do": "snapshot", "max_elements": 5},
                {"do": "evaluate", "expression": "document.querySelectorAll('.field').length"},
                {"do": "back"},
                {"do": "reload"},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual(
            [step["do"] for step in steps],
            ["goto", "type", "select", "click", "hover", "press", "scroll", "wait", "read",
             "click", "extract", "snapshot", "evaluate", "back", "reload"],
        )
        self.assertTrue(all(step["ok"] is True for step in steps))
        self.assertIs(result.data["completed"], True)
        self.assertEqual(result.data["url"], self.url("form.html"))
        self.assertEqual(result.data["title"], "Fixture: Form")
        self.assertEqual(result.images, ())
        self.assertEqual(
            steps[0],
            {
                "do": "goto",
                "ok": True,
                "status": 200,
                "url": self.url("form.html"),
                "title": "Fixture: Form",
            },
        )
        self.assertEqual(steps[1], {"do": "type", "ok": True, "selector": "#name", "value": "Ada"})
        self.assertEqual(steps[2]["label"], "France")
        self.assertEqual(
            steps[8], {"do": "read", "ok": True, "content": "Ada", "truncated": False}
        )
        self.assertEqual(steps[9]["url"], self.site.url + "/echo")
        self.assertEqual(
            steps[10],
            {
                "do": "extract",
                "ok": True,
                "rows": [{"name": "name", "value": "Ada"}, {"name": "city", "value": "Lisbon"}],
                "count": 2,
            },
        )
        self.assertEqual(steps[11]["title"], "Fixture: Echo")
        self.assertEqual(steps[11]["elements"][0]["selector"], 'a[href="/form.html"]')
        self.assertEqual(steps[12], {"do": "evaluate", "ok": True, "value": 7})
        self.assertEqual(steps[13]["url"], self.url("form.html"))

    async def test_the_run_stops_at_the_first_failure(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#checkout"},
                {"do": "click", "selector": "#change"},
                {"do": "read"},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(set(steps[1]), {"do", "ok", "error"})
        self.assertIs(steps[1]["ok"], False)
        self.assertEqual(steps[1]["error"]["code"], "SELECTOR_NOT_FOUND")
        self.assertIn('"#checkout"', steps[1]["error"]["message"])
        self.assertIs(result.data["completed"], False)
        self.assertEqual(result.data["url"], self.url("index.html"))
        self.assertEqual(result.data["title"], "Fixture: Index")
        self.assertEqual(await self.text("#message"), "Not clicked yet")

    async def test_an_optional_step_may_fail(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#close-popup", "optional": True},
                {"do": "wait", "selector": "#banner", "timeout_ms": 200, "optional": True},
                {"do": "click", "selector": "#change"},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual([step["ok"] for step in steps], [True, False, False, True])
        self.assertEqual(steps[1]["error"]["code"], "SELECTOR_NOT_FOUND")
        self.assertEqual(steps[2]["error"]["code"], "TIMEOUT")
        self.assertIs(result.data["completed"], True)
        self.assertEqual(await self.text("#message"), "Clicked")

    async def test_each_kind_of_failure_keeps_its_code(self) -> None:
        for step, code in (
            ({"do": "click", "selector": "#covered"}, "NOT_CLICKABLE"),
            ({"do": "click", "selector": "#hidden-button"}, "NOT_VISIBLE"),
            ({"do": "hover", "selector": "#absent"}, "SELECTOR_NOT_FOUND"),
            ({"do": "wait", "text": "Never", "timeout_ms": 100}, "TIMEOUT"),
            ({"do": "goto", "url": "http://127.0.0.1:1/"}, "NAVIGATION_FAILED"),
            ({"do": "evaluate", "expression": "absent.name"}, "EVALUATION_FAILED"),
            ({"do": "press", "key": "NoSuchKey"}, "INVALID"),
        ):
            with self.subTest(step=step):
                result = await self.run_steps([self.goto("covered.html"), step])
                failed = result.data["steps"][1]
                self.assertEqual(failed["error"]["code"], code)
                self.assertTrue(failed["error"]["message"])
                self.assertIs(result.data["completed"], False)

    async def test_input_the_page_never_received_stops_the_run(self) -> None:
        # As while the browser shows a dialog of its own over the tab.
        await self.page.goto(self.url("index.html"))
        await self.session.send("Input.setIgnoreInputEvents", {"ignore": True})
        try:
            result = await self.run_steps(
                [{"do": "click", "selector": "#change"}, {"do": "read"}]
            )
        finally:
            await self.session.send("Input.setIgnoreInputEvents", {"ignore": False})
        (failed,) = result.data["steps"]
        self.assertEqual(failed["error"]["code"], "INPUT_NOT_RECEIVED")
        self.assertIn("new tab", failed["error"]["message"])
        self.assertIs(result.data["completed"], False)
        self.assertEqual(await self.text("#message"), "Not clicked yet")

    async def test_a_run_can_be_repeated_on_the_same_runner(self) -> None:
        runner = Runner(self.page)
        steps = parse_steps([self.goto("index.html"), {"do": "screenshot"}])
        first = await runner.run(steps)
        second = await runner.run(steps)
        self.assertEqual(len(first.images), 1)
        self.assertEqual(len(second.images), 1)


class ConditionTests(RunnerCase):
    async def test_a_step_whose_condition_does_not_hold_is_skipped(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#cookies", "if": {"exists": "#cookies"}},
                {"do": "click", "selector": "#change", "if": {"missing": "#change"}},
                {"do": "click", "selector": "#change", "if": {"url_contains": "checkout"}},
                {"do": "click", "selector": "#change", "if": {"text": "Sold out"}},
                {"do": "read", "selector": "#message", "format": "text"},
            ]
        )
        steps = result.data["steps"]
        for skipped in steps[1:5]:
            self.assertEqual(skipped, {"do": "click", "skipped": True})
        self.assertEqual(steps[5]["content"], "Not clicked yet")
        self.assertIs(result.data["completed"], True)

    async def test_a_step_whose_condition_holds_is_run(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#change", "if": {"exists": "#change"}},
                {"do": "click", "selector": "#change", "if": {"missing": "#dismiss"}},
                {"do": "click", "selector": "#change", "if": {"url_contains": "index.html"}},
                {"do": "click", "selector": "#change", "if": {"text": "Clicked"}},
                {"do": "read", "selector": "#click-count", "format": "text"},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual([step.get("ok") for step in steps], [True] * 6)
        self.assertEqual(steps[5]["content"], "4")

    async def test_a_condition_is_checked_when_its_step_is_reached(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#link-form"},
                {
                    "do": "type",
                    "selector": "#name",
                    "text": "on the form",
                    "if": {"url_contains": "form.html"},
                },
            ]
        )
        self.assertEqual(result.data["steps"][2]["value"], "on the form")

    async def test_a_condition_that_cannot_be_checked_fails_the_step(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "click", "selector": "#change", "if": {"exists": "div["}},
                {"do": "read"},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[1]["error"]["code"], "INVALID")
        self.assertEqual(await self.text("#message"), "Not clicked yet")


class ScreenshotTests(RunnerCase):
    async def test_pictures_are_returned_and_saved_under_their_names(self) -> None:
        saved: dict[str, bytes] = {}

        def save(name: str, data: bytes) -> str:
            saved[name] = data
            return f"/workspace/{name}"

        result = await self.run_steps(
            [
                self.goto("events.html"),
                {"do": "screenshot", "name": "whole"},
                {"do": "screenshot", "selector": "#target"},
                {"do": "screenshot", "full_page": True, "name": "report.png"},
            ],
            save=save,
        )
        steps = result.data["steps"]
        self.assertEqual(list(saved), ["whole.png", "screenshot-3.png", "report.png"])
        self.assertEqual(
            [step["saved_to"] for step in steps[1:]],
            ["/workspace/whole.png", "/workspace/screenshot-3.png", "/workspace/report.png"],
        )
        self.assertEqual(len(result.images), 3)
        for (data, mime), name, step in zip(result.images, saved, steps[1:]):
            self.assertEqual(mime, "image/png")
            self.assertTrue(data.startswith(PNG_SIGNATURE))
            self.assertEqual(data, saved[name])
            self.assertEqual(step["bytes"], len(data))
        self.assertNotEqual(result.images[0][0], result.images[1][0])

    async def test_without_a_place_to_save_the_picture_is_only_returned(self) -> None:
        result = await self.run_steps([self.goto("index.html"), {"do": "screenshot", "name": "x"}])
        self.assertEqual(len(result.images), 1)
        self.assertEqual(set(result.data["steps"][1]), {"do", "ok", "bytes"})

    async def test_a_picture_that_cannot_be_saved_fails_its_step(self) -> None:
        def save(name: str, data: bytes) -> str:
            raise PermissionError(13, "Permission denied", name)

        result = await self.run_steps([self.goto("index.html"), {"do": "screenshot"}], save=save)
        failed = result.data["steps"][1]
        self.assertEqual(failed["error"]["code"], "SAVE_FAILED")
        self.assertIn("screenshot-2.png", failed["error"]["message"])
        self.assertEqual(len(result.images), 1)

    async def test_a_failed_screenshot_leaves_no_picture(self) -> None:
        result = await self.run_steps(
            [self.goto("index.html"), {"do": "screenshot", "selector": "#absent"}]
        )
        self.assertEqual(result.data["steps"][1]["error"]["code"], "SELECTOR_NOT_FOUND")
        self.assertEqual(result.images, ())


class EvaluateTests(RunnerCase):
    STEPS = [
        {"do": "evaluate", "expression": "document.title = 'changed by a script'"},
        {"do": "read"},
    ]

    async def test_an_upload_gives_the_files_the_caller_resolves(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-runner-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "copy.txt").write_text("content")
        asked: list[list[str]] = []

        def files(names: list[str]) -> list[str]:
            asked.append(names)
            if "secret.txt" in names:
                raise OSError("'secret.txt' is outside your workspace.")
            return [str(folder / "copy.txt")]

        page = data_page(
            '<input id="doc" type="file"><p id="got"></p><script>'
            "document.getElementById('doc').onchange = async (e) => {"
            "  const [file] = e.target.files;"
            "  document.getElementById('got').textContent = file.name + ':' + await file.text();"
            "};</script>"
        )
        steps = [
            {"do": "goto", "url": page},
            {"do": "upload", "selector": "#doc", "files": ["papers/original.txt"]},
            {"do": "wait", "text": "copy.txt:content"},
        ]
        result = await self.run_steps(steps, files=files)
        self.assertTrue(result.data["completed"], result.data)
        self.assertEqual(asked, [["papers/original.txt"]])
        # The step reports the names it was given, never where the copies are.
        self.assertEqual(
            result.data["steps"][1],
            {"do": "upload", "ok": True, "selector": "#doc", "files": ["papers/original.txt"]},
        )
        refused = await self.run_steps(
            [{"do": "upload", "selector": "#doc", "files": ["secret.txt"]}], files=files
        )
        self.assertEqual(refused.data["steps"][0]["error"]["code"], "INVALID_PATH")
        self.assertIn("outside your workspace", refused.data["steps"][0]["error"]["message"])
        nowhere = await self.run_steps([{"do": "upload", "selector": "#doc", "files": ["a"]}])
        self.assertEqual(nowhere.data["steps"][0]["error"]["code"], "NOT_ALLOWED")

    async def test_a_secret_is_typed_for_the_site_the_field_is_on_and_not_reported(self) -> None:
        asked: list[tuple[str, str]] = []

        def secrets(name: str, host: str) -> str:
            asked.append((name, host))
            if name == "shop.password":
                return "correct horse battery"
            raise Refused("UNKNOWN_SECRET", f"There is no secret {name!r}.")

        result = await self.run_steps(
            [
                self.goto("form.html"),
                {"do": "type", "selector": "#name", "secret": "shop.password"},
                {"do": "read", "selector": "#live-name", "format": "text"},
                {"do": "type", "selector": "#name", "secret": "shop.pin", "clear": True},
            ],
            secrets=secrets,
        )
        steps = result.data["steps"]
        # What a plain type step would echo, the field's value, is left out.
        self.assertEqual(
            steps[1],
            {"do": "type", "ok": True, "selector": "#name", "secret": "shop.password"},
        )
        # The page got the value itself; hiding it from later reads is the caller's part.
        self.assertEqual(steps[2]["content"], "correct horse battery")
        self.assertEqual(steps[3]["error"]["code"], "UNKNOWN_SECRET")
        self.assertEqual(asked, [("shop.password", "127.0.0.1"), ("shop.pin", "127.0.0.1")])
        # A refused secret types nothing: the field still holds the first value.
        self.assertEqual(await self.text("#live-name"), "correct horse battery")

    async def test_a_secret_in_a_frame_is_asked_for_the_frame_s_site(self) -> None:
        asked: list[str] = []

        def secrets(name: str, host: str) -> str:
            asked.append(host)
            return "inside"

        result = await self.run_steps(
            [
                self.goto("iframe.html"),
                {"do": "wait", "selector": "#frame >> #inner-input"},
                {"do": "type", "selector": "#frame >> #inner-input", "secret": "shop.password"},
                {"do": "goto", "url": data_page('<input id="field">')},
                {"do": "type", "selector": "#field", "secret": "shop.password"},
            ],
            secrets=secrets,
        )
        self.assertTrue(result.data["completed"], result.data)
        # A page that came from no site has no host to check a secret against.
        self.assertEqual(asked, ["127.0.0.1", ""])

    async def test_without_stored_secrets_a_secret_step_is_refused(self) -> None:
        result = await self.run_steps(
            [self.goto("form.html"), {"do": "type", "selector": "#name", "secret": "a.b"}]
        )
        self.assertEqual(result.data["steps"][1]["error"]["code"], "NOT_ALLOWED")

    async def test_steps_reach_into_frames_and_drag(self) -> None:
        result = await self.run_steps(
            [
                self.goto("iframe.html"),
                {"do": "wait", "selector": "#frame >> #inner-button"},
                {"do": "type", "selector": "#frame >> #inner-input", "text": "inside"},
                {
                    "do": "click",
                    "selector": "#frame >> #inner-button",
                    "if": {"exists": "#frame >> #inner-input"},
                },
                {"do": "click", "selector": "#frame >> #gone", "if": {"exists": "#gone >> a"}},
                {"do": "read", "selector": "#frame >> #inner-status", "format": "text"},
                {"do": "snapshot"},
                {"do": "drag", "selector": "#frame >> #inner-button", "dx": 30, "dy": 10},
            ]
        )
        steps = result.data["steps"]
        self.assertTrue(result.data["completed"], result.data)
        self.assertEqual(steps[2]["value"], "inside")
        self.assertEqual(steps[4], {"do": "click", "skipped": True})
        self.assertEqual(steps[5]["content"], "Clicked 1")
        self.assertEqual(steps[6]["frames"][0]["selector"], 'iframe[title="Inner page"]')
        self.assertIn(
            'iframe[title="Inner page"] >> #inner-button',
            [element["selector"] for element in steps[6]["elements"]],
        )
        self.assertEqual(steps[7]["moved"], [30, 10])

    async def test_evaluate_runs_when_allowed(self) -> None:
        result = await self.run_steps([self.goto("index.html"), *self.STEPS])
        self.assertEqual(
            result.data["steps"][1], {"do": "evaluate", "ok": True, "value": "changed by a script"}
        )
        self.assertEqual(result.data["title"], "changed by a script")

    async def test_evaluate_is_refused_when_switched_off(self) -> None:
        result = await self.run_steps([self.goto("index.html"), *self.STEPS], allow_evaluate=False)
        steps = result.data["steps"]
        self.assertEqual(len(steps), 2)
        self.assertIs(steps[1]["ok"], False)
        self.assertEqual(steps[1]["error"]["code"], "NOT_ALLOWED")
        self.assertIs(result.data["completed"], False)
        self.assertEqual(result.data["title"], "Fixture: Index")

    async def test_a_skipped_evaluate_is_not_refused(self) -> None:
        result = await self.run_steps(
            [
                self.goto("index.html"),
                {"do": "evaluate", "expression": "1", "if": {"exists": "#absent"}},
                {"do": "evaluate", "expression": "1", "optional": True},
                {"do": "read", "selector": "#title", "format": "text"},
            ],
            allow_evaluate=False,
        )
        steps = result.data["steps"]
        self.assertEqual(steps[1], {"do": "evaluate", "skipped": True})
        self.assertEqual(steps[2]["error"]["code"], "NOT_ALLOWED")
        self.assertEqual(steps[3]["content"], "Fixture site")
        self.assertIs(result.data["completed"], True)

    async def test_a_huge_value_is_cut(self) -> None:
        result = await self.run_steps(
            [self.goto("index.html"), {"do": "evaluate", "expression": "'x'.repeat(50000)"}]
        )
        step = result.data["steps"][1]
        self.assertIs(step["truncated"], True)
        self.assertEqual(len(step["value"]), 20_000)


class LongTextTests(RunnerCase):
    async def test_read_is_cut_to_the_steps_max_chars(self) -> None:
        result = await self.run_steps(
            [
                self.goto("article.html"),
                {"do": "read", "max_chars": 21},
                {"do": "read", "selector": "#closing", "format": "text", "max_chars": 500},
            ]
        )
        steps = result.data["steps"]
        self.assertEqual(
            steps[1],
            {"do": "read", "ok": True, "content": "# Keeping a tidy desk", "truncated": True},
        )
        self.assertEqual(steps[2]["content"], "That is the whole routine.")
        self.assertIs(steps[2]["truncated"], False)

    async def test_a_huge_extracted_field_is_cut(self) -> None:
        await self.page.goto(data_page("<p class=row>" + "word " * 2000 + "</p>"))
        result = await self.run_steps(
            [{"do": "extract", "selector": ".row", "fields": {"text": "text", "id": "@id"}}]
        )
        (row,) = result.data["steps"][0]["rows"]
        self.assertEqual(len(row["text"]), 2001)
        self.assertTrue(row["text"].endswith("…"))
        self.assertIsNone(row["id"])


class DialogTests(RunnerCase):
    async def test_a_dialog_is_reported_by_the_step_that_opened_it(self) -> None:
        result = await self.run_steps(
            [
                self.goto("dialogs.html"),
                {"do": "click", "selector": "#confirm-button"},
                {"do": "evaluate", "expression": "alert('from a script')"},
                {"do": "read", "selector": "#confirm-result", "format": "text"},
            ]
        )
        steps = result.data["steps"]
        self.assertNotIn("dialogs", steps[0])
        self.assertEqual(steps[1]["dialogs"], [{"type": "confirm", "message": "Fixture confirm?"}])
        self.assertEqual(steps[2]["dialogs"], [{"type": "alert", "message": "from a script"}])
        self.assertEqual(
            steps[3], {"do": "read", "ok": True, "content": "accepted", "truncated": False}
        )

    async def test_a_dialog_while_loading_is_reported_by_goto(self) -> None:
        result = await self.run_steps([{"do": "goto", "url": self.url("dialogs.html?auto=alert")}])
        self.assertEqual(
            result.data["steps"][0]["dialogs"], [{"type": "alert", "message": "Fixture alert"}]
        )


class BrokenPageTests(RunnerCase):
    async def test_a_tab_closed_under_a_step_is_the_page_gone_not_a_timeout(self) -> None:
        slow = SlowSite()
        self.addCleanup(slow.close)
        page = await self.spare_page()
        steps = parse_steps(
            [
                {
                    "do": "goto",
                    "url": slow.url + "/stuck",
                    "timeout_ms": 3000,
                    "optional": True,
                },
                {"do": "read"},
            ]
        )
        running = asyncio.ensure_future(Runner(page).run(steps))
        await asyncio.sleep(0.4)
        started = time.monotonic()
        await self.chrome.connection.send(
            "Target.closeTarget", {"targetId": page.session.target_id}
        )
        result = await running
        self.assertLess(time.monotonic() - started, 1.0)
        json.dumps(result.data)
        (failed,) = result.data["steps"]
        self.assertEqual(failed["error"]["code"], "BROWSER_CLOSED")
        self.assertIn("tab", failed["error"]["message"])
        self.assertIs(result.data["completed"], False)
        self.assertEqual((result.data["url"], result.data["title"]), ("", ""))

    async def test_a_failure_the_driver_does_not_know_is_reported_not_raised(self) -> None:
        class Stuck:
            """A page whose browser stopped answering."""

            def __init__(self, page: Any) -> None:
                self._page = page

            def __getattr__(self, name: str) -> Any:
                return getattr(self._page, name)

            async def click(self, selector: str, **options: Any) -> dict[str, Any]:
                raise TimeoutError(
                    "Chrome did not answer Input.dispatchMouseEvent within 30 seconds."
                )

        await self.open("index.html")
        result = await Runner(Stuck(self.page)).run(  # type: ignore[arg-type]
            parse_steps([{"do": "click", "selector": "#change"}, {"do": "read"}])
        )
        (failed,) = result.data["steps"]
        self.assertEqual(failed["error"]["code"], "TIMEOUT")
        self.assertIn("did not answer", failed["error"]["message"])
        self.assertIs(result.data["completed"], False)
        self.assertEqual(result.data["url"], self.url("index.html"))

    async def test_page_errors_are_not_swallowed_by_the_page_itself(self) -> None:
        await self.open("index.html")
        with self.assertRaises(PageError):
            await self.page.click("#absent")
