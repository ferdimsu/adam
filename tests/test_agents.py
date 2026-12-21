"""Exercise the operator CLI against a disposable checkout, with a stand-in for cell.sh."""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

_CELL = """#!/bin/sh
set -eu
echo "$*" >> "$CALLS"
case "$1" in
  adam)
    case "$4" in
      init)
        cat > /dev/null
        [ -z "${INIT_STATUS:-}" ] || exit "$INIT_STATUS"
        mkdir -p "$3/home/wiki" "$3/home/workspace" "$3/state"
        printf '[handoff]\\nport = 8766\\n' > "$3/home/adam.toml" ;;
      proxy|account)
        [ -f "$3/home/adam.toml" ] || exit 1
        cat > "$CALLS.stdin"; exit "${INPUT_STATUS:-0}" ;;
    esac ;;
  check)
    if [ -n "${CHECK_OUTPUT:-}" ]; then echo "$CHECK_OUTPUT"
    else echo '{"completed":true,"title":"ok"}'; fi
    exit "${CHECK_STATUS:-0}" ;;
  up)
    case "$*" in *--dry-run*) exit "${REHEARSAL_STATUS:-0}" ;; esac
    printf '%s running %s\\n' "$5-daemon" "$3" "$5-loop" "$3" > "$CALLS.ps"
    echo "${ADAM_BROWSER_EXECUTABLE:-}" > "$CALLS.browser" ;;
  down) : > "$CALLS.ps" ;;
esac
"""


class AgentCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.cli = root / "deploy" / "agents.py"
        cell = self.cli.parent / "cell" / "cell.sh"
        cell.parent.mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "deploy" / "agents.py", self.cli)
        cell.write_text(_CELL)
        cell.chmod(0o755)
        docker = root / "docker"
        docker.write_text("""#!/bin/sh
case "$1" in
  ps) if [ -f "$CALLS.ps" ]; then cat "$CALLS.ps"; fi ;;
  info) exit 0 ;;
  *) exit 1 ;;
esac
""")
        docker.chmod(0o755)
        self.agent = root / "agents" / "one"
        self.config = self.agent / "adam.toml"
        self.calls = root / "calls"
        self.env = {
            "ADAM_AGENTS_DIR": str(self.agent.parent),
            "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(self.calls),
            "HOME": str(root),
        }

    def adam(self, *args: str, stdin: str = "", fails: bool = False) -> str:
        result = subprocess.run(
            [sys.executable, self.cli, *args], env=self.env, input=stdin,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, not fails, (result.stdout, result.stderr))
        return result.stdout + result.stderr

    def test_create_checks_then_starts_and_remembers_codex(self) -> None:
        self.adam("create", "one", "--loop", "codex", "--browser", "chromium", "--port", "8877")
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["agent"]["loop"], "codex")
        self.assertEqual(config["agent"]["browser"], "chromium")
        self.assertEqual(config["handoff"]["port"], 8877)
        home = tomllib.loads((self.agent / "home" / "adam.toml").read_text())
        self.assertEqual(home["handoff"]["port"], 8877)
        calls = self.calls.read_text().splitlines()
        self.assertIn("build", calls)
        self.assertIn(f"adam --cell {self.agent} init --contained", calls)
        up = f"up --cell {self.agent} --name one --loop codex"
        check = next(call for call in calls if call.startswith("check --cell "))
        self.assertLess(calls.index(check), calls.index(up))
        self.adam("stop", "one")
        self.adam("start", "one")
        self.adam("restart", "one")
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls.count(up), 3)
        self.assertEqual(calls.count("down --name one"), 2)

    def test_browser_change_checks_before_saving_and_persists_on_start(self) -> None:
        self.adam("create", "one", "--no-start")
        self.assertNotIn("up --cell", self.calls.read_text())
        before = self.config.read_bytes()
        self.env["CHECK_STATUS"] = "9"
        self.calls.write_text("")
        self.adam("browser", "set", "one", "image:example/browser:1", fails=True)
        self.assertIn("check --cell", self.calls.read_text())
        self.assertEqual(self.config.read_bytes(), before)
        del self.env["CHECK_STATUS"]
        browser = self.calls.parent / "custom browser" / "chrome"
        browser.parent.mkdir()
        browser.touch(mode=0o755)
        self.adam("browser", "set", "one", str(browser))
        old = tomllib.loads((self.agent / "home/adam.toml").read_text())["browser"]
        self.adam("start", "one")
        self.assertEqual(self.calls.with_suffix(".browser").read_text().strip(), str(browser))
        new = tomllib.loads((self.agent / "home/adam.toml").read_text())["browser"]
        self.assertNotEqual(old["profiles_dir"], new["profiles_dir"])
        self.adam("browser", "set", "one", "chromium")
        self.adam("restart", "one")
        self.assertEqual(old, tomllib.loads((self.agent / "home/adam.toml").read_text())["browser"])

    def test_bad_check_does_not_stop_a_running_agent(self) -> None:
        self.adam("create", "one")
        for reply in ("wrong entrypoint", '{"completed": true, "title": "wrong"}'):
            self.env["CHECK_OUTPUT"] = reply
            self.adam("restart", "one", fails=True)
        self.assertNotIn("down --name", self.calls.read_text())

    def test_a_start_that_would_fail_does_not_stop_a_running_agent(self) -> None:
        self.adam("create", "one")
        home = (self.agent / "home/adam.toml").read_bytes()
        self.env["REHEARSAL_STATUS"] = "1"
        for command in ("restart", "update"):
            self.adam(command, "one", fails=True)
        del self.env["REHEARSAL_STATUS"]
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            text = self.config.read_text()
            old = tomllib.loads(text)["handoff"]["port"]
            self.config.write_text(text.replace(f"port = {old}", f"port = {port}"))
            self.assertIn(f"127.0.0.1:{port}", self.adam("restart", "one", fails=True))
        self.assertNotIn("down --name", self.calls.read_text())
        self.assertEqual((self.agent / "home/adam.toml").read_bytes(), home)
        self.adam("restart", "one")
        calls = self.calls.read_text().splitlines()
        rehearsal = max(i for i, call in enumerate(calls) if "--dry-run --settings" in call)
        self.assertLess(rehearsal, calls.index("down --name one"))

    def test_a_running_agent_keeps_its_own_desk_port(self) -> None:
        with socket.socket() as desk:
            desk.bind(("127.0.0.1", 0))
            port = desk.getsockname()[1]
        self.adam("create", "one", "--port", str(port))
        with socket.socket() as desk:
            desk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            desk.bind(("127.0.0.1", port))
            desk.listen()
            self.adam("restart", "one")

    def test_status_shows_the_agents_after_one_that_fails(self) -> None:
        self.adam("create", "one", "--no-start")
        self.adam("create", "two", "--no-start")
        docker = self.calls.parent / "docker"
        docker.write_text("""#!/bin/sh
case "$*" in *"/one-"*) echo "one-loop running /another/folder" ;; esac
""")
        output = self.adam("status", fails=True)
        self.assertIn("Another installation owns one-loop", output)
        self.assertIn("two   loop: stopped   daemon: stopped", output)

    def test_rejects_agent_written_bundles_and_options_before_check(self) -> None:
        self.adam("create", "one")
        self.calls.write_text("")
        folder = self.agent / "home/workspace"
        (folder / "chrome").touch(mode=0o755)
        link = self.calls.parent / "bundle"
        link.symlink_to(folder)
        self.adam("browser", "set", "one", str(link / "chrome"), fails=True)
        (self.agent / "daemon-options").symlink_to(folder / "chrome")
        self.adam("restart", "one", fails=True)
        self.assertFalse(self.calls.read_text())

    def test_other_installation_and_stopped_agent(self) -> None:
        self.adam("create", "one", "--no-start")
        ps = self.calls.with_suffix(".ps")
        ps.write_text("one-loop running /another/folder\n")
        self.adam("stop", "one", fails=True)
        ps.write_text(f"one-loop exited {self.agent}\n")
        self.adam("update", "one")
        self.assertNotIn("down --name", self.calls.read_text())
        self.assertNotIn("up --cell", self.calls.read_text())

    def test_proxy_and_account_read_stdin_without_logging_secrets(self) -> None:
        self.adam("create", "one", "--no-start")
        for args, value in (
            (["proxy", "add", "one"], "http://user:example-secret@host:80"),
            (["account", "set", "one", "github", "--secret", "password"], "example-secret"),
        ):
            output = self.adam(*args, stdin=value + "\n")
            self.assertEqual(self.calls.with_suffix(".stdin").read_text(), value + "\n")
            self.assertNotIn("example-secret", output)
        output = self.adam("proxy", "add", "one", "http://user:example-secret@host:80", fails=True)
        calls = self.calls.read_text()
        self.assertNotIn("example-secret", calls + output + self.config.read_text())
        self.assertIn(f"adam --cell {self.agent} proxy add\n", calls)
        self.assertIn(f"adam --cell {self.agent} account set github --secret password\n", calls)

    def test_create_rejects_invalid_names_and_existing_directories(self) -> None:
        self.agent.mkdir(parents=True)
        self.config.write_text("untouched")
        for name in ("../outside", "a/b", "one"):
            self.adam("create", name, fails=True)
        self.assertEqual(self.config.read_text(), "untouched")
        self.assertFalse(self.calls.exists())

    def test_proxy_import_failure_blocks_start_until_retry(self) -> None:
        proxies = self.calls.parent / "proxies"
        proxies.write_text("http://user:example-secret@host:80\n")
        self.env["INPUT_STATUS"] = "1"
        output = self.adam("create", "one", "--proxies", str(proxies), fails=True)
        self.assertIn("adam proxy add one", output)
        self.assertNotIn("example-secret", output + self.calls.read_text())
        self.adam("start", "one", fails=True)
        self.assertNotIn("up --cell", self.calls.read_text())
        del self.env["INPUT_STATUS"]
        self.adam("proxy", "add", "one", stdin=proxies.read_text())
        self.adam("start", "one")
        self.assertIn("up --cell", self.calls.read_text())

    def test_a_create_that_stopped_half_way_can_be_finished(self) -> None:
        proxies = self.calls.parent / "proxies"
        proxies.write_text("http://user:example-secret@host:80\n")
        self.env["INIT_STATUS"] = "1"
        self.adam("create", "one", "--proxies", str(proxies), fails=True)
        self.assertEqual(self.agent.stat().st_mode & 0o777, 0o700)
        self.assertEqual([path.name for path in self.agent.parent.iterdir()], ["one"])
        del self.env["INIT_STATUS"]
        self.assertIn("adam proxy add one", self.adam("start", "one", fails=True))
        self.adam("proxy", "add", "one", stdin=proxies.read_text())
        # Creating the home first did not take the proxies from the input.
        self.assertEqual(self.calls.with_suffix(".stdin").read_text(), proxies.read_text())
        self.adam("start", "one")

    def test_ports_are_reserved_even_for_agents_that_have_not_started(self) -> None:
        self.adam("create", "one", "--no-start")
        self.adam("create", "two", "--no-start")
        second = self.agent.parent / "two/adam.toml"
        self.assertNotEqual(tomllib.loads(self.config.read_text())["handoff"]["port"],
                            tomllib.loads(second.read_text())["handoff"]["port"])
