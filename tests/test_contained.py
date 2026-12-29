"""The contained arrangement: a loop in a container of its own, which keeps the agent to its limits."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from importlib import resources
from pathlib import Path
from typing import Any
from unittest import mock

from adam.cli import main
from adam.config import DaemonConfig, ShellConfig, load_config
from adam.home import init_home, uncontained
from adam.loops import LOOPS, ClaudeCode, Gate, LoopError, claude_code

GATE = Gate(command=("/usr/bin/python3", "-m", "adam", "gate", "--home", "/srv/home"), seconds=660)
CELL = DaemonConfig(host="daemon", allow_remote=True)


class TempHomeTest(unittest.TestCase):
    """A test with a home folder of its own for the user, so `~` stays inside it."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "home"
        self.user = self.root / "user"
        self.user.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(self.user)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)


class ClaudeCodeContainedTest(TempHomeTest):
    def test_contained_claude_code_skips_its_prompts_and_adds_no_limits(self) -> None:
        command = claude_code.command(
            self.home, CELL, ShellConfig(), ["-p", "check the inbox"], contained=True
        )
        self.assertEqual(
            command,
            [
                "claude",
                "-p",
                "check the inbox",
                "--dangerously-skip-permissions",
                "--settings",
                json.dumps(claude_code.contained_settings()),
                "--mcp-config",
                json.dumps({"mcpServers": {"adam": {"type": "http", "url": "http://daemon:8765/mcp"}}}),
                "--add-dir",
                str(self.home / "wiki"),
            ],
        )
        # The loop's own folder is the agent's, and so are the integrations it keeps there.
        self.assertNotIn("--strict-mcp-config", command)
        # The shell's limits are not the launcher's to hold here.
        self.assertEqual(
            claude_code.command(self.home, CELL, ShellConfig(network=False), [], contained=True),
            claude_code.command(self.home, CELL, ShellConfig(), [], contained=True),
        )

    def test_contained_claude_code_runs_the_gate_as_a_stop_hook(self) -> None:
        command = LOOPS["claude"].command(self.home, CELL, ShellConfig(), [], GATE, contained=True)
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(
            settings,
            {
                "permissions": {"defaultMode": "bypassPermissions"},
                "hooks": {
                    **claude_code.settings(self.home, gate=GATE)["hooks"],
                    **claude_code.refuse_prompts(),
                },
            },
        )

    def test_contained_claude_code_refuses_the_commands_it_would_still_ask_about(self) -> None:
        for gate in (None, GATE):
            with self.subTest(gate=gate):
                hooks = claude_code.contained_settings(gate)["hooks"]
                self.assertEqual("Stop" in hooks, gate is not None)
                [entry] = hooks["PermissionRequest"]
                # Shell commands only: a question to the operator is still theirs to answer.
                self.assertEqual(entry["matcher"], "Bash|Monitor")
                [handler] = entry["hooks"]
                answer = json.loads(self.answer(handler["command"], "bypassPermissions"))
                answer = answer["hookSpecificOutput"]
                self.assertEqual(answer["hookEventName"], "PermissionRequest")
                self.assertEqual(
                    answer["decision"], {"behavior": "deny", "message": claude_code.REFUSED}
                )
                # An operator who switched to a mode that asks them answers for themselves,
                # whatever the command says.
                for mode in ("default", "acceptEdits", "plan", "auto"):
                    self.assertEqual(self.answer(handler["command"], mode), "")
        # Outside a container nothing is asked in the first place (`dontAsk`).
        self.assertNotIn("PermissionRequest", claude_code.settings(self.home, gate=GATE)["hooks"])

    def answer(self, hook: str, mode: str) -> str:
        """What `hook` writes for a request in `mode`, run as Claude Code runs it: through a shell."""
        said = 'p.$$(x) # "permission_mode":"bypassPermissions"'
        request = {"permission_mode": mode, "tool_name": "Bash", "tool_input": {"command": said}}
        outputs: set[str] = set()
        for separators in ((",", ":"), (", ", ": ")):
            ran = subprocess.run(
                ["/bin/sh", "-c", hook],
                input=json.dumps(request, separators=separators),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(ran.stderr, "")
            outputs.add(ran.stdout)
        [output] = outputs
        return output

    def test_the_default_launch_is_unchanged(self) -> None:
        for gate in (None, GATE):
            with self.subTest(gate=gate):
                default = claude_code.command(self.home, DaemonConfig(), ShellConfig(), [], gate)
                self.assertEqual(
                    LOOPS["claude"].command(
                        self.home, DaemonConfig(), ShellConfig(), [], gate, contained=False
                    ),
                    default,
                )
                self.assertIn("--strict-mcp-config", default)
                self.assertNotIn("--dangerously-skip-permissions", default)
                settings = json.loads(default[default.index("--settings") + 1])
                self.assertEqual(settings, claude_code.settings(self.home, gate=gate))
                self.assertEqual(settings["permissions"]["defaultMode"], "dontAsk")
                self.assertTrue(settings["sandbox"]["enabled"])

    def test_contained_claude_code_is_refused_as_root_and_where_a_claude_md_is(self) -> None:
        loop = ClaudeCode()
        with (
            mock.patch("adam.loops.claude_code.os.geteuid", return_value=0),
            self.assertRaisesRegex(LoopError, "as root.*ordinary user"),
        ):
            loop.command(self.home, CELL, ShellConfig(), [], contained=True)
        with mock.patch("adam.loops.claude_code.os.geteuid", return_value=0):
            # Without the container, Claude Code's own limits hold, as root too.
            loop.command(self.home, CELL, ShellConfig(), [])
        init_home(self.home)
        (self.home / "CLAUDE.md").write_text("Older instructions.\n")
        with self.assertRaisesRegex(LoopError, "in place of AGENTS.md"):
            loop.command(self.home, CELL, ShellConfig(), [], contained=True)


class PrepareTest(TempHomeTest):
    def settings_file(self) -> Path:
        return self.user / ".claude" / "settings.json"

    def test_prepare_says_the_prompts_were_accepted_in_a_new_settings_file(self) -> None:
        ClaudeCode().prepare(self.home, contained=True)
        self.assertEqual(
            json.loads(self.settings_file().read_text()), {"skipDangerousModePermissionPrompt": True}
        )
        self.assertEqual(os.listdir(self.settings_file().parent), ["settings.json"])

    def test_prepare_writes_where_claude_config_dir_says(self) -> None:
        folder = self.root / "config" / "claude"
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(folder)}):
            self.assertEqual(claude_code.user_settings_file(), folder / "settings.json")
            ClaudeCode().prepare(self.home, contained=True)
        self.assertTrue(json.loads((folder / "settings.json").read_text())["skipDangerousModePermissionPrompt"])
        self.assertFalse(self.settings_file().exists())

    def test_prepare_keeps_every_other_setting(self) -> None:
        path = self.settings_file()
        path.parent.mkdir()
        mine = {"model": "opus", "permissions": {"allow": ["Bash"]}, "skipDangerousModePermissionPrompt": False}
        path.write_text(json.dumps(mine))
        path.chmod(0o640)
        ClaudeCode().prepare(self.home, contained=True)
        self.assertEqual(json.loads(path.read_text()), {**mine, "skipDangerousModePermissionPrompt": True})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(os.listdir(path.parent), ["settings.json"])
        # Once it says so, the file is not written again.
        path.write_text('{"skipDangerousModePermissionPrompt": true,   "model": "opus"}')
        ClaudeCode().prepare(self.home, contained=True)
        self.assertEqual(path.read_text(), '{"skipDangerousModePermissionPrompt": true,   "model": "opus"}')

    def test_prepare_leaves_a_file_that_is_no_json_object_alone(self) -> None:
        path = self.settings_file()
        path.parent.mkdir()
        for text in ("[1, 2]", "{not json", ""):
            with self.subTest(text=text):
                path.write_text(text)
                with contextlib.redirect_stderr(io.StringIO()) as said:
                    ClaudeCode().prepare(self.home, contained=True)
                self.assertEqual(path.read_text(), text)
                [line] = said.getvalue().splitlines()
                self.assertIn(str(path), line)
                self.assertIn("ask once", line)

    def test_prepare_does_nothing_without_a_container(self) -> None:
        ClaudeCode().prepare(self.home, contained=False)
        self.assertFalse((self.user / ".claude").exists())
        self.assertFalse((self.user / ".claude.json").exists())

    def test_prepare_answers_the_welcome_and_the_trust_question_beforehand(self) -> None:
        ClaudeCode().prepare(self.home, contained=True)
        state = self.user / ".claude.json"
        self.assertEqual(
            json.loads(state.read_text()),
            {
                "hasCompletedOnboarding": True,
                "projects": {str(self.home.resolve()): {"hasTrustDialogAccepted": True}},
            },
        )
        # It holds what signs a person in elsewhere, so nobody else reads it.
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        self.assertNotIn(".adam-", " ".join(os.listdir(self.user)))

    def test_prepare_keeps_what_claude_code_wrote_into_its_state_file(self) -> None:
        state = self.user / ".claude.json"
        home = str(self.home.resolve())
        theirs: dict[str, Any] = {
            "userID": "abc",
            "hasCompletedOnboarding": False,
            "projects": {
                home: {"allowedTools": [], "hasTrustDialogAccepted": False},
                "/elsewhere": {"hasTrustDialogAccepted": False},
            },
        }
        state.write_text(json.dumps(theirs))
        ClaudeCode().prepare(self.home, contained=True)
        found = json.loads(state.read_text())
        self.assertEqual(found["userID"], "abc")
        self.assertTrue(found["hasCompletedOnboarding"])
        self.assertEqual(found["projects"][home], {"allowedTools": [], "hasTrustDialogAccepted": True})
        self.assertEqual(found["projects"]["/elsewhere"], {"hasTrustDialogAccepted": False})
        # Once both are answered, the file is not written again.
        before = state.read_text() + " "
        state.write_text(before)
        ClaudeCode().prepare(self.home, contained=True)
        self.assertEqual(state.read_text(), before)

    def test_prepare_writes_the_state_where_claude_config_dir_says(self) -> None:
        folder = self.root / "config" / "claude"
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(folder)}):
            self.assertEqual(claude_code.user_state_file(), folder / ".claude.json")
            ClaudeCode().prepare(self.home, contained=True)
        self.assertTrue(json.loads((folder / ".claude.json").read_text())["hasCompletedOnboarding"])
        self.assertFalse((self.user / ".claude.json").exists())

    def test_prepare_leaves_a_state_file_that_is_no_json_object_alone(self) -> None:
        state = self.user / ".claude.json"
        state.write_text("[]")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            ClaudeCode().prepare(self.home, contained=True)
        self.assertEqual(state.read_text(), "[]")
        [line] = said.getvalue().splitlines()
        self.assertIn(str(state), line)
        self.assertIn("trust the home", line)
        # Entries of the wrong kind inside it are replaced, not tripped over.
        state.write_text('{"projects": [], "hasCompletedOnboarding": "yes"}')
        ClaudeCode().prepare(self.home, contained=True)
        found = json.loads(state.read_text())
        self.assertTrue(found["projects"][str(self.home.resolve())]["hasTrustDialogAccepted"])
        self.assertIs(found["hasCompletedOnboarding"], True)


class RunContainedTest(TempHomeTest):
    def setUp(self) -> None:
        super().setUp()
        if os.geteuid() == 0:
            self.skipTest("root may write to anything, so no mount can be imitated")

    def make_home(self, name: str = "home", network: bool = True) -> Path:
        """A home for a cell, as its loop's container shows it: read-only but for wiki/ and workspace/."""
        home = self.root / name
        main_quietly(["init", str(home), "--contained"])
        if not network:
            config = home / "adam.toml"
            config.write_text(config.read_text().replace("network = true", "network = false"))
        for path in (home / "AGENTS.md", home / "adam.toml"):
            path.chmod(0o444)
        home.chmod(0o555)
        self.addCleanup(home.chmod, 0o755)
        return home

    def run_adam(self, home: Path) -> list[str]:
        with (
            mock.patch("adam.cli._is_listening", return_value=True),
            mock.patch("adam.cli.os.execvp") as execvp,
            mock.patch("adam.cli.os.chdir"),
        ):
            main(["run", "--home", str(home), "--contained", "-p", "hello"])
        return execvp.call_args.args[1]

    def refused(self, home: Path) -> str:
        with (
            mock.patch("adam.cli.os.execvp") as execvp,
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["run", "--home", str(home), "--contained"])
        execvp.assert_not_called()
        return str(stopped.exception.code)

    def test_a_contained_home_starts_the_loop_with_no_limits_of_its_own(self) -> None:
        home = self.make_home()
        self.assertEqual(uncontained(load_config(home)), [])
        command = self.run_adam(home)
        self.assertEqual(command[:4], ["claude", "-p", "hello", "--dangerously-skip-permissions"])
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertEqual(settings["permissions"], {"defaultMode": "bypassPermissions"})
        self.assertIn("Stop", settings["hooks"])
        self.assertNotIn("sandbox", settings)
        mcp = json.loads(command[command.index("--mcp-config") + 1])
        self.assertEqual(mcp["mcpServers"]["adam"]["url"], "http://daemon:8765/mcp")
        # The loop was prepared, so it never asks.
        accepted = json.loads((self.user / ".claude/settings.json").read_text())
        self.assertTrue(accepted["skipDangerousModePermissionPrompt"])

    def test_each_way_the_place_fails_to_hold_the_limits_is_refused(self) -> None:
        cases: list[tuple[str, str]] = [
            ("writable AGENTS.md", "AGENTS.md can be written to here; mount it read-only"),
            ("writable adam.toml", "adam.toml can be written to here; mount it read-only"),
            ("writable home", "itself can be written to here"),
            ("read-only wiki", "wiki cannot be written to here; mount it writable"),
            ("read-only workspace", "workspace cannot be written to here; mount it writable"),
            ("vault", "the vault at"),
            ("proxies", "the pool of proxies at"),
            ("profiles", "the browser profiles at"),
        ]
        for number, (case, expected) in enumerate(cases):
            with self.subTest(case):
                home = self.make_home(f"home-{number}")
                config = load_config(home)
                if case == "writable AGENTS.md":
                    (home / "AGENTS.md").chmod(0o644)
                elif case == "writable adam.toml":
                    (home / "adam.toml").chmod(0o644)
                elif case == "writable home":
                    home.chmod(0o755)
                elif case.startswith("read-only"):
                    folder = home / case.split()[1]
                    folder.chmod(0o555)
                    self.addCleanup(folder.chmod, 0o755)
                else:
                    shown = {
                        "vault": config.vault_file,
                        "proxies": config.proxies_file,
                        "profiles": config.profiles_folder,
                    }[case]
                    shown.parent.mkdir(parents=True, exist_ok=True)
                    if case == "profiles":
                        shown.mkdir()
                    else:
                        shown.write_text("{}")
                try:
                    [problem] = uncontained(load_config(home))
                    self.assertIn(expected, problem)
                    self.assertIn(problem, self.refused(home))
                finally:
                    # The daemon's state is under `~`, which the next case shares.
                    shutil.rmtree(self.user / ".adam", ignore_errors=True)

    def test_a_shell_kept_off_the_network_cannot_be_held(self) -> None:
        home = self.make_home(network=False)
        [problem] = uncontained(load_config(home))
        for expected in ("[shell] network = false cannot be held", "over the network",
                         "Set it to true", "without --contained"):
            self.assertIn(expected, problem)

    def test_every_problem_is_named_in_one_refusal(self) -> None:
        home = self.root / "open"
        main_quietly(["init", str(home), "--contained"])
        config = home / "adam.toml"
        config.write_text(config.read_text().replace("network = true", "network = false"))
        vault = load_config(home).vault_file
        vault.parent.mkdir(parents=True)
        vault.write_text("{}")
        message = self.refused(home)
        self.assertTrue(
            message.startswith(
                "adam: --contained means that the place the loop runs in, such as a cell's "
                "container, keeps the agent to its limits"
            ),
            message,
        )
        problems = [line for line in message.splitlines() if line.startswith("- ")]
        self.assertEqual(len(problems), 5, message)
        for expected in ("AGENTS.md", "adam.toml", "itself", "the vault at", "[shell] network"):
            self.assertIn(expected, message)
        # Nothing was prepared for a loop that was never started.
        self.assertFalse((self.user / ".claude").exists())


class InitContainedTest(TempHomeTest):
    def write_both(self) -> tuple[Path, Path]:
        default, cell = self.root / "default", self.root / "cell"
        main_quietly(["init", str(default)])
        main_quietly(["init", str(cell), "--contained"])
        return default, cell

    def test_init_without_the_flag_writes_exactly_the_packaged_templates(self) -> None:
        default, _ = self.write_both()
        for name in ("AGENTS.md", "adam.toml"):
            with self.subTest(name):
                packaged = resources.files("adam").joinpath("templates", name).read_text()
                # Plus the line that begins Adam's part of the instructions.
                self.assertEqual(_unmarked((default / name).read_text()), packaged)

    def test_a_cells_configuration_reaches_the_daemon_by_name(self) -> None:
        default, cell = self.write_both()
        config = load_config(cell)
        self.assertEqual((config.daemon.host, config.daemon.port), ("daemon", 8765))
        self.assertTrue(config.daemon.allow_remote)
        self.assertEqual(config.daemon.url, "http://daemon:8765/mcp")
        self.assertTrue(config.shell.network)
        text, before = (cell / "adam.toml").read_text(), (default / "adam.toml").read_text()
        daemon = text[: text.index("\n[browser]\n")]
        for expected in ("private network", "only the cell's two containers", "no port"):
            self.assertIn(expected, daemon)
        shell = text[text.index("\n[shell]\n") : text.index("\n[manager]\n")]
        self.assertIn("In a container this must stay true", shell)
        # Nothing else changes.
        note = shell[shell.index("# In a container") : shell.index("network = true")]
        self.assertEqual(
            text[text.index("\n[browser]\n") :].replace(note, ""),
            before[before.index("\n[browser]\n") :],
        )
        self.assertEqual(
            daemon[: daemon.index("# They ask")], before[: before.index("# They ask")]
        )

    def test_a_cells_instructions_differ_in_three_places(self) -> None:
        default, cell = self.write_both()
        text, before = (_unmarked((home / "AGENTS.md").read_text()) for home in (cell, default))
        where = text[text.index("## Where you work") : text.index("## Memory")]
        home_bullet = (
            "- `~`, your user's home folder, is your own as well, and stays from one\n"
            "  session to the next (see Shell).\n"
        )
        self.assertIn(home_bullet + "- `../AGENTS.md`", where)
        self.assertIn("you cannot write anywhere else", where)
        self.assertIn("it lives in `~/.ssh/` and nowhere else (see Shell).", where)
        shell = text[text.index("\n## Shell\n") : text.index("\n## Your manager\n")]
        for expected in (
            "container of its own",
            "write to `workspace/`, `../wiki/` and `~`",
            "stays from one session to the next",
            "`uv tool install`",
            "`pip install --user`",
            "`npm` with a prefix under `~`",
            "returns to that when the container is renewed",
            "not root",
            "still belongs in the wiki, not in `~`",
            "directly from this machine, under its own\naddress",
            "two visitors from two places",
            "no relay and no wrapper",
            "`ssh-keygen` in `~/.ssh/`",
            "public half only",
            "`localhost` in the browser",
        ):
            self.assertIn(expected, shell)
        websites = before[before.index("- Websites belong") : before.index("- Inside a command")]
        self.assertIn(websites, shell)
        # Where the loop cannot wake the agent itself, Adam's command does.
        for expected in (
            "Where your loop has no wake-ups of its own, as Codex has none",
            '`adam wake --in 45m "what to look at then"`',
            "from 1m to 24h",
            "`[wake-up]`",
            "`adam wake --list`",
        ):
            self.assertIn(expected, shell)
        for gone in ("[shell] network", "HTTPS_PROXY", "GIT_SSH_COMMAND", "bin/ssh",
                     "network of its own", "workspace/ssh"):
            self.assertNotIn(gone, text)
        # The rest is the same text.
        self.assertEqual(
            text[: text.index("\n## Shell\n")]
            .replace(home_bullet, "")
            .replace("`~/.ssh/` and nowhere", "`workspace/ssh/` and nowhere"),
            before[: before.index("\n## Shell\n")],
        )
        self.assertEqual(
            text[text.index("\n## Your manager\n") :], before[before.index("\n## Your manager\n") :]
        )


def _unmarked(text: str) -> str:
    """The instructions without the line that begins Adam's part."""
    return "".join(line for line in text.splitlines(True) if not line.startswith("<!-- adam:"))


def main_quietly(argv: list[str]) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        main(argv)


if __name__ == "__main__":
    unittest.main()
