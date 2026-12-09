"""The accounts the agent may use, and their secrets.

An account is who the agent is at one service: a login name, the sites it belongs to, and
secrets such as a password. The agent is told everything about an account but the secrets'
values: it names a secret as `account.field`, and the daemon types the value into the page and
replaces it by its name wherever it would come back in a tool's answer. The agent may add
accounts and secrets, but never replace or delete a secret or change an account's sites. The
vault is one JSON file that only this user may read, kept outside the agent home.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets as randomness
import stat
import string
import sys
import tempfile
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
FIELD = re.compile(r"[a-z][a-z0-9_]{0,31}")
REFERENCE_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}\.[a-z][a-z0-9_]{0,31}$"
NAME_RULE = "lower-case letters, digits and hyphens, starting with a letter or digit"
FIELD_RULE = "lower-case letters, digits and underscores, starting with a letter"

# A value the agent has generated: long enough for sites that ask for a
# minimum, and within the maximum of all but a few.
GENERATED_LENGTH = 20
GENERATED_MIN_LENGTH = 8
GENERATED_MAX_LENGTH = 64
# The symbols of a generated value. Sites that refuse some symbols mostly
# refuse quotes, spaces, slashes, backslashes and angle brackets, so none of
# those is here.
SYMBOLS = "!#$%&*+-.=?@^_"
# What a generated value may be made of, by name: it holds a character of
# each kind at least once, since that is what sites' rules ask for.
CHARACTERS: dict[str, tuple[str, ...]] = {
    "letters_digits": (string.ascii_lowercase, string.ascii_uppercase, string.digits),
    "letters_digits_symbols": (
        string.ascii_lowercase,
        string.ascii_uppercase,
        string.digits,
        SYMBOLS,
    ),
}
# The longest value from a page that the agent may keep: room for a private
# key, not for a page.
KEPT_MAX_LENGTH = 4_096
# How many accounts, and how many secrets, the agent may add unless the
# operator says otherwise: enough for real work, too few to fill the file.
AGENT_ACCOUNTS = 100
AGENT_SECRETS = 500

_VERSION = 1
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
# A shorter value would be found all over ordinary text.
_SCRUB_MIN_LENGTH = 6
# A number this long is shown by pages with spaces or hyphens between its digits.
_GROUPED_MIN_DIGITS = 8
# The longest login or description the agent may give an account.
_LINE_LIMIT = 200
# Names under which anybody can have a site of their own, so that an account
# for one of them would cover strangers' sites. The full list of such names
# (publicsuffix.org) is long and changes; these are the ones an agent is most
# likely to be led to, and a country's name after one of _SHARED_SECOND_LEVEL,
# such as co.uk, counts too. A name missing here is taken as a service's own.
_SHARED_HOSTS = frozenset(
    {
        "appspot.com",
        "azurewebsites.net",
        "blogspot.com",
        "cloudfront.net",
        "firebaseapp.com",
        "github.io",
        "gitlab.io",
        "herokuapp.com",
        "netlify.app",
        "ngrok-free.app",
        "ngrok.io",
        "onrender.com",
        "pages.dev",
        "vercel.app",
        "web.app",
        "workers.dev",
    }
)
_SHARED_SECOND_LEVEL = frozenset(
    {"ac", "co", "com", "edu", "go", "gob", "gov", "mil", "ne", "net", "nom", "or", "org"}
)


class VaultError(Exception):
    """Something the vault cannot do; `code` names it and the message says what to change."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Account:
    name: str
    # The sites the account's secrets may be typed into: host names. A site
    # covers its subdomains too.
    sites: tuple[str, ...]
    login: str = ""
    about: str = ""
    secrets: Mapping[str, str] = field(default_factory=dict[str, str])
    # When the agent created the account, in UTC; empty for one the operator made.
    made_by_agent: str = ""
    # The secrets the agent added, each with when, so the operator can tell them apart.
    agent_secrets: Mapping[str, str] = field(default_factory=dict[str, str])

    def public(self) -> dict[str, Any]:
        """What the agent is told: everything but the values."""
        return {
            "name": self.name,
            "about": self.about,
            "login": self.login,
            "sites": list(self.sites),
            "secrets": [f"{self.name}.{name}" for name in sorted(self.secrets)],
            "made_by": "you" if self.made_by_agent else "operator",
        }

    def covers(self, host: str) -> bool:
        return any(host == site or host.endswith(f".{site}") for site in self.sites)


class Vault:
    """The accounts in one file. It is read again whenever it has changed on disk.

    The daemon writes the file when the agent adds something, and `adam
    account` when the operator changes it, so every change is made under a
    lock on a file beside it, from a fresh reading.
    """

    def __init__(
        self,
        path: Path,
        *,
        agent_accounts: int = AGENT_ACCOUNTS,
        agent_secrets: int = AGENT_SECRETS,
    ) -> None:
        self.path = path.expanduser()
        self.agent_accounts = agent_accounts
        self.agent_secrets = agent_secrets
        self._lock = self.path.with_name(f"{self.path.name}.lock")
        self._stamp: tuple[int, int] | None = None
        self._accounts: dict[str, Account] = {}

    def accounts(self) -> list[Account]:
        return list(self._load().values())

    def get(self, name: str) -> Account | None:
        return self._load().get(name)

    def reveal(self, reference: str, host: str) -> str:
        """The value of `account.field`, for typing into a page of `host`.

        Raises `VaultError` when there is no such secret, or when the page is
        not on one of the account's sites.
        """
        name, _, secret = reference.partition(".")
        account = self.get(name)
        if account is None or secret not in account.secrets:
            known = [item for account in self.accounts() for item in account.public()["secrets"]]
            listed = ", ".join(known) if known else "none yet"
            raise VaultError(
                "UNKNOWN_SECRET",
                f"There is no secret {reference!r}. The secrets you have: {listed}.",
            )
        host = host.lower().rstrip(".")
        if not host or not account.covers(host):
            where = host or "a page without a site of its own"
            raise VaultError(
                "WRONG_SITE",
                f"{reference} belongs to {', '.join(account.sites)} and is not typed into "
                f"{where}. If this is a page of that service, ask your operator to add its "
                "site to the account.",
            )
        return account.secrets[secret]

    def scrub(self, data: Any) -> Any:
        """A copy of a tool's answer with every secret's value replaced by its name."""
        patterns = self._patterns()
        if not patterns:
            return data

        def clean(value: Any) -> Any:
            if isinstance(value, str):
                for pattern, label in patterns:
                    value = pattern.sub(label, value)
                return value
            # isinstance leaves the items' type unknown: an answer may hold anything,
            # and clean looks at each item itself.
            if isinstance(value, dict):
                mapping = cast(dict[Any, Any], value)
                return {key: clean(item) for key, item in mapping.items()}
            if isinstance(value, list | tuple):
                sequence = cast(list[Any] | tuple[Any, ...], value)
                return type(sequence)(clean(item) for item in sequence)
            return value

        return clean(data)

    def put(self, account: Account) -> None:
        """Add an account, or replace the one of that name."""
        self.change(account.name, lambda _: account)

    def change(self, name: str, changed: Callable[[Account | None], Account]) -> Account:
        """Store what `changed` makes of the account as it is now, or of None if there is none.

        `changed` is called under the lock, so whatever the agent added in the
        meantime is in what it is given. It may raise to change nothing.
        """
        with self._changing() as accounts:
            account = _checked(changed(accounts.get(name)))
            if account.name != name:
                raise ValueError(f"{name} cannot be changed into {account.name}.")
            accounts[name] = account
            return account

    def remove(self, name: str) -> bool:
        with self._changing() as accounts:
            return accounts.pop(name, None) is not None

    # What the agent may do. Each refuses, with a message for the agent, what
    # it may not: these are its only ways to write.

    def agent_create(
        self, name: str, sites: Iterable[str], login: str = "", about: str = ""
    ) -> Account:
        """A new account the agent made. Raises `VaultError` for a name that is taken."""
        _line(login, "login")
        _line(about, "about")
        given = [site(item) for item in sites]
        for host in given:
            if (reason := _too_broad(host)) is not None:
                raise VaultError(
                    "SITE_TOO_BROAD",
                    f"{host} is too broad for an account: {reason}. A secret is only typed "
                    "into the sites of its account, so give the service's own host name, "
                    "such as example.com or shop.example.co.uk. If this really is the "
                    "service's site, ask your operator to set the account up.",
                )
        with self._changing() as accounts:
            if name in accounts:
                raise VaultError(
                    "ACCOUNT_EXISTS",
                    f"There is already an account named {name}, and you cannot replace "
                    f"it: choose another name, such as {_free(name, accounts, '-')}. To "
                    f"give {name} a new secret, use secrets_generate. If its sites are "
                    "wrong, only your operator can change them: tell them what they should be.",
                )
            made = sum(1 for account in accounts.values() if account.made_by_agent)
            if made >= self.agent_accounts:
                raise VaultError(
                    "TOO_MANY_ACCOUNTS",
                    f"You have created {made} accounts, the most you may. Only your "
                    "operator can remove accounts: ask them to remove the ones no longer "
                    "needed (adam account remove NAME), or to allow more.",
                )
            account = _checked(
                Account(name, tuple(given), login, about, {}, made_by_agent=_now())
            )
            accounts[name] = account
            return account

    def agent_change(
        self, name: str, *, login: str | None = None, about: str | None = None
    ) -> Account:
        """A new login or description for an account the agent made; never new sites."""
        for text, what in ((login, "login"), (about, "about")):
            if text is not None:
                _line(text, what)
        with self._changing() as accounts:
            account = _named(accounts, name)
            if not account.made_by_agent:
                raise VaultError(
                    "NOT_YOURS",
                    f"Your operator set up the account {name}, and only they can change it. "
                    "Tell them what should change.",
                )
            changed = _checked(
                replace(
                    account,
                    login=account.login if login is None else login,
                    about=account.about if about is None else about,
                )
            )
            accounts[name] = changed
            return changed

    def agent_generate(
        self,
        reference: str,
        *,
        length: int = GENERATED_LENGTH,
        characters: str = "letters_digits_symbols",
    ) -> None:
        """Store a new random value under `account.field`; it is told to nobody."""
        if not GENERATED_MIN_LENGTH <= length <= GENERATED_MAX_LENGTH:
            raise VaultError(
                "INVALID_LENGTH",
                f"A generated secret has {GENERATED_MIN_LENGTH} to {GENERATED_MAX_LENGTH} "
                f"characters, not {length}. Choose the longest the site allows within that.",
            )
        kinds = CHARACTERS.get(characters)
        if kinds is None:
            raise VaultError(
                "INVALID_CHARACTERS",
                f"characters is one of {', '.join(CHARACTERS)}, not {characters!r}.",
            )
        with self._changing() as accounts:
            account, secret = self._adding(accounts, reference)
            accounts[account.name] = _with_secret(account, secret, generated(length, kinds))

    def agent_keep(self, reference: str, value: str, host: str) -> int:
        """Store a value a page of `host` showed under `account.field`; its length.

        The page must be on one of the account's sites, and the value must
        not hold a secret the vault has: otherwise typing it into a field and
        keeping what the field shows would copy that secret into another
        account, with other sites. That stops the plain copy only: a value
        changed on its way, by the page or by an evaluate step, gets past it,
        and an agent that does that could read the field anyway.
        """
        value = value.strip()
        host = host.lower().rstrip(".")
        with self._changing() as accounts:
            account, secret = self._adding(accounts, reference)
            if not host or not account.covers(host):
                where = host or "a page without a site of its own"
                raise VaultError(
                    "WRONG_SITE",
                    f"{account.name} belongs to {', '.join(account.sites)}, and this page is "
                    f"on {where}. Keep what a page of the account's own sites shows, in an "
                    "account for the site that showed it.",
                )
            if len(value) < _SCRUB_MIN_LENGTH:
                raise VaultError(
                    "TOO_SHORT",
                    f"The element holds {len(value)} characters, and a secret needs at least "
                    f"{_SCRUB_MIN_LENGTH}: a shorter one could not be told apart from "
                    "ordinary text in your answers. Point the selector at the element that "
                    "holds the whole key or code.",
                )
            if len(value) > KEPT_MAX_LENGTH:
                raise VaultError(
                    "TOO_LONG",
                    f"The element holds {len(value)} characters, more than the "
                    f"{KEPT_MAX_LENGTH} a kept secret may have. Point the selector at the "
                    "element that holds only the key or code.",
                )
            for other in accounts.values():
                for name, stored in other.secrets.items():
                    # A short value, such as a card's three digits, turns up by chance.
                    long = len(stored) >= _SCRUB_MIN_LENGTH
                    if stored == value or (long and (stored in value or value in stored)):
                        raise VaultError(
                            "HOLDS_SECRET",
                            f"The element holds the value of {other.name}.{name}, which is "
                            "stored already, and a secret is not copied into another. Type "
                            f"{other.name}.{name} itself where it is needed.",
                        )
            accounts[account.name] = _with_secret(account, secret, value)
        return len(value)

    def _adding(self, accounts: Mapping[str, Account], reference: str) -> tuple[Account, str]:
        """The account a new secret goes to and the secret's name, once the agent may add it."""
        name, _, secret = reference.partition(".")
        if not NAME.fullmatch(name) or not FIELD.fullmatch(secret):
            raise VaultError(
                "INVALID_NAME",
                f"A secret is named account.secret, such as github.password: the account "
                f"is {NAME_RULE}, the secret {FIELD_RULE}. {reference!r} is not.",
            )
        account = _named(accounts, name)
        if secret in account.secrets:
            raise VaultError(
                "SECRET_EXISTS",
                f"{reference} exists already, and a secret is never replaced: the site may "
                "still need it, for example in a form that asks for the old password and "
                f"the new one. Choose another name, such as {name}."
                f"{_free(secret, account.secrets, '_')}, and note in the wiki which one is "
                "current.",
            )
        added = sum(len(account.agent_secrets) for account in accounts.values())
        if added >= self.agent_secrets:
            raise VaultError(
                "TOO_MANY_SECRETS",
                f"You have added {added} secrets, the most you may. Only your operator can "
                "remove secrets: ask them to remove the ones no longer needed (adam account "
                "set NAME --remove-secret SECRET), or to allow more.",
            )
        return account, secret

    def _patterns(self) -> list[tuple[re.Pattern[str], str]]:
        found: list[tuple[str, str, str]] = []
        for account in self._load().values():
            for name, value in account.secrets.items():
                if len(value) >= _SCRUB_MIN_LENGTH:
                    found.append((value, _pattern(value), f"[secret {account.name}.{name}]"))
        # The longest first, so that a secret containing another is replaced whole.
        found.sort(key=lambda item: len(item[0]), reverse=True)
        return [(re.compile(pattern), label) for _, pattern, label in found]

    @contextmanager
    def _changing(self) -> Generator[dict[str, Account]]:
        """The accounts as they are now, to change; saved if the block changed them."""
        with self._locked():
            # Read again whatever the stamp says: another process may have
            # written within the same tick, to a file of the same size.
            self._stamp = None
            current = self._load()
            accounts = dict(current)
            yield accounts
            if accounts != current:
                self._save(accounts)

    @contextmanager
    def _locked(self) -> Generator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if sys.platform == "win32":
            # Without flock the daemon and the command could each write over
            # the other's change; on Windows adam goes without that guard.
            yield
            return
        import fcntl

        handle = os.open(self._lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            # Closing the file gives the lock up.
            os.close(handle)

    def _load(self) -> dict[str, Account]:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._stamp, self._accounts = None, {}
            return self._accounts
        except OSError as error:
            raise VaultError("VAULT_UNREADABLE", f"{self.path} cannot be read: {error}.") from None
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return self._accounts
        if sys.platform != "win32" and stat.S_IMODE(info.st_mode) & 0o077:
            raise VaultError(
                "VAULT_UNSAFE",
                f"{self.path} can be read by other users of this machine. "
                f"Run: chmod 600 {self.path}",
            )
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            accounts = {
                name: _checked(_account(name, entry))
                for name, entry in stored["accounts"].items()
            }
        except VaultError:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise VaultError(
                "VAULT_UNREADABLE", f"{self.path} is not a vault file adam can read: {error!r}."
            ) from None
        self._stamp, self._accounts = stamp, accounts
        return accounts

    def _save(self, accounts: Mapping[str, Account]) -> None:
        stored = {
            "version": _VERSION,
            "accounts": {name: _stored(account) for name, account in sorted(accounts.items())},
        }
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Written beside the file and moved over it, so that a crash leaves
        # the old vault, not half of a new one. mkstemp makes it private.
        handle, temporary = tempfile.mkstemp(prefix=".vault-", dir=folder)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(stored, file, indent=2, ensure_ascii=False)
                file.write("\n")
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        self._stamp = None


def site(text: str) -> str:
    """The host name a site was given as: `github.com`, or an address on it."""
    given = text.strip().lower()
    host = (urlsplit(given).hostname or "") if "://" in given else given.split("/")[0]
    host = host.split(":")[0].rstrip(".")
    if not _HOST.fullmatch(host):
        raise VaultError(
            "INVALID_SITE",
            f"{text!r} is not a site. Give a host name such as github.com; it covers "
            "its subdomains too.",
        )
    return host


def generated(length: int, kinds: tuple[str, ...]) -> str:
    """A random value of `length` characters with at least one of each kind.

    Values that miss a kind are drawn again rather than mended, so that every
    value that meets the rule is as likely as any other.
    """
    alphabet = "".join(kinds)
    while True:
        value = "".join(randomness.choice(alphabet) for _ in range(length))
        if all(any(char in kind for char in value) for kind in kinds):
            return value


def _too_broad(host: str) -> str | None:
    """Why a site would cover more than one service, or None.

    An IP address is one machine and is no broader than a host name; a part
    of one is, since a site covers whatever ends in it.
    """
    labels = host.split(".")
    if all(label.isdigit() for label in labels):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return "it is not a whole IP address, and covers every address that ends in it"
        return None
    if len(labels) == 1 and host != "localhost":
        return f"it is a top-level domain, and covers every site whose name ends in .{host}"
    shared = len(labels) == 2 and len(labels[1]) == 2 and labels[0] in _SHARED_SECOND_LEVEL
    if shared or host in _SHARED_HOSTS:
        return f"anybody can have a site under {host}, and it covers all of them"
    return None


def _line(text: str, what: str) -> None:
    """Refuse a login or description the agent gave that is not one short line."""
    if len(text) > _LINE_LIMIT or "\n" in text or "\r" in text:
        raise VaultError(
            "INVALID_ACCOUNT",
            f"{what} is one line of at most {_LINE_LIMIT} characters.",
        )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _named(accounts: Mapping[str, Account], name: str) -> Account:
    account = accounts.get(name)
    if account is None:
        raise VaultError(
            "UNKNOWN_ACCOUNT",
            f"There is no account named {name}. accounts_list shows the accounts there "
            "are; accounts_create makes a new one.",
        )
    return account


def _with_secret(account: Account, name: str, value: str) -> Account:
    return replace(
        account,
        secrets={**account.secrets, name: value},
        agent_secrets={**account.agent_secrets, name: _now()},
    )


def _free(name: str, taken: Iterable[str], joint: str) -> str:
    """The first of name-2, name-3 ... (or with another joint) that is not taken."""
    name = re.sub(rf"{re.escape(joint)}\d+$", "", name)
    used, number = set(taken), 2
    while f"{name}{joint}{number}" in used:
        number += 1
    return f"{name}{joint}{number}"


def _account(name: str, entry: Mapping[str, Any]) -> Account:
    return Account(
        name=name,
        sites=tuple(entry["sites"]),
        login=entry.get("login", ""),
        about=entry.get("about", ""),
        secrets=dict(entry.get("secrets", {})),
        made_by_agent=entry.get("made_by_agent", ""),
        agent_secrets=dict(entry.get("agent_secrets", {})),
    )


def _stored(account: Account) -> dict[str, Any]:
    """An account as the file holds it. What the agent added is written only when there is some."""
    entry: dict[str, Any] = {
        "about": account.about,
        "login": account.login,
        "sites": list(account.sites),
        "secrets": dict(account.secrets),
    }
    if account.made_by_agent:
        entry["made_by_agent"] = account.made_by_agent
    if account.agent_secrets:
        entry["agent_secrets"] = dict(sorted(account.agent_secrets.items()))
    return entry


def _checked(account: Account) -> Account:
    if not NAME.fullmatch(account.name):
        raise VaultError(
            "INVALID_NAME", f"An account's name is {NAME_RULE}, not {account.name!r}."
        )
    if not account.sites:
        raise VaultError(
            "NO_SITE",
            f"The account {account.name} names no site. Its secrets are only typed into "
            "the sites it names, so it needs at least one.",
        )
    for name, value in account.secrets.items():
        if not FIELD.fullmatch(name):
            raise VaultError("INVALID_NAME", f"A secret's name is {FIELD_RULE}, not {name!r}.")
        # The file is untrusted: its values are only known to be text once this has looked.
        if not isinstance(value, str) or not value:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise VaultError("EMPTY_SECRET", f"{account.name}.{name} has no value.")
    texts = (account.login, account.about, account.made_by_agent, *account.agent_secrets.values())
    # As above: the file may give anything here.
    if not all(isinstance(text, str) for text in texts):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise VaultError("INVALID_ACCOUNT", f"The account {account.name} is malformed.")
    return Account(
        name=account.name,
        sites=tuple(dict.fromkeys(site(item) for item in account.sites)),
        login=account.login,
        about=account.about,
        secrets=dict(account.secrets),
        made_by_agent=account.made_by_agent,
        # A secret the operator has since removed by hand takes its note along.
        agent_secrets={
            name: when for name, when in account.agent_secrets.items() if name in account.secrets
        },
    )


def _pattern(value: str) -> str:
    """What finds a secret in text: itself, and a long number also in groups of digits."""
    digits = re.sub(r"[ -]", "", value)
    if digits.isdigit() and len(digits) >= _GROUPED_MIN_DIGITS:
        return "[ -]?".join(digits)
    return re.escape(value)
