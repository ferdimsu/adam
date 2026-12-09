"""Wake-ups the agent sets with `adam wake`, and the waker that hands them to its loop."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from adam import wakeups
from adam.cli import main
from adam.wakeups import (
    FILE,
    LOG,
    LOOK_SECONDS,
    MOST,
    NOT_YET_MOST_SECONDS,
    RETRY_MOST_SECONDS,
    RETRY_SECONDS,
    NotYet,
    WakeError,
    Waker,
    Wakeup,
    WakeupError,
)

NOW = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)


def keep_locks_in(test: unittest.TestCase, folder: Path) -> Path:
    """Keep the wake-ups' locks in `folder` for the test, not in the machine's `/tmp`."""
    folder.mkdir(parents=True, exist_ok=True)
    patch = mock.patch("adam.wakeups.LOCK_FOLDER", folder)
    patch.start()
    test.addCleanup(patch.stop)
    return folder


class FolderTest(unittest.TestCase):
    """A test with a user home folder of its own, so that `~/.adam` lies inside it."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.user = Path(directory.name).resolve()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.user)})
        environment.start()
        self.addCleanup(environment.stop)
        self.folder = self.user / ".adam"
        self.locks = keep_locks_in(self, self.user / "tmp")

    def adam(self, *argv: str) -> tuple[str, str]:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            main(["wake", *argv])
        return out.getvalue(), err.getvalue()

    def refused(self, *argv: str) -> str:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["wake", *argv])
        return str(stopped.exception.code)

    def held(self) -> None:
        """Hold the folder as a running waker would."""
        lock = wakeups.hold(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)


class SetTest(FolderTest):
    def test_the_agent_sets_a_wakeup_and_sees_it_listed(self) -> None:
        self.held()
        out, err = self.adam("--in", "45m", "check for replies to the outreach")
        self.assertRegex(
            out,
            r"^Wake-up set for \d{4}-\d\d-\d\d \d\d:\d\d UTC \(in 45 minutes\): check for "
            r"replies to the outreach\. It comes as a message that starts with \[wake-up\]\.\n$",
        )
        self.assertEqual(err, "")
        # Unquoted words are one note too.
        self.adam("--in", "2h", "look", "at", "the", "inbox")
        out, _ = self.adam("--list")
        first, second = out.splitlines()
        self.assertTrue(first.endswith("(in 45 minutes): check for replies to the outreach"))
        self.assertTrue(second.endswith("(in 2 hours): look at the inbox"))
        [one, _] = wakeups.pending(self.folder)
        self.assertEqual(one.due - one.set_at, timedelta(minutes=45))
        self.assertEqual(one.set_at.tzinfo, UTC)

    def test_without_a_waker_the_wakeup_is_kept_and_the_agent_is_told(self) -> None:
        out, err = self.adam("--in", "1m", "check")
        self.assertIn("Wake-up set", out)
        self.assertIn("no waker is running here", err)
        self.assertIn("where your loop has wake-ups of its own, use those instead", err)
        self.assertEqual(len(wakeups.pending(self.folder)), 1)

    def test_nothing_set_is_listed_as_such(self) -> None:
        self.held()
        self.assertEqual(self.adam("--list"), ("No wake-ups are set.\n", ""))

    def test_lengths_of_time_are_minutes_or_hours_from_a_minute_to_a_day(self) -> None:
        for text, length in (("1m", 1), ("45m", 45), ("2h", 120), ("1h30m", 90), ("24h", 1440),
                             (" 90M ", 90)):
            with self.subTest(text=text):
                self.assertEqual(wakeups.duration(text), timedelta(minutes=length))
        for text in ("", "45", "m", "45s", "1d", "-5m", "1.5h", "30m1h", "99999999999h"):
            with self.subTest(text=text), self.assertRaisesRegex(WakeupError, "minutes or hours"):
                wakeups.duration(text)
        for text in ("0m", "25h", "1441m"):
            with self.subTest(text=text), self.assertRaisesRegex(WakeupError, "from 1m to 24h"):
                wakeups.duration(text)

    def test_what_cannot_be_set_is_refused_with_why(self) -> None:
        self.assertIn("a wake-up needs a note", self.refused("--in", "5m"))
        self.assertIn("a wake-up needs a note", self.refused("--in", "5m", "  "))
        self.assertIn("keep it to 500", self.refused("--in", "5m", "x" * 501))
        self.assertIn("say when it comes with --in", self.refused("check the inbox"))
        self.assertIn("--list takes nothing else", self.refused("--list", "--in", "5m"))
        self.assertIn("minutes or hours", self.refused("--in", "soon", "check"))
        self.assertFalse((self.folder / FILE).exists())
        for _ in range(MOST):
            wakeups.add(self.folder, timedelta(minutes=5), "check")
        self.assertIn(f"{MOST} wake-ups are set already", self.refused("--in", "5m", "more"))

    def test_a_note_is_kept_on_one_line(self) -> None:
        wakeup, _ = wakeups.add(self.folder, timedelta(minutes=5), "  check\nthe\tinbox  ", NOW)
        self.assertEqual(wakeup.note, "check the inbox")
        self.assertEqual(
            wakeup.message(),
            "[wake-up] check the inbox (you set this wake-up at 2026-12-04 09:30 UTC for "
            "2026-12-04 09:35 UTC)",
        )

    def test_how_long_is_said_in_whole_minutes(self) -> None:
        for seconds, said in ((1, "1 minute"), (60, "1 minute"), (61, "2 minutes"),
                              (3600, "1 hour"), (5400, "1 hour 30 minutes"), (7200, "2 hours")):
            with self.subTest(seconds=seconds):
                self.assertEqual(wakeups.span(timedelta(seconds=seconds)), said)
        wakeup = Wakeup("a", NOW, NOW - timedelta(hours=1), "check")
        self.assertEqual(
            wakeup.described(NOW + timedelta(minutes=3)),
            "2026-12-04 09:30 UTC (due, not handed over yet): check",
        )


class FileTest(FolderTest):
    def test_the_file_is_written_whole_privately_and_read_back(self) -> None:
        first, _ = wakeups.add(self.folder, timedelta(hours=2), "later", NOW)
        second, _ = wakeups.add(self.folder, timedelta(minutes=5), "sooner", NOW)
        data = json.loads((self.folder / FILE).read_text())
        self.assertEqual(
            data["wakeups"][0],
            {"id": second.id, "due": "2026-12-04T09:35:00+00:00",
             "set": "2026-12-04T09:30:00+00:00", "note": "sooner"},
        )
        self.assertEqual(wakeups.load(self.folder), [second, first])
        self.assertEqual(os.listdir(self.folder), [FILE])
        self.assertEqual((self.folder / FILE).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        wakeups.remove(self.folder, second.id)
        wakeups.remove(self.folder, "unknown")
        self.assertEqual(wakeups.load(self.folder), [first])

    def test_a_broken_file_is_read_as_nothing_and_moved_aside_by_the_next_wakeup(self) -> None:
        self.folder.mkdir()
        for text in ("{not json", '["a list"]', '{"wakeups": 3}', "\xff\xfe"):
            with self.subTest(text=text):
                (self.folder / FILE).write_text(text, encoding="latin-1")
                self.assertIsNone(wakeups.load(self.folder))
                self.assertEqual(wakeups.pending(self.folder), [])
        self.assertIn("cannot be read", self.refused("--list"))
        out, err = self.adam("--in", "5m", "check")
        self.assertIn("Wake-up set", out)
        self.assertIn("could not be read, so it was moved to", err)
        [aside] = [name for name in os.listdir(self.folder) if name.startswith(f"{FILE}.broken-")]
        self.assertEqual((self.folder / aside).read_text(encoding="latin-1"), "\xff\xfe")
        self.assertEqual([wakeup.note for wakeup in wakeups.pending(self.folder)], ["check"])

    def test_entries_that_cannot_be_read_are_left_out(self) -> None:
        self.folder.mkdir()
        good = {"id": "a1", "due": "2026-12-04T10:00:00+00:00",
                "set": "2026-12-04T09:00:00+00:00", "note": "check"}
        entries = [
            good,
            "text",
            {**good, "id": ""},
            {**good, "note": " "},
            {**good, "due": "tomorrow"},
            {**good, "due": "2026-12-04T10:00:00"},  # no time zone
            {k: v for k, v in good.items() if k != "set"},
        ]
        (self.folder / FILE).write_text(json.dumps({"wakeups": entries}))
        [wakeup] = wakeups.pending(self.folder)
        self.assertEqual((wakeup.id, wakeup.note), ("a1", "check"))
        # A file that cannot be read at all, such as a folder in its place, stops nothing.
        (self.folder / FILE).unlink()
        (self.folder / FILE).mkdir()
        self.assertEqual(wakeups.pending(self.folder), [])


class Deliveries:
    """A loop's `wake` made up by the test: it takes each message or raises what it is given."""

    def __init__(self) -> None:
        self.taken: list[str] = []
        self.failing: list[Exception] = []

    def __call__(self, message: str) -> None:
        if self.failing:
            raise self.failing.pop(0)
        self.taken.append(message)


class WakerTest(FolderTest):
    def setUp(self) -> None:
        super().setUp()
        self.deliveries = Deliveries()
        self.said: list[str] = []
        self.waker = Waker(self.folder, self.deliveries, self.said.append)

    def test_a_due_wakeup_is_handed_over_and_then_removed(self) -> None:
        soon, _ = wakeups.add(self.folder, timedelta(minutes=1), "check the replies", NOW)
        later, _ = wakeups.add(self.folder, timedelta(minutes=30), "later", NOW)
        # Not due yet: the waker sleeps until it is, at most `LOOK_SECONDS`.
        self.assertEqual(self.waker.step(NOW), LOOK_SECONDS)
        self.assertEqual(self.waker.step(NOW + timedelta(seconds=55)), 5)
        self.assertEqual(self.deliveries.taken, [])
        wait = self.waker.step(NOW + timedelta(minutes=1))
        self.assertEqual(self.deliveries.taken, [soon.message()])
        self.assertEqual(wakeups.pending(self.folder), [later])
        self.assertEqual(wait, LOOK_SECONDS)
        self.assertEqual(len(self.said), 1)
        self.assertIn(f"handed over {soon.id}", self.said[0])

    def test_wakeups_that_came_due_meanwhile_are_all_handed_over_soonest_first(self) -> None:
        first, _ = wakeups.add(self.folder, timedelta(minutes=5), "first", NOW)
        second, _ = wakeups.add(self.folder, timedelta(minutes=10), "second", NOW)
        self.waker.step(NOW + timedelta(hours=3))
        self.assertEqual(self.deliveries.taken, [first.message(), second.message()])
        self.assertEqual(wakeups.pending(self.folder), [])
        self.assertIn("2 hours 55 minutes late", self.said[0])

    def test_a_wakeup_that_cannot_be_removed_is_still_handed_over_once(self) -> None:
        wakeup, _ = wakeups.add(self.folder, timedelta(minutes=1), "check", NOW)
        due = NOW + timedelta(minutes=1)
        with mock.patch.object(wakeups, "remove", side_effect=OSError(28, "No space left")):
            for seconds in (0, 15, 30):
                self.waker.step(due + timedelta(seconds=seconds))
        self.assertEqual(self.deliveries.taken, [wakeup.message()])
        self.assertEqual(wakeups.pending(self.folder), [wakeup])
        self.assertEqual(len([line for line in self.said if "could not be taken out" in line]), 1)
        # Once it can be removed, it is, and still not handed over again.
        self.waker.step(due + timedelta(seconds=45))
        self.assertEqual(wakeups.pending(self.folder), [])
        self.assertEqual(self.deliveries.taken, [wakeup.message()])

    def test_a_failed_wakeup_is_kept_and_tried_again_later_and_later(self) -> None:
        wakeup, _ = wakeups.add(self.folder, timedelta(minutes=1), "check", NOW)
        due = NOW + timedelta(minutes=1)
        self.deliveries.failing = [WakeError("codex queue exited with 1: boom")] * 3
        self.assertEqual(self.waker.step(due), RETRY_SECONDS)
        self.assertEqual(wakeups.pending(self.folder), [wakeup])
        # Before the retry is due, the loop is not asked again.
        self.waker.step(due + timedelta(seconds=5))
        self.assertEqual(len(self.deliveries.failing), 2)
        self.assertEqual(self.waker.step(due + timedelta(seconds=15)), LOOK_SECONDS)
        self.assertEqual(self.waker.retry_at, due + timedelta(seconds=45))
        self.waker.step(due + timedelta(seconds=45))
        self.assertEqual(self.waker.retry_at, due + timedelta(seconds=105))
        # The same failure is said once.
        self.assertEqual(len(self.said), 1)
        self.assertIn("failed, trying again", self.said[0])
        self.assertIn("boom", self.said[0])
        self.waker.step(due + timedelta(seconds=105))
        self.assertEqual(self.deliveries.taken, [wakeup.message()])
        self.assertEqual(wakeups.pending(self.folder), [])
        self.assertIsNone(self.waker.retry_at)

    def test_the_wait_grows_to_its_longest_and_never_spins(self) -> None:
        wakeups.add(self.folder, timedelta(minutes=1), "check", NOW)
        moment = NOW + timedelta(minutes=1)
        for error, longest in ((WakeError("down"), RETRY_MOST_SECONDS),
                               (NotYet("no session yet"), NOT_YET_MOST_SECONDS)):
            with self.subTest(error=error):
                self.waker.failures, self.waker.retry_at = 0, None
                self.deliveries.failing = [error] * 40
                waits: list[float] = []
                for _ in range(20):
                    assert self.waker.retry_at is None or moment >= self.waker.retry_at
                    self.waker.step(moment)
                    assert self.waker.retry_at is not None
                    waits.append((self.waker.retry_at - moment).total_seconds())
                    moment = self.waker.retry_at
                self.assertEqual(waits[0], RETRY_SECONDS)
                self.assertEqual(max(waits), longest)
                self.assertEqual(waits[-1], longest)
        # Each step asks for a pause, never none.
        self.assertGreaterEqual(self.waker.step(moment), 0.5)

    def test_no_session_yet_is_said_as_not_yet(self) -> None:
        wakeups.add(self.folder, timedelta(minutes=1), "check", NOW)
        self.deliveries.failing = [NotYet("the loop's session has had no turn yet")]
        self.waker.step(NOW + timedelta(minutes=1))
        self.assertIn("not yet, trying again", self.said[0])
        self.assertEqual(len(wakeups.pending(self.folder)), 1)

    def test_any_error_of_the_loop_keeps_the_wakeup(self) -> None:
        wakeups.add(self.folder, timedelta(minutes=1), "check", NOW)
        self.deliveries.failing = [RuntimeError("unexpected")]
        self.waker.step(NOW + timedelta(minutes=1))
        self.assertEqual(len(wakeups.pending(self.folder)), 1)

    def test_a_broken_file_is_said_once_and_stops_nothing(self) -> None:
        self.folder.mkdir()
        (self.folder / FILE).write_text("{broken")
        self.assertEqual(self.waker.step(NOW), LOOK_SECONDS)
        self.assertEqual(self.waker.step(NOW), LOOK_SECONDS)
        self.assertEqual(len(self.said), 1)
        self.assertIn("cannot be read", self.said[0])
        (self.folder / FILE).write_text("{broken")
        self.waker.step(NOW)
        self.assertEqual(len(self.said), 1)

    def test_the_waker_goes_on_after_anything(self) -> None:
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise KeyboardInterrupt

        with (
            mock.patch.object(Waker, "step", side_effect=OSError("disk gone")),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.waker.run(sleep)
        self.assertEqual(sleeps, [LOOK_SECONDS, LOOK_SECONDS])
        self.assertIn("could not look at the wake-ups: OSError: disk gone", self.said[0])


class LockTest(FolderTest):
    def test_one_waker_holds_a_folder(self) -> None:
        self.assertFalse(wakeups.waker_running(self.folder))
        first = wakeups.hold(self.folder)
        assert first is not None
        try:
            self.assertTrue(wakeups.waker_running(self.folder))
            self.assertIsNone(wakeups.hold(self.folder, tries=1))
            # Looking does not take it away.
            self.assertTrue(wakeups.waker_running(self.folder))
            self.assertFalse(wakeups.serve(self.folder, Deliveries()))
        finally:
            first.close()
        self.assertFalse(wakeups.waker_running(self.folder))
        second = wakeups.hold(self.folder)
        assert second is not None
        second.close()

    def test_the_lock_is_held_across_processes(self) -> None:
        self.held()
        script = "import sys; from pathlib import Path; from adam import wakeups; " \
                 "wakeups.LOCK_FOLDER = Path(sys.argv[2]); " \
                 "print(wakeups.hold(Path(sys.argv[1]), tries=1) is None)"
        done = subprocess.run([sys.executable, "-c", script, str(self.folder), str(self.locks)],
                              capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout.strip(), "True")

    def test_a_waker_is_started_in_the_background_unless_one_runs(self) -> None:
        with mock.patch("adam.wakeups.subprocess.Popen") as popen:
            wakeups.start_waker("codex", self.folder)
        [call] = popen.call_args_list
        self.assertEqual(call.args[0], [sys.executable, "-P", "-m", "adam", "waker", "--loop", "codex"])
        self.assertTrue(call.kwargs["start_new_session"])
        self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(Path(call.kwargs["stdout"].name), self.folder / LOG)
        self.held()
        with mock.patch("adam.wakeups.subprocess.Popen") as popen:
            wakeups.start_waker("codex", self.folder)
        popen.assert_not_called()

    def test_a_waker_that_cannot_start_says_so_and_stops_nothing(self) -> None:
        with (
            mock.patch(
                "adam.wakeups.subprocess.Popen", side_effect=OSError(8, "Exec format error")
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            wakeups.start_waker("codex", self.folder)
        self.assertIn("cannot start the waker (Exec format error)", err.getvalue())

    def test_adam_waker_refuses_a_loop_that_wakes_its_agent_itself(self) -> None:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["waker", "--loop", "claude"])
        self.assertIn("wakes the agent itself; it needs no waker", str(stopped.exception.code))

    def test_adam_waker_ends_at_once_where_one_runs(self) -> None:
        self.held()
        with mock.patch("adam.wakeups.Waker.run") as run:
            main(["waker", "--loop", "codex"])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
