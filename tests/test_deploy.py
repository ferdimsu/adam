"""The scripts that make a cell: `deploy/cell/cell.sh` and the check it runs on an agent home."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from adam.config import load_config
from adam.home import init_home

_CELL_FOLDER = Path(__file__).resolve().parent.parent / "deploy" / "cell"
_CELL = _CELL_FOLDER / "cell.sh"
_spec = importlib.util.spec_from_file_location("adam_cell_preflight", _CELL_FOLDER / "preflight.py")
assert _spec is not None and _spec.loader is not None
preflight: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(preflight)


def _version() -> str:
    """This checkout's version of Adam, as cell.sh ends its images' names with it."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("ADAM_")}
    names = subprocess.run(["bash", str(_CELL), "images"], env=env, capture_output=True, text=True, check=True)
    return names.stdout.split()[1].removeprefix("adam-loop:")


VERSION = _version() if shutil.which("bash") else ""
DAEMON = f"adam-daemon:chromium-{VERSION}"

# What a home for a cell has under [daemon]: the daemon's name on the cell's network.
ON_NETWORK = '[daemon]\nhost = "daemon"\nallow_remote = true\n'


class PreflightTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-deploy-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.home = folder / "home"
        self.state = folder / "state"
        self.state.mkdir()
        init_home(self.home)

    def problems(
        self,
        browser: str = "",
        tables: str = ON_NETWORK,
        moved: dict[str, Path] | None = None,
        *,
        screen: tuple[int, int] | None = (1920, 1080),
        no_browser: str | None = None,
    ) -> list[str]:
        """What the check finds; `moved` puts the vault, proxies or profiles elsewhere."""
        places = {
            "vault": self.state / "vault.json",
            "proxies": self.state / "proxies.json",
            "profiles": self.state / "profiles",
        } | (moved or {})
        (self.home / "adam.toml").write_text(
            f'[vault]\nfile = "{places["vault"]}"\n'
            f'[proxies]\nfile = "{places["proxies"]}"\n'
            f"{tables}"
            f'[browser]\nprofiles_dir = "{places["profiles"]}"\n{browser}'
        )
        found: list[str] = preflight.problems(
            load_config(self.home), self.state, screen=screen, no_browser=no_browser
        )
        return found

    def run_main(self) -> tuple[int, str, str]:
        """The script's status, its output and its errors, for the home as it is."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = preflight.main([str(self.home), str(self.state)])
        return status, out.getvalue(), err.getvalue()

    def run_main_with_a_browser(self) -> tuple[int, str, str]:
        """The same in a container that has a browser, whatever this machine has."""
        with mock.patch.object(preflight, "find_chrome", lambda: Path("/usr/bin/chromium")):
            return self.run_main()

    def test_a_home_for_a_cell_passes(self) -> None:
        self.assertEqual(self.problems(), [])
        self.assertEqual(self.problems("window_size = [1920, 1080]\n"), [])

    def test_a_shell_that_cannot_reach_the_daemon_is_refused(self) -> None:
        (problem,) = self.problems(tables=ON_NETWORK + "[shell]\nnetwork = false\n")
        self.assertIn("[shell] network must be true", problem)

    def test_a_browser_the_image_does_not_have_is_refused(self) -> None:
        (problem,) = self.problems('executable = "/opt/none/browser"\n')
        self.assertIn("[browser] executable", problem)
        self.assertIn("'/opt/none/browser'", problem)
        self.assertIn("leave executable out", problem)

    def test_a_browser_the_image_has_may_be_named(self) -> None:
        browser = self.state / "browser"
        browser.write_text("#!/bin/sh\n")
        browser.chmod(0o755)
        self.assertEqual(self.problems(f'executable = "{browser}"\n'), [])

    def test_an_image_without_a_browser_is_refused_unless_the_home_names_one(self) -> None:
        (problem,) = self.problems(no_browser="Google Chrome was not found.")
        self.assertIn("no browser Adam can start", problem)
        self.assertIn("Google Chrome was not found.", problem)
        browser = self.state / "browser"
        browser.write_text("#!/bin/sh\n")
        browser.chmod(0o755)
        self.assertEqual(self.problems(f'executable = "{browser}"\n', no_browser="none"), [])

    def test_the_script_measures_by_the_display_and_the_browser_of_its_container(self) -> None:
        def none() -> None:
            raise preflight.ChromeError("no browser here")

        self.problems("window_size = [1400, 900]\n")
        with mock.patch.dict(os.environ, {"ADAM_SCREEN": "1280x1024x24"}):
            status, _, err = self.run_main()
        self.assertEqual(status, 1)
        self.assertIn("1280 x 1024", err)
        with mock.patch.dict(os.environ, {"ADAM_SCREEN": "1920x1080x24"}), mock.patch.object(preflight, "find_chrome", none):
            status, _, err = self.run_main()
        self.assertEqual(status, 1)
        self.assertIn("no browser here", err)
        self.assertNotIn("window_size", err)

    def test_a_window_larger_than_the_images_display_is_refused(self) -> None:
        (problem,) = self.problems("window_size = [1920, 1200]\n")
        self.assertIn("1920 x 1200", problem)
        self.assertIn("1920 x 1080", problem)
        (problem,) = self.problems("window_size = [1400, 900]\n", screen=(1280, 1024))
        self.assertIn("1280 x 1024", problem)

    def test_a_window_is_not_measured_without_a_display_to_measure_it_by(self) -> None:
        # An image that states no display, and a browser that opens no window.
        self.assertEqual(self.problems("window_size = [4000, 3000]\n", screen=None), [])
        self.assertEqual(self.problems("window_size = [4000, 3000]\nheadless = true\n"), [])

    def test_the_display_is_read_as_the_image_states_it(self) -> None:
        for stated, expected in (
            ("1920x1080x24", (1920, 1080)),
            ("1280x1024", (1280, 1024)),
            (" 2560x1440x24\n", (2560, 1440)),
            ("", None),
            ("large", None),
            ("1920x", None),
            (None, None),
        ):
            with self.subTest(stated=stated):
                self.assertEqual(preflight.screen_size(stated), expected)

    def test_what_must_outlive_the_container_has_to_be_in_the_state_folder(self) -> None:
        elsewhere = self.state.parent / "elsewhere"
        for table, moved in (
            ("[vault] file", {"vault": elsewhere / "vault.json"}),
            ("[proxies] file", {"proxies": elsewhere / "proxies.json"}),
            ("[browser] profiles_dir", {"profiles": elsewhere / "profiles"}),
        ):
            with self.subTest(table=table):
                (problem,) = self.problems(moved=moved)
                self.assertIn(table, problem)
                self.assertIn("outlives", problem)

    def test_a_folder_the_containers_user_cannot_write_is_named(self) -> None:
        workspace = self.home / "workspace"
        workspace.chmod(0o500)
        self.addCleanup(workspace.chmod, 0o700)
        (problem,) = self.problems()
        self.assertIn(str(workspace), problem)
        self.assertIn("chown", problem)

    def test_the_tools_are_reached_by_the_daemons_name_and_the_desk_is_published(self) -> None:
        self.problems(tables=ON_NETWORK + '[handoff]\nhost = "::1"\nport = 9002\n')
        self.assertEqual(preflight.publishing(load_config(self.home)), ("daemon", "[::1]:9002"))
        self.problems(tables=ON_NETWORK + '[handoff]\nhost = "localhost"\n')
        self.assertEqual(preflight.publishing(load_config(self.home)), ("daemon", "127.0.0.1:8766"))

    def test_an_address_is_not_a_name_and_the_lines_to_set_are_given(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1", "10.0.0.5", "1234", "daemon.internal"):
            with self.subTest(host=host):
                (problem,) = self.problems(
                    tables=f'[daemon]\nhost = "{host}"\nallow_remote = true\n'
                )
                self.assertIn(f"[daemon] host is {host!r}", problem)
                self.assertIn('host = "daemon"', problem)
                self.assertIn("allow_remote = true", problem)

    def test_the_desk_cannot_be_published_on_a_host_name(self) -> None:
        (problem,) = self.problems(
            tables=ON_NETWORK + '[handoff]\nhost = "desk"\nbase_url = "http://desk:8766"\n'
        )
        self.assertIn("[handoff] host", problem)
        self.assertIn("IP address", problem)

    def test_the_script_gets_one_line_or_the_reasons(self) -> None:
        self.problems()
        self.assertEqual(self.run_main_with_a_browser()[:2], (0, "daemon 127.0.0.1:8766\n"))
        self.problems(tables="")
        status, out, err = self.run_main_with_a_browser()
        self.assertEqual((status, out), (1, ""))
        self.assertIn("preflight: [daemon] host", err)

    def test_a_host_name_is_one_label(self) -> None:
        for host, expected in (
            ("daemon", True),
            ("cell-7", True),
            ("Daemon", True),
            ("localhost", False),
            ("LOCALHOST", False),
            ("1234", False),
            ("127.0.0.1", False),
            ("::1", False),
            ("daemon.internal", False),
            ("-daemon", False),
            ("daemon_1", False),
            ("", False),
            ("a" * 64, False),
        ):
            with self.subTest(host=host):
                self.assertEqual(preflight.is_host_name(host), expected)



# What cell.sh asks Docker during `up`, answered without Docker: both images
# are there, no container of the cell is (unless $CONTAINER_RUNNING says
# whether one runs), its network once made, the runtimes are runc and those
# in $RUNTIMES, the loop's check finds the daemon's name, and the daemon's check
# answers $PREFLIGHT (default: that name and the desk's address). An image
# was built for $IMAGE_PLATFORM (default: linux/arm64). Every call is written
# to $DOCKER_CALLS, one word a line, with a line `== docker` before each.
_DOCKER = """#!/bin/sh
{ echo "== docker"; for word in "$@"; do echo "$word"; done; } >> "$DOCKER_CALLS"
case "$1" in
  image)
    for image in "$@"; do
      [ "$image" != "${MISSING_IMAGE-}" ] || { echo "${IMAGE_ERROR-Error response from daemon: No such image: $image}" >&2; exit 1; }
    done
    case "$*" in *Architecture*) echo "${IMAGE_PLATFORM-linux/arm64}" ;; esac ;;
  container)
    case "$*" in
      *"{{.Image}} t-daemon") echo "sha256:$RUNNING_DAEMON"; exit ;;
    esac
    [ -n "${CONTAINER_RUNNING-}" ] || { echo "Error response from daemon: No such container" >&2; exit 1; }
    case "$*" in *Running*) echo "$CONTAINER_RUNNING" ;; esac ;;
  network)
    case "$2" in
      create) : > "$DOCKER_CALLS.network" ;;
      *)
        [ -e "$DOCKER_CALLS.network" ] || exit 1
        case "$*" in *Labels*|*.Name*) echo t ;; *IPAM*) echo "172.30.0.0/16 " ;; esac ;;
    esac ;;
  info)
    case "$*" in
      *DefaultRuntime*) echo runc ;;
      *) printf '%s\\n' io.containerd.runc.v2 runc ${RUNTIMES-} ;;
    esac ;;
  run)
    case "$*" in
      *--detach*) ;;
      *preflight.py*) echo "${PREFLIGHT-daemon 127.0.0.1:8766}"; exit "${PREFLIGHT_STATUS-0}" ;;
      *"adam check"*) echo '{"completed": true, "title": "ok"}'; exit "${CHECK_STATUS-0}" ;;
      *) echo daemon ;;
    esac ;;
  build) ;;
  ps) [ -z "${RUNNING_DAEMON-}" ] || printf '%s\\n' t-loop t-daemon-previous t-daemon ;;
  *) echo "docker stand-in: unexpected docker $*" >&2; exit 2 ;;
esac
"""


def _calls(file: Path) -> list[list[str]]:
    """What the stand-in was called with, one list of words a call."""
    calls: list[list[str]] = []
    for word in file.read_text().splitlines() if file.exists() else []:
        if word == "== docker":
            calls.append([])
        else:
            calls[-1].append(word)
    return calls


class _WithDocker(unittest.TestCase):
    """A folder with a cell's home in it and the stand-in for Docker on the PATH."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-cell-test-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.folder = folder
        self.cell = folder / "cell"
        for part in ("wiki", "workspace"):
            (self.cell / "home" / part).mkdir(parents=True)
        (self.cell / "home" / "adam.toml").write_text("")
        bin_folder = folder / "bin"
        bin_folder.mkdir()
        docker = bin_folder / "docker"
        docker.write_text(_DOCKER)
        docker.chmod(0o755)
        self.calls = folder / "docker-calls"
        kept = {
            key: value
            for key, value in os.environ.items()
            if key not in (
                "ADAM_BASE_IMAGE", "ADAM_DAEMON_PLATFORM", "ADAM_IMAGE", "ADAM_LOOP_IMAGE",
                "ADAM_BROWSER_EXECUTABLE", "CHECK_STATUS", "PREFLIGHT_STATUS", "MISSING_IMAGE",
            )
        }
        self.env = kept | {
            "PATH": f"{bin_folder}{os.pathsep}{os.environ.get('PATH', '')}",
            "DOCKER_CALLS": str(self.calls),
        }

    def cell_sh(self, *arguments: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(_CELL), *arguments],
            env=self.env | env,
            capture_output=True,
            text=True,
            check=False,
        )

    def docker(self, *start: str) -> list[list[str]]:
        """The calls of Docker that began with these words."""
        return [call for call in _calls(self.calls) if tuple(call[: len(start)]) == start]


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellCheckTest(_WithDocker):
    def test_check_runs_the_image_entrypoint_with_only_the_settings_and_no_network(self) -> None:
        (self.cell / "daemon-image").write_text("browser:7\n")
        (self.cell / "daemon-options").write_text("--env\nADAM_SCREEN=1920x1080x24\n--memory=2g\n")
        other = self.folder / "other.json"
        other.write_text("{}")
        result = self.cell_sh(
            "check", "--cell", str(self.cell), "--seccomp", str(other),
            ADAM_IMAGE="other:1", IMAGE_PLATFORM="linux/amd64",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"completed": True, "title": "ok"})
        settings, run = self.docker("run")
        home = self.cell / "home"
        self.assertIn("/opt/adam-daemon/preflight.py", settings)
        self.assertEqual(settings[settings.index("--network") + 1], "none")
        self.assertIn("ADAM_SCREEN=1920x1080x24", settings)
        self.assertNotIn("--memory=2g", settings)
        for folder in ("/home/adam/.adam", home / "wiki", home / "workspace"):
            self.assertIn(f"{folder}:uid=1000,gid=1000,mode=0700", settings)
        self.assertEqual(run[-7:-1], ["--", "browser:7", "adam", "check", "--home", str(home)])
        self.assertTrue(run[-1].startswith("data:text/html,"))
        for flag, value in (
            ("--platform", "linux/amd64"), ("--security-opt", f"seccomp={other}"),
            ("--env", "ADAM_SCREEN=1920x1080x24"), ("--shm-size", "2g"),
            ("--network", "none"), ("--user", "1000:1000"),
        ):
            self.assertEqual(run[run.index(flag) + 1], value)
        self.assertIn("--rm", run)
        self.assertIn("--memory=2g", run)
        self.assertNotIn("--entrypoint", run)
        self.assertNotIn("--publish", run)
        for call in (settings, run):
            self.assertNotIn("--mount", call)
            volumes = [call[i + 1] for i, flag in enumerate(call) if flag == "--volume"]
            self.assertEqual(volumes, [f"{home}/adam.toml:{home}/adam.toml:ro"])
        self.assertFalse((self.cell / "state").exists())
        self.assertFalse((self.cell / "loop").exists())

    def test_the_check_leaves_out_options_a_throwaway_container_cannot_take(self) -> None:
        (self.cell / "daemon-options").write_text("\n".join((
            "--restart", "always", "--restart=always", "--network", "bridge", "--name=other",
            "-p", "127.0.0.1:9000:9000", "-p9001:9001", "--detach", "-d",
            "--cap-add", "SYS_ADMIN", "--shm-size=4g", "--env", "PLACE=a b",
        )))
        result = self.cell_sh("check", "--cell", str(self.cell))
        self.assertEqual(result.returncode, 0, result.stderr)
        _, run = self.docker("run")
        end = run.index("--")
        self.assertEqual(
            run[end - 5 : end], ["--cap-add", "SYS_ADMIN", "--shm-size=4g", "--env", "PLACE=a b"]
        )
        self.assertEqual([run[i + 1] for i, word in enumerate(run) if word == "--network"], ["none"])
        for word in run[: end - 5]:
            self.assertNotRegex(word, r"restart|bridge|other|900|detach|^-[dp]")

    def test_invalid_settings_stop_the_check_before_starting_the_browser(self) -> None:
        result = self.cell_sh("check", "--cell", str(self.cell), PREFLIGHT_STATUS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not fit", result.stderr)
        self.assertEqual(result.stdout, "")
        (settings,) = self.docker("run")
        self.assertIn("/opt/adam-daemon/preflight.py", settings)

    def test_check_needs_both_images(self) -> None:
        result = self.cell_sh(
            "check", "--cell", str(self.cell), ADAM_LOOP_IMAGE="loop:1", MISSING_IMAGE="loop:1",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("no image loop:1", result.stderr)
        self.assertEqual(self.docker("run"), [])

    def test_a_failed_check_fails_the_command(self) -> None:
        result = self.cell_sh("check", "--cell", str(self.cell), CHECK_STATUS="9")
        self.assertEqual(result.returncode, 9)

    def test_a_bundle_reaches_the_check_preflight_and_daemon_but_never_the_loop(self) -> None:
        folder = self.folder / "linux browser"
        folder.mkdir()
        executable = folder / "chrome $HOME"
        executable.touch(mode=0o755)
        for command in ("check", "up"):
            result = self.cell_sh(
                command, "--cell", str(self.cell), ADAM_BROWSER_EXECUTABLE=str(executable),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        settings, smoke, loop_check, preflight, daemon, loop = self.docker("run")
        for run in (settings, smoke, preflight, daemon):
            self.assertIn(f"{folder}:/opt/adam-browser-bundle:ro", run)
            self.assertIn("ADAM_CHROME=/opt/adam-browser-bundle/chrome $HOME", run)
        for run in (loop_check, loop):
            self.assertNotIn(str(folder), " ".join(run))
            self.assertNotIn("ADAM_CHROME", " ".join(run))

    def test_a_bad_bundle_is_refused_before_any_container_runs(self) -> None:
        bad = self.folder / "bad:source"
        bad.mkdir()
        (bad / "chrome").touch(mode=0o755)
        link = self.folder / "browser"
        link.symlink_to(self.folder / "bin" / "docker")
        unsafe = self.cell / "home" / "workspace" / "browser"
        unsafe.touch(mode=0o755)
        for exe in (
            "relative", self.folder / "missing", self.cell / "home" / "adam.toml",
            self.folder / "bin", bad / "chrome", link, unsafe,
        ):
            with self.subTest(exe=exe):
                result = self.cell_sh(
                    "check", "--cell", str(self.cell), ADAM_BROWSER_EXECUTABLE=str(exe),
                )
                self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.docker("run"), [])


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellUpTest(_WithDocker):
    """`cell.sh up` starts the daemon's container itself, with what the cell's folder says."""

    def up(self, *options: str, **env: str) -> subprocess.CompletedProcess[str]:
        result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", *options, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def started(self) -> tuple[list[str], list[str]]:
        """The two `docker run --detach` calls: the daemon's, then the loop's."""
        daemon, loop = (call for call in self.docker("run") if "--detach" in call)
        return daemon, loop

    def test_the_daemon_is_started_first_on_the_cells_network_with_the_filter(self) -> None:
        self.up()
        daemon, loop = self.started()
        home = str(self.cell / "home")
        self.assertIn("t-daemon", daemon)
        self.assertIn("t-loop", loop)
        self.assertIn(f"seccomp={_CELL_FOLDER / 'seccomp' / 'chrome.json'}", daemon)
        self.assertIn(f"{self.cell / 'state'}:/home/adam/.adam", daemon)
        # Reached by name on the network; only the desk is published.
        self.assertEqual(daemon[daemon.index("--network-alias") + 1], "daemon")
        self.assertEqual([daemon[i + 1] for i, word in enumerate(daemon) if word == "--publish"], ["127.0.0.1:8766:8766"])
        # The options end before the image, so that none can take it for its value.
        self.assertEqual(daemon[-8:], ["--", DAEMON, "adam", "serve", "--home", home, "--listen", "0.0.0.0"])
        # What keeps the browser's profiles whole: time to quit, and a host name that stays.
        self.assertEqual(daemon[daemon.index("--stop-timeout") + 1], "60")
        self.assertEqual(daemon[daemon.index("--hostname") + 1], "t-daemon")
        self.assertEqual(daemon[daemon.index("--user") + 1], "1000:1000")
        self.assertEqual(daemon[daemon.index("--shm-size") + 1], "2g")
        self.assertEqual(daemon[daemon.index("--ulimit") + 1], "nofile=65536:65536")
        self.assertEqual(daemon[daemon.index("--restart") + 1], "unless-stopped")
        self.assertNotIn("--runtime", daemon)
        # The loop never sees the daemon's state.
        self.assertFalse([word for word in loop if str(self.cell / "state") in word])

    def test_a_dry_run_prints_both_commands_and_starts_nothing(self) -> None:
        result = self.up("--dry-run")
        self.assertIn("docker network create", result.stdout)
        self.assertIn("--name t-daemon", result.stdout)
        self.assertIn("--name t-loop", result.stdout)
        self.assertEqual([call for call in self.docker("run") if "--detach" in call], [])
        self.assertEqual(self.docker("network", "create"), [])

    def test_other_settings_are_checked_while_the_cell_runs(self) -> None:
        settings = self.folder / "new.toml"
        settings.write_text("")
        words = ("--settings", str(settings))
        result = self.up("--dry-run", *words, CONTAINER_RUNNING="true")
        loop_check, preflight = self.docker("run")
        mount = f"{settings}:{self.cell / 'home' / 'adam.toml'}:ro"
        for run in (loop_check, preflight):
            self.assertEqual(run[run.index(mount) - 1], "--volume")
        self.assertNotIn(str(settings), result.stdout)
        for options in (words, ("--dry-run", "--settings", str(self.folder / "missing"))):
            refused = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", *options)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("--settings", refused.stderr)

    def test_the_cells_own_options_are_added_to_the_daemons_container_only(self) -> None:
        (self.cell / "daemon-options").write_text(
            "# what this cell's browser needs\n"
            "--env\n"
            "BROWSER_SETTING=a value with spaces\n"
            "\n"
            "--volume\r\n"
            f"{self.folder}/a folder:/etc/browser:ro\n"
            "--memory=4g"
        )
        result = self.up()
        self.assertIn("daemon-options says (5 words)", result.stderr)
        daemon, loop = self.started()
        image = daemon.index(DAEMON)
        own = ["--env", "BROWSER_SETTING=a value with spaces", "--volume", f"{self.folder}/a folder:/etc/browser:ro"]
        self.assertEqual(daemon[image - 6 : image], [*own, "--memory=4g", "--"])
        self.assertNotIn("--memory=4g", loop)
        self.assertNotIn("BROWSER_SETTING=a value with spaces", loop)
        # The check of the home measures by the cell's variables and mounts, and gets no bound.
        (check,) = (call for call in self.docker("run") if "/opt/adam-daemon/preflight.py" in call)
        start = check.index("--env")
        self.assertEqual(check[start : start + 4], own)
        self.assertNotIn("--memory=4g", check)

    def test_an_option_that_lacks_its_value_cannot_take_the_image_for_it(self) -> None:
        (self.cell / "daemon-options").write_text("--env\n")
        self.up()
        daemon, _ = self.started()
        self.assertEqual(daemon[daemon.index("--env") + 1], "--")
        self.assertEqual(daemon[daemon.index("--env") + 2], DAEMON)

    def test_a_cell_without_options_of_its_own_says_nothing_about_them(self) -> None:
        self.assertNotIn("daemon-options", self.up().stderr)

    def test_a_folder_in_place_of_the_options_is_refused(self) -> None:
        (self.cell / "daemon-options").mkdir()
        result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t")
        self.assertEqual(result.returncode, 1)
        self.assertIn("daemon-options is a folder", result.stderr)

    def test_another_filter_can_be_named_and_has_to_be_there(self) -> None:
        other = self.folder / "other.json"
        other.write_text("{}")
        self.up("--seccomp", str(other))
        self.assertIn(f"seccomp={other}", self.started()[0])
        result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", "--seccomp", str(self.folder / "none.json"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no system-call filter", result.stderr)

    def test_both_containers_are_pinned_when_processors_are_named(self) -> None:
        self.up("--cpuset", "8-11,16-19")
        for call in self.started():
            self.assertEqual(call[call.index("--cpuset-cpus") + 1], "8-11,16-19")

    def test_what_is_no_list_of_processors_is_refused_before_anything_is_made(self) -> None:
        for given in ("banana", "0-", "1,,2", "--memory"):
            with self.subTest(given=given):
                result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", "--cpuset", given, "--dry-run")
                self.assertEqual(result.returncode, 1)
                self.assertIn("not a list of processors", result.stderr)
        self.assertEqual(self.docker("network", "create"), [])

    def test_a_container_of_the_cell_that_is_there_is_in_the_way(self) -> None:
        for running, said in (("true", "runs already"), ("false", "a stopped container t-daemon is in the way")):
            with self.subTest(running=running):
                result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", CONTAINER_RUNNING=running)
                self.assertEqual(result.returncode, 1)
                self.assertIn(said, result.stderr)
                self.assertIn("down --name t", result.stderr)
        self.assertEqual(self.docker("run"), [])

    def test_under_gvisor_both_containers_get_addresses_that_stay_and_the_loop_its_resolvers(self) -> None:
        result = self.up("--dns", "1.1.1.1,9.9.9.9", RUNTIMES="runsc")
        self.assertIn("runs with the runtime runsc", result.stderr)
        daemon, loop = self.started()
        # The daemon keeps Docker's own runtime, at the address after the gateway's.
        self.assertNotIn("--runtime", daemon)
        self.assertEqual(daemon[daemon.index("--ip") + 1], "172.30.0.2")
        self.assertEqual(loop[loop.index("--runtime") + 1], "runsc")
        self.assertEqual(loop[loop.index("--ip") + 1], "172.30.0.3")
        self.assertEqual(loop[loop.index("--add-host") + 1], "daemon:172.30.0.2")
        self.assertIn(f"{self.cell / 'resolv.conf'}:/etc/resolv.conf:ro", loop)
        self.assertEqual((self.cell / "resolv.conf").read_text(), "nameserver 1.1.1.1\nnameserver 9.9.9.9\n")

    def test_under_gvisor_a_dry_run_writes_no_resolvers_and_makes_no_network(self) -> None:
        result = self.up("--dns", "1.1.1.1", "--dry-run", RUNTIMES="runsc")
        self.assertIn("DAEMON-ADDRESS", result.stdout)
        self.assertFalse((self.cell / "resolv.conf").exists())
        self.assertEqual(self.docker("network", "create"), [])

    def test_an_image_whose_check_answers_otherwise_is_not_started(self) -> None:
        # An image built before the check changed answers in the old form.
        result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t", PREFLIGHT="127.0.0.1:8765 127.0.0.1:8766 8")
        self.assertEqual(result.returncode, 1)
        self.assertIn("build the images again", result.stderr)
        self.assertEqual([call for call in self.docker("run") if "--detach" in call], [])
        self.assertEqual(self.docker("network", "create"), [])

    def test_the_daemons_image_is_run_for_the_platform_it_was_built_for(self) -> None:
        # Asked of the image itself, so that nothing has to be said again at every start.
        self.up(IMAGE_PLATFORM="linux/amd64", ADAM_BASE_IMAGE="registry.example/browser:7")
        daemon, loop = self.started()
        self.assertEqual(daemon[daemon.index("--platform") + 1], "linux/amd64")
        self.assertTrue(any(word.startswith("adam-daemon:browser-7-") for word in daemon))
        self.assertNotIn("--platform", loop)
        (check,) = (call for call in self.docker("run") if "/opt/adam-daemon/preflight.py" in call)
        self.assertEqual(check[check.index("--platform") + 1], "linux/amd64")

    def test_an_image_that_does_not_say_its_platform_is_run_as_it_is(self) -> None:
        self.up(IMAGE_PLATFORM="")
        self.assertNotIn("--platform", self.started()[0])

    def test_a_cell_that_names_its_image_is_started_on_it_whatever_the_environment_says(self) -> None:
        (self.cell / "daemon-image").write_text("mine/daemon:browser-9\r\nnot this line\n")
        result = self.up(ADAM_IMAGE="other/daemon:1", ADAM_BASE_IMAGE="registry.example/browser:7")
        self.assertIn("runs mine/daemon:browser-9, the image", result.stderr)
        daemon, _ = self.started()
        self.assertIn("mine/daemon:browser-9", daemon)
        self.assertNotIn("other/daemon:1", daemon)
        (check,) = (call for call in self.docker("run") if "/opt/adam-daemon/preflight.py" in call)
        self.assertIn("mine/daemon:browser-9", check)

    def test_a_file_that_names_no_image_is_refused(self) -> None:
        (self.cell / "daemon-image").write_text("\n")
        result = self.cell_sh("up", "--cell", str(self.cell), "--name", "t")
        self.assertEqual(result.returncode, 1)
        self.assertIn("names no image", result.stderr)
        self.assertEqual([call for call in self.docker("run") if "--detach" in call], [])


# What cell.sh asks Docker during `down`, answered without Docker: both
# containers of the cell `t` exist, on the network $ON_NETWORK (none if
# empty); the network t is there if $NETWORK_LABEL is set, labelled with it.
_DOCKER_DOWN = """#!/bin/sh
echo "$*" >> "$DOCKER_CALLS"
case "$1 $2" in
  "container inspect")
    case "$*" in
      *NetworkSettings*) case "$*" in *"\\"$ON_NETWORK\\""*) [ -n "$ON_NETWORK" ] && echo yes ;; esac ;;
    esac ;;
  "network inspect")
    [ -n "${NETWORK_LABEL+set}" ] || exit 1
    case "$*" in *Labels*) echo "$NETWORK_LABEL" ;; *) echo t ;; esac ;;
  "network rm"|"stop "*|"rm "*) ;;
  *) echo "docker stand-in: unexpected docker $*" >&2; exit 2 ;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellDownTest(unittest.TestCase):
    """`cell.sh down` removes the cell's containers, and no others of the same name."""

    def down(self, **docker: str) -> tuple[list[str], str]:
        folder = Path(tempfile.mkdtemp(prefix="adam-cell-down-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "docker").write_text(_DOCKER_DOWN)
        (folder / "docker").chmod(0o755)
        calls = folder / "calls"
        env = {key: value for key, value in os.environ.items() if key != "NETWORK_LABEL"}
        env |= {"PATH": f"{folder}{os.pathsep}{env.get('PATH', '')}", "DOCKER_CALLS": str(calls)}
        result = subprocess.run(
            ["bash", str(_CELL), "down", "--name", "t"],
            env=env | docker,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        removed = [line.split()[1] for line in calls.read_text().splitlines() if line.startswith("rm ")]
        return removed, result.stderr

    def test_the_cells_containers_and_network_are_removed(self) -> None:
        removed, _ = self.down(ON_NETWORK="t", NETWORK_LABEL="t")
        self.assertEqual(removed, ["t-loop", "t-daemon", "t-loop-previous", "t-daemon-previous"])

    def test_containers_on_a_network_cell_sh_did_not_make_are_left_alone(self) -> None:
        removed, said = self.down(ON_NETWORK="t", NETWORK_LABEL="")
        self.assertEqual(removed, [])
        self.assertIn("left the container t-loop alone", said)
        self.assertIn("left the network t alone", said)

    def test_containers_on_another_network_are_left_alone(self) -> None:
        removed, said = self.down(ON_NETWORK="bridge", NETWORK_LABEL="t")
        self.assertEqual(removed, [])
        self.assertIn("left the container t-daemon alone", said)

    def test_containers_whose_network_is_gone_are_removed(self) -> None:
        # Docker removes a network whose containers are stopped; they still name it.
        removed, _ = self.down(ON_NETWORK="t")
        self.assertEqual(removed, ["t-loop", "t-daemon", "t-loop-previous", "t-daemon-previous"])
        removed, _ = self.down(ON_NETWORK="")
        self.assertEqual(removed, [])


# The containers of a cell `t` as files in the folder $CELLS: a file named after
# each, holding `running` or `exited`. `docker exec` answers $LOOP_STATE.
_DOCKER_SWAP = """#!/bin/sh
echo "$*" >> "$DOCKER_CALLS"
for last in "$@"; do :; done
case "$1" in
  container)
    [ "$last" != "${UNKNOWN:-}" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
    [ -e "$CELLS/$last" ] || { echo "Error response from daemon: No such container: $last" >&2; exit 1; }
    case "$*" in
      *RestartCount*) [ "$(cat "$CELLS/$last")" = running ] && echo "true ${RESTARTS:-0}" || echo "false 0" ;;
      *NetworkSettings*) [ "$last" = "${FOREIGN:-}" ] || echo yes ;;
    esac ;;
  network) case "$*" in *Labels*|*.Name*) echo t ;; esac ;;
  stop) [ -n "${KEEP_STATES:-}" ] || echo exited > "$CELLS/$last"; [ "$last" != "${STOP_FAILS:-}" ] || exit 1 ;;
  start) [ -e "$CELLS/$last" ] && { [ -n "${KEEP_STATES:-}" ] || echo running > "$CELLS/$last"; } ;;
  rm) [ "$last" = "${RM_FAILS:-}" ] || rm "$CELLS/$last" ;;
  rename) [ ! -e "$CELLS/$3" ] && mv "$CELLS/$2" "$CELLS/$3" ;;
  exec)
    case "$*" in *capture-pane*) echo "the loop said this"; exit ;; esac
    # One word a look, the last one from then on.
    looks="$(cat "$DOCKER_CALLS.looks" 2>/dev/null || echo 0)"
    echo $((looks + 1)) > "$DOCKER_CALLS.looks"
    set -- $LOOP_STATE
    while [ "$looks" -gt 0 ] && [ $# -gt 1 ]; do shift; looks=$((looks - 1)); done
    echo "$1" ;;
  logs) echo "the daemon said this" ;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellSwapTest(unittest.TestCase):
    """A cell's containers set aside for others, taken back, or let go."""

    def setUp(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="adam-cell-swap-")).resolve()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "docker").write_text(_DOCKER_SWAP)
        (folder / "docker").chmod(0o755)
        # Without the waits between two looks.
        (folder / "sleep").write_text("#!/bin/sh\n")
        (folder / "sleep").chmod(0o755)
        self.cells = folder / "cells"
        self.cells.mkdir()
        self.calls = folder / "calls"
        self.env = os.environ | {
            "PATH": f"{folder}{os.pathsep}{os.environ.get('PATH', '')}",
            "DOCKER_CALLS": str(self.calls),
            "CELLS": str(self.cells),
        }
        self.have("daemon", "loop")

    def have(self, *parts: str, state: str = "running") -> None:
        for part in parts:
            (self.cells / f"t-{part}").write_text(f"{state}\n")

    def there(self) -> dict[str, str]:
        return {path.name.removeprefix("t-"): path.read_text().strip() for path in self.cells.iterdir()}

    def cell_sh(self, *arguments: str, status: int = 0, **env: str) -> str:
        result = subprocess.run(
            ["bash", str(_CELL), *arguments, "--name", "t"],
            env=self.env | env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        return result.stdout + result.stderr

    def test_what_was_set_aside_comes_back_in_place_of_the_new(self) -> None:
        self.cell_sh("down", "--keep")
        self.assertEqual(self.there(), {"daemon-previous": "exited", "loop-previous": "exited"})
        self.assertNotIn("network rm", self.calls.read_text())
        self.have("daemon", "loop", state="new")
        self.cell_sh("restore")
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running"})
        starts = [line for line in self.calls.read_text().splitlines() if line.startswith("start ")]
        self.assertEqual(starts, ["start t-daemon", "start t-loop"])

    def test_what_was_set_aside_can_be_let_go(self) -> None:
        self.cell_sh("down", "--keep")
        self.have("daemon", "loop")
        self.cell_sh("forget")
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running"})
        self.cell_sh("down", "--keep")
        self.cell_sh("down")
        self.assertEqual(self.there(), {})

    def test_a_stop_that_fails_half_way_can_be_taken_back(self) -> None:
        for part in ("loop", "daemon"):
            self.cell_sh("down", "--keep", status=1, STOP_FAILS=f"t-{part}")
            self.cell_sh("restore")
            self.assertEqual(self.there(), {"daemon": "running", "loop": "running"})

    def test_a_swap_cut_off_at_any_step_leads_back_to_the_original_containers(self) -> None:
        old = {"daemon": "old", "loop": "old"}
        for there in (
            old,
            {"loop-previous": "old", "daemon": "old"},
            {"loop-previous": "old", "daemon-previous": "old"},
            {"loop-previous": "old", "daemon-previous": "old", "daemon": "new"},
            {"loop-previous": "old", "daemon-previous": "old", "daemon": "new", "loop": "new"},
            # A restore that was cut off itself.
            {"loop": "old", "daemon-previous": "old", "daemon": "new"},
            {"loop": "old", "daemon-previous": "old"},
        ):
            with self.subTest(there=there):
                for path in self.cells.iterdir():
                    path.unlink()
                for part, state in there.items():
                    self.have(part, state=state)
                if any(part.endswith("previous") for part in there):
                    self.assertIn("set aside already", self.cell_sh("down", "--keep", status=1))
                    self.assertEqual(self.there(), there)
                self.cell_sh("restore", KEEP_STATES="1")
                self.assertEqual(self.there(), old)

    def test_half_a_cell_is_not_set_aside(self) -> None:
        (self.cells / "t-loop").unlink()
        self.assertIn("no whole cell", self.cell_sh("down", "--keep", status=1))
        self.assertEqual(self.there(), {"daemon": "running"})

    def test_docker_not_answering_is_not_taken_for_a_container_that_is_gone(self) -> None:
        self.cell_sh("down", "--keep")
        self.have("daemon", "loop", state="new")
        there = self.there()
        for part in ("loop-previous", "daemon-previous", "loop"):
            for command in ("restore", "forget"):
                self.assertIn("did not say", self.cell_sh(command, status=1, UNKNOWN=f"t-{part}"))
                self.assertEqual(self.there(), there)

    def test_a_stop_docker_is_still_at_does_not_undo_the_start(self) -> None:
        # As after Ctrl+C in `docker stop`: the client is gone, Docker goes on.
        self.cell_sh("restore", "--stopped")
        self.assertEqual(self.there(), {"daemon": "exited", "loop": "exited"})
        self.cell_sh("restore")
        calls = self.calls.read_text().splitlines()
        self.assertLess(calls.index("stop t-daemon"), calls.index("start t-daemon"))
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running"})

    def test_a_cell_can_be_brought_back_without_starting_it(self) -> None:
        self.cell_sh("down", "--keep")
        self.have("daemon", "loop", state="new")
        self.cell_sh("restore", "--stopped")
        self.assertEqual(self.there(), {"daemon": "exited", "loop": "exited"})
        self.cell_sh("restore")
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running"})

    def test_letting_go_fails_where_a_container_stays(self) -> None:
        self.have("loop-previous", "daemon-previous", state="old")
        self.assertIn("t-daemon-previous is still there", self.cell_sh("forget", status=1, RM_FAILS="t-daemon-previous"))
        self.assertEqual(len(self.there()), 4)

    def test_a_confirmed_swap_is_not_taken_back(self) -> None:
        self.have("loop-previous", state="old")
        self.assertIn("forget", self.cell_sh("restore", status=1))
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running", "loop-previous": "old"})

    def test_another_cells_container_in_the_way_stops_a_swap_before_it_begins(self) -> None:
        self.have("loop-previous", state="foreign")
        for command in (["down", "--keep"], ["restore"], ["forget"]):
            self.assertIn("t-loop-previous is not on the network", self.cell_sh(*command, status=1, FOREIGN="t-loop-previous"))
        self.assertEqual(self.there(), {"daemon": "running", "loop": "running", "loop-previous": "foreign"})

    def test_ready_waits_for_a_loop_that_stays_up(self) -> None:
        self.assertIn("is ready", self.cell_sh("ready", LOOP_STATE="runs"))
        for state, why in (("ended", "the loop ended"), ("starting runs runs runs ended", "the loop ended"), ("starting", "did not start within 0 seconds")):
            Path(f"{self.calls}.looks").unlink()
            said = self.cell_sh("ready", status=1, LOOP_STATE=state,
                                **({"ADAM_READY_SECONDS": "0"} if state == "starting" else {}))
            self.assertIn(why, said)
            self.assertIn("the daemon said this", said)
            self.assertIn("the loop said this", said)
        self.assertIn("t-daemon does not stay up", self.cell_sh("ready", status=1, LOOP_STATE="runs", RESTARTS="1"))


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellBuildTest(_WithDocker):
    def builds(self) -> list[list[str]]:
        return self.docker("build")

    def test_built_checks_both_selected_images_without_building_them(self) -> None:
        for missing in ("daemon:2", "loop:3", "unrelated:4"):
            result = self.cell_sh(
                "built", ADAM_IMAGE="daemon:2", ADAM_LOOP_IMAGE="loop:3", MISSING_IMAGE=missing,
            )
            self.assertEqual(result.returncode == 0, missing == "unrelated:4")
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.builds(), [])

    def test_both_images_are_built_every_time(self) -> None:
        result = self.cell_sh("build")
        self.assertEqual(result.returncode, 0, result.stderr)
        daemon, loop = self.builds()
        self.assertEqual(daemon[daemon.index("--tag") + 1], DAEMON)
        self.assertEqual(daemon[daemon.index("--file") + 1], str(_CELL_FOLDER / "daemon.Dockerfile"))
        self.assertNotIn("--build-arg", daemon)
        self.assertNotIn("--platform", daemon)
        self.assertEqual(loop[loop.index("--tag") + 1], f"adam-loop:{VERSION}")
        self.assertEqual(loop[loop.index("--file") + 1], str(_CELL_FOLDER / "loop.Dockerfile"))
        self.assertIn(f"Built {DAEMON}.", result.stdout)

    def test_the_daemons_image_can_be_built_on_another_image(self) -> None:
        for base, tag in (
            ("my-browser:120.1", "my-browser-120.1"),
            ("registry.example:5000/team/browser:v2", "browser-v2"),
            ("my-browser", "my-browser"),
            ("registry.example:5000/team/browser", "browser"),
            ("registry.example/browser@sha256:" + "a" * 64, "browser"),
            ("other-browser:120.1", "other-browser-120.1"),
        ):
            with self.subTest(base=base):
                self.calls.unlink(missing_ok=True)
                digest = hashlib.sha256(base.encode()).hexdigest()[:8]
                result = self.cell_sh("build", ADAM_BASE_IMAGE=base, ADAM_DAEMON_PLATFORM="linux/amd64")
                self.assertEqual(result.returncode, 0, result.stderr)
                daemon, loop = self.builds()
                self.assertEqual(daemon[daemon.index("--build-arg") + 1], f"BASE_IMAGE={base}")
                self.assertEqual(daemon[daemon.index("--platform") + 1], "linux/amd64")
                self.assertEqual(daemon[daemon.index("--tag") + 1], f"adam-daemon:{tag}-{digest}-{VERSION}")
                self.assertNotIn("--platform", loop)

    def test_an_image_the_build_changes_gets_a_new_name(self) -> None:
        root = self.folder / "checkout"
        source = _CELL_FOLDER.parent.parent
        shutil.copytree(source / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(_CELL_FOLDER, root / "deploy/cell")
        for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", ".python-version"):
            shutil.copy(source / name, root / name)
        project = tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]

        def names() -> list[str]:
            result = subprocess.run(["bash", str(root / "deploy/cell/cell.sh"), "images"],
                                    env=self.env, capture_output=True, text=True, check=True)
            return result.stdout.split()

        seen = [names()]
        self.assertRegex(seen[0][0], rf"^adam-daemon:chromium-{project}-[0-9a-f]{{12}}$")
        self.assertRegex(seen[0][1], rf"^adam-loop:{project}-[0-9a-f]{{12}}$")
        self.assertEqual(seen[0][1], f"adam-loop:{VERSION}")
        (root / "src/adam/__pycache__").mkdir()
        (root / "src/adam/__pycache__/cli.pyc").write_text("")
        (root / "deploy/cell/seccomp/README.md").write_text("not in an image")
        self.assertEqual(names(), seen[0])
        for change in ("src/adam/new.py", "uv.lock", "deploy/cell/loop.Dockerfile", "deploy/cell/daemon.Dockerfile.dockerignore"):
            (root / change).write_text("changed")
            seen.append(names())
        (root / "deploy/cell/adam-loop").chmod(0o644)
        seen.append(names())
        for part in (0, 1):
            self.assertEqual(len({both[part] for both in seen}), len(seen))

    def test_named_images_need_no_checkout(self) -> None:
        cell_sh = self.folder / "alone" / "deploy" / "cell" / "cell.sh"
        cell_sh.parent.mkdir(parents=True)
        shutil.copy(_CELL, cell_sh)
        shutil.copytree(_CELL_FOLDER / "seccomp", cell_sh.parent / "seccomp")
        (self.cell / "daemon-image").write_text("mine/daemon:1\n")
        result = subprocess.run(["bash", str(cell_sh), "check", "--cell", str(self.cell)],
                                env=self.env | {"ADAM_LOOP_IMAGE": "mine/loop:1"}, capture_output=True, text=True)
        self.assertEqual((result.returncode, "No such file" in result.stderr), (0, False), result.stderr)

    def test_the_images_can_be_named(self) -> None:
        self.cell_sh("build", ADAM_IMAGE="mine/daemon:1", ADAM_LOOP_IMAGE="mine/loop:1")
        daemon, loop = self.builds()
        self.assertEqual((daemon[daemon.index("--tag") + 1], loop[loop.index("--tag") + 1]), ("mine/daemon:1", "mine/loop:1"))


@unittest.skipUnless(shutil.which("bash"), "cell.sh needs bash")
class CellAdamTest(_WithDocker):
    def test_the_adam_command_runs_in_the_daemons_image_with_the_cells_home_and_state(self) -> None:
        cell = self.folder / "new"
        result = self.cell_sh("adam", "--cell", str(cell), "init", "--contained")
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = self.docker("run")
        self.assertIn(f"{cell / 'home'}:{cell / 'home'}", run)
        self.assertIn(f"{cell / 'state'}:/home/adam/.adam", run)
        self.assertEqual(run[run.index("--workdir") + 1], str(cell / "home"))
        self.assertEqual(run[-2:], ["init", "--contained"])
        self.assertIn(DAEMON, run)
        self.assertEqual(run[run.index("--platform") + 1], "linux/arm64")
        self.assertTrue((cell / "home").is_dir() and (cell / "state").is_dir())

    def test_the_adam_command_runs_beside_a_daemon_in_the_image_it_was_started_on(self) -> None:
        result = self.cell_sh("adam", "--cell", str(self.cell), "account", "list", RUNNING_DAEMON="adam-daemon:old")
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = self.docker("run")
        self.assertIn("sha256:adam-daemon:old", run)
        (asked,) = self.docker("ps")
        self.assertIn(f"volume={self.cell}/home", asked)
        # Also a stopped one, as when a cell is brought back.
        self.assertIn("--all", asked)
        # An image whose name went to another cannot be started, and the other
        # one is not what the daemon runs.
        before = len(self.docker("run"))
        result = self.cell_sh("adam", "--cell", str(self.cell), "account", "list",
                              RUNNING_DAEMON="adam-daemon:old", MISSING_IMAGE="sha256:adam-daemon:old")
        self.assertIn("Restart or update the cell", result.stderr)
        # Docker not answering is not that.
        result = self.cell_sh("adam", "--cell", str(self.cell), "account", "list", IMAGE_ERROR="connection reset",
                              RUNNING_DAEMON="adam-daemon:old", MISSING_IMAGE="sha256:adam-daemon:old")
        self.assertIn("did not say", result.stderr)
        self.assertNotIn("can no longer be started", result.stderr)
        self.assertEqual(len(self.docker("run")), before)
        # The image the cell names comes first.
        (self.cell / "daemon-image").write_text("mine/daemon:9\n")
        self.cell_sh("adam", "--cell", str(self.cell), "account", "list", RUNNING_DAEMON="adam-daemon:old")
        self.assertIn("mine/daemon:9", self.docker("run")[-1])

    def test_the_adam_command_runs_in_the_image_the_cell_names(self) -> None:
        self.cell.mkdir(exist_ok=True)
        (self.cell / "daemon-image").write_text("mine/daemon:browser-9\n")
        result = self.cell_sh("adam", "--cell", str(self.cell), "proxy", "list", ADAM_IMAGE="other/daemon:1")
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = self.docker("run")
        self.assertIn("mine/daemon:browser-9", run)
        self.assertNotIn("other/daemon:1", run)


class FilterTest(unittest.TestCase):
    """The system-call filter beside cell.sh is the one its generator writes."""

    def test_the_filter_is_dockers_default_and_one_rule(self) -> None:
        folder = _CELL_FOLDER / "seccomp"
        spec = importlib.util.spec_from_file_location("adam_cell_seccomp", folder / "generate.py")
        assert spec is not None and spec.loader is not None
        generate: Any = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generate)
        base = json.loads(generate.DEFAULT_BASE.read_text())
        shipped = json.loads((folder / "chrome.json").read_text())
        self.assertEqual(shipped, generate.build(base))
        self.assertEqual(shipped["syscalls"][:-1], base["syscalls"])
        self.assertEqual(shipped["syscalls"][-1]["names"], ["clone", "unshare"])
        self.assertEqual({key: value for key, value in shipped.items() if key != "syscalls"},
                         {key: value for key, value in base.items() if key != "syscalls"})


if __name__ == "__main__":
    unittest.main()
