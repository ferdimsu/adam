"""`adam check`: one page read on a temporary profile, against the local fixture site only."""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from fixture_site import FixtureSite
from test_chrome_page import CHROME, closed_port

from adam.cli import main
from adam.home import init_home


class CheckTest(unittest.TestCase):
    def setUp(self) -> None:
        if CHROME is None:
            self.skipTest("No Chrome or Chromium is installed.")
        folder = Path(tempfile.mkdtemp(prefix="adam-check-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.home = folder / "home"
        init_home(self.home)

    def check(self, settings: str) -> tuple[dict[str, object], str]:
        """What `adam check` prints about a fixture page, and what it warns of."""
        (self.home / "adam.toml").write_text(
            f'[browser]\nprofiles_dir = "{self.home.parent / "profiles"}"\n{settings}'
        )
        printed, warned = io.StringIO(), io.StringIO()
        with FixtureSite() as site:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(warned):
                main(["check", "--home", str(self.home), site.page("index.html")])
        return json.loads(printed.getvalue()), warned.getvalue()

    def test_check_reads_a_page_and_warns_that_headless_shows(self) -> None:
        result, warned = self.check("headless = true\n")
        self.assertIs(result["completed"], True)
        self.assertEqual(result["title"], "Fixture: Index")
        for expected in ("adam: warning: headless = true", "HeadlessChrome", "virtual display"):
            self.assertIn(expected, warned)

    def test_check_can_hand_the_page_over_at_the_desks_own_address(self) -> None:
        port = closed_port()
        (self.home / "adam.toml").write_text(
            f'[browser]\nprofiles_dir = "{self.home.parent / "profiles"}"\nheadless = true\n'
            f"[handoff]\nport = {port}\n"
        )
        printed, warned = io.StringIO(), io.StringIO()
        failures: list[BaseException] = []

        def check(url: str) -> None:
            try:
                main(["check", "--handoff", "--home", str(self.home), url])
            except BaseException as failure:
                failures.append(failure)

        with FixtureSite() as site:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(warned):
                command = threading.Thread(target=check, args=(site.page("index.html"),))
                command.start()
                deadline = time.monotonic() + 30
                link = None
                shown: int | None = None
                while link is None and command.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                    link = re.search(r"http://\S+/handoff/\S+", warned.getvalue())
                if link is not None:
                    with urllib.request.urlopen(link[0], timeout=10) as page:
                        shown = page.status
                    finish = urllib.request.Request(
                        link[0] + "/finish",
                        data=json.dumps({"outcome": "done", "note": "seen"}).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                    urllib.request.urlopen(finish, timeout=10).close()
                command.join(30)
        self.assertEqual(failures, [])
        self.assertIsNotNone(link, warned.getvalue())
        assert link is not None
        self.assertTrue(link[0].startswith(f"http://127.0.0.1:{port}/handoff/"), link[0])
        self.assertEqual(shown, 200)
        _, end = json.JSONDecoder().raw_decode(printed.getvalue())
        outcome = json.loads(printed.getvalue()[end:])
        self.assertEqual((outcome["status"], outcome["note"]), ("done", "seen"))
        self.assertEqual(outcome["title"], "Fixture: Index")


if __name__ == "__main__":
    unittest.main()
