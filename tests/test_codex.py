"""Codex CLI as Adam's agent loop: its command line, its preparation, its side of the gate."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import subprocess
import tempfile
import tomllib
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from adam import wakeups
from adam.agent_tools import WAIT_SECONDS
from adam.cli import main
from adam.config import DaemonConfig, ShellConfig
from adam.loops import (
    DEFAULT_LOOP,
    LOOPS,
    Answer,
    ClaudeCode,
    Codex,
    Gate,
    LoopError,
    NotYet,
    WakeError,
    codex,
)
from adam.loops.transcript import WORK_CHARS
from adam.manager import ADAM_WAKE_NOTE, STAYS_STOPPED, UNWOKEN, decisions

CELL = DaemonConfig(host="daemon", allow_remote=True)


def settings(line: list[str]) -> dict[str, Any]:
    """The `-c key=value` settings of a command line, each value read back as TOML."""
    found: dict[str, Any] = {}
    for at, word in enumerate(line):
        if word == "-c":
            key, value = line[at + 1].split("=", 1)
            found[key] = tomllib.loads(f"value = {value}")["value"]
    return found


class TempHomeTest(unittest.TestCase):
    """A test with an agent home whose path needs quoting, and a user home folder of its own."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / 'the "agent" home'
        self.user = self.root / "user"
        self.user.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.user)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CODEX_HOME", None)
        locks = mock.patch("adam.wakeups.LOCK_FOLDER", self.user)
        locks.start()
        self.addCleanup(locks.stop)
        # `prepare` starts a waker in the background, which would outlive the test.
        starting = mock.patch("adam.loops.codex.start_waker")
        self.start_waker = starting.start()
        self.addCleanup(starting.stop)
        self.gate = Gate(
            command=("/usr/bin/python3", "-m", "adam", "gate", "--home", str(self.home),
                     "--loop", "codex"),
            seconds=660,
        )


class CommandTest(TempHomeTest):
    def test_codex_is_a_loop_beside_claude_code_which_stays_the_default(self) -> None:
        self.assertIsInstance(LOOPS["codex"], Codex)
        self.assertEqual(DEFAULT_LOOP, "claude")

    def test_contained_codex_never_asks_and_reaches_the_daemon(self) -> None:
        line = Codex().command(self.home, CELL, ShellConfig(), [], contained=True)
        self.assertEqual(
            line[:3], ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"]
        )
        self.assertEqual(
            settings(line),
            {
                "mcp_servers.adam": {
                    "url": "http://daemon:8765/mcp",
                    "startup_timeout_sec": 30.0,
                    "tool_timeout_sec": 120.0,
                },
                "project_root_markers": ["adam.toml"],
                "check_for_update_on_startup": False,
            },
        )
        # Without a gate there is no hook, and no hook's trust to bypass.
        self.assertNotIn("--dangerously-bypass-hook-trust", line)
        # The shell's limits are not the launcher's to hold here.
        self.assertEqual(
            Codex().command(self.home, CELL, ShellConfig(network=False), [], contained=True), line
        )

    def test_a_tool_call_may_wait_for_a_person_and_still_have_time_left(self) -> None:
        self.assertGreaterEqual(codex.TOOL_SECONDS, 2 * WAIT_SECONDS)

    def test_the_gate_is_an_inline_stop_hook_whose_command_survives_the_quoting(self) -> None:
        line = Codex().command(self.home, CELL, ShellConfig(), [], self.gate, contained=True)
        self.assertEqual(
            settings(line)["hooks.Stop"],
            [{"hooks": [{"type": "command", "command": shlex.join(self.gate.command),
                         "timeout": 660}]}],
        )
        [hook] = settings(line)["hooks.Stop"][0]["hooks"]
        self.assertEqual(shlex.split(hook["command"]), list(self.gate.command))
        self.assertIn("--dangerously-bypass-hook-trust", line)

    def test_the_operators_arguments_come_last_so_they_may_name_a_subcommand(self) -> None:
        line = Codex().command(
            self.home, CELL, ShellConfig(), ["resume", "--last"], self.gate, contained=True
        )
        self.assertEqual(line[-3:], ["--dangerously-bypass-hook-trust", "resume", "--last"])

    def test_toml_strings_take_any_text(self) -> None:
        for text in ('plain', 'a "quoted" \\ path', "tab\tnew\nline\x7f\x00", "ünï ☃ 𝄞"):
            with self.subTest(text=text):
                self.assertEqual(tomllib.loads(f"x = {codex.toml_string(text)}")["x"], text)
                self.assertEqual(
                    tomllib.loads(f"[t.{codex.toml_string(text)}]\nk = 1")["t"][text], {"k": 1}
                )

    def test_codex_is_refused_outside_a_container(self) -> None:
        for gate in (None, self.gate):
            with self.subTest(gate=gate), self.assertRaisesRegex(
                LoopError, r"cannot yet hold Codex.*Run it contained \(`adam run --contained`"
            ):
                Codex().command(self.home, CELL, ShellConfig(), [], gate)

    def test_codex_is_refused_where_an_override_would_replace_the_instructions(self) -> None:
        self.home.mkdir()
        (self.home / "AGENTS.override.md").write_text("Other instructions.\n")
        with self.assertRaisesRegex(LoopError, "AGENTS.override.md exists.*in place of AGENTS.md"):
            Codex().command(self.home, CELL, ShellConfig(), [], contained=True)


class PrepareTest(TempHomeTest):
    def config_file(self) -> Path:
        return self.user / ".codex" / "config.toml"

    def prepare(self) -> list[str]:
        with contextlib.redirect_stderr(io.StringIO()) as said:
            Codex().prepare(self.home, contained=True)
        return said.getvalue().splitlines()

    def trusted(self, path: Path) -> object:
        return tomllib.loads(path.read_text())["projects"][str(self.home)]["trust_level"]

    def test_prepare_trusts_the_home_in_a_new_user_configuration(self) -> None:
        self.assertEqual(self.prepare(), [])
        self.assertEqual(self.trusted(self.config_file()), "trusted")
        self.assertEqual(os.listdir(self.config_file().parent), ["config.toml"])

    def test_prepare_writes_where_codex_home_says(self) -> None:
        folder = self.root / "codex home"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(folder)}):
            self.assertEqual(codex.user_config_file(), folder / "config.toml")
            self.prepare()
        self.assertEqual(self.trusted(folder / "config.toml"), "trusted")
        self.assertFalse(self.config_file().exists())

    def test_prepare_trusts_the_resolved_path(self) -> None:
        self.home.mkdir()
        link = self.root / "link"
        link.symlink_to(self.home)
        with contextlib.redirect_stderr(io.StringIO()):
            Codex().prepare(link, contained=True)
        self.assertEqual(self.trusted(self.config_file()), "trusted")

    def test_prepare_appends_to_a_configuration_and_keeps_the_rest(self) -> None:
        path = self.config_file()
        path.parent.mkdir()
        mine = 'model = "o3"  # mine\n\n[projects."/srv/other"]\ntrust_level = "trusted"'
        path.write_text(mine)
        path.chmod(0o640)
        self.assertEqual(self.prepare(), [])
        text = path.read_text()
        self.assertTrue(text.startswith(mine + "\n\n[projects."), text)
        found = tomllib.loads(text)
        self.assertEqual(found["model"], "o3")
        self.assertEqual(found["projects"]["/srv/other"], {"trust_level": "trusted"})
        self.assertEqual(self.trusted(path), "trusted")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(os.listdir(path.parent), ["config.toml"])
        # Once it says so, the file is not written again.
        self.assertEqual(self.prepare(), [])
        self.assertEqual(path.read_text(), text)

    def test_prepare_leaves_a_home_already_listed_otherwise_alone(self) -> None:
        path = self.config_file()
        path.parent.mkdir()
        key = codex.toml_string(str(self.home))
        for text, said in (
            (f'[projects.{key}]\ntrust_level = "untrusted"\n', "as untrusted"),
            (f"[projects.{key}]\n", "already lists"),
        ):
            with self.subTest(text=text):
                path.write_text(text)
                [line] = self.prepare()
                self.assertEqual(path.read_text(), text)
                for expected in (str(path), said, "left alone", "Codex will ask"):
                    self.assertIn(expected, line)

    def test_prepare_leaves_a_file_it_cannot_add_to_alone(self) -> None:
        path = self.config_file()
        path.parent.mkdir()
        for text, said in (
            ("model = ", "is not TOML"),
            (b"\xff\xfe".decode("latin-1"), "is not TOML"),
            ('projects = { "/srv/other" = { trust_level = "trusted" } }\n', "cannot take a table"),
            ("projects = 3\n", "cannot take a table"),
        ):
            with self.subTest(text=text):
                path.write_text(text, encoding="latin-1")
                [line] = self.prepare()
                self.assertEqual(path.read_text(encoding="latin-1"), text)
                self.assertIn(said, line)
                self.assertIn("Codex will ask whether to trust", line)

    def test_prepare_does_nothing_without_a_container(self) -> None:
        Codex().prepare(self.home, contained=False)
        self.assertFalse((self.user / ".codex").exists())


def line(kind: str, payload: dict[str, Any], at: str = "2026-12-04T09:15:00.123Z") -> str:
    return json.dumps({"timestamp": at, "ordinal": 1, "type": kind, "payload": payload})


def message(role: str, *texts: str, at: str = "2026-12-04T09:15:00.123Z") -> str:
    kind = "output_text" if role == "assistant" else "input_text"
    content = [{"type": kind, "text": text} for text in texts]
    return line("response_item", {"type": "message", "role": role, "content": content}, at)


# A session as Codex 0.173.0 wrote it, cut to what the gate reads.
ROLLOUT = [
    line("session_meta", {"id": "0a1b2c3d", "cwd": "/srv/home/workspace"}),
    message("developer", "<permissions instructions>\nsandbox_mode is danger-full-access\n</permissions instructions>"),
    message(
        "user",
        "# AGENTS.md instructions for /srv/home\n\n<INSTRUCTIONS>\n# Adam\n</INSTRUCTIONS>",
        "<environment_context>\n  <cwd>/srv/home/workspace</cwd>\n</environment_context>",
    ),
    line("turn_context", {"turn_id": "t1", "cwd": "/srv/home/workspace"}),
    message("user", "Run the deploy."),
    line("event_msg", {"type": "user_message", "message": "Run the deploy."}),
    line("response_item", {"type": "reasoning", "summary": [{"type": "summary_text", "text": "secret thoughts"}]}),
    line("response_item", {"type": "function_call", "name": "exec_command",
                           "arguments": '{"cmd":  "./deploy.sh"}', "call_id": "call_1"}),
    line("response_item", {"type": "function_call_output", "call_id": "call_1",
                           "output": "Process exited with code 0\nOutput:\ndeployed v2"}),
    line("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "call_2",
                           "input": "*** Begin Patch\n*** Add File: notes.md\n+hello\n*** End Patch"}),
    line("response_item", {"type": "custom_tool_call_output", "call_id": "call_2", "output": "Done!"}),
    line("response_item", {"type": "function_call", "name": "open_page", "namespace": "mcp__adam",
                           "arguments": '{"url": "https://example.com"}', "call_id": "call_3"}),
    line("response_item", {"type": "function_call_output", "call_id": "call_3",
                           "output": [{"type": "input_text", "text": "Example Domain"},
                                      {"type": "input_image", "image_url": "data:..."}]}),
    "not json",
    message("assistant", "Done. Next: announce it.", at="2026-12-04T09:20:00.000Z"),
    message("user", '<hook_prompt hook_run_id="stop:0:/&lt;session-flags&gt;/config.toml">'
                    "[manager] Write the post &amp; send it.</hook_prompt>",
            at="2026-12-04T09:21:00.000Z"),
    line("event_msg", {"type": "task_complete", "last_agent_message": "Posted."}),
]

HOOK_INPUT = {
    "session_id": "0a1b2c3d-0000-7000-8000-000000000001",
    "turn_id": "0a1b2c3d-0000-7000-8000-000000000002",
    "transcript_path": None,
    "cwd": "/srv/home/workspace",
    "hook_event_name": "Stop",
    "model": "gpt-5.5-codex",
    "permission_mode": "bypassPermissions",
    "stop_hook_active": False,
    "last_assistant_message": "Done. Next: announce it.",
}


class GateTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def test_the_hooks_input_becomes_a_stop_that_nothing_will_wake(self) -> None:
        rollout = self.root / "rollout-2026-12-04T09-15-00-0a1b2c3d.jsonl"
        rollout.write_text("\n".join(ROLLOUT) + "\n")
        event = codex.stop_event(json.dumps({**HOOK_INPUT, "transcript_path": str(rollout)}))
        self.assertEqual(event.last_message, "Done. Next: announce it.")
        self.assertEqual((event.running, event.wakeups), ((), ()))
        self.assertFalse(event.can_wake)
        self.assertFalse(event.will_wake)
        self.assertEqual(
            event.recent_work.splitlines(),
            [
                "[09:15] To Adam: Run the deploy.",
                '[09:15] Adam used exec_command: {"cmd": "./deploy.sh"}',
                "[09:15] Result: Process exited with code 0 Output: deployed v2",
                "[09:15] Adam used apply_patch: *** Begin Patch *** Add File: notes.md +hello *** End Patch",
                "[09:15] Result: Done!",
                '[09:15] Adam used mcp__adam.open_page: {"url": "https://example.com"}',
                "[09:15] Result: Example Domain",
                "[09:20] Adam: Done. Next: announce it.",
                "[09:21] To Adam: [manager] Write the post & send it.",
            ],
        )

    def test_a_stop_without_a_readable_rollout_still_reads(self) -> None:
        for transcript in (None, "", str(self.root / "missing.jsonl"), str(self.root)):
            with self.subTest(transcript=transcript):
                event = codex.stop_event(
                    json.dumps({**HOOK_INPUT, "transcript_path": transcript,
                                "last_assistant_message": None})
                )
                self.assertEqual((event.last_message, event.recent_work), ("", ""))
        with self.assertRaises(ValueError):
            codex.stop_event("[]")

    def test_only_the_end_of_a_long_rollout_is_kept(self) -> None:
        rollout = self.root / "long.jsonl"
        rollout.write_text(
            "\n".join(message("assistant", f"step {number} " + "x" * 100) for number in range(400))
        )
        work = codex.recent_work(rollout)
        self.assertLessEqual(len(work), WORK_CHARS)
        self.assertTrue(work.splitlines()[-1].startswith("[09:15] Adam: step 399 "))
        self.assertNotIn("step 0 ", work)

    def test_the_answer_blocks_the_stop_with_the_work_or_says_nothing(self) -> None:
        self.assertEqual(codex.answer_stop(None), "")
        self.assertEqual(
            json.loads(Codex().answer_stop("[manager] Do X.")),
            {"decision": "block", "reason": "[manager] Do X."},
        )


def meta(session: str, source: object) -> str:
    """The first line of a rollout file, as Codex 0.173.0 writes it, cut to what is read."""
    return line("session_meta", {"session_id": session, "id": session, "originator": "codex-tui",
                                 "cli_version": "0.173.0", "source": source})


class WakeTest(TempHomeTest):
    """Codex's side of Adam's wake-ups: which session takes them, and how."""

    def setUp(self) -> None:
        super().setUp()
        self.folder = self.user / ".adam"
        self.sessions = self.user / ".codex" / "sessions"
        self.start = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)

    def rollout(
        self, session: str, source: object, minutes: float, day: str = "2026/12/04"
    ) -> Path:
        """A rollout file last written `minutes` after the loop started."""
        folder = self.sessions / day
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-12-04T09-00-00-{session}.jsonl"
        path.write_text(meta(session, source) + "\n" + message("user", "hello") + "\n")
        written = (self.start + timedelta(minutes=minutes)).timestamp()
        os.utime(path, (written, written))
        return path

    def test_the_session_the_gate_was_handed_is_taken_first(self) -> None:
        codex.forget_thread(self.folder, self.start)
        self.rollout("newest", "cli", 5)
        self.assertEqual(codex.thread(self.folder), "newest")
        codex.remember_thread(self.folder, "handed")
        self.assertEqual(codex.thread(self.folder), "handed")
        # A start forgets it: it may begin a new session.
        codex.forget_thread(self.folder, self.start)
        self.assertEqual(codex.thread(self.folder), "newest")
        self.assertEqual(sorted(os.listdir(self.folder)), ["codex-thread.json"])

    def test_otherwise_the_newest_interactive_session_since_the_start(self) -> None:
        codex.forget_thread(self.folder, self.start)
        self.rollout("before-start", "cli", -10)
        self.rollout("interactive", "cli", 3, day="2026/12/01")  # resumed: an old day's folder
        self.rollout("exec", "exec", 4)
        self.rollout("subagent", {"subagent": "review"}, 5)
        broken = self.rollout("broken", "cli", 6)
        broken.write_text("not json\n")
        written = self.start.timestamp() + 360
        os.utime(broken, (written, written))
        self.assertEqual(codex.thread(self.folder), "interactive")
        # The agent's own `codex exec` is not taken for the loop, however new.
        self.assertEqual(codex.newest_session(self.sessions, self.start.timestamp()), "interactive")
        # Without a start noted, the newest of all.
        (self.folder / "codex-thread.json").unlink()
        self.rollout("before-start", "cli", 10)
        self.assertEqual(codex.thread(self.folder), "before-start")

    def test_before_the_first_turn_there_is_no_session(self) -> None:
        codex.forget_thread(self.folder, self.start)
        self.assertIsNone(codex.thread(self.folder))
        self.rollout("earlier", "cli", -1)
        self.assertIsNone(codex.thread(self.folder))
        (self.folder / "codex-thread.json").write_text("not json")
        self.assertEqual(codex.thread(self.folder), "earlier")

    def queueing(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
        done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
        return mock.patch("adam.loops.codex.subprocess.run", return_value=done)

    def test_a_wakeup_is_queued_for_the_session(self) -> None:
        codex.remember_thread(self.folder, "0a1b2c3d")
        text = "[wake-up] check -n the `inbox` (you set this wake-up at ...)"
        with self.queueing(0, "Queued message 9 for thread 0a1b2c3d.\n") as run:
            Codex().wake(text)
        line = run.call_args.args[0]
        self.assertEqual(line, ["codex", "queue", "--thread", "0a1b2c3d", "--message", text])
        options = run.call_args.kwargs
        self.assertEqual(options["timeout"], codex.QUEUE_SECONDS)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)

    def test_a_wakeup_codex_does_not_take_fails_and_no_rollout_is_not_yet(self) -> None:
        with mock.patch("adam.loops.codex.subprocess.run") as run, self.assertRaises(NotYet):
            Codex().wake("[wake-up] x")
        run.assert_not_called()
        codex.remember_thread(self.folder, "0a1b2c3d")
        with (
            self.queueing(1, stderr="Error: no rollout found for thread id 0a1b2c3d\n"),
            self.assertRaisesRegex(NotYet, "no rollout found"),
        ):
            Codex().wake("[wake-up] x")
        with (
            self.queueing(1, stderr="Error: failed to queue session message: busy\n"),
            self.assertRaisesRegex(WakeError, "^codex queue exited with 1: Error: failed to queue"),
        ):
            Codex().wake("[wake-up] x")
        for error in (FileNotFoundError(2, "No such file", "codex"),
                      subprocess.TimeoutExpired("codex", 60)):
            with (
                self.subTest(error=error),
                mock.patch("adam.loops.codex.subprocess.run", side_effect=error),
                self.assertRaisesRegex(WakeError, "codex queue did not run"),
            ):
                Codex().wake("[wake-up] x")

    def test_a_stop_reports_the_wakeups_and_whether_a_waker_runs(self) -> None:
        event = Codex().stop_event(json.dumps(HOOK_INPUT))
        self.assertEqual(event.wakeups, ())
        # No waker runs, so nothing can wake the agent.
        self.assertFalse(event.can_wake)
        self.assertEqual(codex.thread(self.folder), HOOK_INPUT["session_id"])
        lock = wakeups.hold(self.folder)
        assert lock is not None
        self.addCleanup(lock.close)
        event = Codex().stop_event(json.dumps(HOOK_INPUT))
        self.assertTrue(event.can_wake)
        self.assertFalse(event.will_wake)
        wakeups.add(self.folder, timedelta(minutes=45), "check for replies to the outreach")
        event = Codex().stop_event(json.dumps(HOOK_INPUT))
        [said] = event.wakeups
        self.assertRegex(
            said,
            r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC \(in 45 minutes\): check for replies to the outreach$",
        )
        self.assertTrue(event.will_wake)
        self.assertEqual(event.last_message, "Done. Next: announce it.")

    def test_a_stop_whose_session_cannot_be_kept_still_reads(self) -> None:
        self.folder.mkdir()
        self.folder.chmod(0o500)
        self.addCleanup(self.folder.chmod, 0o700)
        if os.access(self.folder, os.W_OK):
            self.skipTest("root may write to anything")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            event = Codex().stop_event(json.dumps(HOOK_INPUT))
        self.assertEqual(event.last_message, "Done. Next: announce it.")
        self.assertIn("cannot write", said.getvalue())

    def test_prepare_forgets_the_session_and_starts_the_waker(self) -> None:
        codex.remember_thread(self.folder, "old")
        with contextlib.redirect_stderr(io.StringIO()):
            Codex().prepare(self.home, contained=True)
        self.start_waker.assert_called_once_with("codex", self.folder)
        record = json.loads((self.folder / "codex-thread.json").read_text())
        self.assertEqual(list(record), ["since"])
        self.assertIsNone(codex.thread(self.folder))
        self.start_waker.reset_mock()
        Codex().prepare(self.home, contained=False)
        self.start_waker.assert_not_called()

    def test_codex_is_woken_by_adams_waker_and_claude_code_by_itself(self) -> None:
        self.assertFalse(Codex().wakes_itself)
        self.assertTrue(ClaudeCode().wakes_itself)
        with self.assertRaises(WakeError):
            ClaudeCode().wake("[wake-up] x")


class AskTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        self.home.mkdir()
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def answering(self, text: str | None, returncode: int = 0, stderr: str = "") -> Any:
        def run(line: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append((line, options))
            self.assertEqual(os.listdir(options["cwd"]), [])
            if text is not None:
                Path(line[line.index("--output-last-message") + 1]).write_text(text)
            return subprocess.CompletedProcess(line, returncode, stdout="", stderr=stderr)

        return mock.patch("adam.loops.codex.subprocess.run", side_effect=run)

    def test_the_manager_runs_codex_exec_read_only_in_a_folder_of_its_own(self) -> None:
        instructions = 'You are the manager.\nAnswer with "JSON" only \\ nothing else.'
        with self.answering('{"decision": "rest", "message": "Wait."}'):
            answer = Codex().ask(
                self.home,
                instructions,
                "What now?",
                model="gpt-5.5",
                seconds=120,
                environment={"CODEX_API_KEY": "k3y"},
            )
        self.assertEqual(answer, Answer('{"decision": "rest", "message": "Wait."}', usd=None))
        [(line, options)] = self.calls
        self.assertEqual(line[:2], ["codex", "exec"])
        self.assertEqual(line[line.index("--sandbox") + 1], "read-only")
        for flag in ("--skip-git-repo-check", "--ephemeral", "--ignore-user-config"):
            self.assertIn(flag, line)
        disabled = [line[at + 1] for at, word in enumerate(line) if word == "--disable"]
        self.assertEqual(disabled, ["hooks", "apps"])
        self.assertEqual(settings(line), {"developer_instructions": instructions})
        self.assertEqual(line[line.index("--model") + 1], "gpt-5.5")
        self.assertEqual(line[-1], "-")
        self.assertEqual(options["input"], "What now?")
        self.assertEqual(options["timeout"], 120)
        self.assertEqual(options["env"]["CODEX_API_KEY"], "k3y")
        self.assertNotIn(str(self.home), options["cwd"])
        # The folder and the answer in it are gone afterwards.
        self.assertFalse(Path(options["cwd"]).exists())

    def test_without_a_model_codex_chooses(self) -> None:
        with self.answering("{}"):
            codex.ask(self.home, "i", "q", model="", seconds=1, environment={})
        self.assertNotIn("--model", self.calls[0][0])

    def test_a_failed_manager_run_is_an_error(self) -> None:
        for text, returncode, problem in (
            (None, 1, "exited with 1: ERROR: unexpected status 401 Unauthorized"),
            ("half an answer", 1, "exited with 1"),
            (None, 0, "exited with 0: no output"),
        ):
            with self.subTest(problem=problem):
                stderr = "Reading prompt from stdin...\nERROR: unexpected status 401 Unauthorized\n"
                with (
                    self.answering(text, returncode, stderr if returncode else ""),
                    self.assertRaisesRegex(RuntimeError, f"^codex exec {problem}"),
                ):
                    codex.ask(self.home, "i", "q", model="", seconds=1, environment={})


class RunCodexContainedTest(TempHomeTest):
    def setUp(self) -> None:
        super().setUp()
        if os.geteuid() == 0:
            self.skipTest("root may write to anything, so no mount can be imitated")
        with contextlib.redirect_stdout(io.StringIO()):
            main(["init", str(self.home), "--contained"])
        # As the loop's container shows it: read-only but for wiki/ and workspace/.
        for path in (self.home / "AGENTS.md", self.home / "adam.toml"):
            path.chmod(0o444)
        self.home.chmod(0o555)
        self.addCleanup(self.home.chmod, 0o755)

    def test_adam_run_starts_codex_with_the_gate_and_trusts_the_home(self) -> None:
        with (
            mock.patch("adam.cli._is_listening", return_value=True),
            mock.patch("adam.cli.os.execvp") as execvp,
            mock.patch("adam.cli.os.chdir"),
            mock.patch.dict(os.environ, {"CODEX_API_KEY": "k3y"}),
        ):
            main(["run", "--home", str(self.home), "--contained", "--loop", "codex",
                  "resume", "--last"])
        line: list[str] = execvp.call_args.args[1]
        self.assertEqual(line[0], "codex")
        self.assertEqual(line[-2:], ["resume", "--last"])
        [hook] = settings(line)["hooks.Stop"][0]["hooks"]
        self.assertEqual(
            shlex.split(hook["command"])[1:],
            ["-P", "-m", "adam", "gate", "--home", str(self.home), "--loop", "codex"],
        )
        self.assertEqual(settings(line)["mcp_servers.adam"]["url"], "http://daemon:8765/mcp")
        config = tomllib.loads((self.user / ".codex/config.toml").read_text())
        self.assertEqual(config["projects"][str(self.home)], {"trust_level": "trusted"})
        self.assertNotIn("k3y", " ".join(line))

    def test_adam_gate_lets_a_codex_agent_rest_and_records_why(self) -> None:
        answer = Answer(json.dumps({"decision": "rest", "message": "Nothing is due."}))
        with (
            mock.patch.object(Codex, "ask", return_value=answer),
            mock.patch("sys.stdin", io.StringIO(json.dumps(HOOK_INPUT))),
            contextlib.redirect_stdout(io.StringIO()) as said,
        ):
            main(["gate", "--home", str(self.home), "--loop", "codex"])
        self.assertEqual(said.getvalue(), "")
        [record] = decisions(self.user / ".adam/manager")
        self.assertEqual(record["decision"], "rest")
        self.assertEqual(record["stays_stopped"], STAYS_STOPPED)

    def gate_codex(self, payload: dict[str, Any]) -> str:
        answer = Answer(json.dumps({"decision": "rest", "message": "Nothing is due."}))
        with (
            mock.patch.object(Codex, "ask", return_value=answer),
            mock.patch("sys.stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(io.StringIO()) as said,
        ):
            main(["gate", "--home", str(self.home), "--loop", "codex"])
        return said.getvalue()

    def test_where_the_waker_runs_a_codex_agent_is_told_once_to_set_a_wakeup(self) -> None:
        folder = self.user / ".adam"
        lock = wakeups.hold(folder)
        assert lock is not None
        self.addCleanup(lock.close)
        self.assertEqual(
            json.loads(self.gate_codex(HOOK_INPUT)), {"decision": "block", "reason": ADAM_WAKE_NOTE}
        )
        self.assertTrue(decisions(folder / "manager")[-1]["wake"])
        # It stops again without one, as when a person told it to start nothing: it may.
        self.assertEqual(self.gate_codex({**HOOK_INPUT, "stop_hook_active": True}), "")
        self.assertEqual(decisions(folder / "manager")[-1]["stays_stopped"], UNWOKEN)
        # With a wake-up set, it rests, and the record says what will wake it.
        wakeups.add(folder, timedelta(minutes=45), "check for replies")
        self.assertEqual(self.gate_codex(HOOK_INPUT), "")
        record = decisions(folder / "manager")[-1]
        self.assertEqual(record["decision"], "rest")
        [said] = record["wakeups"]
        self.assertTrue(said.endswith("(in 45 minutes): check for replies"), said)
        for absent in ("wake", "stays_stopped"):
            self.assertNotIn(absent, record)
        # The gate kept the session for the waker.
        self.assertEqual(codex.thread(folder), HOOK_INPUT["session_id"])

    def test_the_codex_manager_is_handed_the_home_it_cannot_read(self) -> None:
        answer = Answer(json.dumps({"decision": "rest", "message": "Nothing is due."}))
        with (
            mock.patch.object(Codex, "ask", return_value=answer) as ask,
            mock.patch("sys.stdin", io.StringIO(json.dumps(HOOK_INPUT))),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            main(["gate", "--home", str(self.home), "--loop", "codex"])
        home, told, question = ask.call_args.args
        self.assertEqual(home, self.home)
        self.assertIn("That is all of it you can see", told)
        self.assertNotIn("You may read its home", told)
        agents = (self.home / "AGENTS.md").read_text().strip()
        self.assertIn(f"<agents_md>\n{agents}\n</agents_md>", question)
        self.assertIn("decision | Wiki created", question)
        self.assertIn("<wiki_bets>\n(there is no such file)\n</wiki_bets>", question)


if __name__ == "__main__":
    unittest.main()
