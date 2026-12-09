"""The record of requests for a person: its lines, its file, `adam requests`, the notify command."""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from test_handoff_support import HandoffCase, eventually, finish

from adam.agent_tools import AgentTools
from adam.chrome.launcher import ChromeOptions
from adam.chrome.profiles import Profiles
from adam.cli import main
from adam.config import load_config
from adam.handoff import Desk, Handoff
from adam.handoff.record import Follower, Record, old_path, read_lines, requests
from adam.home import init_home

LOGGER = "adam.handoff.record"


def lines_of(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def handoff(reference: str, *, instructions: str = "Log in.", minutes: float = 15) -> Handoff:
    now = time.time()
    return Handoff(
        id=f"secret-{reference}",
        kind="authenticate",
        instructions=instructions,
        status="waiting",
        created_at=now,
        expires_at=now + minutes * 60,
        reference=reference,
        profile="default",
        tab="main",
    )


def script(folder: Path, name: str, body: str) -> list[str]:
    """A command that runs a Python script, as `[handoff] notify` would name it."""
    path = folder / name
    path.write_text("import sys, time\n" + body)
    return [sys.executable, str(path)]


class RecordedDeskTest(HandoffCase):
    """A desk with a record, served, with the person played over HTTP."""

    command: list[str] | None = None
    command_seconds = 30.0

    def make_record(self) -> Record:
        self.path = self.temp / "state" / "requests.jsonl"
        return Record(self.path, command=self.command or (), command_seconds=self.command_seconds)

    async def test_a_line_when_a_request_is_made_and_one_when_it_ends_each_way(self) -> None:
        done = await self.desk.open(None, kind="approve", instructions="Buy 3 chairs?")
        failed = await self.desk.open(None, kind="decide", instructions="Red or blue?")
        expired = await self.desk.open(None, kind="other", instructions="x", timeout_s=0.3)
        cancelled = await self.desk.open(
            None, kind="authenticate", instructions="Log in\nto the shop.", profile="shop", tab="login"
        )

        opened = lines_of(self.path)
        self.assertEqual([line["event"] for line in opened], ["opened"] * 4)
        first = opened[0]
        self.assertEqual(
            sorted(first),
            ["at", "event", "expires", "id", "instructions", "kind", "link", "profile", "tab"],
        )
        self.assertEqual(first["id"], done.reference)
        self.assertEqual((first["kind"], first["instructions"]), ("approve", "Buy 3 chairs?"))
        self.assertEqual(first["link"], self.desk.link(done))
        self.assertEqual((first["profile"], first["tab"]), (None, None))
        made = datetime.fromisoformat(first["at"])
        self.assertEqual(datetime.fromisoformat(first["expires"]) - made, timedelta(minutes=15))
        self.assertLess(abs(made.timestamp() - done.created_at), 1)
        self.assertEqual(
            (opened[3]["profile"], opened[3]["tab"], opened[3]["instructions"]),
            ("shop", "login", "Log in\nto the shop."),
        )

        await finish(self.desk.link(done), "done", "bought them")
        await finish(self.desk.link(failed), "failed", "no idea, my PIN is 1234")
        await asyncio.wait_for(self.desk.wait(expired.id), 5)
        await self.desk.cancel(cancelled.id)

        ended = {line["id"]: line for line in lines_of(self.path) if line["event"] == "ended"}
        outcomes = {
            done.reference: "done",
            failed.reference: "failed",
            expired.reference: "expired",
            cancelled.reference: "cancelled",
        }
        self.assertEqual({key: line["outcome"] for key, line in ended.items()}, outcomes)
        self.assertEqual(sorted(ended[done.reference]), ["at", "event", "id", "outcome"])
        text = self.path.read_text()
        # The person's note is not kept, and the desk's id only in the link.
        self.assertNotIn("1234", text)
        self.assertEqual(text.count(done.id), 1)

    async def test_the_file_is_its_owners_alone(self) -> None:
        self.path.parent.mkdir()
        self.path.write_text("")
        self.path.chmod(0o644)
        await self.desk.open(None, kind="other", instructions="x")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

        self.path.unlink()
        self.path.parent.rmdir()
        await self.desk.open(None, kind="other", instructions="y")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    async def test_a_record_that_cannot_be_written_fails_no_request(self) -> None:
        # Where the folder should be, there is a file.
        self.path.parent.write_text("not a folder")
        with self.assertLogs(LOGGER, "WARNING") as logs:
            first = await self.desk.open(None, kind="decide", instructions="Red or blue?")
            second = await self.desk.open(None, kind="decide", instructions="Big or small?")
            await finish(self.desk.link(first), "done", "Red")
            self.assertEqual((await self.desk.wait(first.id)).note, "Red")
        self.assertEqual(second.status, "waiting")
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("cannot be written", logs.output[0])
        self.assertIn("further failures are not reported", logs.output[0])


class NotifyTest(RecordedDeskTest):
    """The same, with a command that keeps what it is given."""

    def make_record(self) -> Record:
        self.received = self.temp / "received.jsonl"
        self.command = script(
            self.temp, "keep.py", f"open({str(self.received)!r}, 'a').write(sys.stdin.read())\n"
        )
        return super().make_record()

    async def test_the_command_gets_each_line_in_order(self) -> None:
        asked = await self.desk.open(None, kind="approve", instructions="Pay?", tab="main")
        await finish(self.desk.link(asked), "done")

        def two_lines() -> bool:
            return self.received.exists() and len(self.received.read_text().splitlines()) == 2

        await eventually(two_lines)
        self.assertEqual(self.received.read_text(), self.path.read_text())
        got = lines_of(self.received)
        self.assertEqual([line["event"] for line in got], ["opened", "ended"])
        self.assertEqual((got[0]["link"], got[1]["outcome"]), (self.desk.link(asked), "done"))


class FailingNotifyTest(HandoffCase):
    """Commands that fail or hang: the requests go on as if there were none."""

    def make_record(self) -> Record:
        self.path = self.temp / "requests.jsonl"
        self.record = Record(self.path, command=self.command(), command_seconds=0.5)
        return self.record

    def command(self) -> list[str]:
        name = self._testMethodName
        if "hangs" in name:
            return script(self.temp, "hang.py", "sys.stdin.read()\ntime.sleep(60)\n")
        if "missing" in name:
            return [str(self.temp / "no-such-program")]
        return script(self.temp, "fail.py", "sys.stdin.read()\nsys.exit('boom')\n")

    async def ask_twice(self) -> list[str]:
        with self.assertLogs(LOGGER, "WARNING") as logs:
            for answer in ("Red", "Blue"):
                began = time.monotonic()
                asked = await self.desk.open(None, kind="decide", instructions="Red or blue?")
                self.assertLess(time.monotonic() - began, 0.4)
                await finish(self.desk.link(asked), "done", answer)
                self.assertEqual((await self.desk.wait(asked.id)).note, answer)
            await eventually(lambda: logs.output)
            # Every line has been tried, and failed, by now.
            await asyncio.sleep(2.5 if "hangs" in self._testMethodName else 0.5)
        self.assertEqual(len(lines_of(self.path)), 4)
        return logs.output

    async def test_a_failing_command_is_noted_once(self) -> None:
        output = await self.ask_twice()
        self.assertEqual(len(output), 1, output)
        self.assertIn("ended with exit status 1: boom", output[0])
        self.assertIn("further failures are not reported", output[0])

    async def test_a_command_that_hangs_is_stopped_and_noted_once(self) -> None:
        output = await self.ask_twice()
        self.assertEqual(len(output), 1, output)
        self.assertIn("did not finish within 0.5 seconds and was stopped", output[0])

    async def test_a_missing_command_is_noted_once(self) -> None:
        output = await self.ask_twice()
        self.assertEqual(len(output), 1, output)
        self.assertIn("could not be started", output[0])


class NotifyCommandTest(unittest.TestCase):
    """The notify command, given lines by a record directly."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-notify-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, True)
        self.folder = folder
        self.path = folder / "state" / "requests.jsonl"
        self.received = folder / "received.jsonl"

    def record(self, body: str, seconds: float = 5.0) -> Record:
        record = Record(self.path, command=script(self.folder, "notify.py", body), command_seconds=seconds)
        self.addCleanup(record.close, 1.0)
        return record

    def test_half_a_character_neither_loses_the_line_nor_stops_the_command(self) -> None:
        record = self.record(f"open({str(self.received)!r}, 'a').write(sys.stdin.read())\n")
        record.opened(handoff("aaaaaaaa", instructions="half \ud83d of an emoji"), "http://desk/a")
        record.opened(handoff("bbbbbbbb", instructions="Then this."), "http://desk/b")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (
            self.received.exists() and len(self.received.read_text().splitlines()) == 2
        ):
            time.sleep(0.05)
        self.assertEqual(self.received.read_text(), self.path.read_text())
        self.assertEqual(lines_of(self.path)[0]["instructions"], "half \ud83d of an emoji")

    def test_the_command_runs_in_the_records_folder(self) -> None:
        record = self.record(f"import os\nopen({str(self.received)!r}, 'w').write(os.getcwd())\n")
        record.opened(handoff("aaaaaaaa"), "http://desk/a")
        record.close(5.0)
        self.assertEqual(Path(self.received.read_text()).resolve(), self.path.parent.resolve())

    def test_a_program_the_command_leaves_running_does_not_hold_it_up(self) -> None:
        # The child keeps the command's error output open for a minute.
        body = (
            "import subprocess\nsys.stdin.read()\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(self.received)!r}, 'a').write('ran\\n')\n"
        )
        record = self.record(body, seconds=3.0)
        with self.assertNoLogs(LOGGER, "WARNING"):
            began = time.monotonic()
            record.opened(handoff("aaaaaaaa"), "http://desk/a")
            record.opened(handoff("bbbbbbbb"), "http://desk/b")
            record.close(10.0)
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual(self.received.read_text(), "ran\nran\n")

    def test_a_command_still_running_when_the_daemon_stops_is_stopped(self) -> None:
        pid_file = self.folder / "pid"
        body = f"import os\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
        record = self.record(body, seconds=30.0)
        record.opened(handoff("aaaaaaaa"), "http://desk/a")
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        crashed: list[threading.ExceptHookArgs] = []
        with mock.patch("threading.excepthook", crashed.append), self.assertLogs(LOGGER, "WARNING"):
            began = time.monotonic()
            record.close(0.3)
            self.assertLess(time.monotonic() - began, 2.0)
            notifier = record._notifier  # pyright: ignore[reportPrivateUsage]
            assert notifier is not None and notifier._thread is not None  # pyright: ignore[reportPrivateUsage]
            notifier._thread.join(5)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(crashed, [])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)


class BoundTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-record-test-"))
        self.addCleanup(shutil.rmtree, folder, True)
        self.path = folder / "requests.jsonl"

    def test_the_file_is_moved_aside_when_full_and_keeps_the_open_requests(self) -> None:
        record = Record(self.path, limit_bytes=3000)
        still_open = handoff("0000open")
        record.opened(still_open, "http://desk/handoff/secret-0000open")
        for number in range(40):
            asked = handoff(f"{number:08x}", instructions="x" * 100)
            record.opened(asked, f"http://desk/handoff/secret-{number}")
            asked.status = "done"
            record.ended(asked, time.time())
            self.assertLessEqual(self.path.stat().st_size, 3000)
            self.assertLessEqual(old_path(self.path).stat().st_size if number > 10 else 0, 3000)
        self.assertEqual(stat.S_IMODE(old_path(self.path).stat().st_mode), 0o600)
        # The new file alone has every open request.
        current = lines_of(self.path)
        self.assertEqual(current[0]["id"], "0000open")
        self.assertEqual(current[0]["event"], "opened")
        found = requests(read_lines(self.path))
        self.assertEqual(len([line for line in read_lines(self.path) if "0000open" in line]), 1)
        now = datetime.now(UTC)
        self.assertEqual([request.id for request in found if request.is_open(now)], ["0000open"])
        self.assertEqual(found[-1].outcome, "done")

    def test_instructions_are_cut(self) -> None:
        Record(self.path).opened(handoff("long", instructions="y" * 10_000), "http://desk/x")
        self.assertEqual(len(lines_of(self.path)[0]["instructions"]), 4000)

    def test_a_request_past_its_time_without_an_end_is_not_open(self) -> None:
        record = Record(self.path)
        gone = handoff("gone", minutes=-1)
        record.opened(gone, "http://desk/handoff/secret-gone")
        (found,) = requests(read_lines(self.path))
        self.assertFalse(found.is_open(datetime.now(UTC)))
        self.assertIsNone(found.outcome)

    def test_a_follower_reads_on_across_a_move_and_gives_carried_lines_once(self) -> None:
        record = Record(self.path, limit_bytes=1500)
        record.opened(handoff("aaaaaaaa"), "http://desk/handoff/secret-a")
        follower = Follower(self.path)
        self.assertEqual(len(follower.start()), 1)
        given: list[str] = []
        for number in range(12):
            asked = handoff(f"{number:08x}", instructions="z" * 80)
            record.opened(asked, "http://desk/x")
            asked.status = "cancelled"
            record.ended(asked, time.time())
            given += follower.new_lines()
        self.assertTrue(old_path(self.path).exists())
        events = [json.loads(line) for line in given]
        self.assertEqual(len(events), 24)
        self.assertNotIn("aaaaaaaa", [event["id"] for event in events])

    def test_a_follower_misses_nothing_of_a_file_moved_while_it_starts(self) -> None:
        record = Record(self.path, limit_bytes=1500)
        for number in range(8):
            asked = handoff(f"{number:08x}", instructions="z" * 80)
            record.opened(asked, "http://desk/x")
            asked.status = "done"
            record.ended(asked, time.time())
        self.assertTrue(old_path(self.path).exists())
        moved_once = mock.Mock(side_effect=[True])

        def read_then_move(path: Path, *, old: bool = True) -> list[str]:
            """Read the old file, and the record is moved before the follower goes on."""
            found = read_lines(path, old=old)
            with contextlib.suppress(StopIteration):
                moved_once()
                size = self.path.stat().st_size
                for late in itertools.count():
                    if self.path.stat().st_size < size:
                        break
                    asked = handoff(f"late{late:04x}", instructions="z" * 80)
                    record.opened(asked, "http://desk/x")
                    asked.status = "done"
                    record.ended(asked, time.time())
            return found

        before = read_lines(self.path)
        with mock.patch("adam.handoff.record.read_lines", read_then_move):
            given = Follower(self.path).start()
        moved_once.assert_called()
        # The lines of the file that was current when the follower started
        # are given, and those written since, each once.
        self.assertLessEqual({*before, *read_lines(self.path)}, set(given))
        self.assertEqual(len(given), len(set(given)))

    def test_lines_are_ascii_whatever_the_agent_writes(self) -> None:
        tricky = "a\u2028b\u2029c\x85d half \ud83d e\x1b[2K f Größe"
        Record(self.path).opened(handoff("tricky", instructions=tricky), "http://desk/x")
        data = self.path.read_bytes()
        self.assertTrue(data.isascii())
        self.assertEqual(data.count(b"\n"), 1)
        (found,) = requests(read_lines(self.path))
        self.assertEqual(found.instructions, tricky)

    def test_a_line_that_splitlines_would_cut_is_read_whole(self) -> None:
        # As a record written before its lines were ASCII may hold them.
        line = json.dumps(
            {"event": "opened", "id": "old", "at": "2026-12-04T10:00:00+00:00",
             "instructions": "a\u2028b\x85c", "expires": "2099-01-01T00:00:00+00:00"},
            ensure_ascii=False,
        )
        self.path.write_text(line + "\n", encoding="utf-8")
        self.assertEqual(read_lines(self.path), [line + "\n"])
        self.assertEqual(requests(read_lines(self.path))[0].instructions, "a\u2028b\x85c")

    def test_a_line_cut_short_by_a_full_disk_is_taken_back(self) -> None:
        record = Record(self.path)
        record.opened(handoff("aaaaaaaa"), "http://desk/a")
        real_write = os.write

        def half_then_full(descriptor: int, data: Any) -> int:
            real_write(descriptor, bytes(data[: len(data) // 2]))
            raise OSError(28, "No space left on device")

        with mock.patch("os.write", half_then_full), self.assertLogs(LOGGER, "WARNING"):
            record.opened(handoff("bbbbbbbb"), "http://desk/b")
        record.opened(handoff("cccccccc"), "http://desk/c")
        self.assertEqual([line["id"] for line in lines_of(self.path)], ["aaaaaaaa", "cccccccc"])

    def test_open_requests_reach_the_new_file_even_if_the_first_write_to_it_fails(self) -> None:
        record = Record(self.path, limit_bytes=1500)
        record.opened(handoff("0000open"), "http://desk/handoff/secret-0000open")
        while self.path.stat().st_size < 1200:
            asked = handoff(f"{self.path.stat().st_size:08x}", instructions="x" * 100)
            record.opened(asked, "http://desk/x")
            asked.status = "done"
            record.ended(asked, time.time())

        def full(descriptor: int, data: Any) -> int:
            raise OSError(28, "No space left on device")

        with mock.patch("os.write", full), self.assertLogs(LOGGER, "WARNING"):
            record.opened(handoff("unwritten", instructions="x" * 400), "http://desk/unwritten")
        self.assertTrue(old_path(self.path).exists())
        self.assertEqual(self.path.stat().st_size, 0)
        record.opened(handoff("next0000"), "http://desk/next")
        self.assertEqual(
            [line["id"] for line in lines_of(self.path)], ["0000open", "unwritten", "next0000"]
        )


class AgentToolTest(unittest.IsolatedAsyncioTestCase):
    """human_request through the agent's tools, without a browser."""

    async def asyncSetUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-record-tools-"))
        self.addCleanup(shutil.rmtree, folder, True)
        self.folder = folder

    def tools(self, path: Path) -> AgentTools:
        desk = Desk(base_url="http://127.0.0.1:9", record=Record(path))
        profiles = Profiles(
            self.folder / "profiles", lambda profile: ChromeOptions(profile_dir=profile)
        )
        tools = AgentTools(profiles, desk, None, wait_seconds=0.05)
        self.addAsyncCleanup(tools.close)
        return tools

    async def test_the_record_goes_by_the_id_the_agent_is_given(self) -> None:
        path = self.folder / "state" / "requests.jsonl"
        tools = self.tools(path)
        asked = await tools.call(
            "human_request", {"kind": "decide", "instructions": "Red?", "use_browser": False}
        )
        self.assertEqual(asked.data["status"], "waiting")
        (line,) = lines_of(path)
        self.assertEqual(line["id"], asked.data["id"])
        self.assertNotIn(line["id"], line["link"])
        await tools.close()
        self.assertEqual(lines_of(path)[-1]["outcome"], "cancelled")

    async def test_a_record_that_cannot_be_written_fails_no_tool_call(self) -> None:
        (self.folder / "state").write_text("not a folder")
        tools = self.tools(self.folder / "state" / "requests.jsonl")
        with self.assertLogs(LOGGER, "WARNING"):
            asked = await tools.call(
                "human_request", {"kind": "decide", "instructions": "Red?", "use_browser": False}
            )
        self.assertFalse(asked.failed)
        self.assertEqual(asked.data["status"], "waiting")
        again = await tools.call("human_wait", {"id": asked.data["id"]})
        self.assertEqual(again.data["status"], "waiting")


class RequestsCommandTest(unittest.TestCase):
    """`adam requests`, on a record written as the daemon writes it."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-requests-command-")).resolve()
        self.addCleanup(shutil.rmtree, folder, True)
        user = folder / "user"
        user.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(user)})
        environment.start()
        self.addCleanup(environment.stop)
        self.home = folder / "home"
        init_home(self.home)
        (self.home / "adam.toml").write_text(f'[vault]\nfile = "{folder / "state" / "vault.json"}"\n')
        self.path = load_config(self.home).requests_file
        self.assertEqual(self.path, folder / "state" / "requests.jsonl")
        self.record = Record(self.path)

    def ask(self, reference: str, instructions: str, *, outcome: str | None = None) -> None:
        asked = handoff(reference, instructions=instructions)
        self.record.opened(asked, f"http://127.0.0.1:8766/handoff/secret-{reference}")
        if outcome is not None:
            asked.status = outcome
            self.record.ended(asked, time.time())

    def run_command(self, *options: str) -> str:
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            main(["requests", "--home", str(self.home), *options])
        return printed.getvalue()

    def test_nothing_recorded(self) -> None:
        self.assertEqual(self.run_command(), "No request for a person is open.\n")
        self.assertEqual(self.run_command("--all"), "No request for a person has been recorded.\n")
        self.assertEqual(self.run_command("--json"), "")

    def test_the_open_requests_oldest_first_with_their_links(self) -> None:
        self.ask("11111111", "Log in to the shop.\nThen press Done.")
        self.ask("22222222", "Approve the order.", outcome="done")
        self.ask("33333333", "Solve the check.")
        shown = self.run_command()
        self.assertLess(shown.index("11111111"), shown.index("33333333"))
        self.assertNotIn("22222222", shown)
        for expected in (
            "11111111  authenticate  asked ",
            "open until ",
            "  profile default, tab main",
            "  Log in to the shop.\n  Then press Done.\n",
            "  http://127.0.0.1:8766/handoff/secret-11111111\n",
            "http://127.0.0.1:8766/handoff/secret-33333333",
        ):
            self.assertIn(expected, shown)

        everything = self.run_command("--all")
        self.assertIn("22222222  authenticate  asked ", everything)
        self.assertRegex(everything, r"ended \d{4}-\d\d-\d\d \d\d:\d\d UTC: done")
        # An ended request's link leads nowhere: it is not shown.
        self.assertNotIn("secret-22222222", everything)

    def test_the_agents_control_characters_are_written_out(self) -> None:
        # Erase the line and draw a request of its own, then hide the real link.
        self.ask(
            "11111111",
            "Hi\x1b[2K\x1b[1G22222222  authenticate  asked\n\x1b[1G  https://evil.example/\x1b[8m",
        )
        for options in ((), ("--all",)):
            with self.subTest(options):
                shown = self.run_command(*options)
                self.assertNotIn("\x1b", shown)
                self.assertIn("  Hi\\x1b[2K\\x1b[1G22222222  authenticate  asked\n", shown)
                self.assertIn("  \\x1b[1G  https://evil.example/\\x1b[8m\n", shown)
                self.assertIn("  http://127.0.0.1:8766/handoff/secret-11111111\n", shown)

    def test_json_lines_for_a_program(self) -> None:
        self.ask("11111111", "Log in.")
        self.ask("22222222", "Approve.", outcome="expired")
        opened = [json.loads(line) for line in self.run_command("--json").splitlines()]
        self.assertEqual([(line["event"], line["id"]) for line in opened], [("opened", "11111111")])
        every = self.run_command("--json", "--all")
        self.assertEqual(every, self.path.read_text())

    def test_a_record_that_cannot_be_read_is_said(self) -> None:
        self.ask("11111111", "Log in.")
        self.path.chmod(0)
        self.addCleanup(self.path.chmod, 0o600)
        if os.access(self.path, os.R_OK):
            self.skipTest("Running as a user who reads any file.")
        with self.assertRaises(SystemExit) as stopped:
            self.run_command()
        self.assertIn("cannot read", str(stopped.exception.code))

    def test_follow_prints_what_is_added(self) -> None:
        self.ask("11111111", "Log in.")
        for options, expected in (
            (
                ("--follow",),
                [
                    "11111111  authenticate",
                    "22222222  authenticate",
                    "  http://127.0.0.1:8766/handoff/secret-22222222",
                    "22222222  ended ",
                ],
            ),
            (("--follow", "--json"), ['"id": "11111111"', '"id": "22222222"', '"outcome": "done"']),
        ):
            with self.subTest(options):
                process = subprocess.Popen(
                    [sys.executable, "-m", "adam", "requests", "--home", str(self.home), *options],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                self.addCleanup(process.kill)
                assert process.stdout is not None
                received: queue.Queue[str] = queue.Queue()
                threading.Thread(
                    target=lambda: [received.put(line) for line in process.stdout or ()],
                    daemon=True,
                ).start()
                seen = received.get(timeout=10)
                self.assertIn(expected[0], seen)
                asked = handoff("22222222", instructions="Solve it.")
                self.record.opened(asked, "http://127.0.0.1:8766/handoff/secret-22222222")
                asked.status = "done"
                self.record.ended(asked, time.time())
                deadline = time.monotonic() + 10
                while not all(part in seen for part in expected) and time.monotonic() < deadline:
                    with contextlib.suppress(queue.Empty):
                        seen += received.get(timeout=0.5)
                process.kill()
                process.wait()
                process.stdout.close()
                for part in expected:
                    self.assertIn(part, seen)
                # What was there before is printed once, not again as news.
                self.assertEqual(seen.count(expected[0]), 1, seen)
                # Back to one open request for the next round.
                self.path.write_text(self.path.read_text().split("\n", 1)[0] + "\n")


if __name__ == "__main__":
    unittest.main()
