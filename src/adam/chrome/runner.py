"""Runs a list of steps on a page and reports what each one did.

The result is written for the model that sent the steps: one entry per step
in order, the first failure with a code and a message it can act on, and
where the page is afterwards. A failed step stops the run unless the step is
marked optional, so a later step never acts on a page the model did not expect.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .cdp import CDPError, ConnectionClosed, TargetClosed
from .page import ClosedByPage, Page, PageError
from .steps import Step

PNG = "image/png"

_TAB_GONE = (
    "The browser's tab is gone: it was closed, or it crashed. The next run starts on a "
    "new, empty tab."
)

# Longest value an extract field or an evaluate step may carry back to the model.
_FIELD_LIMIT = 2_000
_VALUE_LIMIT = 20_000


@dataclass(frozen=True)
class RunResult:
    data: dict[str, Any]
    images: tuple[tuple[bytes, str], ...]


class _Failure(Exception):
    """A step that failed for a reason the page driver does not know of."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class Refused(Exception):
    """What the caller of a runner will not give a step; `code` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class Runner:
    """Carries out steps on one page.

    `save(name, data)` stores a screenshot and returns where it went. `files(names)`
    turns an `upload` step's file names into full paths, or raises `OSError`.
    `secrets(name, host)` gives a stored secret for typing into a page of `host`;
    `keep(name, host, value)` stores a new one and returns its length. Both may
    raise `Refused`, and no value is reported. `gone` is what a step that finds the
    tab gone says. A step that makes the page close its own window succeeds with
    `window_closed` and ends the run.
    """

    def __init__(
        self,
        page: Page,
        *,
        allow_evaluate: bool = True,
        save: Callable[[str, bytes], str] | None = None,
        files: Callable[[list[str]], list[str]] | None = None,
        secrets: Callable[[str, str], str] | None = None,
        gone: str | None = None,
        keep: Callable[[str, str, str], int] | None = None,
    ) -> None:
        self._page = page
        self._allow_evaluate = allow_evaluate
        self._save = save
        self._files = files
        self._secrets = secrets
        self._gone = gone or _TAB_GONE
        self._keep_secret = keep
        self._images: list[tuple[bytes, str]] = []
        self._actions: dict[str, Callable[[Step], Awaitable[dict[str, Any]]]] = {
            "goto": self._goto,
            "back": lambda step: page.back(),
            "reload": lambda step: page.reload(),
            "click": lambda step: page.click(**_given(step)),
            "hover": lambda step: page.hover(**_given(step)),
            "type": self._type,
            "keep": self._keep,
            "press": lambda step: page.press(**_given(step)),
            "select": lambda step: page.select(**_given(step)),
            "upload": self._upload,
            "drag": lambda step: page.drag(**_given(step)),
            "scroll": lambda step: page.scroll(**_given(step)),
            "wait": lambda step: page.wait(**_given(step)),
            "read": lambda step: page.read(**_given(step)),
            "extract": self._extract,
            "screenshot": self._screenshot,
            "snapshot": lambda step: page.snapshot(**_given(step)),
            "evaluate": self._evaluate,
        }

    async def run(self, steps: list[Step]) -> RunResult:
        self._images = []
        entries: list[dict[str, Any]] = []
        completed = True
        for step in steps:
            entry, lost = await self._entry(step)
            entries.append(entry)
            # Without a browser no later step can work, optional or not.
            if lost or (entry.get("ok") is False and not step.optional):
                # A window that closed itself in the last step did all it was asked.
                completed = entry.get("window_closed") is True and step is steps[-1]
                break
        data = {"steps": entries, "completed": completed, **await self._whereabouts()}
        return RunResult(data, tuple(self._images))

    async def _entry(self, step: Step) -> tuple[dict[str, Any], bool]:
        """The result entry of one step, and whether the browser was lost in it."""
        entry: dict[str, Any] = {"do": step.do}
        lost = False
        try:
            if step.condition is not None and not await self._page.holds(step.condition):
                entry["skipped"] = True
            else:
                fields = await self._actions[step.do](step)
                entry |= {"ok": True, **fields}
        except (PageError, _Failure, Refused) as error:
            entry |= _failed(error.code, str(error))
        except ConnectionClosed as error:
            lost = True
            entry |= _failed("BROWSER_CLOSED", f"The browser is gone: {error}")
        except ClosedByPage:
            lost = True
            entry |= {"ok": True, "window_closed": True}
        except TargetClosed:
            lost = True
            entry |= _failed("BROWSER_CLOSED", self._gone)
        except CDPError as error:
            entry |= _failed("BROWSER_ERROR", f"Chrome refused: {error}")
        except TimeoutError as error:
            entry |= _failed("TIMEOUT", str(error) or "Chrome did not answer in time.")
        if not lost and (dialogs := self._page.take_dialogs()):
            entry["dialogs"] = dialogs
        if not lost:
            # Those of an evaluate step, whose result is the expression's value.
            entry |= self._page.take_new_tabs()
        return entry, lost

    async def _goto(self, step: Step) -> dict[str, Any]:
        return await self._page.goto(**_given(step))

    async def _extract(self, step: Step) -> dict[str, Any]:
        rows = await self._page.extract(**_given(step))
        cut = [{name: _cut_field(value) for name, value in row.items()} for row in rows]
        return {"rows": cut, "count": len(cut)}

    async def _screenshot(self, step: Step) -> dict[str, Any]:
        arguments = _given(step)
        name = arguments.pop("name", None) or f"screenshot-{step.index + 1}"
        data, whole = await self._page.screenshot(**arguments)
        self._images.append((data, PNG))
        fields: dict[str, Any] = {"bytes": len(data)}
        if not whole:
            fields["cut_off"] = "Only the part of the element that the window shows is on it."
        if self._save is not None:
            file_name = name if name.lower().endswith(".png") else f"{name}.png"
            try:
                fields["saved_to"] = self._save(file_name, data)
            except OSError as error:
                raise _Failure(
                    "SAVE_FAILED", f"The screenshot could not be saved as {file_name}: {error}"
                ) from None
        return fields

    async def _type(self, step: Step) -> dict[str, Any]:
        arguments = _given(step)
        name = arguments.pop("secret", None)
        if name is None:
            return await self._page.type(**arguments)
        if self._secrets is None:
            raise _Failure("NOT_ALLOWED", "There are no stored secrets to type from.")
        # Asked for the site the field is on, which for a field in a frame is the frame's.
        value = self._secrets(name, await self._page.site(arguments["selector"]))
        result = await self._page.type(text=value, echo=False, **arguments)
        return {**result, "secret": name}

    async def _keep(self, step: Step) -> dict[str, Any]:
        if self._keep_secret is None:
            raise _Failure("NOT_ALLOWED", "There is no vault to keep a secret in.")
        selector: str = step.args["selector"]
        name: str = step.args["secret"]
        # The site is the element's own, which for an element in a frame is the frame's.
        host = await self._page.site(selector)
        length = self._keep_secret(name, host, await self._page.held(selector))
        return {"selector": selector, "secret": name, "length": length}

    async def _upload(self, step: Step) -> dict[str, Any]:
        if self._files is None:
            raise _Failure("NOT_ALLOWED", "There is no workspace to take files from.")
        names: list[str] = step.args["files"]
        try:
            paths = self._files(names)
        except OSError as error:
            raise _Failure("INVALID_PATH", str(error)) from None
        result = await self._page.upload(step.args["selector"], paths)
        return {**result, "files": names}

    async def _evaluate(self, step: Step) -> dict[str, Any]:
        if not self._allow_evaluate:
            raise _Failure(
                "NOT_ALLOWED",
                "evaluate steps are switched off. Use read, extract or snapshot to look at "
                "the page, and click, type or select to act on it.",
            )
        value = await self._page.evaluate(**_given(step))
        text = json.dumps(value, ensure_ascii=False)
        if len(text) <= _VALUE_LIMIT:
            return {"value": value}
        return {"value": text[:_VALUE_LIMIT], "truncated": True}

    async def _whereabouts(self) -> dict[str, str]:
        try:
            return await self._page.location()
        except (PageError, CDPError, TimeoutError):
            return {"url": "", "title": ""}


def _given(step: Step) -> dict[str, Any]:
    """The step's arguments that have a value; the page's own defaults cover the rest."""
    return {name: value for name, value in step.args.items() if value is not None}


def _failed(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _cut_field(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _FIELD_LIMIT:
        return value[:_FIELD_LIMIT] + "…"
    return value
