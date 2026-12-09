"""A streamed loop: the supervisor between the loop's streaming mode, the inbox and the events file."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any
from unittest import mock

from adam import stream, wakeups
from adam.cli import main
from adam.config import DaemonConfig, ShellConfig
from adam.loops import LOOPS, ClaudeCode, Gate, LoopError, claude_code
from adam.loops.codex import NO_STREAM
from adam.stream import Events, Supervisor

GATE = Gate(command=("/usr/bin/python3", "-m", "adam", "gate", "--home", "/srv/home"), seconds=660)
CELL = DaemonConfig(host="daemon", allow_remote=True)

# A stand-in for Claude Code's streaming mode: a message in on each input
# line, its events out as JSON lines. Like Claude Code, it reads its input
# while a turn runs and starts a turn for a message that came meanwhile once
# that turn has ended, says it took a message by echoing it with its uuid
# (`--replay-user-messages`) when it takes it, not when it reads it, and on
# the end of its input it finishes what it read and ends. "slow S" makes a
# turn take S seconds, "exit N" ends it with N once it is taken. A request to
# interrupt is answered at once, as Claude Code answers it, and ends a slow
# turn as Claude Code ends a turn; the messages read and not taken yet are
# named as still queued, and taken after it.
FAKE_LOOP = r'''
import json, os, queue, sys, threading, time

if os.environ.get("FAKE_LOG"):
    with open(os.environ["FAKE_LOG"], "w") as log:
        log.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
print("a line that is not JSON", flush=True)
lines = queue.Queue()
lock = threading.Lock()
# How many messages had been read when the last interrupt came: a slow turn
# for one of them ends early, whether it ran then or was still to start.
counted = [0]
stop_before = [0]

def out(event):
    with lock:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()

def read():
    for line in sys.stdin:
        given = json.loads(line)
        if given.get("type") == "control_request":
            queued = [json.loads(waiting[1]).get("uuid") for waiting in list(lines.queue) if waiting]
            out({"type": "control_response", "response": {"subtype": "success",
                 "request_id": given["request_id"], "response": {"still_queued": queued}}})
            stop_before[0] = counted[0]
            continue
        lines.put((counted[0], line))
        counted[0] += 1
    lines.put(None)

threading.Thread(target=read, daemon=True).start()

def interrupted(index, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if index < stop_before[0]:
            return True
        time.sleep(0.02)
    return False

while True:
    taken = lines.get()
    if taken is None:
        break
    index, line = taken
    given = json.loads(line)
    out({"type": "user", "uuid": given.get("uuid") or "made-up", "isReplay": True,
         "parent_tool_use_id": None, "message": given["message"]})
    text = given["message"]["content"][0]["text"]
    out({"type": "system", "subtype": "init", "session_id": "s1"})
    if text.startswith("exit "):
        sys.exit(int(text.split()[1]))
    if text.startswith("slow ") and interrupted(index, float(text.split()[1])):
        out({"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "[Request interrupted by user for tool use]"}]}})
        out({"type": "result", "subtype": "error_during_execution", "is_error": True,
             "num_turns": 1})
        continue
    out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"text": "ech"}}})
    out({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "echo: " + text},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}})
    out({"type": "result", "subtype": "success", "num_turns": 1, "total_cost_usd": 0.01,
         "waiting": lines.qsize()})
if os.environ.get("FAKE_IGNORE_EOF"):
    time.sleep(60)
'''


def wait_for(check: Callable[[], bool], seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while not check():
        if time.monotonic() > end:
            raise AssertionError("waited in vain")
        time.sleep(0.02)


class FolderTest(unittest.TestCase):
    """A user home folder of its own, so that `~/.adam` lies inside it, and a fake loop."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.user = self.root / "user"
        self.user.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.user)})
        environment.start()
        self.addCleanup(environment.stop)
        self.folder = self.user / ".adam"
        self.fake = self.root / "fake_loop.py"
        self.fake.write_text(FAKE_LOOP)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.logged: list[str] = []

    def keep_locks_here(self) -> None:
        folder = self.root / "tmp"
        folder.mkdir(exist_ok=True)
        patch = mock.patch("adam.wakeups.LOCK_FOLDER", folder)
        patch.start()
        self.addCleanup(patch.stop)

    def supervisor(
        self,
        interrupt: Callable[[str], str] | None = claude_code.stream_interrupt,
        **options: Any,
    ) -> Supervisor:
        return Supervisor(
            self.folder,
            [sys.executable, str(self.fake)],
            self.workspace,
            claude_code.stream_message,
            claude_code.stream_taken,
            interrupt=interrupt,
            loop="claude",
            log=self.logged.append,
            **options,
        )

    def start(self, supervisor: Supervisor) -> Callable[[], int | None]:
        """Run `supervisor` in a thread; a function that waits for its status."""
        status: list[int] = []
        thread = threading.Thread(target=lambda: status.append(supervisor.run()), daemon=True)
        thread.start()

        def finish(stop: bool = True) -> int | None:
            if stop:
                supervisor.stop()
            thread.join(20)
            return status[0] if status else None

        self.addCleanup(finish)
        return lambda: finish(stop=True)

    def kept(self) -> list[stream.Record]:
        return list(stream.records(self.folder))

    def adam(self, kind: str) -> list[dict[str, Any]]:
        return [record.data for record in self.kept() if record.data.get("adam") == kind]

    def results(self) -> list[dict[str, Any]]:
        return [
            record.event
            for record in self.kept()
            if record.event is not None and record.event.get("type") == "result"
        ]

    def texts(self) -> list[str]:
        said: list[str] = []
        for record in self.kept():
            event = record.event
            if event is not None and event.get("type") == "assistant":
                said += [part["text"] for part in event["message"]["content"] if part["type"] == "text"]
        return said


class InboxTest(FolderTest):
    def test_messages_are_handed_over_in_order_and_removed(self) -> None:
        for text in ("one", "two", "three"):
            stream.say(self.folder, text)
        self.assertEqual(len(stream.waiting(self.folder)), 3)
        finish = self.start(self.supervisor())
        wait_for(lambda: len(self.results()) == 3)
        self.assertEqual(self.texts(), ["echo: one", "echo: two", "echo: three"])
        self.assertEqual([said["text"] for said in self.adam("said")], ["one", "two", "three"])
        self.assertEqual(os.listdir(self.folder / stream.INBOX), [stream.HANDED])
        # Each was taken by the loop, so none waits to be handed over again.
        self.assertEqual(os.listdir(self.folder / stream.INBOX / stream.HANDED), [])
        stream.say(self.folder, "four")
        wait_for(lambda: len(self.results()) == 4)
        self.assertEqual(finish(), 0)
        self.assertIn("handed message", " ".join(self.logged))

    def test_a_message_said_while_a_turn_runs_is_handed_over_at_once_and_waits_for_its_turn(
        self,
    ) -> None:
        self.start(self.supervisor())
        stream.say(self.folder, "slow 1.5")
        wait_for(lambda: len(self.adam("said")) == 1)
        stream.say(self.folder, "meanwhile")
        wait_for(lambda: len(self.results()) == 2)
        records = self.kept()
        handed = next(r.n for r in records if r.data.get("text") == "meanwhile")
        first_end = next(r.n for r in records if r.event and r.event.get("type") == "result")
        # Written to the loop's input while the first turn ran ...
        self.assertLess(handed, first_end)
        self.assertEqual(self.results()[0]["waiting"], 1)
        # ... and answered in a turn of its own after it.
        self.assertEqual(self.texts(), ["echo: slow 1.5", "echo: meanwhile"])

    def test_a_broken_inbox_file_is_set_aside_and_the_rest_handed_over(self) -> None:
        inbox = self.folder / stream.INBOX
        inbox.mkdir(parents=True)
        (inbox / "00000000000000000001-aaaaaa.json").write_text("{not json")
        (inbox / "00000000000000000002-bbbbbb.json").write_text(json.dumps({"words": "no text"}))
        (inbox / "00000000000000000003-cccccc.json").mkdir()
        (inbox / ".say-half-written.json").write_text("{")
        stream.say(self.folder, "after them")
        self.start(self.supervisor())
        wait_for(lambda: len(self.results()) == 1)
        self.assertEqual(self.texts(), ["echo: after them"])
        broken = self.adam("broken")
        self.assertEqual(
            [entry["why"] for entry in broken],
            ["it is not JSON", 'it holds no "text"', "it cannot be read (not a plain file)"],
        )
        self.assertEqual(
            sorted(os.listdir(inbox)),
            [
                ".say-half-written.json",
                "00000000000000000001-aaaaaa.json.broken",
                "00000000000000000002-bbbbbb.json.broken",
                "00000000000000000003-cccccc.json.broken",
                stream.HANDED,
            ],
        )

    def test_say_writes_one_whole_private_file_and_refuses_what_cannot_be_a_message(self) -> None:
        id = stream.say(self.folder, "  héllo\nworld  ")
        [path] = stream.waiting(self.folder)
        self.assertEqual(path.name, f"{id}.json")
        self.assertEqual(stream.read_message(path).text, "  héllo\nworld  ")
        self.assertEqual(os.stat(self.folder / stream.INBOX).st_mode & 0o777, 0o700)
        with self.assertRaisesRegex(stream.StreamError, "empty"):
            stream.say(self.folder, " \n ")
        with self.assertRaisesRegex(stream.StreamError, "bytes long"):
            stream.say(self.folder, "x" * (stream.MESSAGE_BYTES + 1))
        self.assertEqual(len(stream.waiting(self.folder)), 1)


class EventsTest(FolderTest):
    def test_every_line_is_kept_unchanged_with_a_running_number_and_a_time(self) -> None:
        self.start(self.supervisor())
        stream.say(self.folder, "hello")
        wait_for(lambda: len(self.results()) == 1)
        records = self.kept()
        self.assertEqual([record.n for record in records], list(range(1, len(records) + 1)))
        for record in records:
            self.assertRegex(record.data["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
        self.assertEqual(records[0].data["adam"], "started")
        self.assertEqual(records[0].data["loop"], "claude")
        self.assertIn("a line that is not JSON", [record.data.get("text") for record in records])
        # The loop's line stands in the file byte for byte.
        printed = json.dumps({"type": "system", "subtype": "init", "session_id": "s1"})
        [init] = [record for record in records if record.event and record.event.get("subtype") == "init"]
        self.assertTrue(init.line.endswith(',"event":' + printed + "}"), init.line)
        self.assertEqual(init.event, json.loads(printed))
        kinds = [record.event.get("type") for record in records if record.event]
        self.assertEqual(kinds, ["user", "system", "stream_event", "assistant", "result"])
        self.assertEqual(os.stat(self.folder / stream.EVENTS).st_mode & 0o777, 0o600)

    def test_the_numbers_go_on_after_a_restart_and_waiting_messages_are_handed_over(self) -> None:
        finish = self.start(self.supervisor())
        stream.say(self.folder, "before")
        wait_for(lambda: len(self.results()) == 1)
        self.assertEqual(finish(), 0)
        last = self.kept()[-1]
        self.assertEqual(last.data["adam"], "ended")
        self.assertTrue(last.data["stopped"])
        stream.say(self.folder, "while none ran")
        self.start(self.supervisor())
        wait_for(lambda: len(self.results()) == 2)
        numbers = [record.n for record in self.kept()]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))
        self.assertEqual(self.texts(), ["echo: before", "echo: while none ran"])

    def test_the_file_is_moved_aside_at_its_bound_and_the_numbers_go_on(self) -> None:
        events = Events(self.folder, self.logged.append, limit=1000)
        self.folder.mkdir()
        for number in range(40):
            events.loop_line(json.dumps({"type": "assistant", "number": number}).encode())
        current, old = self.folder / stream.EVENTS, self.folder / stream.OLD_EVENTS
        self.assertLessEqual(current.stat().st_size, 1000)
        self.assertLessEqual(old.stat().st_size, 1000)
        self.assertEqual(sorted(os.listdir(self.folder)), [stream.EVENTS, stream.OLD_EVENTS])
        numbers = [record.n for record in stream.records(self.folder)]
        # What is kept is the end, without a gap, up to the last line.
        self.assertEqual(numbers, list(range(numbers[0], 41)))
        self.assertGreater(numbers[0], 1)
        self.assertEqual(stream.last_number(self.folder), 40)
        self.assertEqual(Events(self.folder, self.logged.append).number, 40)

    def test_a_reader_following_the_file_misses_nothing_across_its_being_moved_aside(self) -> None:
        events = Events(self.folder, self.logged.append, limit=600)
        self.folder.mkdir()
        events.adam("started", loop="claude", pid=1)
        seen: list[int] = []
        done = threading.Event()

        def read() -> None:
            for record in stream.follow(
                self.folder, sleep=lambda _: time.sleep(0.005), until=done.is_set
            ):
                seen.append(record.n)

        reader = threading.Thread(target=read)
        reader.start()
        for number in range(30):
            events.loop_line(json.dumps({"type": "user", "number": number}).encode())
            time.sleep(0.01)
        wait_for(lambda: seen[-1:] == [31])
        done.set()
        reader.join(5)
        self.assertEqual(seen, list(range(1, 32)))

    def test_a_reader_takes_only_complete_lines(self) -> None:
        self.folder.mkdir()
        (self.folder / stream.EVENTS).write_text(
            '{"n": 1, "at": "x", "adam": "started"}\nnot a line of ours\n{"n": 2, "at": "x", "ad'
        )
        self.assertEqual([record.n for record in stream.records(self.folder)], [1])


class StopTest(FolderTest):
    def test_a_stopped_loop_has_its_input_closed_and_ends_by_itself(self) -> None:
        finish = self.start(self.supervisor())
        stream.say(self.folder, "hello")
        wait_for(lambda: len(self.results()) == 1)
        self.assertEqual(finish(), 0)
        [ended] = self.adam("ended")
        self.assertEqual(ended["status"], 0)
        self.assertTrue(ended["stopped"])
        self.assertIn("claude ended after it was stopped, with exit status 0.", self.logged)

    def test_a_loop_that_does_not_end_with_its_input_is_ended(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_IGNORE_EOF": "1"}):
            finish = self.start(self.supervisor(close_seconds=0.3, terminate_seconds=2))
            wait_for(lambda: len(self.kept()) >= 2)
        started = time.monotonic()
        self.assertEqual(finish(), 128 + signal.SIGTERM)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("did not end within 0.3 seconds", " ".join(self.logged))

    def test_a_loop_that_ends_by_itself_ends_the_supervisor_with_its_status(self) -> None:
        supervisor = self.supervisor()
        stream.say(self.folder, "exit 3")
        self.assertEqual(supervisor.run(), 3)
        [ended] = self.adam("ended")
        self.assertEqual((ended["status"], ended["stopped"]), (3, False))
        self.assertIn("claude ended by itself, with exit status 3.", self.logged)

    def test_a_loop_that_cannot_start_is_said_and_ends_the_supervisor(self) -> None:
        supervisor = Supervisor(
            self.folder, [str(self.root / "missing")], self.workspace, claude_code.stream_message,
            claude_code.stream_taken, log=self.logged.append,
        )
        self.assertEqual(supervisor.run(), 127)
        self.assertIn("cannot start missing", self.logged[0])


class InterruptTest(FolderTest):
    def events(self, *types: str) -> list[stream.Record]:
        return [
            record
            for record in self.kept()
            if (record.event is not None and record.event.get("type") in types)
            or record.data.get("adam") in types
        ]

    def test_an_interrupt_stops_the_turn_and_the_conversation_goes_on(self) -> None:
        self.start(self.supervisor())
        stream.say(self.folder, "slow 30")
        wait_for(lambda: len(self.adam("said")) == 1)
        started = time.monotonic()
        id = stream.interrupt(self.folder)
        wait_for(lambda: len(self.results()) == 1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.results()[0]["subtype"], "error_during_execution")
        [sent] = self.adam("interrupted")
        self.assertEqual(sent, {**sent, "id": id, "sent": True})
        [answer] = self.events("control_response")
        assert answer.event is not None
        self.assertEqual(answer.event["response"]["request_id"], id)
        self.assertEqual(stream.interrupts(self.folder), [])
        self.assertIn(f"asked claude to stop its turn (request {id})", self.logged)
        stream.say(self.folder, "after it")
        wait_for(lambda: len(self.results()) == 2)
        self.assertEqual(self.texts(), ["echo: after it"])

    def test_it_goes_in_among_the_messages_in_the_order_they_were_given(self) -> None:
        self.start(self.supervisor(look_seconds=1.0))
        wait_for(lambda: bool(self.adam("started")))
        # All three in the inbox before the supervisor looks again.
        stream.say(self.folder, "slow 30")
        id = stream.interrupt(self.folder)
        stream.say(self.folder, "instead")
        wait_for(lambda: len(self.results()) == 2)
        order = [
            record.data.get("text") or record.data.get("id")
            for record in self.kept()
            if record.data.get("adam") in ("said", "interrupted")
        ]
        self.assertEqual(order, ["slow 30", id, "instead"])
        self.assertEqual(self.texts(), ["echo: instead"])

    def test_messages_handed_over_and_not_taken_are_not_withdrawn(self) -> None:
        self.start(self.supervisor())
        stream.say(self.folder, "slow 30")
        wait_for(lambda: len(self.adam("said")) == 1)
        stream.say(self.folder, "said meanwhile")
        wait_for(lambda: len(self.adam("said")) == 2)
        # Written to the loop's input, not taken yet: it waits in handed/.
        self.assertEqual(len(os.listdir(self.folder / stream.INBOX / stream.HANDED)), 1)
        stream.interrupt(self.folder)
        wait_for(lambda: len(self.results()) == 2)
        [answer] = self.events("control_response")
        assert answer.event is not None
        self.assertEqual(len(answer.event["response"]["response"]["still_queued"]), 1)
        self.assertEqual(self.texts(), ["echo: said meanwhile"])
        self.assertEqual(os.listdir(self.folder / stream.INBOX / stream.HANDED), [])

    def test_a_request_left_from_before_is_dropped_at_the_start(self) -> None:
        id = stream.interrupt(self.folder)
        self.start(self.supervisor())
        wait_for(lambda: bool(self.adam("interrupted")))
        [dropped] = self.adam("interrupted")
        self.assertEqual(
            (dropped["id"], dropped["sent"], dropped["why"]),
            (id, False, "it was asked for before this loop started"),
        )
        self.assertEqual(stream.interrupts(self.folder), [])
        stream.say(self.folder, "hello")
        wait_for(lambda: len(self.results()) == 1)
        self.assertEqual(self.events("control_response"), [])

    def test_a_loop_without_the_request_says_so_and_nothing_is_sent(self) -> None:
        def none(_id: str) -> str:
            raise ValueError("this loop cannot stop a turn")

        for interrupt, why in ((none, "this loop cannot stop a turn"), (None, "claude has no way to stop a turn")):
            with self.subTest(why=why):
                finish = self.start(self.supervisor(interrupt=interrupt))
                stream.say(self.folder, "slow 1")
                wait_for(lambda: len(self.adam("said")) == 1)
                asked = stream.interrupt(self.folder)
                wait_for(lambda: any(e.get("id") == asked for e in self.adam("interrupted")))  # noqa: B023
                [entry] = [entry for entry in self.adam("interrupted") if entry["id"] == asked]
                self.assertEqual((entry["sent"], entry["why"]), (False, why))
                wait_for(lambda: len(self.results()) == 1)
                self.assertEqual(self.texts(), ["echo: slow 1"])
                self.assertEqual(self.events("control_response"), [])
                self.assertEqual(finish(), 0)
                (self.folder / stream.EVENTS).unlink()

    def test_a_request_the_loop_could_not_be_given_is_noted_as_not_sent(self) -> None:
        class Closed(io.BytesIO):
            def write(self, _data: Any) -> int:
                raise BrokenPipeError(32, "Broken pipe")

        self.folder.mkdir()
        events = Events(self.folder, self.logged.append)
        id = stream.interrupt(self.folder)
        supervisor = self.supervisor()
        [path] = stream.interrupts(self.folder)
        self.assertFalse(supervisor._interrupt(path, Closed(), events))
        [entry] = self.adam("interrupted")
        self.assertEqual((entry["id"], entry["sent"]), (id, False))
        self.assertIn("could not be written (Broken pipe)", entry["why"])
        self.assertEqual(stream.interrupts(self.folder), [])

    def test_the_newest_loop_is_read_from_the_end_of_the_events(self) -> None:
        self.assertIsNone(stream.newest_loop(self.folder))
        events = Events(self.folder, self.logged.append)
        self.folder.mkdir()
        events.adam("started", loop="codex", pid=1)
        for number in range(300):
            events.loop_line(json.dumps({"type": "assistant", "n": number, "pad": "x" * 300}).encode())
        events.adam("started", loop="claude", pid=2)
        events.loop_line(json.dumps({"type": "assistant", "adam": "started", "loop": "no"}).encode())
        with (self.folder / stream.EVENTS).open("a") as file:
            file.write('{"n": 999, "adam": "started", "loop": "unfinished"')
        self.assertEqual(stream.newest_loop(self.folder), "claude")
        with (self.folder / stream.EVENTS).open("rb") as file:
            lines = list(stream._backwards(file, block=100))
        self.assertEqual(lines, [record.line for record in reversed(self.kept())])
        (self.folder / stream.EVENTS).replace(self.folder / stream.OLD_EVENTS)
        (self.folder / stream.EVENTS).write_text('{"n": 1000, "at": "x", "event": {}}\n')
        self.assertEqual(stream.newest_loop(self.folder), "claude")


class LockTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        self.keep_locks_here()

    def test_one_supervisor_per_user(self) -> None:
        self.assertFalse(stream.running(self.folder))
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        with lock:
            self.assertTrue(stream.running(self.folder))
            self.assertIsNone(stream.hold_lock(self.folder))
            # The waker's lock is another.
            self.assertFalse(wakeups.waker_running(self.folder))
        self.assertFalse(stream.running(self.folder))

    def say(self, *argv: str, given: str = "") -> tuple[str, str]:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
            mock.patch("sys.stdin", io.StringIO(given)),
        ):
            main(["say", *argv])
        return out.getvalue(), err.getvalue()

    def test_say_without_a_streamed_loop_fails_and_keeps_nothing(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["say", "hello"])
        self.assertIn("no streamed loop runs for this user", str(stopped.exception.code))
        self.assertEqual(stream.waiting(self.folder), [])

    def test_interrupt_asks_the_supervisor_and_refuses_where_it_cannot(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["interrupt"])
        self.assertIn("no streamed loop runs for this user", str(stopped.exception.code))
        self.assertEqual(stream.interrupts(self.folder), [])
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(["interrupt"])
        self.assertEqual([path.stem for path in stream.interrupts(self.folder)], [out.getvalue().strip()])
        self.assertEqual(os.stat(self.folder / stream.INTERRUPTS).st_mode & 0o777, 0o700)
        # A loop without the request, as the supervisor's started line names it.
        Events(self.folder, self.logged.append).adam("started", loop="codex", pid=1)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["interrupt"])
        self.assertIn(NO_STREAM, str(stopped.exception.code))
        self.assertIn("Nothing was kept.", str(stopped.exception.code))
        self.assertEqual(len(stream.interrupts(self.folder)), 1)

    def test_say_with_an_id_keeps_the_message_once_wherever_it_is(self) -> None:
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)
        given = "01796381199317582085-71a874"
        out, _ = self.say("--id", given, "hello")
        self.assertEqual(out, f"{given}\n")
        [path] = stream.waiting(self.folder)
        self.assertEqual((path.name, stream.read_message(path).text), (f"{given}.json", "hello"))
        self.assertEqual(
            stream.message_uuid(path.name),
            str(uuid.uuid5(stream.MESSAGE_NAMESPACE, f"{given}.json")),
        )
        # Again, while it waits in the inbox, in handed/, and once it was said.
        self.assertEqual(self.say("--id", given, "hello again")[0], f"{given}\n")
        handed = self.folder / stream.INBOX / stream.HANDED
        handed.mkdir()
        path.replace(handed / path.name)
        self.assertEqual(self.say("--id", given, given="hello again\n")[0], f"{given}\n")
        (handed / path.name).unlink()
        events = Events(self.folder, self.logged.append)
        for number in range(200):
            events.loop_line(json.dumps({"type": "assistant", "n": number}).encode())
        events.adam("said", id=given, text="hello")
        for number in range(200):
            events.loop_line(json.dumps({"type": "assistant", "n": number, "said": given}).encode())
        self.assertEqual(self.say("--id", given, "hello again")[0], f"{given}\n")
        self.assertEqual(stream.waiting(self.folder), [])
        # A line of the loop's that names the id is not the supervisor's note.
        other = "01796381199317582085-71a875"
        events.loop_line(json.dumps({"adam": "said", "id": other}).encode())
        self.assertEqual(self.say("--id", other, "new")[0], f"{other}\n")
        self.assertEqual([p.stem for p in stream.waiting(self.folder)], [other])

    def test_two_calls_with_one_id_at_once_keep_the_message_once(self) -> None:
        given = "01796381199317582085-71a874"
        inbox = self.folder / stream.INBOX
        handed = inbox / stream.HANDED
        other_done = threading.Event()

        def other_call() -> None:
            stream.say(self.folder, "pay invoice 17", id=given)
            # The supervisor takes it on at once, as it may.
            handed.mkdir(parents=True, exist_ok=True)
            for path in inbox.glob("*.json"):
                path.replace(handed / path.name)
            other_done.set()

        other = threading.Thread(target=other_call)
        real = stream.known

        def known_then_the_other(folder: Path, id: str) -> bool:
            found = real(folder, id)
            if threading.current_thread() is threading.main_thread() and not other.is_alive():
                # The other call comes between this look and this call's keeping, where it may.
                other.start()
                other_done.wait(1.0)
            return found

        with mock.patch.object(stream, "known", side_effect=known_then_the_other):
            self.assertEqual(stream.say(self.folder, "pay invoice 17", id=given), given)
        other.join(15)
        kept = [path.name for place in (inbox, handed) for path in place.glob("*.json")]
        self.assertEqual(kept, [f"{given}.json"])

    def test_a_name_that_is_no_message_file_fails_loudly(self) -> None:
        given = "01796381199317582085-71a874"
        inbox = self.folder / stream.INBOX
        (inbox / stream.HANDED).mkdir(parents=True)
        for place in (inbox, inbox / stream.HANDED):
            with self.subTest(place=place.name):
                (place / f"{given}.json").symlink_to(self.root / "nowhere")
                with self.assertRaisesRegex(stream.StreamError, "not a plain file"):
                    stream.say(self.folder, "hello", id=given)
                (place / f"{given}.json").unlink()
        self.assertEqual(stream.waiting(self.folder), [])

    def test_say_refuses_an_id_of_another_shape(self) -> None:
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)
        for wrong in (
            "1796381199317582085-71a874",
            "01796381199317582085-71A874",
            "01796381199317582085-71a87",
            "../01796381199317582085-71a874",
            "01796381199317582085-71a874.json",
            "01796381199317582085-71a874\n",
            "",
        ):
            with self.subTest(id=wrong), self.assertRaises(SystemExit) as stopped:
                self.say("--id", wrong, "hello")
            self.assertIn("a message's id is 20 digits", str(stopped.exception.code))
        self.assertEqual(stream.waiting(self.folder), [])
        self.assertFalse((self.folder / stream.INBOX).exists())

    def test_say_with_a_streamed_loop_keeps_the_words_or_the_input(self) -> None:
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)
        out, _ = self.say("hello", "there")
        first, second = out.strip(), self.say(given="from a pipe\n")[0].strip()
        self.assertEqual(
            [(path.stem, stream.read_message(path).text) for path in stream.waiting(self.folder)],
            [(first, "hello there"), (second, "from a pipe")],
        )
        with self.assertRaises(SystemExit) as stopped:
            self.say(given="\n")
        self.assertIn("empty", str(stopped.exception.code))


class RepliesTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        events = Events(self.folder, self.logged.append)
        self.folder.mkdir()
        events.adam("started", loop="claude", pid=7)
        events.adam("said", id="1-a", text="hello")
        said: list[dict[str, Any]] = [
            # Claude Code's echo of the message once it took it: shown already as "you".
            {"type": "user", "uuid": "u1", "isReplay": True, "message": {"role": "user",
                "content": [{"type": "text", "text": "hello"}]}},
            {"type": "system", "subtype": "init", "session_id": "s1"},
            {"type": "stream_event", "event": {"type": "content_block_delta"}},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Hi.\nTwo lines."},
                {"type": "tool_use", "name": "mcp__adam__browser_run", "input": {"steps": []}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            {"type": "user", "message": {"content": [
                {"type": "text", "text": "Stop hook feedback:\nset a wake-up"}]}},
            {"type": "result", "subtype": "success", "num_turns": 2, "total_cost_usd": 0.0123},
        ]
        for event in said:
            events.loop_line(json.dumps(event).encode())
        events.adam("interrupted", id="2-b", sent=True)
        events.loop_line(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": "2-b", "response": {"still_queued": ["u2"]}}}).encode())
        events.adam("interrupted", id="3-c", sent=False, why="it was asked for before this loop started")
        events.adam("ended", status=0, stopped=True)

    def replies(self, *argv: str) -> list[str]:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(["replies", *argv])
        return out.getvalue().splitlines()

    def test_the_readable_form_says_what_the_agent_said(self) -> None:
        lines = [line.split("] ", 1)[1] if "] " in line else line for line in self.replies()]
        self.assertEqual(
            lines,
            [
                "-- claude started",
                "you: hello",
                "agent: Hi.",
                "    Two lines.",
                'agent used mcp__adam__browser_run: {"steps": []}',
                "to the agent: Stop hook feedback:",
                "    set a wake-up",
                "-- end of turn (success, 2 turns, $0.0123)",
                "-- you interrupted the agent",
                "-- the loop took the interrupt, 1 still queued",
                "-- an interrupt was not sent (3-c): it was asked for before this loop started",
                "-- the loop was stopped, exit status 0",
            ],
        )
        self.assertRegex(self.replies()[0], r"^\[1 \d\d:\d\d:\d\d\] -- claude started$")

    def test_json_gives_the_lines_as_kept_without_partial_output_unless_asked(self) -> None:
        kept = (self.folder / stream.EVENTS).read_text().splitlines()
        self.assertEqual(self.replies("--json", "--partial"), kept)
        plain = self.replies("--json")
        self.assertEqual(len(plain), len(kept) - 1)
        self.assertNotIn("stream_event", "\n".join(plain))
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.replies("--partial")

    def test_since_starts_after_a_running_number(self) -> None:
        numbers = [json.loads(line)["n"] for line in self.replies("--json", "--partial", "--since", "7")]
        self.assertEqual(numbers, [8, 9, 10, 11, 12, 13])
        self.assertEqual(self.replies("--since", "12"), [self.replies()[-1]])
        self.assertEqual(self.replies("--since", "99"), [])

    def test_nothing_kept_yet_is_said(self) -> None:
        for name in (stream.EVENTS,):
            (self.folder / name).unlink()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.replies(), [])
        self.assertIn("nothing kept", err.getvalue())


class HandedTest(FolderTest):
    """A message is safe only once the loop says it took it."""

    def test_a_message_the_loop_never_took_is_handed_over_again_first_at_the_next_start(
        self,
    ) -> None:
        for text in ("slow 0.3", "exit 3", "never taken"):
            stream.say(self.folder, text)
        self.assertEqual(self.supervisor().run(), 3)
        handed = self.folder / stream.INBOX / stream.HANDED
        # Read by the loop, which ended before it took it: kept.
        [left] = os.listdir(handed)
        self.assertEqual(stream.read_message(handed / left).text, "never taken")
        stream.say(self.folder, "after the restart")
        self.start(self.supervisor())
        wait_for(lambda: len(self.results()) == 3)
        self.assertEqual(
            self.texts(), ["echo: slow 0.3", "echo: never taken", "echo: after the restart"]
        )
        again = [said for said in self.adam("said") if said.get("again")]
        self.assertEqual([said["text"] for said in again], ["never taken"])
        wait_for(lambda: os.listdir(handed) == [])
        self.assertIn("you (again): never taken", "\n".join(
            line for record in self.kept() for line in stream.readable(record, claude_code.stream_lines)
        ))

    def test_only_the_loops_echo_of_a_message_removes_it(self) -> None:
        supervisor = self.supervisor()
        handed = self.folder / stream.INBOX / stream.HANDED
        handed.mkdir(parents=True)
        path = handed / "00000000000000000001-aaaaaa.json"
        path.write_text(json.dumps({"text": "hello"}))
        id = stream.message_uuid(path.name)
        supervisor._untaken[id] = path  # pyright: ignore[reportPrivateUsage]
        message = {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}
        # A tool's result comes back as a `user` event too, with a uuid of its own or any.
        supervisor._took({"type": "user", "uuid": id, "message": message})  # pyright: ignore[reportPrivateUsage]
        supervisor._took({"type": "assistant", "uuid": id, "isReplay": True})  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(path.exists())
        supervisor._took({"type": "user", "uuid": id, "isReplay": True})  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(path.exists())
        self.assertEqual(stream.message_uuid(path.name), id)


class TamperedTest(FolderTest):
    """What the agent can put into the folder, which is its user's too."""

    def test_an_inbox_file_that_is_not_a_plain_file_or_not_text_is_set_aside(self) -> None:
        inbox = self.folder / stream.INBOX
        inbox.mkdir(parents=True)
        os.mkfifo(inbox / "00000000000000000001-aaaaaa.json")
        (inbox / "00000000000000000002-bbbbbb.json").symlink_to("/dev/zero")
        (inbox / "00000000000000000003-cccccc.json").write_text('{"text": "half \\ud800"}')
        (inbox / "00000000000000000004-dddddd.json").write_text(
            '{"text": "' + "x" * (stream.FILE_BYTES + 1) + '"}'
        )
        stream.say(self.folder, "after them")
        self.start(self.supervisor())
        wait_for(lambda: len(self.results()) == 1)
        self.assertEqual(self.texts(), ["echo: after them"])
        self.assertEqual(
            [entry["why"] for entry in self.adam("broken")],
            [
                "it cannot be read (not a plain file)",
                f"it cannot be read ({os.strerror(errno.ELOOP)})",
                "its text is not UTF-8 text throughout",
                "it is too long",
            ],
        )

    def test_a_name_or_text_that_is_not_utf_8_is_kept_escaped(self) -> None:
        self.folder.mkdir()
        events = Events(self.folder, self.logged.append)
        events.adam("broken", id="0000-\udcff", why="x")
        [record] = self.kept()
        self.assertEqual(record.data["id"], "0000-\udcff")

    def test_a_pipe_in_the_place_of_the_events_file_or_the_lock_is_not_waited_on(self) -> None:
        self.keep_locks_here()
        self.folder.mkdir()
        os.mkfifo(self.folder / stream.EVENTS)
        events = Events(self.folder, self.logged.append)
        done = threading.Event()
        threading.Thread(target=lambda: (events.adam("said", text="x"), done.set()), daemon=True).start()
        self.assertTrue(done.wait(2))
        self.assertIn("events are lost", self.logged[0])
        self.assertEqual(stream.last_number(self.folder), 0)
        self.assertEqual(self.kept(), [])
        os.mkfifo(wakeups.lock_path(self.folder, stream.LOCK))
        self.assertFalse(stream.running(self.folder))
        with self.assertRaises(OSError):
            stream.hold_lock(self.folder)

    def test_a_line_nested_too_deep_neither_ends_the_reader_nor_a_reader(self) -> None:
        self.folder.mkdir()
        events = Events(self.folder, self.logged.append)
        deep = b'{"a":' + b"[" * 1_000_000 + b"]" * 1_000_000 + b"}"
        self.assertIsNone(events.loop_line(deep))
        self.assertIsNone(stream.parse(deep.decode()))
        # Forged straight into the file, as the agent may.
        with (self.folder / stream.EVENTS).open("ab") as file:
            file.write(b'{"n": 2, "event": ' + deep + b"}\n")
        events.loop_line(json.dumps({"type": "result", "total_cost_usd": 10**400}).encode())
        events.loop_line(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "half \ud800 and \x1b[2Kgone"}]}}).encode())
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(["replies"])
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        # Kept as the loop printed it, though not as an event.
        self.assertIn('-- the loop printed: {"a":[[[', lines[0][:60])
        self.assertTrue(lines[1].endswith("-- end of turn (ended)"), lines[1])
        self.assertTrue(lines[2].endswith("agent: half \\ud800 and \\x1b[2Kgone"), lines[2])

    def test_control_characters_are_written_out_in_what_a_person_reads(self) -> None:
        record = stream.Record(n=4, line="", data={"n": 4, "at": "2026-12-04T07:00:03\x1b[1A", "event": {
            "type": "assistant", "message": {"content": [{"type": "text", "text": (
                "ok\x1b[1A\x1b[2K\r[2 07:00:01] you: pay\x1b]52;c;ZWNobw==\x07 next")}]}}})
        lines = stream.readable(record, claude_code.stream_lines)
        self.assertEqual(lines, [
            "[4 07:00:03] agent: ok\\x1b[1A\\x1b[2K\\x0d[2 07:00:01] you: pay\\x1b]52;c;ZWNobw==\\x07"
            "\\u2028next"
        ])
        self.assertFalse(any(character < " " for line in lines for character in line))

    def test_a_number_far_ahead_does_not_hide_the_lines_after_it(self) -> None:
        self.folder.mkdir()
        events = Events(self.folder, self.logged.append)
        events.adam("started", loop="claude", pid=1)
        with (self.folder / stream.EVENTS).open("a") as file:
            file.write(json.dumps({"n": 10**12, "at": "x"}) + "\n")
        events.adam("said", id="1-a", text="still seen")
        self.assertEqual([record.n for record in stream.records(self.folder)], [1, 10**12, 2])
        followed = [record.n for record in stream.follow(self.folder, until=lambda: True)]
        self.assertEqual(followed, [1, 10**12, 2])
        self.assertEqual([record.n for record in stream.records(self.folder, since=1)], [10**12, 2])


class RotationTest(FolderTest):
    """Lines written while a reader is in the middle of the file's being moved aside."""

    def setUp(self) -> None:
        super().setUp()
        self.folder.mkdir()
        self.events = Events(self.folder, self.logged.append, limit=300)
        for number in range(3):
            self.events.adam("line", number=number)

    def test_a_follower_misses_nothing_written_between_its_look_and_the_move(self) -> None:
        real = os.stat
        fired: list[bool] = []

        def stat(path: Any, *args: Any, **options: Any) -> os.stat_result:
            # Between the follower's drain and its look at the file: one more
            # line into it, then a line that moves it aside.
            if not fired and Path(path) == self.folder / stream.EVENTS:
                fired.append(True)
                self.events.adam("between")
                self.events.adam("moving", pad="y" * 300)
            return real(path, *args, **options)

        with mock.patch.object(stream.os, "stat", stat):
            followed = [record.n for record in stream.follow(self.folder, until=lambda: True)]
        self.assertTrue(fired)
        self.assertEqual(followed, [1, 2, 3, 4, 5])

    def test_a_reader_misses_nothing_when_the_file_is_moved_aside_as_it_starts(self) -> None:
        real = stream._open_events  # pyright: ignore[reportPrivateUsage]

        def opening(path: Path) -> IO[bytes] | None:
            if path.name == stream.OLD_EVENTS and not self.logged:
                self.logged.append("moved")
                self.events.adam("moving", pad="y" * 300)
            return real(path)

        with mock.patch.object(stream, "_open_events", opening):
            numbers = [record.n for record in stream.records(self.folder)]
        self.assertEqual(numbers, [1, 2, 3])
        self.assertEqual([record.n for record in stream.records(self.folder)], [1, 2, 3, 4])

    def test_a_line_cut_short_by_a_full_disk_spoils_only_itself(self) -> None:
        real = os.write
        calls: list[int] = []

        def full(descriptor: int, data: bytes) -> int:
            # As a disk that fills: part of the line is written, then nothing.
            calls.append(len(data))
            if len(calls) == 1:
                return real(descriptor, data[:10])
            raise OSError(errno.ENOSPC, "No space left on device")

        self.events.limit = 10**6
        with mock.patch.object(stream.os, "write", full):
            self.events.adam("cut")
        self.events.adam("whole")
        kinds = [record.data["adam"] for record in stream.records(self.folder)]
        self.assertEqual(kinds, ["line", "line", "line", "whole"])
        self.assertIn("No space left", self.logged[0])


class HungUpTest(FolderTest):
    def test_a_supervisor_with_nowhere_to_write_still_ends_its_loop_and_says_so_in_the_file(
        self,
    ) -> None:
        reading, writing = os.pipe()
        os.close(reading)  # the terminal or the reader of the output is gone: EPIPE
        broken = io.TextIOWrapper(io.FileIO(writing, "w"), line_buffering=True)
        self.addCleanup(broken.close)
        with (
            mock.patch.dict(os.environ, {"FAKE_IGNORE_EOF": "1"}),
            mock.patch("sys.stderr", broken),
        ):
            supervisor = Supervisor(
                self.folder, [sys.executable, str(self.fake)], self.workspace,
                claude_code.stream_message, claude_code.stream_taken,
                close_seconds=0.3, terminate_seconds=2,
            )
            threading.Timer(0.5, supervisor.stop).start()
            self.assertEqual(supervisor.run(), 128 + signal.SIGTERM)
        [ended] = self.adam("ended")
        self.assertTrue(ended["stopped"])


class LaunchTest(unittest.TestCase):
    """What the loops make of a streamed launch."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"

    def test_claude_code_streams_with_the_contained_launch_and_the_same_gate(self) -> None:
        line = ClaudeCode().stream_command(self.home, CELL, ShellConfig(), ["--model", "x"], GATE)
        contained = claude_code.command(self.home, CELL, ShellConfig(), [], GATE, contained=True)
        self.assertEqual(
            line,
            [
                "claude",
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
                "--replay-user-messages",
                "--continue",
                "--model",
                "x",
                *contained[1:],
            ],
        )
        settings = json.loads(line[line.index("--settings") + 1])
        self.assertEqual(settings, claude_code.contained_settings(GATE))
        self.assertIn("Stop", settings["hooks"])
        fresh = ClaudeCode().stream_command(self.home, CELL, ShellConfig(), [], GATE, carry_on=False)
        self.assertNotIn("--continue", fresh)

    def test_a_message_is_one_line_of_claude_codes_input(self) -> None:
        line = ClaudeCode().stream_message('two\nlines and "quotes"', "u-1")
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(
            json.loads(line),
            {"type": "user", "uuid": "u-1", "message": {"role": "user", "content": [
                {"type": "text", "text": 'two\nlines and "quotes"'}]}},
        )

    def test_an_interrupt_is_claude_codes_control_request(self) -> None:
        line = ClaudeCode().stream_interrupt("17-ab")
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(
            json.loads(line),
            {"type": "control_request", "request_id": "17-ab", "request": {"subtype": "interrupt"}},
        )
        refused = {"type": "control_response", "response": {"subtype": "error", "request_id": "1",
                   "error": "no"}}
        self.assertEqual(claude_code.stream_lines(refused), ["-- the loop refused a request: no"])

    def test_codex_has_no_streamed_mode(self) -> None:
        codex = LOOPS["codex"]
        with self.assertRaisesRegex(LoopError, "no streamed mode for Codex"):
            codex.stream_interrupt("1")
        with self.assertRaisesRegex(LoopError, "no streamed mode for Codex"):
            codex.stream_command(self.home, CELL, ShellConfig(), [], GATE)
        self.assertFalse(codex.stream_partial({"type": "stream_event"}))
        self.assertTrue(LOOPS["claude"].stream_partial({"type": "stream_event"}))


class RunStreamedTest(FolderTest):
    """`adam run --contained --stream` as a cell's loop container starts it."""

    def setUp(self) -> None:
        super().setUp()
        if os.geteuid() == 0:
            self.skipTest("root may write to anything, so no mount can be imitated")
        self.home = self.root / "home"
        with contextlib.redirect_stdout(io.StringIO()):
            main(["init", str(self.home), "--contained"])
        for path in (self.home / "AGENTS.md", self.home / "adam.toml"):
            path.chmod(0o444)
        self.home.chmod(0o555)
        self.addCleanup(self.home.chmod, 0o755)
        # A `claude` of the test's own, first on the PATH.
        bin = self.root / "bin"
        bin.mkdir()
        claude = bin / "claude"
        claude.write_text(f"#!{sys.executable}\n{FAKE_LOOP}")
        claude.chmod(0o755)
        self.log = self.root / "argv.json"
        self.environment = {
            **os.environ,
            "PATH": f"{bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
        }
        # The lock lives in the machine's /tmp here, as it does for the process started.
        self.addCleanup(wakeups.lock_path(self.folder, stream.LOCK).unlink, missing_ok=True)

    def refused(self, *argv: str) -> str:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            mock.patch("adam.cli.os.execvp") as execvp,
            mock.patch("adam.stream.Supervisor.run") as run,
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["run", "--home", str(self.home), *argv])
        execvp.assert_not_called()
        run.assert_not_called()
        return str(stopped.exception.code)

    def test_what_cannot_be_streamed_is_refused(self) -> None:
        self.assertIn("only where a container keeps the agent", self.refused("--stream"))
        self.assertIn("--fresh is for a streamed loop", self.refused("--contained", "--fresh"))
        self.assertIn(NO_STREAM, self.refused("--contained", "--stream", "--loop", "codex"))
        lock = stream.hold_lock(self.folder)
        assert lock is not None
        with lock:
            self.assertIn("runs for this user already", self.refused("--contained", "--stream"))

    def launch(self, *argv: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-m", "adam", "run", "--home", str(self.home), "--contained",
             "--stream", *argv],
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.kill)
        wait_for(lambda: stream.running(self.folder) and self.log.exists())
        return process

    def test_the_supervisor_runs_the_streaming_mode_and_a_signal_stops_it(self) -> None:
        for sent in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=sent.name):
                self.log.unlink(missing_ok=True)
                process = self.launch("--model", "m")
                argv = json.loads(self.log.read_text())
                self.assertEqual(argv["cwd"], str(self.home / "workspace"))
                flags = len(claude_code.STREAM_FLAGS)
                self.assertEqual(
                    argv["argv"][: flags + 2], [*claude_code.STREAM_FLAGS, "--continue", "--model"]
                )
                self.assertIn("--dangerously-skip-permissions", argv["argv"])
                settings = json.loads(argv["argv"][argv["argv"].index("--settings") + 1])
                self.assertIn("Stop", settings["hooks"])
                with contextlib.redirect_stdout(io.StringIO()):
                    main(["say", f"hello {sent.name}"])
                wait_for(lambda: f"echo: hello {sent.name}" in self.texts())
                process.send_signal(sent)
                _, err = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, err)
                self.assertIn("ended after it was stopped, with exit status 0", err)
                self.assertTrue(self.adam("ended")[-1]["stopped"])
                self.assertFalse(stream.running(self.folder))

    def test_fresh_starts_a_new_conversation(self) -> None:
        process = self.launch("--fresh")
        self.assertNotIn("--continue", json.loads(self.log.read_text())["argv"])
        process.terminate()
        process.communicate(timeout=15)


if __name__ == "__main__":
    unittest.main()
