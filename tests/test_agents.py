"""Exercise the operator CLI against a disposable checkout, with a stand-in for cell.sh."""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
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
        # In the version of the daemon there is, else in the checkout's.
        name="${3##*/}"
        version="$(sed -n "s/^$name-daemon [a-z]* adam:\\([^ ]*\\) .*/\\1/p" "$CALLS.ps" 2>/dev/null || true)"
        [ -z "$version" ] || [ -z "${OLD_INIT_SAYS:-}" ] || { echo "$OLD_INIT_SAYS" >&2; exit 2; }
        [ -n "$version" ] || { version="${VERSION:-1}"; [ -z "${INIT_STATUS:-}" ] || exit "$INIT_STATUS"; }
        mkdir -p "$3/home/wiki" "$3/home/workspace" "$3/state"
        [ -f "$3/home/adam.toml" ] || printf '[handoff]\\nport = 8766\\n' > "$3/home/adam.toml"
        if grep -qs "^edited" "$3/home/AGENTS.md"; then echo "kept AGENTS.md as it is"
        else echo "instructions $version" > "$3/home/AGENTS.md"; fi ;;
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
    [ "${UP_FAILS:-}" != "$5" ] || exit 1
    grep -q "^$5-" "$CALLS.ps" 2>/dev/null && exit 1
    printf '%s running adam:%s %s\\n' "$5-daemon" "${VERSION:-1}" "$3" "$5-loop" "${VERSION:-1}" "$3" >> "$CALLS.ps"
    echo "${ADAM_BROWSER_EXECUTABLE:-}" > "$CALLS.browser" ;;
  images) printf 'daemon:%s\\nloop:%s\\n' "${VERSION:-1}" "${VERSION:-1}" ;;
  ready)
    [ -z "${ON_READY:-}" ] || sh -c "$ON_READY"
    # Only the version that is broken does not come up.
    [ "$(grep -c "^$3-[a-z]* running " "$CALLS.ps")" = 2 ]
    ! grep -q "^$3-loop running adam:${BROKEN:-none} " "$CALLS.ps" ;;
  down)
    for name in "$@"; do :; done
    case "$*" in *--keep*)
      [ "$(grep -c "^$name-" "$CALLS.ps")" = 2 ]
      ! grep -q "^$name-" "$CALLS.kept" 2>/dev/null || exit 1
      grep "^$name-" "$CALLS.ps" | sed 's/ running / exited /' >> "$CALLS.kept" ;;
    *) [ -n "${DOWN_LEAVES:-}" ] || [ ! -f "$CALLS.kept" ] || sed -i.bak "/^$name-/d" "$CALLS.kept" ;; esac
    sed -i.bak "/^$name-/d" "$CALLS.ps" ;;
  restore)
    [ "${RESTORE_STATUS:-0}" = 0 ] || exit 1
    # What the new daemon still does before it is gone.
    [ -z "${LAST_WORDS:-}" ] || ! grep -q "^$3-" "$CALLS.kept" 2>/dev/null || sh -c "$LAST_WORDS"
    if grep -q "^$3-" "$CALLS.kept" 2>/dev/null; then
      sed -i.bak "/^$3-/d" "$CALLS.ps"; grep "^$3-" "$CALLS.kept" >> "$CALLS.ps"
      sed -i.bak "/^$3-/d" "$CALLS.kept"
    fi
    case "$*" in *--stopped) state=exited ;; *) state=running ;; esac
    sed -i.bak "s/^\\($3-[a-z]*\\) [a-z]* /\\1 $state /" "$CALLS.ps" ;;
  forget) [ -z "${FORGET_FAILS:-}" ] || [ ! -s "$CALLS.kept" ] || exit 1
    [ ! -f "$CALLS.kept" ] || sed -i.bak "/^$3-/d" "$CALLS.kept" ;;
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
  ps) name="${4#name=^/}"; name="${name%-(*}"
    [ ! -f "$CALLS.ps" ] || grep "^$name-" "$CALLS.ps" || true
    [ ! -f "$CALLS.kept" ] || sed -n "s/^\\($name-[a-z]*\\) /\\1-previous /p" "$CALLS.kept" ;;
  info) exit 0 ;;
  image) shift 4; for name in "$@"; do echo "id-$name"; done ;;
  container) shift 4; for name in "$@"; do
      sed -n "s/^$name [a-z]* adam:\\([^ ]*\\) .*/id-${name##*-}:\\1/p" "$CALLS.ps"
    done ;;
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

    def adam(self, *args: str, stdin: str = "", fails: bool | None = False, **env: str) -> str:
        result = subprocess.run(
            [sys.executable, self.cli, *args], env=self.env | env, input=stdin,
            capture_output=True, text=True, timeout=10,
        )
        if fails is not None:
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
        self.assertEqual(calls.count("down --name one"), 1)
        self.assertEqual(calls.count("down --keep --name one"), 1)
        self.assertEqual(calls.count("ready --name one"), 3)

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
        self.assertNotIn("down ", self.calls.read_text())

    def test_a_start_that_would_fail_does_not_stop_a_running_agent(self) -> None:
        self.adam("create", "one")
        home = (self.agent / "home/adam.toml").read_bytes()
        self.env |= {"REHEARSAL_STATUS": "1", "VERSION": "2"}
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
        self.assertNotIn("down ", self.calls.read_text())
        self.assertEqual((self.agent / "home/adam.toml").read_bytes(), home)
        self.adam("restart", "one")
        calls = self.calls.read_text().splitlines()
        rehearsal = max(i for i, call in enumerate(calls) if "--dry-run --settings" in call)
        self.assertLess(rehearsal, calls.index("down --keep --name one"))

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
case "$*" in *"/one-"*) echo "one-loop running adam:1 /another/folder" ;; esac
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

    def test_an_update_moves_a_running_agent_once(self) -> None:
        self.adam("create", "one")
        self.assertNotIn("moves it to", self.adam("status", "one"))
        self.env["VERSION"] = "2"
        self.assertIn("version: 1 (adam update one moves it to 2)", self.adam("status", "one"))
        self.assertIn("Updated one", self.adam("update", "one"))
        self.assertIn("version: 2\n", self.adam("status", "one"))
        self.assertEqual((self.agent / "home/AGENTS.md").read_text(), "instructions 2\n")
        self.assertEqual(self.containers("kept"), [])
        self.calls.write_text("")
        self.assertIn("this version already", self.adam("update", "one"))
        self.assertNotIn("down ", self.calls.read_text())
        ps = self.calls.with_suffix(".ps")
        for part in ("daemon", "loop"):
            ps.write_text(ps.read_text().replace(f"one-{part} running adam:2", f"one-{part} running adam:1"))
            self.assertIn("Updated one", self.adam("update", "one"))
        ps.write_text(ps.read_text().replace(" running adam:2", " exited adam:1"))
        self.assertIn("(adam restart one moves it to 2)", self.adam("status", "one"))

    def containers(self, kind: str = "ps") -> list[str]:
        file = self.calls.with_suffix(f".{kind}")
        return sorted(file.read_text().splitlines()) if file.exists() else []

    def test_an_agent_that_does_not_come_up_gets_back_what_it_had(self) -> None:
        self.adam("create", "one")
        home = self.agent / "home"
        before = {name: (home / name).read_bytes() for name in ("adam.toml", "AGENTS.md")}
        running = self.containers()
        self.config.write_text(self.config.read_text() + "human_speed = 2.0\n")
        self.env["VERSION"] = "2"
        for failure, value in (("UP_FAILS", "one"), ("BROKEN", "2"), ("INIT_STATUS", "1")):
            for command in ("update", "restart"):
                with self.subTest(failure=failure, command=command):
                    self.env[failure] = value
                    self.assertIn("one runs again as before", self.adam(command, "one", fails=True))
                    del self.env[failure]
                    self.assertEqual(self.containers(), running)
                    self.assertEqual(self.containers("kept"), [])
                    self.assertEqual({name: (home / name).read_bytes() for name in before}, before)
                    self.assertFalse((self.agent / "before-update.toml").exists())
        self.adam("restart", "one")
        self.assertIn("human_speed", (home / "adam.toml").read_text())
        self.assertEqual(self.containers("kept"), [])

    def test_an_old_agent_that_does_not_work_either_is_not_called_recovered(self) -> None:
        self.adam("create", "one")
        running = self.containers()
        self.env |= {"VERSION": "2", "BROKEN": "[12]"}
        output = self.adam("update", "one", fails=True)
        self.assertIn("the agent does not work", output)
        self.assertNotIn("runs again as before", output)
        self.assertEqual(self.containers(), running)
        # Nor after an update that was cut off, whichever command finds it.
        for command in ("start", "restart", "update"):
            self.cut_off()
            self.assertIn("the agent does not work", self.adam(command, "one", fails=True))
            self.assertEqual(self.containers(), running)
        # A version that works still gets its chance.
        self.env["BROKEN"] = "1"
        self.adam("update", "one")

    def cut_off(self) -> None:
        """An update that is killed while it waits for the new containers."""
        self.adam("update", "one", fails=True, ON_READY="kill -9 $(ps -o ppid= -p $PPID)")
        self.assertEqual(len(self.containers("kept")), 2)

    def test_an_update_that_was_cut_off_is_taken_back_first(self) -> None:
        self.adam("create", "one")
        home = self.agent / "home"
        running, settings = self.containers(), (home / "adam.toml").read_bytes()
        self.config.write_text(self.config.read_text() + "human_speed = 2.0\n")
        self.env["VERSION"] = "2"
        for moment in ("restore fails", "killed"):
            for command in ("update", "restart", "start"):
                with self.subTest(moment=moment, command=command):
                    if moment == "killed":
                        self.cut_off()
                    else:
                        output = self.adam("update", "one", fails=True, BROKEN="2", RESTORE_STATUS="1")
                        self.assertIn("adam restart one tries again", output)
                    self.assertEqual(self.containers("kept"), [row.replace(" running ", " exited ") for row in running])
                    self.assertIn("not finished", self.adam("status", "one"))
                    # Still broken: the retry has to end on the first containers again.
                    self.adam(command, "one", fails=command != "start", BROKEN="2")
                    self.assertEqual(self.containers(), running)
                    self.assertEqual((home / "adam.toml").read_bytes(), settings)
                    self.assertEqual((home / "AGENTS.md").read_text(), "instructions 1\n")
        # Settings that cannot be used do not stand in the way of going back.
        self.cut_off()
        good = self.config.read_text()
        self.config.write_text("[agent\n")
        self.adam("restart", "one", fails=True)
        self.assertEqual(self.containers(), running)
        self.config.write_text(good)
        self.adam("update", "one")
        self.assertIn("adam:2", self.containers()[0])

    def test_a_script_that_outlives_its_command_still_holds_the_agent(self) -> None:
        self.adam("create", "one")
        self.env |= {"VERSION": "2", "BROKEN": "2"}
        gate = self.calls.parent / "gate"
        # Killed while it goes back, as the script removes the new containers.
        self.adam("update", "one", fails=True,
                  LAST_WORDS=f"kill -9 $(ps -o ppid= -p $PPID); until [ -e '{gate}' ]; do sleep 0.05; done")
        try:
            for command in ("start", "restart", "update", "stop"):
                self.assertIn("Another adam command is changing one", self.adam(command, "one", fails=True))
        finally:
            gate.touch()
        end = time.monotonic() + 10
        while "Another" in (output := self.adam("start", "one", fails=None)) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn("runs again as before", output)
        self.assertEqual({row.split()[2] for row in self.containers()}, {"adam:1"})

    def test_half_an_agent_is_started_anew(self) -> None:
        self.adam("create", "one")
        ps = self.calls.with_suffix(".ps")
        ps.write_text(f"one-daemon running adam:1 {self.agent}\n")
        self.calls.write_text("")
        self.adam("restart", "one")
        self.assertNotIn("--keep", self.calls.read_text())
        self.assertEqual(len(self.containers()), 2)

    def test_only_one_command_changes_an_agent_at_a_time(self) -> None:
        self.adam("create", "one")
        running = self.containers()
        nested = f"! ADAM_AGENTS_DIR='{self.agent.parent}' '{sys.executable}' '{self.cli}' {{}} one 2>> '{self.calls}.nested'"
        for command in ("update", "restart", "start", "stop"):
            self.adam("update", "one", VERSION="2", ON_READY=nested.format(command))
            self.adam("update", "one", VERSION="1")
        self.assertEqual(Path(f"{self.calls}.nested").read_text().count("Another adam command is changing one"), 4)
        self.assertEqual(self.containers(), running)

    def test_a_stop_after_an_update_that_was_cut_off_starts_afresh(self) -> None:
        self.adam("create", "one")
        self.env |= {"VERSION": "2", "BROKEN": "2", "RESTORE_STATUS": "1"}
        self.adam("update", "one", fails=True)
        self.adam("stop", "one", fails=True, FORGET_FAILS="1", DOWN_LEAVES="1")
        self.assertIn("not finished", self.adam("status", "one"))
        self.adam("stop", "one")
        self.assertEqual(self.containers() + self.containers("kept"), [])
        self.env["BROKEN"] = "none"
        self.adam("start", "one")
        self.assertNotIn("not finished", self.adam("status", "one"))

    def test_old_containers_that_stay_do_not_undo_an_update(self) -> None:
        self.adam("create", "one")
        self.env |= {"VERSION": "2", "FORGET_FAILS": "1"}
        self.assertIn("Updated one", self.adam("update", "one"))
        self.assertEqual(len(self.containers("kept")), 2)
        del self.env["FORGET_FAILS"]
        self.adam("restart", "one")
        self.assertIn("adam:2", self.containers()[0])
        self.assertEqual(self.containers("kept"), [])

    def test_the_new_daemon_does_not_have_the_last_word_on_the_settings(self) -> None:
        self.adam("create", "one")
        file = self.agent / "home/adam.toml"
        settings = file.read_bytes()
        self.adam("update", "one", fails=True, VERSION="2", BROKEN="2", LAST_WORDS=f"echo mine > '{file}'")
        self.assertEqual(file.read_bytes(), settings)

    def test_old_containers_do_not_start_on_newer_settings(self) -> None:
        self.adam("create", "one")
        running = self.containers()
        file = self.agent / "home/adam.toml"
        settings = file.read_bytes()
        self.config.write_text(self.config.read_text() + "human_speed = 2.0\n")
        # A folder where the file was: nothing can be moved into its place.
        self.env |= {"VERSION": "2", "BROKEN": "2", "ON_READY": f"rm -f '{file}'; mkdir -p '{file}'"}
        for command in ("update", "start"):
            output = self.adam(command, "one", fails=True)
            self.assertIn("Could not put back the settings", output)
            self.assertIn("stay stopped", output)
            self.assertEqual(self.containers(), [row.replace(" running ", " exited ") for row in running])
        file.rmdir()
        del self.env["BROKEN"], self.env["ON_READY"]
        self.assertIn("runs again as before", self.adam("start", "one"))
        self.assertEqual(self.containers(), running)
        self.assertEqual(file.read_bytes(), settings)

    def test_settings_that_did_not_change_need_no_room_to_go_back(self) -> None:
        self.adam("create", "one")
        running = self.containers()
        home = self.agent / "home"
        self.addCleanup(home.chmod, 0o755)
        # No new file can be made there, as on a full disk.
        self.env |= {"VERSION": "2", "BROKEN": "2", "ON_READY": f"chmod 555 '{home}'"}
        self.assertIn("runs again as before", self.adam("update", "one", fails=True))
        self.assertEqual(self.containers(), running)

    def test_lost_settings_are_not_made_up(self) -> None:
        self.adam("create", "one")
        file = self.agent / "home/adam.toml"
        file.unlink()
        for command in (("restart", "one"), ("update", "one"), ("account", "list", "one")):
            self.assertIn("are gone", self.adam(*command, fails=True, VERSION="2"))
            self.assertFalse(file.exists())
        self.assertNotIn("down ", self.calls.read_text())
        self.adam("stop", "one")
        self.adam("start", "one")
        self.assertTrue(file.exists())

    def test_settings_the_daemon_replaced_are_not_read(self) -> None:
        self.adam("create", "one")
        file = self.agent / "home/adam.toml"
        elsewhere = self.calls.parent / "elsewhere"
        file.rename(elsewhere)
        content = elsewhere.read_bytes()
        self.env["VERSION"] = "2"
        file.symlink_to(elsewhere)
        self.assertIn("symbolic links", self.adam("update", "one", fails=True))
        file.unlink()
        with file.open("wb") as opened:
            opened.truncate(2**40)
        self.assertIn("not a settings file", self.adam("update", "one", fails=True))
        self.assertNotIn("down ", self.calls.read_text())
        self.assertEqual(elsewhere.read_bytes(), content)

    def test_an_update_of_all_agents_stops_at_the_first_that_fails(self) -> None:
        for name in ("four", "one", "three", "two"):
            self.adam("create", name)
        self.adam("stop", "four")
        self.env |= {"VERSION": "2", "UP_FAILS": "three"}
        output = self.adam("update", fails=True)
        self.assertIn("four is stopped", output)
        self.assertIn("Updated one", output)
        self.assertIn("Stopped at three", output)
        versions = {row.split()[0]: row.split()[2] for row in self.containers()}
        self.assertEqual({name: versions[f"{name}-loop"] for name in ("one", "three", "two")},
                         {"one": "adam:2", "three": "adam:1", "two": "adam:1"})
        del self.env["UP_FAILS"]
        output = self.adam("update")
        self.assertIn("one runs this version already. If you changed its settings, adam restart one", output)
        self.assertIn("Updated two", output)

    def test_an_edited_instructions_file_is_mentioned(self) -> None:
        self.adam("create", "one")
        instructions = self.agent / "home/AGENTS.md"
        instructions.write_text("edited\n")
        self.assertIn("kept AGENTS.md as it is", self.adam("restart", "one"))
        self.assertEqual(instructions.read_text(), "edited\n")

    def test_missing_instructions_are_not_replaced_in_silence(self) -> None:
        self.assertNotIn("was missing", self.adam("create", "one"))
        (self.agent / "home/AGENTS.md").unlink()
        self.assertIn("AGENTS.md was missing", self.adam("restart", "one"))
        self.assertTrue((self.agent / "home/AGENTS.md").exists())

    def test_old_instructions_that_cannot_be_put_back_are_tried_again(self) -> None:
        self.adam("create", "one")
        running = self.containers()
        self.env |= {"VERSION": "2", "BROKEN": "2"}
        output = self.adam("update", "one", fails=True, OLD_INIT_SAYS="No space left on device")
        self.assertIn("Could not put back the instructions", output)
        calls = self.calls.read_text().splitlines()
        back = calls.index("restore --name one --stopped")
        self.assertEqual(calls[back + 1:], [f"adam --cell {self.agent} init --instructions", "restore --name one"])
        self.assertEqual(self.containers(), running)
        output = self.adam("start", "one")
        self.assertIn("runs again as before", output)
        self.assertNotIn("cannot put back", output)
        self.assertEqual(self.calls.read_text().splitlines()[-1], "ready --name one")
        self.assertEqual((self.agent / "home/AGENTS.md").read_text(), "instructions 1\n")
        for never in ("adam: error: unrecognized arguments: --instructions",
                      "cell.sh: the image one-daemon runs on was built anew and can no longer be started."):
            output = self.adam("update", "one", fails=True, OLD_INIT_SAYS=never)
            self.assertIn("cannot put back its own part of AGENTS.md", output)
            self.assertIn("runs again as before", output)

    def test_a_stopped_agent_that_could_not_start_does_not_stop_an_update_of_all(self) -> None:
        self.adam("create", "one", "--no-start")
        (self.agent / ".proxies-pending").touch()
        self.config.write_text(self.config.read_text().replace('"chromium"', '"/gone/chrome"'))
        self.adam("create", "two")
        output = self.adam("update", VERSION="2")
        self.assertIn("one is stopped. adam start one", output)
        self.assertIn("Updated two", output)

    def test_other_installation_and_stopped_agent(self) -> None:
        self.adam("create", "one", "--no-start")
        ps = self.calls.with_suffix(".ps")
        ps.write_text("one-loop running adam:1 /another/folder\n")
        self.adam("stop", "one", fails=True)
        # Also where its containers are only set aside, as in an update.
        ps.write_text("")
        kept = self.calls.with_suffix(".kept")
        kept.write_text("one-loop running adam:1 /another/folder\n")
        self.assertIn("owns one-loop-previous", self.adam("stop", "one", fails=True))
        kept.write_text("")
        ps.write_text(f"one-loop exited adam:1 {self.agent}\n")
        self.assertIn("adam restart one", self.adam("update", "one"))
        self.assertNotIn("down ", self.calls.read_text())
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
