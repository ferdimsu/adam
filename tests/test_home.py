"""The agent home, its configuration, and the launchers for agent loops."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock

import adam.home
from adam.cli import main
from adam.config import (
    ConfigError,
    DaemonConfig,
    ShellConfig,
    load_config,
    load_daemon_config,
    load_shell_config,
)
from adam.home import init_home, refresh_instructions
from adam.loops import DEFAULT_LOOP, LOOPS, LoopError, claude_code
from adam.proxies import Proxies
from adam.vault import Vault

PROXY_PASSWORD = "pr0xy-Passw0rd"

# What the instructions said of closing tabs in 0.1.0, and in the versions after
# it that did not mark Adam's part yet either.
_TABS_BEFORE = """\
- `browser_close` closes a tab. Close the ones you no longer need, since only
  a limited number can be open; `browser_tabs` shows what is open.
"""
_TABS_AFTER = """\
- `browser_close` closes a tab. Close the ones you no longer need, since only
  a limited number can be open and each takes memory. `browser_tabs` shows
  what is open, how long each tab has been idle and roughly how much memory
  each profile's browser takes. Close only tabs whose work you know is finished:
  one that looks idle may belong to a subagent, hold a login or a form, or
  run a script you left in it. Do not close a profile's last tab only to save
  memory: that quits its browser and ends logins that last only as long as it
  runs, and a site notices an account that signs in again and again.
"""


class HomeTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        # `~` in the configuration, such as the manager's folder that `adam run`
        # writes to, stays inside the test.
        user = Path(directory.name).resolve() / "user"
        user.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(user)})
        environment.start()
        self.addCleanup(environment.stop)

    def test_init_creates_instructions_config_wiki_and_workspace(self) -> None:
        created = init_home(self.home, today=date(2026, 11, 26))
        self.assertEqual(
            sorted(str(path.relative_to(self.home)) for path in created),
            [
                "AGENTS.md",
                "adam.toml",
                "wiki/index.md",
                "wiki/log.md",
                "wiki/raw/.gitkeep",
                "workspace/.gitkeep",
            ],
        )
        log = (self.home / "wiki/log.md").read_text()
        self.assertIn("## [2026-11-26] decision | Wiki created", log)

    def test_init_never_overwrites_what_the_agent_wrote(self) -> None:
        init_home(self.home)
        index = self.home / "wiki/index.md"
        index.write_text("# Index\n\n- [Acme](entities/acme.md)\n")
        self.assertEqual(init_home(self.home), [])
        self.assertIn("Acme", index.read_text())

    def test_adams_part_of_the_instructions_follows_adam_and_the_operators_stays(self) -> None:
        for contained in (False, True):
            with self.subTest(contained=contained):
                home = self.home / str(contained)
                init_home(home, contained=contained)
                path = home / "AGENTS.md"
                shipped = path.read_text()
                self.assertIsNone(refresh_instructions(home))
                own = "# Shop\n\nYou run a shop. Größe zählt. Leave `<!-- adam:` alone.\n\n"
                mark = shipped.index("<!-- adam:")
                path.write_text(own + shipped[mark:])
                self.assertIsNone(refresh_instructions(home))
                # As a later Adam finds it, whose own part reads otherwise.
                template = adam.home._template

                def later(name: str, *, contained: bool = False, template: Any = template) -> str:
                    return template(name, contained=contained).replace("## Memory", "## New\n\n## Memory")

                with mock.patch.object(adam.home, "_template", later):
                    self.assertTrue(refresh_instructions(home))
                    self.assertIsNone(refresh_instructions(home))
                updated = path.read_text()
                self.assertTrue(updated.startswith(own + "<!-- adam:"))
                self.assertIn("## New", updated)
                self.assertEqual("container" in shipped, "container" in updated)
                self.assertEqual(sorted(p.name for p in home.iterdir()), ["AGENTS.md", "adam.toml", "wiki", "workspace"])

    def test_instructions_from_before_the_line_get_it(self) -> None:
        self.home.mkdir()
        path = self.home / "AGENTS.md"
        released = Path(__file__).parent / "fixtures" / "instructions-0.1.0"
        for kind in ("contained", "home"):
            first = (released / f"{kind}.md").read_text()
            self.assertIn(_TABS_BEFORE, first)
            for text in (first, first.replace(_TABS_BEFORE, _TABS_AFTER)):
                start = text.index("## Where you work\n")
                for own in ("# Shop\n\nYou run a shop.\n\n", "", text[:start]):
                    with self.subTest(kind=kind, first=text == first, own=own[:10]):
                        path.write_text(own + text[start:])
                        self.assertTrue(refresh_instructions(self.home))
                        self.assertTrue(path.read_text().startswith(f"{own}<!-- adam:{kind} "))
                        self.assertIsNone(refresh_instructions(self.home))

    def test_instructions_whose_adams_part_was_edited_are_left_alone(self) -> None:
        init_home(self.home)
        path = self.home / "AGENTS.md"
        text = path.read_text()
        mark = next(line for line in text.splitlines(True) if line.startswith("<!-- adam:"))
        for edited in (
            text.replace("### Lint", "### Tidy"),
            text + "One more rule.\n",
            text.replace(mark, "").replace("### Lint", "### Tidy"),
            text.replace(mark, mark * 2),
            text.replace(mark, " " + mark),
            text.replace("<!-- adam:", "<!--adam:"),
            text.replace("<!-- adam:", "<!-- Adam:"),
            text.replace("<!-- adam:", "<!-- adam :"),
            text.replace("<!-- adam:", "<!-- adam "),
            text.replace(mark, mark[:-1] + " <!-- never deploy -->\n"),
            text.replace(mark, mark[:-1] + "\r\n"),
            text.replace("Write your own", "Never ship. Write your own"),
            text.replace("adam:home", "adam:contained"),
            text.replace("\n", "\r\n"),
            "My own instructions.\n",
            # As an editor for Windows may have saved it.
            text.replace("You are Adam", "You\x92re Adam"),
        ):
            content = edited.encode().replace("\x92".encode(), b"\x92")
            path.write_bytes(content)
            self.assertIs(refresh_instructions(self.home), False)
            self.assertEqual(path.read_bytes(), content)
        elsewhere = self.home / "elsewhere.md"
        elsewhere.write_text((Path(__file__).parent / "fixtures/instructions-0.1.0/home.md").read_text())
        before = elsewhere.read_bytes()
        path.unlink()
        path.symlink_to(elsewhere)
        self.assertIs(refresh_instructions(self.home), False)
        self.assertTrue(path.is_symlink())
        self.assertEqual(elsewhere.read_bytes(), before)
        path.unlink()
        os.mkfifo(path)
        self.assertIs(refresh_instructions(self.home), False)

    def test_the_instructions_alone_can_be_brought_up_to_date(self) -> None:
        self.home.mkdir()
        path = self.home / "AGENTS.md"
        path.write_text((Path(__file__).parent / "fixtures/instructions-0.1.0/contained.md").read_text())
        with contextlib.redirect_stdout(io.StringIO()) as said:
            main(["init", "--instructions", str(self.home)])
        self.assertEqual(said.getvalue(), f"updated Adam's part of {path}\n")
        self.assertIn("<!-- adam:contained ", path.read_text())
        self.assertEqual([p.name for p in self.home.iterdir()], ["AGENTS.md"])
        path.unlink()
        with self.assertRaisesRegex(SystemExit, "has no AGENTS.md"):
            main(["init", "--instructions", str(self.home)])
        self.assertEqual(list(self.home.iterdir()), [])

    def write_config(self, text: str) -> None:
        (self.home / "adam.toml").write_text(text)

    def test_generated_config_loads_with_its_defaults(self) -> None:
        init_home(self.home)
        config = load_config(self.home)
        self.assertEqual(config.daemon.url, "http://127.0.0.1:8765/mcp")
        self.assertFalse(config.daemon.allow_remote)
        self.assertEqual((config.handoff.host, config.handoff.port), ("127.0.0.1", 8766))
        self.assertEqual(config.handoff_base_url, "http://127.0.0.1:8766")
        self.assertEqual(config.handoff.timeout_minutes, 15)
        self.assertEqual(
            config.profile_dir, (Path.home() / ".adam/profiles/default").resolve()
        )
        options = config.browser.chrome_options(config.profile_dir)
        self.assertEqual(options.profile_dir, config.profile_dir)
        self.assertIsNone(options.executable)
        self.assertFalse(options.headless)
        self.assertEqual(options.window_size, (1280, 800))
        self.assertEqual(config.browser.human_speed, 1.0)
        self.assertTrue(config.browser.allow_evaluate)
        self.assertEqual(config.vault_file, (Path.home() / ".adam/vault.json").resolve())
        self.assertEqual(config.proxies_file, (Path.home() / ".adam/proxies.json").resolve())
        self.assertEqual(config.requests_file, (Path.home() / ".adam/requests.jsonl").resolve())
        self.assertEqual((config.handoff.notify, config.handoff.notify_command), ("", ()))

    def test_every_browser_and_handoff_key_can_be_set(self) -> None:
        init_home(self.home)
        profiles = self.home.parent / "profiles"
        self.write_config(
            f"""
[daemon]
host = "127.0.0.1"
port = 9000
[browser]
executable = "/opt/chrome"
profile = "shop-owner"
profiles_dir = "{profiles}"
headless = true
proxy = "socks5://127.0.0.1:1080"
timezone = "Europe/Lisbon"
locale = "pt-PT"
window_size = [1440, 900]
human_speed = 0
allow_evaluate = false
[handoff]
host = "100.64.0.5"
port = 9001
base_url = "https://adam.example.net"
timeout_minutes = 5
notify = "/usr/local/bin/tell-me --to 'the operator'"
"""
        )
        config = load_config(self.home)
        self.assertEqual((config.handoff.host, config.handoff.port), ("100.64.0.5", 9001))
        self.assertEqual(config.profile_dir, profiles / "shop-owner")
        options = config.browser.chrome_options(config.profile_dir)
        self.assertEqual(options.executable, Path("/opt/chrome"))
        self.assertTrue(options.headless)
        self.assertEqual(options.proxy, "socks5://127.0.0.1:1080")
        self.assertEqual((options.timezone, options.locale), ("Europe/Lisbon", "pt-PT"))
        self.assertEqual(options.window_size, (1440, 900))
        self.assertFalse(config.browser.allow_evaluate)
        self.assertEqual(config.handoff_base_url, "https://adam.example.net")
        self.assertEqual(config.handoff.timeout_minutes, 5)
        self.assertEqual(
            config.handoff.notify_command, ("/usr/local/bin/tell-me", "--to", "the operator")
        )

    def test_the_template_explains_every_key_without_secrets(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        for key in (
            "executable",
            "profile",
            "profiles_dir",
            "proxy",
            "base_url",
            "allow_remote",
            "network",
            "notify",
        ):
            self.assertIn(key, template)
        self.assertNotIn("token", template.lower())

    def test_the_template_says_what_headless_gives_away_and_how_to_reach_the_desk(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        headless = template[template.index("# true runs Chrome") : template.index("headless =")]
        for expected in ("HeadlessChrome", "every site", "virtual display"):
            self.assertIn(expected, headless)
        handoff = template[template.index("[handoff]") :]
        for expected in ("Tailscale", "ssh -L 8766:127.0.0.1:8766", "port = 8766"):
            self.assertIn(expected, handoff)

    def test_the_template_says_where_requests_are_recorded_and_whose_the_command_is(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        handoff = template[template.index("[handoff]") : template.index("[vault]")]
        for expected in (
            "requests.jsonl",
            "adam requests",
            "without a shell",
            "as the daemon's user",
            "yours alone",
            'notify = ""',
        ):
            self.assertIn(expected, handoff)

    def test_the_watch_is_off_until_the_operator_turns_it_on(self) -> None:
        cell = self.home.parent / "cell"
        init_home(cell, contained=True)
        self.assertFalse(load_config(cell).handoff.watch)
        init_home(self.home)
        config = load_config(self.home)
        self.assertFalse(config.handoff.watch)
        self.assertEqual(config.watch_key_file, config.vault_file.parent / "watch.key")
        template = (self.home / "adam.toml").read_text()
        handoff = template[template.index("[handoff]") : template.index("[vault]")]
        for expected in (
            "view-only watch",
            "adam watch",
            "watch.key",
            "adam watch --new",
            "a key or code a page shows in clear is seen",
            "# watch = true",
        ):
            self.assertIn(expected, handoff)
        # Left out, so that a home made here still starts an older daemon, which knows no such key.
        self.assertNotRegex(template, r"(?m)^watch\s*=")
        self.write_config("[handoff]\nwatch = true\n")
        self.assertTrue(load_config(self.home).handoff.watch)
        self.write_config('[handoff]\nwatch = "yes"\n')
        with self.assertRaisesRegex(ConfigError, r"\[handoff\] watch must be true or false"):
            load_config(self.home)

    def watch(self, *arguments: str) -> tuple[str, str]:
        """Run `adam watch ...` on this home; what it printed, and what it said on stderr."""
        printed, said = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(said):
            main(["watch", *arguments, "--home", str(self.home)])
        return printed.getvalue(), said.getvalue()

    def test_adam_watch_prints_the_link_and_replaces_its_key(self) -> None:
        init_home(self.home)
        state = self.home.parent / "state"
        settings = f'[vault]\nfile = "{state / "vault.json"}"\n'
        self.write_config(settings)
        with self.assertRaises(SystemExit) as stopped:
            self.watch()
        self.assertIn("the watch is off", str(stopped.exception.code))
        self.write_config(settings + "[handoff]\nwatch = true\n")
        with self.assertRaises(SystemExit) as stopped:
            self.watch()
        self.assertIn("the daemon makes it when it starts", str(stopped.exception.code))
        self.assertFalse((state / "watch.key").exists())

        made, said = self.watch("--new")
        self.assertIn("cut off", said)
        key = (state / "watch.key").read_text().strip()
        self.assertEqual(made, f"http://127.0.0.1:8766/watch/{key}\n")
        self.assertEqual(self.watch(), (made, ""))
        self.assertEqual(json.loads(self.watch("--json")[0]), {"link": made.strip()})
        replaced, _ = self.watch("--new")
        self.assertNotEqual(replaced, made)

        self.write_config(
            settings + '[handoff]\nwatch = true\nbase_url = "https://desk.example/adam/"\n'
        )
        printed, _ = self.watch()
        self.assertRegex(printed, r"^https://desk\.example/adam/watch/[A-Za-z0-9_-]{43}\n$")
        (state / "watch.key").chmod(0o644)
        with self.assertRaises(SystemExit) as stopped:
            self.watch()
        self.assertIn("chmod 600", str(stopped.exception.code))

    def test_the_handoff_desk_has_an_address_of_its_own(self) -> None:
        init_home(self.home)
        self.write_config('[handoff]\nhost = "100.64.0.5"\nport = 9001\n')
        config = load_config(self.home)
        self.assertEqual(config.handoff_base_url, "http://100.64.0.5:9001")
        self.assertEqual(config.daemon.url, "http://127.0.0.1:8765/mcp")
        self.write_config('[daemon]\nhost = "::1"\n[handoff]\nhost = "::1"\n')
        config = load_config(self.home)
        self.assertEqual(config.daemon.url, "http://[::1]:8765/mcp")
        self.assertEqual(config.handoff_base_url, "http://[::1]:8766")
        self.write_config(
            '[handoff]\nhost = "0.0.0.0"\nbase_url = "http://192.168.1.20:8766"\n'
        )
        self.assertEqual(load_config(self.home).handoff_base_url, "http://192.168.1.20:8766")

    def test_the_tools_stay_on_this_machine_unless_told_otherwise(self) -> None:
        init_home(self.home)
        for host in ("0.0.0.0", "192.168.1.20", "100.64.0.5", "::", "adam.example.net"):
            with self.subTest(host):
                self.write_config(f'[daemon]\nhost = "{host}"\n')
                for load in (load_config, load_daemon_config):
                    with self.assertRaises(ConfigError) as refused:
                        load(self.home)
                    message = str(refused.exception)
                    for expected in (host, "no password", "logins", "[handoff] host",
                                     "allow_remote = true"):
                        self.assertIn(expected, message)
                self.write_config(f'[daemon]\nhost = "{host}"\nallow_remote = true\n')
                self.assertEqual(load_config(self.home).daemon.host, host)
                self.assertTrue(load_daemon_config(self.home).allow_remote)
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "::1"):
            with self.subTest(host):
                self.write_config(f'[daemon]\nhost = "{host}"\n')
                self.assertEqual(load_config(self.home).daemon.host, host)

    def test_config_problems_say_how_to_fix_them(self) -> None:
        with self.assertRaisesRegex(ConfigError, "adam init"):
            load_daemon_config(self.home)
        init_home(self.home)
        for text, problem in (
            ("[browser]\nprofil = 'x'\n", r"\[browser\].*profil"),
            ("[handoff]\nbase = 'x'\n", r"\[handoff\].*base"),
            ("[browsers]\n", "browsers"),
            ("[browser]\nheadless = 'yes'\n", "headless must be true or false"),
            ("[browser]\nwindow_size = [1280]\n", "window_size"),
            ("[browser]\nprofile = '../x'\n", "plain folder name"),
            ("[browser]\nhuman_speed = -1\n", "human_speed"),
            ("[handoff]\nbase_url = 'adam.local'\n", "http or https"),
            ("[handoff]\ntimeout_minutes = 0\n", "timeout_minutes"),
            ("[handoff]\nport = 70000\n", r"\[handoff\] port must be between"),
            ("[handoff]\nhost = 5\n", r"\[handoff\] host must be text"),
            ("[handoff]\nport = 8765\n", "port of its own"),
            ("[handoff]\nhost = '0.0.0.0'\n", "set base_url"),
            ("[handoff]\nnotify = 5\n", r"\[handoff\] notify must be text"),
            ("[handoff]\nnotify = ['a', 'b']\n", r"\[handoff\] notify must be text"),
            ("[handoff]\nnotify = \"tell 'me\"\n", "cannot be read as a command line"),
            ("[handoff]\nnotify = \"''\"\n", "names no program"),
            ("[daemon]\nallow_remote = 'yes'\n", "allow_remote must be true or false"),
        ):
            with self.subTest(text):
                self.write_config(text)
                with self.assertRaisesRegex(ConfigError, problem):
                    load_config(self.home)

    def test_browser_profiles_may_not_live_in_the_agent_home(self) -> None:
        init_home(self.home)
        link = self.home.parent / "link-to-home"
        link.symlink_to(self.home)
        for profiles_dir in ("profiles", str(self.home / "wiki"), str(link / "x"), "."):
            with self.subTest(profiles_dir):
                self.write_config(f'[browser]\nprofiles_dir = "{profiles_dir}"\n')
                with self.assertRaisesRegex(ConfigError, "inside the agent home"):
                    load_config(self.home)
        self.write_config('[browser]\nprofiles_dir = "../profiles"\n')
        self.assertEqual(
            load_config(self.home).profile_dir, self.home.parent / "profiles/default"
        )

    def test_the_vault_may_not_live_in_the_agent_home(self) -> None:
        init_home(self.home)
        for file in ("vault.json", str(self.home / "wiki" / "vault.json"), "workspace/v.json"):
            with self.subTest(file):
                self.write_config(f'[vault]\nfile = "{file}"\n')
                with self.assertRaisesRegex(ConfigError, "inside the agent home"):
                    load_config(self.home)
        self.write_config('[vault]\nfile = "../private/vault.json"\n')
        self.assertEqual(load_config(self.home).vault_file, self.home.parent / "private/vault.json")
        self.write_config("[vault]\nfile = 5\n")
        with self.assertRaisesRegex(ConfigError, r"\[vault\] file must be text"):
            load_config(self.home)

    def test_the_pool_of_proxies_may_not_live_in_the_agent_home(self) -> None:
        init_home(self.home)
        for file in ("proxies.json", str(self.home / "wiki" / "p.json"), "workspace/p.json"):
            with self.subTest(file):
                self.write_config(f'[proxies]\nfile = "{file}"\n')
                with self.assertRaisesRegex(ConfigError, "inside the agent home") as refused:
                    load_config(self.home)
                for expected in ("[proxies] file", "passwords", "~/.adam/proxies.json"):
                    self.assertIn(expected, str(refused.exception))
        self.write_config('[proxies]\nfile = "../private/proxies.json"\n')
        self.assertEqual(
            load_config(self.home).proxies_file, self.home.parent / "private/proxies.json"
        )
        for text, problem in (
            ("[proxies]\nfile = 5\n", r"\[proxies\] file must be text"),
            ("[proxies]\npath = 'x'\n", r"\[proxies\].*path"),
        ):
            with self.subTest(text):
                self.write_config(text)
                with self.assertRaisesRegex(ConfigError, problem):
                    load_config(self.home)

    def test_the_template_explains_the_pool_and_the_one_proxy(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        pool = template[template.index("[proxies]") :]
        for expected in ("adam proxy", "for good", "as many profiles", "Never inside"):
            self.assertIn(expected, pool)
        start = template.index("# One proxy for every profile")
        one = template[start : template.index("# proxy =")]
        self.assertIn("only while the pool", one)
        self.assertEqual(load_config(self.home).proxies.file, "~/.adam/proxies.json")

    def account(self, *arguments: str, typed: str = "") -> str:
        """Run `adam account ...` on this home, with `typed` on its input; what it printed."""
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(sys, "stdin", io.StringIO(typed)),
        ):
            main(["account", *arguments, "--home", str(self.home)])
        return printed.getvalue()

    def account_refused(self, *arguments: str, typed: str = "") -> str:
        with self.assertRaises(SystemExit) as stopped:
            self.account(*arguments, typed=typed)
        return str(stopped.exception.code)

    def test_the_operator_adds_changes_lists_and_removes_accounts(self) -> None:
        init_home(self.home)
        vault_file = self.home.parent / "private" / "vault.json"
        (self.home / "adam.toml").write_text(f'[vault]\nfile = "{vault_file}"\n')
        self.assertIn("No accounts", self.account("list"))

        added = self.account(
            "set", "github", "--login", "adam@example.com", "--site", "https://github.com/login",
            "--about", "Code hosting", "--secret", "password", "--secret", "recovery_code",
            typed="correct horse battery\nr3c0v3ry\n",
        )
        self.assertIn("added github", added)
        listed = self.account("list")
        self.assertIn("github: Code hosting", listed)
        self.assertIn("adam@example.com", listed)
        self.assertIn("github.com", listed)
        self.assertIn("github.password, github.recovery_code", listed)
        # Nothing the command prints holds a value.
        self.assertNotIn("correct horse", added + listed)
        vault = Vault(vault_file)
        self.assertEqual(vault.reveal("github.password", "github.com"), "correct horse battery")

        # A change keeps whatever it does not name.
        self.assertIn("changed github", self.account("set", "github", "--secret", "password", typed="new one\n"))
        account = Vault(vault_file).get("github")
        assert account is not None
        self.assertEqual(account.secrets, {"password": "new one", "recovery_code": "r3c0v3ry"})
        self.assertEqual((account.login, account.sites), ("adam@example.com", ("github.com",)))

        self.assertIn("removed github", self.account("remove", "github"))
        self.assertIn("no account named github", self.account_refused("remove", "github"))

    def test_an_account_that_cannot_be_stored_changes_nothing(self) -> None:
        init_home(self.home)
        vault_file = self.home.parent / "private" / "vault.json"
        (self.home / "adam.toml").write_text(f'[vault]\nfile = "{vault_file}"\n')
        for arguments, typed, problem in (
            (("set", "github", "--secret", "password"), "x\n", "needs --site"),
            (("set", "GitHub", "--site", "github.com"), "", "lower-case"),
            (("set", "github", "--site", "not a site"), "", "is not a site"),
            (("set", "github", "--site", "github.com", "--secret", "Pass Word"), "x\n", "lower-case"),
            (("set", "github", "--site", "github.com", "--secret", "password"), "\n", "no value"),
        ):
            with self.subTest(arguments=arguments):
                self.assertIn(problem, self.account_refused(*arguments, typed=typed))
                self.assertFalse(vault_file.exists())

    def test_the_operator_sees_and_keeps_what_the_agent_added(self) -> None:
        init_home(self.home)
        vault_file = self.home.parent / "private" / "vault.json"
        (self.home / "adam.toml").write_text(
            f'[vault]\nfile = "{vault_file}"\nmax_agent_accounts = 7\n'
        )
        self.account("set", "github", "--site", "github.com", "--secret", "password", typed="pw-github\n")
        agent = Vault(vault_file)
        agent.agent_create("shop", ["shop.example"], "adam@shop.example", "A shop")
        agent.agent_generate("shop.password")
        agent.agent_generate("github.password_2")
        listed = self.account("list")
        self.assertRegex(listed, r"shop: A shop\n  made by the agent on \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\n")
        self.assertRegex(
            listed,
            r"secrets: github\.password, github\.password_2 \(added by the agent on "
            r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\)\n",
        )
        self.assertNotRegex(listed, r"github: .*\n  made by the agent")
        self.assertIn(
            "The agent made 1 of the 7 accounts and added 2 of the 500 secrets it may.", listed
        )
        for account in agent.accounts():
            for value in account.secrets.values():
                self.assertNotIn(value, listed)

        # A change keeps what the agent added, also while the operator was typing.
        def typing(name: str) -> str:
            agent.agent_generate("github.api_key")
            return "pw-new"

        with mock.patch("adam.cli._ask_secret", side_effect=typing):
            self.account("set", "github", "--secret", "password", "--about", "Code")
        github = Vault(vault_file).get("github")
        assert github is not None
        self.assertEqual(sorted(github.secrets), ["api_key", "password", "password_2"])
        self.assertEqual(github.secrets["password"], "pw-new")
        self.assertEqual(sorted(github.agent_secrets), ["api_key", "password_2"])
        # The operator's value in place of the agent's is the operator's, and a secret goes.
        self.account("set", "github", "--secret", "password_2", "--remove-secret", "api_key", typed="mine\n")
        github = Vault(vault_file).get("github")
        assert github is not None
        self.assertEqual((sorted(github.secrets), dict(github.agent_secrets)), (["password", "password_2"], {}))
        self.assertIn("no secret api_key", self.account_refused("set", "github", "--remove-secret", "api_key"))
        self.assertIn("made by the agent", self.account("list"))
        self.assertIn("removed shop", self.account("remove", "shop"))

    def test_a_program_pipes_several_values_in_and_none_is_shown(self) -> None:
        init_home(self.home)
        vault_file = self.home.parent / "private" / "vault.json"
        (self.home / "adam.toml").write_text(f'[vault]\nfile = "{vault_file}"\n')
        printed, said = io.StringIO(), io.StringIO()
        values = ("first value 1", "second value 2", "third value 3")
        with (
            contextlib.redirect_stdout(printed),
            contextlib.redirect_stderr(said),
            mock.patch.object(sys, "stdin", io.StringIO("".join(f"{v}\r\n" for v in values))),
            mock.patch("getpass.getpass") as asked,
        ):
            main([
                "account", "set", "shop", "--site", "shop.example", "--secret", "password",
                "--secret", "api_key", "--secret", "backup_code_1", "--home", str(self.home),
            ])
        asked.assert_not_called()
        vault = Vault(vault_file)
        self.assertEqual(
            [vault.reveal(f"shop.{name}", "shop.example") for name in ("password", "api_key", "backup_code_1")],
            list(values),
        )
        listed = self.account("list") + self.account("list", "--json")
        for value in values:
            for where in (printed.getvalue(), said.getvalue(), listed):
                self.assertNotIn(value, where)
        # Fewer lines than names: nothing is stored.
        refused = self.account_refused(
            "set", "shop", "--secret", "one", "--secret", "two", typed="only one\n"
        )
        self.assertIn("no value was given for shop.two; nothing was changed", refused)
        self.assertNotIn("only one", refused)
        shop = Vault(vault_file).get("shop")
        assert shop is not None
        self.assertEqual(sorted(shop.secrets), ["api_key", "backup_code_1", "password"])

    def test_the_listing_for_a_program_is_one_json_document_without_values(self) -> None:
        init_home(self.home)
        vault_file = self.home.parent / "private" / "vault.json"
        (self.home / "adam.toml").write_text(f'[vault]\nfile = "{vault_file}"\n')
        self.assertEqual(json.loads(self.account("list", "--json")), {"accounts": []})
        self.account(
            "set", "github", "--login", "me", "--site", "github.com", "--about", "Code \x1b[2J",
            "--secret", "password", typed="pw-github\n",
        )
        agent = Vault(vault_file)
        agent.agent_create("shop", ["shop.example"], "adam@shop.example", "A shop")
        agent.agent_generate("shop.password")
        agent.agent_generate("github.api_key")
        printed = self.account("list", "--json")
        self.assertTrue(printed.isascii())
        document = json.loads(printed)
        stamp = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$"
        github, shop = document["accounts"]
        self.assertRegex(github["secrets"][0]["added_by_agent"], stamp)
        github["secrets"][0]["added_by_agent"] = "when"
        self.assertEqual(
            github,
            {
                "name": "github",
                "about": "Code \x1b[2J",
                "login": "me",
                "sites": ["github.com"],
                "made_by_agent": None,
                "secrets": [
                    {"name": "api_key", "secret": "github.api_key", "added_by_agent": "when"},
                    {"name": "password", "secret": "github.password", "added_by_agent": None},
                ],
            },
        )
        self.assertRegex(shop["made_by_agent"], stamp)
        self.assertEqual(
            [secret["secret"] for secret in shop["secrets"]], ["shop.password"]
        )
        self.assertEqual((shop["login"], shop["sites"]), ("adam@shop.example", ["shop.example"]))
        for account in agent.accounts():
            for value in account.secrets.values():
                self.assertNotIn(value, printed)

    def test_the_agents_writing_can_be_switched_off_and_limited(self) -> None:
        init_home(self.home)
        vault = load_config(self.home).vault
        self.assertEqual((vault.agent_writes, vault.max_agent_accounts, vault.max_agent_secrets), (True, 100, 500))
        self.write_config("[vault]\nagent_writes = false\nmax_agent_accounts = 0\nmax_agent_secrets = 3\n")
        vault = load_config(self.home).vault
        self.assertEqual((vault.agent_writes, vault.max_agent_accounts, vault.max_agent_secrets), (False, 0, 3))
        for text, problem in (
            ("[vault]\nagent_writes = 1\n", r"\[vault\] agent_writes must be true or false"),
            ("[vault]\nmax_agent_secrets = -1\n", r"\[vault\] max_agent_secrets must be a whole number"),
            ("[vault]\nmax_agent_accounts = true\n", r"\[vault\] max_agent_accounts must be a whole number"),
        ):
            with self.subTest(text):
                self.write_config(text)
                with self.assertRaisesRegex(ConfigError, problem):
                    load_config(self.home)

    def test_the_template_says_what_the_agent_may_add(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        vault = template[template.index("\n[vault]\n") : template.index("\n[proxies]\n")]
        for expected in (
            "agent_writes = true",
            "never told",
            "cannot replace or delete",
            "`adam account\n# list`",
            "max_agent_accounts = 100",
            "max_agent_secrets = 500",
            "Only you can remove",
        ):
            self.assertIn(expected, vault)

    def proxy(self, *arguments: str, typed: str = "") -> str:
        """Run `adam proxy ...` on this home, with `typed` on its input; what it printed."""
        printed = io.StringIO()
        with (
            contextlib.redirect_stdout(printed),
            mock.patch.object(sys, "stdin", io.StringIO(typed)),
        ):
            main(["proxy", *arguments, "--home", str(self.home)])
        return printed.getvalue()

    def proxy_refused(self, *arguments: str, typed: str = "") -> str:
        with self.assertRaises(SystemExit) as stopped:
            self.proxy(*arguments, typed=typed)
        message = str(stopped.exception.code)
        self.assertTrue(message.startswith("adam: "), message)
        self.assertNotIn(PROXY_PASSWORD, message)
        return message

    def pool_home(self) -> Path:
        init_home(self.home)
        pool_file = self.home.parent / "private" / "proxies.json"
        self.write_config(f'[proxies]\nfile = "{pool_file}"\n')
        return pool_file

    def test_the_operator_adds_lists_and_removes_proxies(self) -> None:
        pool_file = self.pool_home()
        self.assertIn("No proxies", self.proxy("list"))
        added = self.proxy("add", f"http://alice:{PROXY_PASSWORD}@proxy.example:8000")
        self.assertIn("added p1: http://proxy.example:8000 as alice", added)
        self.assertIn("1 of 1 proxy free", added)
        added = self.proxy("add", "socks5://10.0.0.2:1080", "--name", "home-line")
        self.assertIn("added home-line: socks5://10.0.0.2:1080", added)
        Proxies(pool_file).assign("shop")
        listed = self.proxy("list")
        lines = listed.splitlines()
        self.assertEqual(lines[0].split(), ["p1", "http://proxy.example:8000", "alice",
                                            "profile", "shop"])
        self.assertEqual(lines[1].split(), ["home-line", "socks5://10.0.0.2:1080", "(no",
                                            "login)", "free"])
        self.assertIn("1 of 2 proxies free", listed)
        # Nothing the command prints holds a password.
        self.assertNotIn(PROXY_PASSWORD, added + listed)
        self.assertEqual(Proxies(pool_file).all()[0].password, PROXY_PASSWORD)

        message = self.proxy_refused("remove", "p1")
        self.assertIn("adam proxy assign shop NAME", message)
        self.assertIn("removed home-line", self.proxy("remove", "home-line"))
        self.assertIn("no proxy named home-line", self.proxy_refused("remove", "home-line"))
        self.assertIn("already in the pool", self.proxy_refused(
            "add", f"proxy.example:8000:alice:{PROXY_PASSWORD}"
        ))

    def test_a_providers_list_is_piped_in(self) -> None:
        pool_file = self.pool_home()
        listing = "".join(
            f"10.0.0.{number}:8000:user{number}:{PROXY_PASSWORD}\n" for number in (1, 2, 3)
        )
        added = self.proxy("add", typed=f"\n{listing}\n   \n")
        for number in (1, 2, 3):
            self.assertIn(f"added p{number}: http://10.0.0.{number}:8000 as user{number}", added)
        self.assertIn("3 of 3 proxies free", added)
        self.assertNotIn(PROXY_PASSWORD, added)
        self.assertEqual(len(Proxies(pool_file).all()), 3)
        self.assertIn("no proxies were given", self.proxy_refused("add", typed="\n \n"))
        # One that is no proxy, and none of the list is added.
        message = self.proxy_refused(
            "add", typed=f"10.0.0.4:8000:a:{PROXY_PASSWORD}\n10.0.0.5:{PROXY_PASSWORD}\n"
        )
        self.assertIn("Proxy 2 of the 2 given", message)
        self.assertEqual(len(Proxies(pool_file).all()), 3)
        self.assertIn("one proxy at a time", self.proxy_refused(
            "add", "10.0.0.6:1", "10.0.0.7:1", "--name", "two"
        ))

    def test_the_operator_assigns_and_releases_a_profiles_proxy(self) -> None:
        pool_file = self.pool_home()
        self.proxy("add", "10.0.0.1:8000", "10.0.0.2:8000:bob:x")
        said = self.proxy("assign", "shop", "p2")
        self.assertIn("shop goes out through p2: http://10.0.0.2:8000 as bob", said)
        self.assertEqual(Proxies(pool_file).assignments(), {"shop": "p2"})
        self.assertIn("bound to the profile shop", self.proxy_refused("assign", "bank", "p2"))
        self.assertIn("no proxy named p9", self.proxy_refused("assign", "bank", "p9"))
        self.assertIn("released p2 from shop", self.proxy("release", "shop"))
        self.assertEqual(Proxies(pool_file).assignments(), {})
        self.assertIn("bound to no proxy", self.proxy_refused("release", "shop"))

    def test_a_pool_others_can_read_is_refused_by_the_command(self) -> None:
        pool_file = self.pool_home()
        self.proxy("add", f"10.0.0.1:8000:alice:{PROXY_PASSWORD}")
        pool_file.chmod(0o644)
        self.assertIn(f"chmod 600 {pool_file}", self.proxy_refused("list"))

    def test_tab_and_profile_limits_are_whole_numbers_from_one(self) -> None:
        init_home(self.home)
        self.write_config("")
        browser = load_config(self.home).browser
        self.assertEqual(
            (browser.max_tabs, browser.max_profiles, browser.max_running_profiles), (8, 10, 3)
        )
        self.write_config("[browser]\nmax_tabs = 2\nmax_profiles = 4\nmax_running_profiles = 1\n")
        browser = load_config(self.home).browser
        self.assertEqual(
            (browser.max_tabs, browser.max_profiles, browser.max_running_profiles), (2, 4, 1)
        )
        for line in ("max_tabs = 0", "max_profiles = 2.5", "max_running_profiles = true"):
            with self.subTest(line):
                self.write_config(f"[browser]\n{line}\n")
                with self.assertRaisesRegex(ConfigError, line.split()[0]):
                    load_config(self.home)

    def test_claude_code_may_only_write_to_wiki_and_workspace(self) -> None:
        settings = claude_code.settings(self.home)
        permissions = settings["permissions"]
        self.assertEqual(permissions["defaultMode"], "dontAsk")
        self.assertEqual(
            [rule for rule in permissions["allow"] if rule.startswith("Edit(")],
            [f"Edit(/{self.home}/wiki/**)", f"Edit(/{self.home}/workspace/**)"],
        )
        self.assertIn(f"Read(/{self.home}/**)", permissions["allow"])
        sandbox = settings["sandbox"]
        self.assertTrue(sandbox["enabled"])
        self.assertTrue(sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertEqual(sandbox["filesystem"]["allowRead"], [str(self.home)])

    def test_the_shell_reaches_every_host_or_none(self) -> None:
        # Claude Code's own list of hosts starts empty and nothing is ever asked,
        # so leaving the list out is what closes the shell's network.
        self.assertEqual(
            claude_code.settings(self.home)["sandbox"]["network"], {"allowedDomains": ["*"]}
        )
        closed = claude_code.settings(self.home, ShellConfig(network=False))
        self.assertNotIn("network", closed["sandbox"])
        opened = claude_code.settings(self.home, ShellConfig(network=True))
        for settings in (closed, opened):
            # Which files the shell may touch does not change with it.
            self.assertEqual(settings["sandbox"]["filesystem"]["denyRead"], ["~/"])
            self.assertFalse(settings["sandbox"]["allowUnsandboxedCommands"])
        self.assertEqual(closed["permissions"], opened["permissions"])

    def test_the_shells_network_is_read_from_the_configuration(self) -> None:
        init_home(self.home)
        self.assertTrue(load_shell_config(self.home).network)
        self.assertTrue(load_config(self.home).shell.network)
        # A home from before the table existed has the network too.
        self.write_config("[daemon]\nport = 8765\n")
        self.assertTrue(load_shell_config(self.home).network)
        self.write_config("[shell]\nnetwork = false\n")
        self.assertFalse(load_shell_config(self.home).network)
        self.assertFalse(load_config(self.home).shell.network)
        for text, problem in (
            ('[shell]\nnetwork = "open"\n', r"\[shell\] network must be true or false"),
            ("[shell]\nhosts = []\n", r"Unknown keys in \[shell\]"),
        ):
            with self.subTest(text):
                self.write_config(text)
                for load in (load_shell_config, load_config):
                    with self.assertRaisesRegex(ConfigError, problem):
                        load(self.home)

    def test_adam_run_passes_the_shells_network_to_the_loop(self) -> None:
        init_home(self.home)
        for line, expected in (("network = true", True), ("network = false", False)):
            with self.subTest(line):
                self.write_config(f"[shell]\n{line}\n")
                with (
                    mock.patch("adam.cli._is_listening", return_value=True),
                    mock.patch("adam.cli.os.execvp") as execvp,
                    mock.patch("adam.cli.os.chdir"),
                ):
                    main(["run", "--home", str(self.home)])
                command = execvp.call_args.args[1]
                sandbox = json.loads(command[command.index("--settings") + 1])["sandbox"]
                self.assertEqual("network" in sandbox, expected)

    def test_adam_run_says_so_when_the_loops_program_is_not_installed(self) -> None:
        init_home(self.home)
        with (
            mock.patch("adam.cli._is_listening", return_value=True),
            mock.patch("adam.cli.os.execvp", side_effect=FileNotFoundError(2, "No such file")),
            mock.patch("adam.cli.os.chdir"),
            self.assertRaises(SystemExit) as stopped,
        ):
            main(["run", "--home", str(self.home)])
        said = str(stopped.exception.code)
        for expected in ("Claude Code", "`claude`", "PATH", "install Claude Code", "sign in"):
            self.assertIn(expected, said)
        self.assertNotIn("Traceback", said)

    def test_adam_init_says_what_comes_next_for_a_home_on_this_machine(self) -> None:
        home = self.home / "a home"
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            main(["init", str(home)])
        quoted = f"'{home}'"
        self.assertIn(f"adam serve --home {quoted}", said.getvalue())
        self.assertIn(f"adam run --home {quoted}", said.getvalue())
        # Nothing new the second time, and a contained home is started by its cell.
        for arguments in (["init", str(home)], ["init", str(self.home / "cell"), "--contained"]):
            with self.subTest(arguments):
                said = io.StringIO()
                with contextlib.redirect_stdout(said):
                    main(arguments)
                self.assertNotIn("adam serve", said.getvalue())

    def test_a_folder_that_is_no_home_is_named_by_its_full_path(self) -> None:
        with self.assertRaisesRegex(ConfigError, f"No adam.toml in {self.home.resolve()}.*--home"):
            load_daemon_config(self.home)

    def test_the_templates_say_what_the_shell_reaches_and_how_ssh_gets_out(self) -> None:
        init_home(self.home)
        template = (self.home / "adam.toml").read_text()
        shell = template[template.index("\n[shell]\n") :]
        for expected in ("network = true", "browser reaches every site", "own address", "adam run"):
            self.assertIn(expected, shell)
        instructions = (self.home / "AGENTS.md").read_text()
        section = instructions[
            instructions.index("\n## Shell\n") : instructions.index("\n## Asking for a person\n")
        ]
        for expected in (
            "`[shell] network`",
            'eval "exec /usr/bin/ssh ${GIT_SSH_COMMAND#ssh } \\"\\$@\\""',
            'scp -S "$PWD/bin/ssh"',
            "`workspace/ssh/`",
            "public half only",
            "network of its own",
            "directly from this machine,\nunder its own address",
            "Websites belong in the browser",
            "no proxy in the browser's sense",
        ):
            self.assertIn(expected, section)
        self.assertIn("exception is an SSH key", instructions)

    def test_launch_command_carries_the_limits_and_the_daemon(self) -> None:
        command = claude_code.command(
            self.home, DaemonConfig(port=9000), ShellConfig(), ["-p", "check the inbox"]
        )
        self.assertEqual(command[:3], ["claude", "-p", "check the inbox"])
        self.assertIn("--strict-mcp-config", command)
        mcp = json.loads(command[command.index("--mcp-config") + 1])
        self.assertEqual(
            mcp["mcpServers"]["adam"],
            {"type": "http", "url": "http://127.0.0.1:9000/mcp"},
        )
        self.assertEqual(
            json.loads(command[command.index("--settings") + 1]),
            claude_code.settings(self.home),
        )
        self.assertEqual(
            command[command.index("--add-dir") + 1], str(self.home / "wiki")
        )

    def test_claude_code_is_the_loop_adam_starts_unless_told_otherwise(self) -> None:
        self.assertEqual(DEFAULT_LOOP, "claude")
        self.assertEqual(
            LOOPS[DEFAULT_LOOP].command(self.home, DaemonConfig(), ShellConfig(), ["-p", "hello"]),
            claude_code.command(self.home, DaemonConfig(), ShellConfig(), ["-p", "hello"]),
        )

    def test_claude_code_is_refused_where_a_claude_md_would_hide_the_instructions(self) -> None:
        init_home(self.home)
        (self.home / "CLAUDE.md").write_text("Older instructions.\n")
        with self.assertRaisesRegex(LoopError, "in place of AGENTS.md"):
            LOOPS["claude"].command(self.home, DaemonConfig(), ShellConfig(), [])
        with self.assertRaises(SystemExit) as exit:
            main(["run", "--home", str(self.home)])
        self.assertIn("CLAUDE.md exists", str(exit.exception.code))

    def test_no_loop_is_started_on_a_home_without_instructions(self) -> None:
        init_home(self.home)
        (self.home / "AGENTS.md").unlink()
        with self.assertRaises(SystemExit) as exit:
            main(["run", "--home", str(self.home)])
        self.assertIn("has no AGENTS.md", str(exit.exception.code))

    def test_an_unknown_loop_is_refused(self) -> None:
        init_home(self.home)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as said:
            main(["run", "--home", str(self.home), "--loop", "nobody"])
        self.assertIn("invalid choice", said.getvalue())


if __name__ == "__main__":
    unittest.main()
