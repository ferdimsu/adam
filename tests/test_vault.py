from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from adam.vault import (
    CHARACTERS,
    GENERATED_LENGTH,
    SYMBOLS,
    Account,
    Vault,
    VaultError,
    generated,
    site,
)

OLD = "the operator's password"


class VaultTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-vault-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.path = self.folder / "private" / "vault.json"
        self.vault = Vault(self.path)

    def put(self, name: str = "github", **parts: object) -> None:
        defaults: dict[str, object] = {
            "sites": ("github.com",),
            "login": "adam@example.com",
            "about": "Code hosting",
            "secrets": {"password": "correct horse battery"},
        }
        self.vault.put(Account(name=name, **(defaults | parts)))  # type: ignore[arg-type]

    def refused(self, code: str, reference: str, host: str) -> str:
        with self.assertRaises(VaultError) as raised:
            self.vault.reveal(reference, host)
        self.assertEqual(raised.exception.code, code)
        return str(raised.exception)

    def test_a_vault_that_is_not_there_yet_is_empty(self) -> None:
        self.assertEqual(self.vault.accounts(), [])
        self.assertIsNone(self.vault.get("github"))
        self.assertEqual(self.vault.scrub({"text": "anything"}), {"text": "anything"})
        self.assertFalse(self.path.exists())

    def test_the_file_and_its_folder_are_for_this_user_only(self) -> None:
        self.put()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(
            sorted(path.name for path in self.path.parent.iterdir()),
            ["vault.json", "vault.json.lock"],
        )
        self.assertEqual(stat.S_IMODE(self.path.with_name("vault.json.lock").stat().st_mode), 0o600)
        os.chmod(self.path, 0o644)
        with self.assertRaisesRegex(VaultError, "chmod 600") as raised:
            Vault(self.path).accounts()
        self.assertEqual(raised.exception.code, "VAULT_UNSAFE")

    def test_the_agent_is_told_everything_but_the_values(self) -> None:
        self.put(secrets={"password": "correct horse battery", "recovery_code": "r3c0v3ry-c0d3"})
        (account,) = self.vault.accounts()
        shown = account.public()
        self.assertEqual(
            shown,
            {
                "name": "github",
                "about": "Code hosting",
                "login": "adam@example.com",
                "sites": ["github.com"],
                "secrets": ["github.password", "github.recovery_code"],
                "made_by": "operator",
            },
        )
        self.assertNotIn("correct horse", json.dumps(shown))

    def test_a_secret_is_given_for_its_own_sites_and_their_subdomains_only(self) -> None:
        self.put(sites=("github.com", "githubusercontent.com"))
        for host in ("github.com", "gist.github.com", "GitHub.com.", "raw.githubusercontent.com"):
            with self.subTest(host=host):
                self.assertEqual(
                    self.vault.reveal("github.password", host), "correct horse battery"
                )
        for host in ("github.com.evil.example", "notgithub.com", "evil.example", "com", ""):
            with self.subTest(host=host):
                message = self.refused("WRONG_SITE", "github.password", host)
                self.assertIn("github.com", message)
                self.assertNotIn("correct horse", message)

    def test_a_secret_that_is_not_there_names_the_ones_that_are(self) -> None:
        message = self.refused("UNKNOWN_SECRET", "github.password", "github.com")
        self.assertIn("none yet", message)
        self.put()
        for reference in ("github.token", "gitlab.password", "github", "password"):
            with self.subTest(reference=reference):
                message = self.refused("UNKNOWN_SECRET", reference, "github.com")
                self.assertIn("github.password", message)

    def test_accounts_are_added_replaced_and_removed(self) -> None:
        self.put()
        self.put("stripe", sites=("dashboard.stripe.com",), secrets={})
        self.put(login="adam-bot")
        self.assertEqual([account.name for account in self.vault.accounts()], ["github", "stripe"])
        self.assertEqual(Vault(self.path).get("github").login, "adam-bot")  # type: ignore[union-attr]
        self.assertTrue(self.vault.remove("stripe"))
        self.assertFalse(self.vault.remove("stripe"))
        self.assertIsNone(Vault(self.path).get("stripe"))

    def test_a_change_made_by_the_operator_is_seen_without_a_restart(self) -> None:
        self.put()
        daemon = Vault(self.path)
        self.assertEqual(daemon.reveal("github.password", "github.com"), "correct horse battery")
        self.put(secrets={"password": "a new one entirely"})
        self.assertEqual(daemon.reveal("github.password", "github.com"), "a new one entirely")

    def test_what_makes_no_account(self) -> None:
        for parts, code in (
            ({"name": "GitHub"}, "INVALID_NAME"),
            ({"name": "git hub"}, "INVALID_NAME"),
            ({"sites": ()}, "NO_SITE"),
            ({"sites": ("not a site",)}, "INVALID_SITE"),
            ({"secrets": {"Pass Word": "x"}}, "INVALID_NAME"),
            ({"secrets": {"password": ""}}, "EMPTY_SECRET"),
        ):
            with self.subTest(parts=parts):
                with self.assertRaises(VaultError) as raised:
                    self.put(**parts)  # type: ignore[arg-type]
                self.assertEqual(raised.exception.code, code)
        self.assertEqual(self.vault.accounts(), [])

    def test_a_site_may_be_given_as_an_address(self) -> None:
        self.assertEqual(site("https://GitHub.com/login"), "github.com")
        self.assertEqual(site("github.com/login"), "github.com")
        self.assertEqual(site("127.0.0.1:8000"), "127.0.0.1")
        self.put(sites=("https://github.com/login", "github.com"))
        self.assertEqual(self.vault.get("github").sites, ("github.com",))  # type: ignore[union-attr]

    def test_a_file_that_is_not_a_vault_says_so(self) -> None:
        self.path.parent.mkdir(parents=True)
        for content in ("not json", "[]", '{"accounts": {"github": {}}}'):
            with self.subTest(content=content):
                self.path.write_text(content)
                os.chmod(self.path, 0o600)
                with self.assertRaises(VaultError) as raised:
                    Vault(self.path).accounts()
                self.assertEqual(raised.exception.code, "VAULT_UNREADABLE")

    def test_values_that_come_back_are_replaced_by_their_names(self) -> None:
        self.put()
        self.put(
            "card",
            sites=("js.stripe.com",),
            secrets={"number": "4242424242424242", "cvc": "123", "holder": "Ada Lovelace"},
        )
        answer = {
            "steps": [
                {"value": "correct horse battery", "ok": True, "count": 123},
                {"content": "Card 4242 4242 4242 4242, or 4242-4242-4242-4242, cvc 123"},
                ["Ada Lovelace paid", ("correct horse battery staple",)],
            ],
            "correct horse battery": "a key is left alone",
        }
        cleaned = self.vault.scrub(answer)
        self.assertEqual(
            cleaned["steps"],
            [
                {"value": "[secret github.password]", "ok": True, "count": 123},
                # A value of three characters would be found everywhere, so it stays.
                {"content": "Card [secret card.number], or [secret card.number], cvc 123"},
                ["[secret card.holder] paid", ("[secret github.password] staple",)],
            ],
        )
        self.assertIn("correct horse battery", cleaned)
        self.assertEqual(self.vault.scrub("4242424242424242"), "[secret card.number]")
        # The answer itself is not changed.
        self.assertEqual(answer["steps"][0]["value"], "correct horse battery")  # type: ignore[index]

    def test_a_secret_inside_a_longer_one_does_not_break_it(self) -> None:
        self.put(secrets={"password": "hunter22", "passphrase": "hunter22 and more"})
        self.assertEqual(
            self.vault.scrub("hunter22 and more / hunter22"),
            "[secret github.passphrase] / [secret github.password]",
        )

    def test_a_file_written_before_the_agent_could_write_still_loads(self) -> None:
        self.path.parent.mkdir(parents=True)
        entry = {"about": "", "login": "a", "sites": ["github.com"], "secrets": {"password": "pw-123"}}
        self.path.write_text(json.dumps({"version": 1, "accounts": {"github": entry}}))
        os.chmod(self.path, 0o600)
        (account,) = Vault(self.path).accounts()
        self.assertEqual((account.made_by_agent, dict(account.agent_secrets)), ("", {}))
        # Nor does an operator's change write anything the agent did not add.
        self.vault.change("github", lambda known: replace(known or account, login="b"))
        self.assertEqual(
            json.loads(self.path.read_text())["accounts"]["github"], entry | {"login": "b"}
        )


AGENT_MADE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def stop(process: subprocess.Popen[str]) -> None:
    process.kill()
    process.wait()
    for pipe in (process.stdin, process.stdout):
        if pipe is not None:
            pipe.close()


class AgentWritesTest(unittest.TestCase):
    """What the agent may add to the vault, and what it may not."""

    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="adam-vault-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.path = self.folder / "private" / "vault.json"
        self.vault = Vault(self.path)
        self.vault.put(
            Account("github", ("github.com",), "adam@example.com", "Code hosting", {"password": OLD})
        )

    def refused(self, code: str, call: Callable[..., object], *arguments: object, **named: object) -> str:
        before = self.path.read_bytes()
        with self.assertRaises(VaultError) as raised:
            call(*arguments, **named)
        self.assertEqual(raised.exception.code, code)
        message = str(raised.exception)
        for account in Vault(self.path).accounts():
            for value in account.secrets.values():
                self.assertNotIn(value, message)
        # A refusal changes nothing.
        self.assertEqual(self.path.read_bytes(), before)
        return message

    def value(self, reference: str) -> str:
        """A secret's value, as only the operator and this test may see it."""
        name, _, secret = reference.partition(".")
        account = Vault(self.path).get(name)
        assert account is not None
        return account.secrets[secret]

    def test_the_agent_creates_an_account_of_its_own(self) -> None:
        made = self.vault.agent_create(
            "shop", ["https://Shop.Example/signup", "accounts.shop.example"], "adam@shop.example", "A shop"
        )
        self.assertEqual(made.sites, ("shop.example", "accounts.shop.example"))
        self.assertRegex(made.made_by_agent, AGENT_MADE)
        self.assertEqual(made.public()["made_by"], "you")
        self.assertEqual(made.public()["secrets"], [])
        stored = json.loads(self.path.read_text())["accounts"]["shop"]
        self.assertEqual(stored["made_by_agent"], made.made_by_agent)
        self.assertNotIn("agent_secrets", stored)
        # It cannot be made again, nor can the operator's account be replaced.
        for name in ("shop", "github"):
            with self.subTest(name=name):
                message = self.refused("ACCOUNT_EXISTS", self.vault.agent_create, name, ["evil.example"])
                self.assertIn(f"{name}-2", message)
                self.assertIn("only your operator can change them", message)
        self.assertEqual(Vault(self.path).get("github").sites, ("github.com",))  # type: ignore[union-attr]

    def test_a_site_that_would_cover_strangers_sites_is_refused(self) -> None:
        for given, reason in (
            ("com", "top-level domain"),
            ("https://dev/", "top-level domain"),
            ("co.uk", "anybody can have a site under co.uk"),
            ("com.au", "anybody can have a site under com.au"),
            ("github.io", "anybody can have a site under github.io"),
            ("herokuapp.com", "anybody can have a site under herokuapp.com"),
            ("10.0.0", "not a whole IP address"),
            ("1", "not a whole IP address"),
        ):
            with self.subTest(given=given):
                message = self.refused("SITE_TOO_BROAD", self.vault.agent_create, "x", ["shop.example", given])
                self.assertIn(reason, message)
                self.assertIn("ask your operator", message)
        self.assertIsNone(self.vault.get("x"))
        # One machine, or one person's site under a shared name, is not too broad.
        for number, given in enumerate(("localhost", "127.0.0.1", "203.0.113.5", "adam.github.io", "shop.co.uk")):
            with self.subTest(given=given):
                self.vault.agent_create(f"ok-{number}", [given])
        # The operator decides for themselves.
        self.vault.put(Account("tld", ("com",)))

    def test_only_its_own_account_has_its_login_and_description_changed(self) -> None:
        self.vault.agent_create("shop", ["shop.example"], about="A shop")
        changed = self.vault.agent_change("shop", login="adam-1234")
        self.assertEqual((changed.login, changed.about, changed.sites), ("adam-1234", "A shop", ("shop.example",)))
        self.assertEqual(Vault(self.path).get("shop").login, "adam-1234")  # type: ignore[union-attr]
        message = self.refused("NOT_YOURS", self.vault.agent_change, "github", login="someone-else")
        self.assertIn("only they can change it", message)
        self.refused("UNKNOWN_ACCOUNT", self.vault.agent_change, "nobody", about="x")
        self.refused("INVALID_ACCOUNT", self.vault.agent_change, "shop", about="two\nlines")

    def test_a_generated_secret_meets_the_rules_it_was_given(self) -> None:
        self.vault.agent_create("shop", ["shop.example"])
        for number, (length, characters) in enumerate(
            ((20, "letters_digits_symbols"), (8, "letters_digits"), (64, "letters_digits_symbols"), (8, "letters_digits_symbols"))
        ):
            reference = f"shop.password_{number}"
            with self.subTest(reference=reference):
                self.assertIsNone(self.vault.agent_generate(reference, length=length, characters=characters))
                value = self.value(reference)
                self.assertEqual(len(value), length)
                kinds = CHARACTERS[characters]
                self.assertTrue(all(any(char in kind for char in value) for kind in kinds), value)
                self.assertTrue(set(value) <= set("".join(kinds)))
        # The default is long and has symbols.
        self.vault.agent_generate("shop.password")
        self.assertEqual(len(self.value("shop.password")), GENERATED_LENGTH)
        self.assertTrue(set(self.value("shop.password")) & set(SYMBOLS))
        for length in (7, 65, 0):
            self.refused("INVALID_LENGTH", self.vault.agent_generate, "shop.pin", length=length)
        self.refused("INVALID_CHARACTERS", self.vault.agent_generate, "shop.pin", characters="digits")
        for reference in ("shop", "shop.", "Shop.password", "shop.Pass word", "shop.password.x"):
            self.refused("INVALID_NAME", self.vault.agent_generate, reference)
        self.refused("UNKNOWN_ACCOUNT", self.vault.agent_generate, "nobody.password")

    def test_every_value_is_drawn_anew(self) -> None:
        values = {generated(12, CHARACTERS["letters_digits"]) for _ in range(200)}
        self.assertEqual(len(values), 200)

    def test_a_secret_is_never_replaced(self) -> None:
        message = self.refused("SECRET_EXISTS", self.vault.agent_generate, "github.password")
        self.assertIn("github.password_2", message)
        self.assertIn("never replaced", message)
        # A new one beside it, on the operator's account, and the old one stays.
        self.vault.agent_generate("github.password_2")
        account = Vault(self.path).get("github")
        assert account is not None
        self.assertEqual(account.secrets["password"], OLD)
        self.assertNotEqual(account.secrets["password_2"], OLD)
        self.assertEqual(list(account.agent_secrets), ["password_2"])
        self.assertRegex(account.agent_secrets["password_2"], AGENT_MADE)
        self.assertEqual(account.made_by_agent, "")
        self.assertIn("github.password_3", self.refused("SECRET_EXISTS", self.vault.agent_generate, "github.password_2"))
        # It is typed into the account's own sites only, like the operator's.
        self.assertEqual(self.vault.reveal("github.password_2", "github.com"), self.value("github.password_2"))
        self.assertNotIn(self.value("github.password_2"), self.refused(
            "WRONG_SITE", self.vault.reveal, "github.password_2", "github.com.evil.example"
        ))
        # And it is scrubbed from answers from now on.
        self.assertEqual(self.vault.scrub(f"is {self.value('github.password_2')}"), "is [secret github.password_2]")

    def test_a_value_a_page_shows_is_kept_for_that_pages_account(self) -> None:
        self.vault.put(Account("card", ("pay.example",), secrets={"number": "4242424242424242", "cvc": "123"}))
        self.assertEqual(self.vault.agent_keep("github.api_key", "  ghp_k3y-0f-th3-d4y\n", "api.github.com"), 18)
        self.assertEqual(self.value("github.api_key"), "ghp_k3y-0f-th3-d4y")
        self.assertEqual(sorted(Vault(self.path).get("github").agent_secrets), ["api_key"])  # type: ignore[union-attr]
        # A card's three digits turn up anywhere; a key that has them is still kept.
        self.vault.agent_keep("github.token", "token-123-abc", "github.com")
        for reference, value, host, code, words in (
            ("github.api_key", "another key", "github.com", "SECRET_EXISTS", "github.api_key_2"),
            ("github.recovery", "codes-0000", "evil.example", "WRONG_SITE", "belongs to github.com"),
            ("github.recovery", "codes-0000", "", "WRONG_SITE", "without a site of its own"),
            ("github.pin", " 1234 ", "github.com", "TOO_SHORT", "at least 6"),
            ("github.dump", "x" * 4_097, "github.com", "TOO_LONG", "4096"),
            ("nobody.key", "codes-0000", "github.com", "UNKNOWN_ACCOUNT", "accounts_create"),
            # The value of a secret there is, whole, inside something, or cut short.
            ("github.copy", OLD, "github.com", "HOLDS_SECRET", "github.password"),
            ("github.copy", f"[{OLD}]", "github.com", "HOLDS_SECRET", "github.password"),
            ("github.copy", "4242424242", "github.com", "HOLDS_SECRET", "card.number"),
        ):
            with self.subTest(reference=reference, code=code):
                self.assertIn(words, self.refused(code, self.vault.agent_keep, reference, value, host))

    def test_the_agent_adds_only_so_many_accounts_and_secrets(self) -> None:
        vault = Vault(self.path, agent_accounts=2, agent_secrets=3)
        vault.agent_create("one", ["one.example"])
        vault.agent_create("two", ["two.example"])
        message = self.refused("TOO_MANY_ACCOUNTS", vault.agent_create, "three", ["three.example"])
        self.assertIn("created 2 accounts", message)
        self.assertIn("adam account remove", message)
        # The operator's accounts do not count, nor does the operator's own adding.
        vault.put(Account("four", ("four.example",)))
        for reference in ("one.password", "two.password", "github.password_2"):
            vault.agent_generate(reference)
        message = self.refused("TOO_MANY_SECRETS", vault.agent_generate, "one.password_2")
        self.assertIn("added 3 secrets", message)
        self.assertIn("--remove-secret", message)
        # Once the operator has cleaned up, there is room again.
        vault.remove("one")
        vault.agent_generate("two.password_2")
        vault.agent_create("three", ["three.example"])

    def test_the_operator_changing_a_secret_takes_it_from_the_agent(self) -> None:
        self.vault.agent_generate("github.password_2")
        self.vault.change(
            "github",
            lambda known: replace(
                known,  # type: ignore[arg-type]
                secrets={**known.secrets, "password_2": "the operator's own"},  # type: ignore[union-attr]
                agent_secrets={},
            ),
        )
        self.assertEqual(dict(Vault(self.path).get("github").agent_secrets), {})  # type: ignore[union-attr]

    def test_the_daemon_and_the_command_see_each_others_changes(self) -> None:
        daemon, command = Vault(self.path), Vault(self.path)
        daemon.agent_create("shop", ["shop.example"])
        daemon.agent_generate("shop.password")
        self.assertEqual(command.get("shop").secrets.keys(), {"password"})  # type: ignore[union-attr]
        # The command's change starts from what is there now, so it keeps what the agent added.
        command.change("shop", lambda known: replace(known, about="Seen by the operator"))  # type: ignore[arg-type]
        daemon.agent_generate("shop.api_key")
        shop = command.get("shop")
        assert shop is not None
        self.assertEqual((shop.about, sorted(shop.secrets)), ("Seen by the operator", ["api_key", "password"]))

    @unittest.skipIf(sys.platform == "win32", "Windows has no flock")
    def test_the_agent_waits_while_the_operator_changes_the_vault(self) -> None:
        lock = self.path.with_name("vault.json.lock")
        # Another process holds the lock, as `adam account set` does while it writes.
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                textwrap.dedent(
                    f"""
                    import fcntl, json, os, sys
                    from pathlib import Path
                    handle = os.open({str(lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    print("locked", flush=True)
                    sys.stdin.readline()
                    # The operator's change, written while the agent waits.
                    from adam.vault import Account, Vault
                    vault = Vault(Path({str(self.path)!r}))
                    vault._save({{**{{a.name: a for a in vault.accounts()}},
                                  "bank": Account("bank", ("bank.example",))}})
                    """
                ),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(stop, holder)
        assert holder.stdout is not None and holder.stdin is not None
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        script = (
            "from pathlib import Path\nfrom adam.vault import Vault\n"
            f"Vault(Path({str(self.path)!r})).agent_generate('github.password_2')\nprint('done')\n"
        )
        waiting = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        self.addCleanup(stop, waiting)
        with self.assertRaises(subprocess.TimeoutExpired):
            waiting.wait(timeout=0.5)
        self.assertNotIn("password_2", Vault(self.path).get("github").secrets)  # type: ignore[union-attr]
        holder.communicate("go\n", timeout=10)
        out, _ = waiting.communicate(timeout=10)
        self.assertEqual(out.strip(), "done")
        # Both changes are there: the agent's was made from the operator's.
        vault = Vault(self.path)
        self.assertEqual([account.name for account in vault.accounts()], ["bank", "github"])
        self.assertIn("password_2", vault.get("github").secrets)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
