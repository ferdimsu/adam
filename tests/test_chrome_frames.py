"""Frames, file choosers and drags, against a real Chrome.

The pages are served on 127.0.0.1 and reached under two names, 127.0.0.1 and
localhost. Chrome counts those as two sites, so a frame of the one inside a
page of the other runs in a process of its own, as a payment or sign-in frame
does on a real site.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

from test_chrome_page import BrowserCase, png_size

from adam.chrome.browser import page_for
from adam.chrome.page import Page
from adam.chrome.steps import Condition

_STYLE = (
    "<style>body{margin:20px;font:14px/1.3 sans-serif}"
    "iframe{display:block;border:4px solid #888;padding:6px;margin:0 0 12px}</style>"
)
_INNER = """<!doctype html><title>Inner</title><body style="margin:8px;font:14px sans-serif">
<input id="name" aria-label="Name"> <button id="go">Go</button>
<select id="colour"><option value="r">Red<option value="g">Green<option value="b">Blue</select>
<button id="ask">Ask</button>
<p id="status">idle</p>
<script>
const say = (text) => {
  document.getElementById('status').textContent = text;
  parent.postMessage(text, '*');
};
const field = document.getElementById('name');
document.getElementById('go').onclick = (e) => say('went:' + field.value + ':' + e.isTrusted);
document.getElementById('ask').onclick = () => say('asked:' + confirm('Sure?'));
document.getElementById('colour').onchange = (e) => say('colour:' + e.target.value);
field.addEventListener('keydown', (e) => { if (!e.isTrusted) say('untrusted key'); });
</script>"""
_HEARS = (
    "<script>addEventListener('message', (e) => "
    "{ document.getElementById('said').textContent = e.data; });</script>"
)
_UPLOAD = """<!doctype html><title>Upload</title><body style="margin:8px;font:14px sans-serif">
<p><input id="one" type="file"> <input id="many" type="file" multiple></p>
<p><button id="pick">Pick</button> <button id="loose">Loose</button>
<button id="plain">Plain</button> <input id="off" type="file" disabled></p>
<input id="hidden" type="file" multiple style="display:none">
<pre id="log"></pre>
<script>
const log = (text) => { document.getElementById('log').textContent += text + '\\n'; };
const watch = (input, label) => {
  input.addEventListener('change', async (e) => {
    const files = await Promise.all([...input.files].map(async (f) => [f.name, await f.text()]));
    log(JSON.stringify({ field: label, files, trusted: e.isTrusted }));
  });
  input.addEventListener('cancel', () => log(JSON.stringify({ field: label, cancelled: true })));
};
for (const id of ['one', 'many', 'hidden', 'off']) watch(document.getElementById(id), id);
document.getElementById('pick').onclick = () => document.getElementById('hidden').click();
document.getElementById('loose').onclick = () => {
  const input = document.createElement('input');
  input.type = 'file';
  watch(input, 'loose');
  input.click();
};
</script>"""
_DRAG = """<!doctype html><title>Drag</title>
<style>body{margin:20px;font:14px sans-serif}
#track{position:relative;width:400px;height:24px;background:#ddd}
#knob{position:absolute;left:0;top:0;width:24px;height:24px;background:#333}
#card{width:120px;height:40px;background:#8cf;margin-top:20px}
#bin{width:220px;height:90px;background:#fc8;margin-top:24px}
#low{margin-top:1500px;height:40px;background:#cfc}</style>
<div id="track"><div id="knob"></div></div>
<div id="card" draggable="true">Card</div>
<div id="bin">Bin</div>
<pre id="log"></pre>
<div id="low">Low</div>
<script>
const log = (entry) => { document.getElementById('log').textContent += JSON.stringify(entry) + '\\n'; };
const knob = document.getElementById('knob');
let grip = null, moves = [];
knob.addEventListener('pointerdown', (e) => {
  grip = e.clientX - knob.offsetLeft;
  knob.setPointerCapture(e.pointerId);
  moves = [];
});
knob.addEventListener('pointermove', (e) => {
  if (grip === null) return;
  moves.push({ x: e.clientX, y: e.clientY, button: e.button, buttons: e.buttons,
               trusted: e.isTrusted, at: e.timeStamp });
  knob.style.left = (e.clientX - grip) + 'px';
});
knob.addEventListener('pointerup', () => {
  grip = null;
  log({ knob: knob.offsetLeft, moves });
});
const card = document.getElementById('card'), bin = document.getElementById('bin');
let overs = 0;
card.addEventListener('dragstart', (e) => {
  e.dataTransfer.setData('text/plain', 'the card');
  log({ event: 'dragstart', trusted: e.isTrusted });
});
card.addEventListener('dragend', () => log({ event: 'dragend' }));
bin.addEventListener('dragenter', (e) => { e.preventDefault(); log({ event: 'dragenter' }); });
bin.addEventListener('dragover', (e) => { e.preventDefault(); overs += 1; });
bin.addEventListener('drop', (e) => {
  e.preventDefault();
  log({ event: 'drop', data: e.dataTransfer.getData('text/plain'), overs: overs > 0,
        trusted: e.isTrusted });
});
card.addEventListener('mouseup', () => log({ event: 'mouseup' }));
bin.addEventListener('mouseup', () => log({ event: 'mouseup' }));
</script>"""

PAGES = {
    "/inner": _INNER,
    "/upload": _UPLOAD,
    "/drag": _DRAG,
    # A frame of the same site, and one of another.
    "/outer": f"""<!doctype html><title>Outer</title>{_STYLE}
<h1 id="title">Outer</h1><p id="said">nothing</p>
<iframe id="same" title="Same site" src="/inner" width="420" height="120"></iframe>
<iframe id="other" title="Other site" src="{{other}}/inner" width="420" height="120"></iframe>
{_HEARS}""",
    # A frame inside a frame: this site, the other site, this site again.
    "/nest": f"""<!doctype html><title>Nest</title>{_STYLE}
<iframe id="deep" title="Deep" src="{{other}}/inner" width="380" height="110"></iframe>""",
    "/outer-nest": f"""<!doctype html><title>Outer nest</title>{_STYLE}
<p id="said">nothing</p>
<iframe id="middle" title="Middle" src="{{other}}/nest" width="440" height="170"></iframe>
<iframe id="near" title="Near" src="/nest" width="440" height="170"></iframe>""",
    # A frame far down the page, showing a document that is itself long.
    "/far": """<!doctype html><title>Far</title><body style="margin:8px">
<div style="height:1400px">Long</div><button id="far">Far</button><p id="status">idle</p>
<script>document.getElementById('far').onclick = () => {
  document.getElementById('status').textContent = 'reached';
};</script>""",
    "/outer-far": f"""<!doctype html><title>Outer far</title>{_STYLE}
<div style="height:1800px">Long</div>
<iframe id="low" title="Low" src="{{other}}/far" width="420" height="160"></iframe>""",
    # Frames that cannot be used, and one that comes late.
    "/outer-odd": f"""<!doctype html><title>Outer odd</title>{_STYLE}
<div id="box">Not a frame</div>
<iframe id="unseen" title="Unseen" src="{{other}}/inner" style="display:none"></iframe>
<div style="position:relative">
<iframe id="under" title="Under" src="{{other}}/inner" width="420" height="120"></iframe>
<div id="lid" style="position:absolute;inset:0;background:#0003"></div>
</div>
<div id="later"></div>
<script>setTimeout(() => {{
  document.getElementById('later').innerHTML =
    '<iframe id="late" title="Late" src="{{other}}/inner" width="420" height="120"></iframe>';
}}, 400);</script>""",
    "/outer-upload": f"""<!doctype html><title>Outer upload</title>{_STYLE}
<iframe id="papers" title="Papers" src="{{other}}/upload" width="640" height="220"></iframe>""",
    "/outer-drag": f"""<!doctype html><title>Outer drag</title>{_STYLE}
<iframe id="board" title="Board" src="{{other}}/drag" width="640" height="320"></iframe>""",
}


def once(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A page's notes without immediate repeats: a thing held over a target enters it anew
    whenever the pointer stirs."""
    return [entry for index, entry in enumerate(entries) if entries[index - 1 : index] != [entry]]


class FrameSite:
    """The pages above, on one port that answers to 127.0.0.1 and to localhost."""

    def __init__(self, pages: dict[str, str] = PAGES) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                page = pages.get(self.path)
                host, _, port = self.headers.get("Host", "").partition(":")
                other = "localhost" if host == "127.0.0.1" else "127.0.0.1"
                body = (page or "").replace("{other}", f"http://{other}:{port}").encode()
                try:
                    self.send_response(200 if page else 404)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FrameCase(BrowserCase):
    frames: ClassVar[FrameSite]
    pages: ClassVar[dict[str, str]] = PAGES

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.frames = FrameSite(cls.pages)
        cls.addClassCleanup(cls.frames.close)

    async def visit(self, path: str, *ready: str) -> None:
        """Open a page of the frame site and wait for what must be there."""
        await self.page.goto(self.frames.url + path)
        for selector in ready:
            await self.page.wait(selector=selector)

    async def log(self, selector: str = "#log", entries: int = 0) -> list[dict[str, Any]]:
        """What a page wrote down, once it holds as many entries as are expected."""
        found: list[dict[str, Any]] = []
        for _ in range(100):
            text = (await self.page.read(selector=selector, format="text"))["content"]
            found = [json.loads(line) for line in text.splitlines() if line.strip()]
            if len(found) >= entries:
                break
            await asyncio.sleep(0.02)
        return found

    async def said(self, text: str) -> None:
        """Wait until the outer page has heard this from one of its frames."""
        await self.page.wait(text=text, timeout_ms=3_000)
        self.assertEqual(await self.text("#said"), text)

    async def frame_targets(self) -> list[dict[str, Any]]:
        targets = (await self.chrome.connection.send("Target.getTargets"))["targetInfos"]
        return [target for target in targets if target["type"] == "iframe"]


class FrameTests(FrameCase):
    async def outer(self) -> None:
        await self.visit("/outer", "#same >> #go", "#other >> #go")

    async def test_the_other_site_s_frame_is_a_process_of_its_own(self) -> None:
        # What these tests rest on: without it they would not test what they say.
        await self.outer()
        addresses = [target["url"] for target in await self.frame_targets()]
        self.assertEqual(addresses, [self.frames.url.replace("127.0.0.1", "localhost") + "/inner"])

    async def test_typing_and_clicking_in_a_frame_of_the_same_site(self) -> None:
        await self.outer()
        typed = await self.page.type("#same >> #name", "Ada")
        self.assertEqual(typed, {"selector": "#same >> #name", "value": "Ada"})
        await self.page.click("#same >> #go")
        self.assertEqual(await self.text("#same >> #status"), "went:Ada:true")
        await self.said("went:Ada:true")

    async def test_typing_and_clicking_in_a_frame_of_another_site(self) -> None:
        await self.outer()
        typed = await self.page.type("#other >> #name", "Grace Hopper")
        self.assertEqual(typed["value"], "Grace Hopper")
        await self.page.type("#other >> #name", "Lin", clear=True)
        await self.page.click("#other >> #go")
        self.assertEqual(await self.text("#other >> #status"), "went:Lin:true")
        await self.said("went:Lin:true")
        # The frame beside it heard none of it.
        self.assertEqual(await self.text("#same >> #status"), "idle")

    async def test_enter_and_other_keys_go_to_the_frame_that_has_the_focus(self) -> None:
        await self.outer()
        await self.page.type("#other >> #name", "abc")
        await self.page.press("Backspace")
        await self.page.press("Tab")
        await self.page.press("Enter")
        self.assertEqual(await self.text("#other >> #status"), "went:ab:true")

    async def test_choosing_from_a_list_in_a_frame(self) -> None:
        await self.outer()
        for frame in ("#same", "#other"):
            chosen = await self.page.select(f"{frame} >> #colour", "Green")
            self.assertEqual(chosen["value"], "g")
            self.assertEqual(await self.text(f"{frame} >> #status"), "colour:g")

    async def test_reading_and_extracting_from_a_frame(self) -> None:
        await self.outer()
        read = await self.page.read(selector="#other >> body", format="markdown")
        self.assertIn("idle", read["content"])
        rows = await self.page.extract("#other >> option", {"value": "@value", "label": "text"})
        self.assertEqual(rows[1], {"value": "g", "label": "Green"})
        # Without a selector the outer page is read, and the frame is named in it.
        outer = (await self.page.read())["content"]
        self.assertIn("# Outer", outer)
        self.assertNotIn("idle", outer)

    async def test_a_dialog_from_a_frame_is_answered_and_reported(self) -> None:
        await self.outer()
        clicked = await self.page.click("#other >> #ask")
        self.assertEqual(clicked["dialogs"], [{"type": "confirm", "message": "Sure?"}])
        self.assertEqual(await self.text("#other >> #status"), "asked:true")

    async def test_a_frame_inside_a_frame(self) -> None:
        await self.visit("/outer-nest", "#middle >> #deep >> #go", "#near >> #deep >> #go")
        # This site, the other site, this site again: the innermost frame is
        # back in the page's own process, though its parent is not.
        for path in ("#middle >> #deep", "#near >> #deep"):
            with self.subTest(path=path):
                await self.page.type(f"{path} >> #name", "deep")
                await self.page.click(f"{path} >> #go")
                self.assertEqual(await self.text(f"{path} >> #status"), "went:deep:true")

    async def test_a_picture_of_an_element_inside_frames(self) -> None:
        await self.visit("/outer-nest", "#middle >> #deep >> #go")
        shot, _ = await self.page.screenshot(selector="#middle >> #deep >> #go")
        width, height = png_size(shot)
        self.assertTrue(20 < width < 80 and 15 < height < 40, (width, height))

    async def test_a_frame_far_down_showing_a_long_document(self) -> None:
        await self.visit("/outer-far")
        await self.page.wait(selector="#low >> #far", state="attached")
        await self.page.click("#low >> #far")
        self.assertEqual(await self.text("#low >> #status"), "reached")

    async def test_waiting_for_a_frame_that_comes_late(self) -> None:
        await self.visit("/outer-odd")
        self.assertFalse(await self.page.holds(Condition("exists", "#late >> #go")))
        self.assertTrue(await self.page.holds(Condition("missing", "#late >> #go")))
        waited = await self.page.wait(selector="#late >> #go", timeout_ms=5_000)
        self.assertEqual(waited["selector"], "#late >> #go")
        self.assertTrue(await self.page.holds(Condition("exists", "#late >> #go")))
        await self.page.click("#late >> #go")
        self.assertEqual(await self.text("#late >> #status"), "went::true")

    async def test_a_frame_that_is_not_shown_or_lies_under_something(self) -> None:
        await self.visit("/outer-odd", "#under >> #go")
        hidden = await self.failure(self.page.click("#unseen >> #go"), "NOT_VISIBLE")
        self.assertIn('"#unseen"', hidden)
        covered = await self.failure(self.page.click("#under >> #go"), "NOT_CLICKABLE")
        self.assertIn('id="lid"', covered)
        # What is in a frame nobody can see is in the page, but not visible.
        await self.page.wait(selector="#unseen >> #go", state="attached")
        await self.page.wait(selector="#unseen >> #go", state="hidden", timeout_ms=500)

    async def test_what_is_not_a_frame_and_what_is_not_there(self) -> None:
        await self.visit("/outer-odd", "#under >> #go")
        wrong = await self.failure(self.page.click("#box >> #go"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#box" is not a frame', wrong)
        self.assertIn("snapshot", wrong)
        missing = await self.failure(self.page.click("#nowhere >> #go"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#nowhere"', missing)
        inside = await self.failure(self.page.click("#under >> #nowhere"), "SELECTOR_NOT_FOUND")
        self.assertIn('"#nowhere"', inside)
        await self.failure(self.page.click("#under >> ]"), "INVALID")

    async def test_a_frame_that_loads_another_page_can_be_used_again(self) -> None:
        await self.outer()
        await self.page.click("#other >> #go")
        await self.page.evaluate(
            "document.querySelector('#other').src = "
            "document.querySelector('#other').src.replace('/inner', '/far')"
        )
        await self.page.wait(selector="#other >> #far", state="attached")
        await self.page.click("#other >> #far")
        self.assertEqual(await self.text("#other >> #status"), "reached")
        # And one that moves to the page's own site, into the page's process.
        await self.page.evaluate("document.querySelector('#other').src = '/inner'")
        await self.page.wait(selector="#other >> #go")
        await self.page.click("#other >> #go")
        self.assertEqual(await self.text("#other >> #status"), "went::true")
        self.assertEqual(await self.frame_targets(), [])

    async def test_a_snapshot_lists_what_is_inside_the_frames(self) -> None:
        await self.outer()
        snapshot = await self.page.snapshot()
        other = self.frames.url.replace("127.0.0.1", "localhost") + "/inner"
        self.assertEqual(
            snapshot["frames"],
            [
                {
                    "selector": 'iframe[title="Same site"]',
                    "label": "Same site",
                    "url": self.frames.url + "/inner",
                    "title": "Inner",
                    "elements": 4,
                },
                {
                    "selector": 'iframe[title="Other site"]',
                    "label": "Other site",
                    "url": other,
                    "title": "Inner",
                    "elements": 4,
                },
            ],
        )
        self.assertEqual(snapshot["total"], 8)
        self.assertFalse(snapshot["truncated"])
        selectors = [element["selector"] for element in snapshot["elements"]]
        self.assertIn('iframe[title="Other site"] >> #go', selectors)
        # Its selectors can be used as they are.
        await self.page.type('iframe[title="Other site"] >> input[aria-label="Name"]', "listed")
        await self.page.click('iframe[title="Other site"] >> #go')
        await self.said("went:listed:true")

    async def test_a_snapshot_goes_into_frames_inside_frames_and_keeps_its_limit(self) -> None:
        await self.visit("/outer-nest", "#middle >> #deep >> #go", "#near >> #deep >> #go")
        snapshot = await self.page.snapshot()
        self.assertEqual(
            [frame["selector"] for frame in snapshot["frames"]],
            [
                'iframe[title="Middle"]',
                'iframe[title="Near"]',
                'iframe[title="Middle"] >> iframe[title="Deep"]',
                'iframe[title="Near"] >> iframe[title="Deep"]',
            ],
        )
        self.assertEqual(snapshot["total"], 8)
        cut = await self.page.snapshot(max_elements=5)
        self.assertEqual(len(cut["elements"]), 5)
        self.assertEqual(cut["total"], 8)
        self.assertTrue(cut["truncated"])


class InputNotReceivedTests(FrameCase):
    """Input into frames that the tab never receives (see the tests of that in test_chrome_page)."""

    async def deaf(self, ignore: bool = True) -> None:
        await self.session.send("Input.setIgnoreInputEvents", {"ignore": ignore})
        if ignore:
            self.addCleanup(lambda: self.loop.run(self.deaf(False)))

    async def outer(self) -> None:
        await self.visit("/outer", "#same >> #go", "#other >> #go")

    async def test_input_into_a_frame_that_never_arrives_fails(self) -> None:
        await self.outer()
        for frame in ("#same", "#other"):
            with self.subTest(frame=frame):
                await self.page.type(f"{frame} >> #name", "Ada")
                await self.deaf()
                # The pointer already rests on the field, so the frame seems to take it.
                await self.failure(self.page.type(f"{frame} >> #name", "x"), "INPUT_NOT_RECEIVED")
                await self.failure(self.page.click(f"{frame} >> #name"), "INPUT_NOT_RECEIVED")
                await self.deaf(False)
                await self.page.click(f"{frame} >> #go")
                self.assertEqual(await self.text(f"{frame} >> #status"), "went:Ada:true")

    async def test_a_press_on_a_frame_itself_goes_to_its_document(self) -> None:
        # The page around the frame is told nothing of it, and that is no alarm.
        await self.outer()
        for frame in ("#same", "#other"):
            with self.subTest(frame=frame):
                self.assertEqual(await self.page.click(frame), {"selector": frame})

    async def test_keys_while_the_focus_is_in_a_frame_are_not_judged(self) -> None:
        # Where the keys went cannot be seen from the page around the frame,
        # and that is known before they are sent, so nothing is waited for.
        await self.outer()
        for frame in ("#same", "#other"):
            with self.subTest(frame=frame):
                await self.page.type(f"{frame} >> #name", "Ada")
                started = time.monotonic()
                self.assertEqual(await self.page.press("Backspace"), {"key": "Backspace"})
                self.assertLess(time.monotonic() - started, 0.5)
                await self.deaf()
                self.assertEqual(await self.page.press("x"), {"key": "x"})
                await self.deaf(False)
                await self.page.click(f"{frame} >> #go")
                self.assertEqual(await self.text(f"{frame} >> #status"), "went:Ad:true")


class UploadTests(FrameCase):
    folder: ClassVar[Path]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.folder = Path(tempfile.mkdtemp(prefix="adam-upload-test-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.folder, ignore_errors=True)
        (cls.folder / "a.txt").write_text("alpha")
        (cls.folder / "b.txt").write_text("beta")

    def file(self, name: str) -> str:
        return str(self.folder / name)

    async def test_a_file_field_is_pressed_and_its_chooser_answered(self) -> None:
        await self.visit("/upload")
        result = await self.page.upload("#one", [self.file("a.txt")])
        self.assertEqual(result, {"selector": "#one", "files": 1})
        self.assertEqual(
            await self.log(entries=1),
            [{"field": "one", "files": [["a.txt", "alpha"]], "trusted": True}],
        )

    async def test_several_files_where_the_field_takes_several(self) -> None:
        await self.visit("/upload")
        await self.page.upload("#many", [self.file("a.txt"), self.file("b.txt")])
        (entry,) = await self.log(entries=1)
        self.assertEqual(entry["files"], [["a.txt", "alpha"], ["b.txt", "beta"]])
        message = await self.failure(
            self.page.upload("#one", [self.file("a.txt"), self.file("b.txt")]), "INVALID"
        )
        self.assertIn("takes one file, not 2", message)

    async def test_a_button_that_asks_for_a_file(self) -> None:
        await self.visit("/upload")
        await self.page.upload("#pick", [self.file("a.txt")])
        await self.page.upload("#loose", [self.file("b.txt")])
        self.assertEqual(
            await self.log(entries=2),
            [
                {"field": "hidden", "files": [["a.txt", "alpha"]], "trusted": True},
                # A field the page made up on the spot and never put in the document.
                {"field": "loose", "files": [["b.txt", "beta"]], "trusted": True},
            ],
        )

    async def test_a_file_field_that_is_not_displayed_is_given_the_files(self) -> None:
        await self.visit("/upload")
        await self.page.upload("#hidden", [self.file("a.txt"), self.file("b.txt")])
        (entry,) = await self.log(entries=1)
        self.assertEqual(entry["files"], [["a.txt", "alpha"], ["b.txt", "beta"]])

    async def test_what_asks_for_no_file(self) -> None:
        await self.visit("/upload")
        message = await self.failure(self.page.upload("#plain", [self.file("a.txt")]), "INVALID")
        self.assertIn("did not open a file chooser", message)
        await self.failure(self.page.upload("#off", [self.file("a.txt")]), "NOT_CLICKABLE")
        await self.failure(self.page.upload("#nowhere", [self.file("a.txt")]), "SELECTOR_NOT_FOUND")
        self.assertEqual(await self.log(), [])

    async def test_a_click_that_opens_a_chooser_says_so(self) -> None:
        await self.visit("/upload")
        clicked = await self.page.click("#pick")
        self.assertIn("upload step", clicked["file_chooser"])
        again = await self.page.click("#plain")
        self.assertNotIn("file_chooser", again)
        message = await self.failure(self.page.click("#one"), "INVALID")
        self.assertIn("upload step", message)

    async def test_a_file_field_in_a_frame_of_another_site(self) -> None:
        await self.visit("/outer-upload", "#papers >> #one")
        await self.page.upload("#papers >> #one", [self.file("a.txt")])
        await self.page.upload("#papers >> #pick", [self.file("b.txt")])
        await self.page.upload("#papers >> #hidden", [self.file("a.txt")])
        self.assertEqual(
            [
                (entry["field"], entry["files"][0][0])
                for entry in await self.log("#papers >> #log", entries=3)
            ],
            [("one", "a.txt"), ("hidden", "b.txt"), ("hidden", "a.txt")],
        )
        clicked = await self.page.click("#papers >> #pick")
        self.assertIn("upload step", clicked["file_chooser"])


class DragTests(FrameCase):
    def paced_page(self, speed: float) -> Page:
        page = page_for(self.session, speed=speed)
        self.addCleanup(page.close)
        return page

    async def test_a_handle_is_carried_a_distance(self) -> None:
        await self.visit("/drag")
        result = await self.page.drag("#knob", dx=150)
        self.assertEqual(result, {"selector": "#knob", "moved": [150, 0]})
        (entry,) = await self.log()
        self.assertEqual(entry["knob"], 150)

    async def test_a_drag_is_a_held_button_on_a_hand_s_path(self) -> None:
        await self.visit("/drag")
        await self.paced_page(1.0).drag("#knob", dx=260, dy=4)
        (entry,) = await self.log()
        self.assertEqual(entry["knob"], 260)
        moves = entry["moves"]
        self.assertGreaterEqual(len(moves), 8)
        # While it is carried, the button is down and no other button changes.
        self.assertEqual({(move["button"], move["buttons"]) for move in moves}, {(-1, 1)})
        self.assertTrue(all(move["trusted"] for move in moves))
        self.assertGreater(moves[-1]["at"] - moves[0]["at"], 100)
        self.assertGreater(len({move["y"] for move in moves}), 1)

    async def test_something_the_page_made_draggable_is_dropped_on_its_target(self) -> None:
        await self.visit("/drag")
        result = await self.page.drag("#card", onto="#bin")
        self.assertEqual(result["selector"], "#card")
        self.assertIs(result["dropped"], True)
        self.assertEqual(
            once(await self.log()),
            [
                {"event": "dragstart", "trusted": True},
                {"event": "dragenter"},
                {"event": "drop", "data": "the card", "overs": True, "trusted": True},
                # No mouseup: to the page the button was let go inside the drag.
                {"event": "dragend"},
            ],
        )
        # The button is up again: the next thing is a plain click.
        await self.page.drag("#knob", dx=40)
        self.assertEqual((await self.log())[-1]["knob"], 40)

    async def test_a_drop_the_page_does_not_take_is_reported(self) -> None:
        await self.visit("/drag")
        result = await self.page.drag("#card", onto="#track")
        self.assertIs(result["dropped"], False)
        self.assertEqual(
            [entry["event"] for entry in await self.log()], ["dragstart", "dragend"]
        )
        # What the page moves itself says nothing about a drop.
        self.assertNotIn("dropped", await self.page.drag("#knob", dx=30))

    async def test_both_ends_must_be_in_the_window(self) -> None:
        await self.visit("/drag")
        far = await self.failure(self.page.drag("#card", onto="#low"), "NOT_VISIBLE")
        self.assertIn("Scroll until both are visible", far)
        out = await self.failure(self.page.drag("#knob", dx=5000), "INVALID")
        self.assertIn("would leave the", out)
        await self.failure(self.page.drag("#knob"), "INVALID")
        await self.failure(self.page.drag("#knob", onto="#bin", dx=5), "INVALID")
        await self.failure(self.page.drag("#nowhere", dx=5), "SELECTOR_NOT_FOUND")
        await self.failure(self.page.drag("#knob", onto="#nowhere"), "SELECTOR_NOT_FOUND")
        self.assertEqual(await self.log(), [])

    async def test_a_drag_inside_a_frame_of_another_site(self) -> None:
        await self.visit("/outer-drag", "#board >> #knob")
        await self.page.drag("#board >> #knob", dx=120)
        dragged = await self.page.drag("#board >> #card", onto="#board >> #bin")
        self.assertIs(dragged["dropped"], True)
        log = await self.log("#board >> #log")
        self.assertEqual(log[0]["knob"], 120)
        self.assertEqual(
            [entry["event"] for entry in once(log[1:])],
            ["dragstart", "dragenter", "drop", "dragend"],
        )
