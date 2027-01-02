"""Shadow trees, open and closed, against a real Chrome.

The pages are built from small components of the kind a design system has:
the same field and the same button many times over, each with its inner
element in a shadow tree, some of them inside one another.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

from test_chrome_frames import PAGES, FrameCase, once

from adam.chrome.page import _Doc  # pyright: ignore[reportPrivateUsage]
from adam.chrome.steps import Condition

_LOG = (
    "const log = (entry) => "
    "{ document.getElementById('log').textContent += JSON.stringify(entry) + '\\n'; };"
)
_PARTS = """<!doctype html><title>Parts</title>
<style>body{margin:20px;font:14px/1.3 sans-serif}</style>
<h1 id="title">Parts</h1>
<x-field id="email" label="Email"></x-field>
<x-field id="phone" label="Phone"></x-field>
<p><x-button id="save">Save</x-button> <x-button id="cancel">Cancel</x-button></p>
<x-card id="card"><span id="note">Slotted note</span></x-card>
<div id="thin" style="display:contents"></div>
<div id="vault"></div>
<div id="late"></div>
<pre id="log"></pre>
<script>
__LOG__
customElements.define('x-field', class extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = '<label for="input"></label> <input id="input">';
    root.querySelector('label').textContent = this.getAttribute('label');
    root.querySelector('input').addEventListener('input', (e) =>
      log({ field: this.id, value: e.target.value, trusted: e.isTrusted }));
  }
});
customElements.define('x-button', class extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = '<button part="base" style="padding:6px 12px"><slot></slot></button>';
    root.querySelector('button').addEventListener('click', (e) =>
      log({ pressed: this.id, trusted: e.isTrusted }));
  }
});
customElements.define('x-card', class extends HTMLElement {
  constructor() {
    super();
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = '<section style="border:1px solid #888;padding:8px;margin:8px 0">' +
      '<h2>Card</h2><p>Says: <slot></slot></p><x-button id="inner">Open</x-button> ' +
      '<select id="colour"><option value="r">Red<option value="g">Green' +
      '<option value="b">Blue</select></section>';
    root.querySelector('select').addEventListener('change', (e) =>
      log({ colour: e.target.value }));
  }
});
document.getElementById('thin').attachShadow({ mode: 'open' }).innerHTML =
  '<button id="thin-button">Thin</button>';
document.getElementById('thin').shadowRoot.getElementById('thin-button')
  .addEventListener('click', () => log({ thin: true }));
const vault = document.getElementById('vault').attachShadow({ mode: 'closed' });
vault.innerHTML = '<p id="sealed">Sealed words</p><input id="pin" aria-label="Pin"> ' +
  '<button id="unlock">Unlock</button><div id="deeper"></div>';
vault.getElementById('unlock').addEventListener('click', (e) =>
  log({ unlocked: vault.getElementById('pin').value, trusted: e.isTrusted }));
const deeper = vault.getElementById('deeper').attachShadow({ mode: 'closed' });
deeper.innerHTML = '<button id="deepest">Deepest</button>';
deeper.getElementById('deepest').addEventListener('click', () => log({ deepest: true }));
setTimeout(() => {
  const late = document.getElementById('late').attachShadow({ mode: 'closed' });
  late.innerHTML = '<button id="arrived">Arrived</button>';
  late.getElementById('arrived').addEventListener('click', () => log({ arrived: true }));
}, 400);
</script>""".replace("__LOG__", _LOG)

_ODD = """<!doctype html><title>Odd parts</title>
<style>body{margin:20px;font:14px/1.3 sans-serif}</style>
<div id="covered"></div>
<div id="scroller"></div>
<div id="files"></div>
<div id="board"></div>
<div id="framed"></div>
<pre id="log"></pre>
<script>
__LOG__
const part = (id, mode, html) => {
  const root = document.getElementById(id).attachShadow({ mode });
  root.innerHTML = html;
  return root;
};
part('covered', 'open', '<div style="position:relative;width:200px;height:40px">' +
  '<button id="under">Under</button>' +
  '<div id="lid" style="position:absolute;inset:0;background:#0003"></div></div>');
const scroller = part('scroller', 'open',
  '<div id="box" style="height:120px;overflow:auto;border:1px solid #888">' +
  '<div style="height:600px">Tall</div><button id="low">Low</button></div>');
scroller.getElementById('low').addEventListener('click', () => log({ low: true }));
const files = part('files', 'closed', '<input id="doc" type="file"> ' +
  '<input id="quiet" type="file" style="display:none"> <button id="pick">Pick</button>');
for (const id of ['doc', 'quiet']) {
  files.getElementById(id).addEventListener('change', async (e) => {
    const given = await Promise.all([...e.target.files].map(async (f) => [f.name, await f.text()]));
    log({ field: id, files: given, trusted: e.isTrusted });
  });
}
files.getElementById('pick').onclick = () => files.getElementById('quiet').click();
const board = part('board', 'open',
  '<div id="chip" draggable="true" style="width:120px;height:40px;background:#8cf">Chip</div>' +
  '<div id="tray" style="width:220px;height:80px;background:#fc8;margin-top:16px">Tray</div>');
board.getElementById('chip').addEventListener('dragstart', (e) => {
  e.dataTransfer.setData('text/plain', 'the chip');
  log({ event: 'dragstart' });
});
const tray = board.getElementById('tray');
tray.addEventListener('dragover', (e) => e.preventDefault());
tray.addEventListener('drop', (e) => {
  e.preventDefault();
  log({ event: 'drop', data: e.dataTransfer.getData('text/plain'), trusted: e.isTrusted });
});
part('framed', 'closed',
  '<iframe title="Pay" src="{other}/inner" width="420" height="120"></iframe>');
addEventListener('message', (e) => log({ heard: e.data }));
</script>""".replace("__LOG__", _LOG)

SHADOW_PAGES = {**PAGES, "/parts": _PARTS, "/odd": _ODD}


class ShadowCase(FrameCase):
    pages = SHADOW_PAGES

    async def parts(self) -> None:
        await self.visit("/parts", "#title")

    def commands(self) -> list[str]:
        return [method for method, _ in self.sent]


class SelectorTests(ShadowCase):
    async def test_an_element_in_a_shadow_tree_is_found_like_any_other(self) -> None:
        await self.parts()
        # In a shadow tree that is inside another one.
        await self.page.click("#inner")
        await self.page.click("#thin-button")
        self.assertEqual(
            await self.log(entries=2), [{"pressed": "inner", "trusted": True}, {"thin": True}]
        )

    async def test_the_host_says_which_of_many_alike(self) -> None:
        await self.parts()
        typed = await self.page.type("#phone >> #input", "0170")
        self.assertEqual(typed, {"selector": "#phone >> #input", "value": "0170"})
        await self.page.type("#email >> #input", "ada@example.com")
        await self.page.click("#cancel >> button")
        await self.page.click("#card >> #inner >> button")
        log = await self.log(entries=21)
        self.assertEqual(
            log[3], {"field": "phone", "value": "0170", "trusted": True}
        )
        self.assertEqual(
            log[18], {"field": "email", "value": "ada@example.com", "trusted": True}
        )
        self.assertEqual(
            log[19:], [{"pressed": "cancel", "trusted": True}, {"pressed": "inner", "trusted": True}]
        )

    async def test_a_host_can_be_acted_on_itself(self) -> None:
        await self.parts()
        await self.page.click("#save")
        self.assertEqual(await self.log(entries=1), [{"pressed": "save", "trusted": True}])
        # The press lands on the label or the field; either way the field has the focus.
        typed = await self.page.type("#email", "a@b.c")
        self.assertEqual(typed["value"], "a@b.c")

    async def test_a_host_that_has_no_box_of_its_own(self) -> None:
        await self.parts()
        await self.page.click("#thin >> #thin-button")
        self.assertEqual(await self.log(entries=1), [{"thin": True}])

    async def test_what_is_not_inside_the_host_is_not_found_there(self) -> None:
        await self.parts()
        message = await self.failure(self.page.click("#save >> #thin-button"), "SELECTOR_NOT_FOUND")
        self.assertIn('No element inside "#save" matches "#thin-button"', message)
        await self.failure(self.page.click("#save >> div:has("), "INVALID")
        self.assertTrue(await self.page.holds(Condition("exists", "#card >> #colour")))
        self.assertTrue(await self.page.holds(Condition("missing", "#save >> #colour")))

    async def test_choosing_from_a_select_in_a_shadow_tree(self) -> None:
        await self.parts()
        chosen = await self.page.select("#colour", "Green")
        self.assertEqual(chosen, {"selector": "#colour", "value": "g", "label": "Green"})
        self.assertEqual(await self.log(entries=1), [{"colour": "g"}])

    async def test_what_lies_over_an_element_in_a_shadow_tree(self) -> None:
        await self.visit("/odd", "#under")
        message = await self.failure(self.page.click("#under"), "NOT_CLICKABLE")
        self.assertIn('covered by <div id="lid">', message)

    async def test_an_element_in_a_box_that_scrolls_inside_a_shadow_tree(self) -> None:
        await self.visit("/odd", "#low")
        await self.page.click("#low")
        self.assertEqual(await self.log(entries=1), [{"low": True}])

    async def test_something_draggable_in_a_shadow_tree(self) -> None:
        await self.visit("/odd", "#chip")
        result = await self.page.drag("#chip", onto="#tray")
        self.assertIs(result["dropped"], True)
        self.assertEqual(
            once(await self.log(entries=2)),
            [{"event": "dragstart"}, {"event": "drop", "data": "the chip", "trusted": True}],
        )


class LookingTests(ShadowCase):
    async def test_the_snapshot_lists_what_shadow_trees_hold(self) -> None:
        await self.parts()
        listed = (await self.page.snapshot())["elements"]
        found = {element["selector"]: element for element in listed}
        self.assertEqual(
            list(found),
            [
                "#email >> #input",
                "#phone >> #input",
                "#save >> button:nth-of-type(1)",
                "#cancel >> button:nth-of-type(1)",
                "#inner >> button:nth-of-type(1)",
                "#colour",
                "#thin-button",
                'input[aria-label="Pin"]',
                "#unlock",
                "#deepest",
            ],
        )
        # A button's words come through its slot, from outside its shadow tree.
        self.assertEqual(found["#save >> button:nth-of-type(1)"]["label"], "Save")
        self.assertEqual(found["#inner >> button:nth-of-type(1)"]["label"], "Open")
        for selector in found:
            await self.page.hover(selector)

    async def test_reading_follows_the_page_as_it_is_drawn(self) -> None:
        await self.parts()
        content = (await self.page.read())["content"]
        self.assertIn("## Card\n\nSays: Slotted note", content)
        self.assertIn("Sealed words", content)
        text = (await self.page.read(format="text"))["content"]
        self.assertIn("Card\n\nSays: Slotted note", text)
        self.assertNotIn("#", text)
        self.assertEqual(await self.text("#card >> p"), "Says: Slotted note")
        self.assertEqual(await self.text("#sealed"), "Sealed words")

    async def test_html_has_the_shadow_trees_written_out(self) -> None:
        await self.parts()
        html = (await self.page.read(selector="#vault", format="html"))["content"]
        self.assertTrue(html.startswith('<div id="vault"><template shadowrootmode="closed">'))
        self.assertIn('<button id="deepest">Deepest</button>', html)
        self.assertTrue(html.endswith("</div>"))
        plain = (await self.page.read(selector="#title", format="html"))["content"]
        self.assertEqual(plain, '<h1 id="title">Parts</h1>')

    async def test_extracting_from_parts(self) -> None:
        await self.parts()
        rows = await self.page.extract(
            "x-field", {"id": "@id", "label": {"selector": "label", "get": "text"}}
        )
        self.assertEqual(
            rows, [{"id": "email", "label": "Email"}, {"id": "phone", "label": "Phone"}]
        )
        buttons = await self.page.extract("#vault >> button", {"says": "text"})
        self.assertEqual(buttons, [{"says": "Unlock"}, {"says": "Deepest"}])

    async def test_waiting_for_text_a_shadow_tree_shows(self) -> None:
        await self.parts()
        await self.page.wait(text="Says: Slotted note")
        self.assertTrue(await self.page.holds(Condition("text", "Sealed words")))
        self.assertFalse(await self.page.holds(Condition("text", "Words nobody wrote")))


class ClosedTests(ShadowCase):
    async def test_a_closed_shadow_tree_is_reached_without_looking_first(self) -> None:
        await self.parts()
        typed = await self.page.type("#pin", "1234")
        self.assertEqual(typed, {"selector": "#pin", "value": "1234"})
        await self.page.click("#unlock")
        # In a closed tree inside the closed tree.
        await self.page.click("#vault >> #deepest")
        self.assertEqual(
            await self.log(entries=2), [{"unlocked": "1234", "trusted": True}, {"deepest": True}]
        )

    async def test_the_page_is_told_nothing_of_it(self) -> None:
        await self.parts()
        await self.page.snapshot()
        await self.page.click("#unlock")
        # Still closed to scripts, and Chrome was not set to report on the document.
        self.assertIsNone(await self.page.evaluate("document.getElementById('vault').shadowRoot"))
        self.assertNotIn("DOM.enable", self.commands())
        self.assertNotIn("DOM.getDocument", self.commands())

    async def test_a_closed_tree_that_comes_late_is_waited_for(self) -> None:
        await self.parts()
        self.assertFalse(await self.page.holds(Condition("exists", "#arrived")))
        await self.page.wait(selector="#arrived", timeout_ms=5_000)
        await self.page.click("#arrived")
        self.assertEqual(await self.log(entries=1), [{"arrived": True}])

    async def test_trees_with_the_same_number_in_two_processes_are_told_apart(self) -> None:
        handed: list[str] = []

        class Numbered:
            """The session of a frame whose process numbers its worlds and trees from one."""

            def __init__(self, session_id: str) -> None:
                self.session_id = session_id

            async def send(self, method: str, *_: Any, **__: Any) -> dict[str, Any]:
                if method == "DOM.describeNode":
                    closed = {"shadowRootType": "closed", "backendNodeId": 5}
                    return {"node": {"shadowRoots": [closed]}}
                if method == "DOM.resolveNode":
                    handed.append(self.session_id)
                return {"result": {"objectId": "1"}, "object": {"objectId": "2"}}

        async def first_world(_: Any) -> int:
            return 1

        await self.parts()
        with mock.patch.object(self.page, "_context", first_world):
            for name in ("one", "two", "one"):
                doc = _Doc(Numbered(name), "frame")  # type: ignore[arg-type]
                await self.page._open_closed(doc)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(handed, ["one", "two"])

    async def test_the_document_is_not_searched_before_every_action(self) -> None:
        await self.parts()
        await self.page.click("#unlock")
        self.sent.clear()
        await self.page.click("#unlock")
        await self.page.click("#save")
        self.assertNotIn("DOM.describeNode", self.commands())

    async def test_a_frame_inside_a_closed_shadow_tree(self) -> None:
        await self.visit("/odd", "#under")
        await self.page.wait(selector='iframe[title="Pay"] >> #go', timeout_ms=5_000)
        await self.page.type('iframe[title="Pay"] >> #name', "Ada")
        await self.page.click("#framed >> iframe >> #go")
        await self.page.wait(text="went:Ada:true", timeout_ms=3_000)
        listed = await self.page.snapshot()
        self.assertEqual([frame["selector"] for frame in listed["frames"]], ['iframe[title="Pay"]'])
        self.assertIn(
            'iframe[title="Pay"] >> #go', [element["selector"] for element in listed["elements"]]
        )


class InputNotReceivedTests(ShadowCase):
    """Input into shadow trees that the tab never receives (see test_chrome_page)."""

    pages: ClassVar[dict[str, str]] = {
        **SHADOW_PAGES,
        "/sealed": """<!doctype html><title>Sealed</title>
<div id="framed" style="width:420px"></div><script>
document.getElementById('framed').attachShadow({ mode: 'closed' }).innerHTML =
  '<iframe src="/inner" style="display:block;border:0" width="420" height="120"></iframe>';
</script>""",
    }

    async def deaf(self, ignore: bool = True) -> None:
        await self.session.send("Input.setIgnoreInputEvents", {"ignore": ignore})
        if ignore:
            self.addCleanup(lambda: self.loop.run(self.deaf(False)))

    async def test_input_into_open_and_closed_trees_that_never_arrives_fails(self) -> None:
        await self.parts()
        await self.deaf()
        for action in (
            self.page.click("#save"),
            self.page.type("#email >> #input", "ada@example.com"),
            self.page.click("#unlock"),
            self.page.type("#pin", "1234"),
            self.page.click("#vault >> #deepest"),
        ):
            await self.failure(action, "INPUT_NOT_RECEIVED")
        await self.deaf(False)
        await self.page.click("#unlock")
        self.assertEqual(await self.log(entries=1), [{"unlocked": "", "trusted": True}])

    async def test_a_press_on_a_host_whose_closed_tree_shows_a_frame(self) -> None:
        # A press there goes to the frame's document, which the page does not
        # count, so a page that counted nothing tells nothing. Nothing has
        # looked into the closed tree before, so the frame is found there only
        # once the page has counted nothing, which a tab without input makes sure of.
        await self.visit("/sealed")
        await self.deaf()
        self.sent.clear()
        self.assertEqual(await self.page.click("#framed"), {"selector": "#framed"})
        self.assertIn("DOM.describeNode", self.commands())

    async def test_a_press_on_a_host_whose_frame_is_known_is_not_waited_for(self) -> None:
        await self.visit("/sealed")
        await self.page.hover("#framed >> iframe >> #status")
        started = time.monotonic()
        self.assertEqual(await self.page.click("#framed"), {"selector": "#framed"})
        self.assertLess(time.monotonic() - started, 0.8)


class UploadTests(ShadowCase):
    folder: ClassVar[Path]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.folder = Path(tempfile.mkdtemp(prefix="adam-shadow-test-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.folder, ignore_errors=True)
        (cls.folder / "a.txt").write_text("alpha")
        (cls.folder / "b.txt").write_text("beta")

    async def test_file_fields_in_a_closed_shadow_tree(self) -> None:
        await self.visit("/odd", "#under")
        file = str(self.folder / "a.txt")
        await self.page.upload("#doc", [file])
        await self.page.upload("#pick", [file])
        await self.page.upload("#files >> #quiet", [str(self.folder / "b.txt")])
        entry: dict[str, Any] = {"files": [["a.txt", "alpha"]], "trusted": True}
        self.assertEqual(
            await self.log(entries=3),
            [
                {"field": "doc", **entry},
                {"field": "quiet", **entry},
                {"field": "quiet", "files": [["b.txt", "beta"]], "trusted": True},
            ],
        )
