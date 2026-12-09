"""The proxies the browser profiles go out through, one for each profile.

A profile is one identity, and an identity is also where it comes from: two
accounts that share nothing in the browser still share the machine's address.
So the operator gives adam a pool of proxies, and each profile is bound to one
of them when it is first used, for good: an account is always seen from the
same address. The pool is also the limit: there is no profile without a proxy
left for it.

The pool is one JSON file that only this user may read, kept outside the
agent home, because proxies come with passwords and the agent can read
everything in its home.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from .vault import NAME, NAME_RULE

SCHEMES = ("http", "https", "socks4", "socks5")


class ProxyError(Exception):
    """Something the pool cannot do; `code` names it and the message says what to change."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class Proxy:
    name: str
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def address(self) -> str:
        """Where the proxy is, without its login: what Chrome can be given."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"

    @property
    def needs_login(self) -> bool:
        return bool(self.username or self.password)

    def public(self) -> dict[str, Any]:
        """What may be shown: everything but the password."""
        return {"name": self.name, "address": self.address, "user": self.username or None}


_VERSION = 1
_HOST = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]{0,15}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ENCODED = "a password with /, ?, # or @ in it is written percent-encoded, such as %2F for /"
_LOOKS = (
    "A proxy is written http://host:port or http://user:password@host:port (or with "
    "https, socks5, or socks4 without a login), or as a provider lists it, host:port or "
    "host:port:user:password, which is taken as http."
)


def parse(text: str, name: str = "") -> Proxy:
    """The proxy written as `text`: an address, or `host:port:user:password` as providers list it.

    A refusal never repeats the text, which may hold the password.
    """
    given = text.strip()
    if "://" in given:
        scheme, host, port, username, password = _split_address(given)
    else:
        scheme, host, port, username, password = _split_listed(given)
    proxy = Proxy(name, scheme, host, port, username, password)
    if problem := _problem(proxy):
        raise _invalid(problem, host)
    return proxy


@dataclass
class _Pool:
    """What the file holds: the proxies in the order added, and which profile has which."""

    proxies: list[Proxy] = field(default_factory=list[Proxy])
    profiles: dict[str, str] = field(default_factory=dict[str, str])

    def named(self, name: str) -> Proxy | None:
        return next((proxy for proxy in self.proxies if proxy.name == name), None)


class Proxies:
    """The pool in one file. It is read again whenever it has changed on disk.

    The daemon writes the file when it binds a profile, and `adam proxy` when
    the operator changes the pool, so every change is made under a lock on a
    file beside it, from a fresh reading.
    """

    def __init__(self, path: Path) -> None:
        self.path = path.expanduser()
        self._lock = self.path.with_name(f"{self.path.name}.lock")
        self._stamp: tuple[int, int] | None = None
        self._pool = _Pool()

    def all(self) -> list[Proxy]:
        return list(self._load().proxies)

    def assignments(self) -> dict[str, str]:
        """Which profile is bound to which proxy, by their names."""
        return dict(self._load().profiles)

    def of(self, profile: str) -> Proxy | None:
        """The proxy the profile goes out through, or None if it has not been given one."""
        return self._bound(self._load(), profile)

    def assign(self, profile: str) -> Proxy | None:
        """The profile's proxy, binding it to the first free one if it has none yet.

        None when the pool is empty: then adam runs without one, and nothing is
        bound. Raises `ProxyError` when every proxy belongs to another profile.
        """
        pool = self._load()
        if (bound := self._bound(pool, profile)) is not None or not pool.proxies:
            return bound
        with self._changing() as pool:
            if (bound := self._bound(pool, profile)) is not None or not pool.proxies:
                return bound
            taken = set(pool.profiles.values())
            free = next((proxy for proxy in pool.proxies if proxy.name not in taken), None)
            if free is None:
                count = len(pool.proxies)
                raise ProxyError(
                    "NO_FREE_PROXY",
                    f"All {count} proxies of the pool are bound to other profiles, and each "
                    f"profile needs one of its own, so the profile {profile} cannot be used. "
                    "Ask your operator to add a proxy with `adam proxy add`, or to free one "
                    "whose profile is gone with `adam proxy release PROFILE`.",
                )
            pool.profiles[profile] = free.name
            return free

    def add(self, texts: list[str], name: str | None = None) -> list[Proxy]:
        """Add the proxies written in `texts`, all of them or, if one is refused, none."""
        if name is not None:
            if len(texts) != 1:
                raise ProxyError(
                    "INVALID_NAME",
                    f"A name is given to one proxy at a time, and {len(texts)} were given. "
                    "Leave the name out, and they are called p1, p2 and so on.",
                )
            if not NAME.fullmatch(name):
                raise ProxyError("INVALID_NAME", f"A proxy's name is {NAME_RULE}, not {name!r}.")
        parsed: list[Proxy] = []
        for index, text in enumerate(texts, 1):
            try:
                parsed.append(parse(text, name or ""))
            except ProxyError as error:
                if len(texts) == 1:
                    raise
                raise ProxyError(
                    error.code,
                    f"Proxy {index} of the {len(texts)} given: {error} Nothing was added.",
                ) from None
        added: list[Proxy] = []
        with self._changing() as pool:
            used = {proxy.name for proxy in pool.proxies}
            for proxy in parsed:
                if not proxy.name:
                    proxy = Proxy(_free_name(used), *_fields(proxy))
                elif proxy.name in used:
                    raise ProxyError(
                        "PROXY_EXISTS",
                        f"There is already a proxy named {proxy.name}. Choose another name, "
                        f"or remove that one first with `adam proxy remove {proxy.name}`.",
                    )
                twin = next((p for p in [*pool.proxies, *added] if _same(p, proxy)), None)
                if twin is not None:
                    raise ProxyError(
                        "PROXY_EXISTS",
                        f"{_described(proxy)} is already in the pool, as {twin.name}."
                        + (" Nothing was added." if len(parsed) > 1 else ""),
                    )
                used.add(proxy.name)
                added.append(proxy)
            pool.proxies.extend(added)
        return added

    def remove(self, name: str) -> None:
        with self._changing() as pool:
            proxy = self._named(pool, name)
            for profile, bound in pool.profiles.items():
                if bound == name:
                    raise ProxyError(
                        "PROXY_IN_USE",
                        f"The proxy {name} is bound to the profile {profile}, which is always "
                        "seen from its address. Give that profile another proxy first with "
                        f"`adam proxy assign {profile} NAME`, or run "
                        f"`adam proxy release {profile}` if the profile is gone.",
                    )
            pool.proxies.remove(proxy)

    def move(self, profile: str, name: str) -> Proxy:
        """Bind the profile to the proxy the operator chose, in place of the one it had."""
        with self._changing() as pool:
            proxy = self._named(pool, name)
            for other, bound in pool.profiles.items():
                if bound == name and other != profile:
                    raise ProxyError(
                        "PROXY_IN_USE",
                        f"The proxy {name} is bound to the profile {other}, and a proxy is one "
                        f"profile's. Choose a free one (`adam proxy list` shows them), or run "
                        f"`adam proxy release {other}` first if that profile is gone.",
                    )
            pool.profiles[profile] = name
            return proxy

    def release(self, profile: str) -> bool:
        """Unbind the profile; whether it was bound. It is given a free proxy when next used."""
        with self._changing() as pool:
            return pool.profiles.pop(profile, None) is not None

    def _bound(self, pool: _Pool, profile: str) -> Proxy | None:
        name = pool.profiles.get(profile)
        if name is None:
            return None
        proxy = pool.named(name)
        if proxy is None:
            raise ProxyError(
                "PROXY_GONE",
                f"The profile {profile} is bound to the proxy {name}, which is no longer in "
                f"{self.path}, so it cannot go out from its own address. Ask your operator to "
                f"add {name} back, or to give the profile another proxy with "
                f"`adam proxy assign {profile} NAME`.",
            )
        return proxy

    def _named(self, pool: _Pool, name: str) -> Proxy:
        proxy = pool.named(name)
        if proxy is None:
            names = ", ".join(proxy.name for proxy in pool.proxies) or "none yet"
            raise ProxyError(
                "UNKNOWN_PROXY", f"There is no proxy named {name}. The proxies there are: {names}."
            )
        return proxy

    @contextmanager
    def _changing(self) -> Generator[_Pool]:
        """The pool as it is now, to change; it is saved if the block changed it."""
        with self._locked():
            # Read again whatever the stamp says: another process may have
            # written within the same tick, to a file of the same size.
            self._stamp = None
            current = self._load()
            pool = _Pool(list(current.proxies), dict(current.profiles))
            yield pool
            if pool != current:
                self._save(pool)

    @contextmanager
    def _locked(self) -> Generator[None]:
        if sys.platform == "win32":
            # Without flock the daemon and the command could each write over
            # the other's change; on Windows adam goes without that guard.
            yield
            return
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = os.open(self._lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            # Closing the file gives the lock up.
            os.close(handle)

    def _load(self) -> _Pool:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            self._stamp, self._pool = None, _Pool()
            return self._pool
        except OSError as error:
            raise ProxyError(
                "PROXIES_UNREADABLE", f"{self.path} cannot be read: {error}."
            ) from None
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return self._pool
        if sys.platform != "win32" and stat.S_IMODE(info.st_mode) & 0o077:
            raise ProxyError(
                "PROXIES_UNSAFE",
                f"{self.path} can be read by other users of this machine, and it holds the "
                f"proxies' passwords. Run: chmod 600 {self.path}",
            )
        try:
            pool = _read(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            raise ProxyError(
                "PROXIES_UNREADABLE",
                f"{self.path} is not a proxy pool adam can read: {error}. Correct the file, "
                "or move it away and add the proxies again with `adam proxy add`.",
            ) from None
        self._stamp, self._pool = stamp, pool
        return pool

    def _save(self, pool: _Pool) -> None:
        stored = {
            "version": _VERSION,
            "proxies": [
                {
                    "name": proxy.name,
                    "scheme": proxy.scheme,
                    "host": proxy.host,
                    "port": proxy.port,
                    "username": proxy.username,
                    "password": proxy.password,
                }
                for proxy in pool.proxies
            ],
            "profiles": dict(sorted(pool.profiles.items())),
        }
        folder = self.path.parent
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Written beside the file and moved over it, so that a crash leaves
        # the old pool, not half of a new one. mkstemp makes it private.
        handle, temporary = tempfile.mkstemp(prefix=".proxies-", dir=folder)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(stored, file, indent=2, ensure_ascii=False)
                file.write("\n")
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        self._stamp = None


def _split_address(given: str) -> tuple[str, str, int, str, str]:
    # urlsplit's own messages may quote the text, password and all, so they are
    # not passed on, nor kept as the refusal's cause.
    try:
        parts = urlsplit(given)
        host = parts.hostname or ""
    except ValueError:
        raise _invalid("it is no address adam can read", "") from None
    if "@" in parts.path + parts.query + parts.fragment:
        # A password that was not percent-encoded ended the address early: what
        # was read as the host may be part of the login.
        host = ""
    try:
        port = parts.port
    except ValueError:
        raise _invalid(f"its port is not a number from 1 to 65535 ({_ENCODED})", host) from None
    scheme = parts.scheme.lower()
    if not scheme:
        raise _invalid("it does not start with a scheme, such as http://", host)
    if scheme not in SCHEMES:
        named = repr(scheme) if _SCHEME.fullmatch(scheme) else "its scheme"
        raise _invalid(f"{named} is not a kind of proxy adam knows ({', '.join(SCHEMES)})", host)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise _invalid(
            f"something follows the port, and a proxy is only a host and a port ({_ENCODED})",
            host,
        )
    if not host:
        raise _invalid("it names no host", host)
    if port is None:
        raise _invalid("it names no port", host)
    return scheme, host, port, unquote(parts.username or ""), unquote(parts.password or "")


def _split_listed(given: str) -> tuple[str, str, int, str, str]:
    if not given:
        raise _invalid("it is empty", "")
    if "@" in given or "/" in given:
        raise _invalid("it has no scheme: write http://, https:// or socks5:// in front", "")
    parts = given.split(":")
    host = parts[0].lower()
    if len(parts) < 2 or len(parts) == 3:
        raise _invalid("it is neither an address nor host:port or host:port:user:password", host)
    port = parts[1]
    if not (port.isascii() and port.isdigit() and len(port) <= 5):
        raise _invalid("its port is not a number from 1 to 65535", host)
    # A password may hold colons of its own: everything after the user is the password.
    username, password = (parts[2], ":".join(parts[3:])) if len(parts) >= 4 else ("", "")
    return "http", host, int(port), username, password


def _problem(proxy: Proxy) -> str | None:
    """What makes this no proxy adam can use, or None."""
    if proxy.scheme not in SCHEMES:
        return f"its scheme is not one adam knows ({', '.join(SCHEMES)})"
    if not _is_host(proxy.host):
        return "its host is not a host name or an IP address"
    if not 1 <= proxy.port <= 65535:
        return "its port is not a number from 1 to 65535"
    if proxy.scheme == "socks4" and proxy.needs_login:
        return (
            "socks4 has no user names or passwords; a proxy with a login is http, https or socks5"
        )
    if _CONTROL.search(proxy.username + proxy.password):
        return "its user name or password holds a line break or another control character"
    return None


def _invalid(problem: str, host: str) -> ProxyError:
    # The host is named only when it is plainly one, so that no other part of the text is.
    where = f" ({host})" if _is_host(host) else ""
    return ProxyError("INVALID_PROXY", f"That is no proxy{where}: {problem}. {_LOOKS}")


def _is_host(host: str) -> bool:
    if _HOST.fullmatch(host):
        return True
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _read(stored: Any) -> _Pool:
    """The pool a file holds. It may have been edited by hand, so all of it is checked."""
    if not isinstance(stored, dict):
        raise ValueError("it holds no JSON object")
    data = cast(dict[str, Any], stored)
    if (version := data.get("version", _VERSION)) != _VERSION:
        raise ValueError(f"it is of version {version!r}, and this adam reads version {_VERSION}")
    entries, bindings = data.get("proxies", []), data.get("profiles", {})
    if not isinstance(entries, list) or not isinstance(bindings, dict):
        raise ValueError('"proxies" must be a list and "profiles" an object')
    proxies = [_stored(index, entry) for index, entry in enumerate(cast(list[Any], entries), 1)]
    seen: set[str] = set()
    for proxy in proxies:
        if proxy.name in seen:
            raise ValueError(f"two proxies are named {proxy.name}")
        seen.add(proxy.name)
    profiles: dict[str, str] = {}
    owners: dict[str, str] = {}
    for profile, name in cast(dict[str, Any], bindings).items():
        if not profile or not isinstance(name, str):
            raise ValueError('"profiles" must name a proxy for each profile')
        if name in owners:
            raise ValueError(
                f"the proxy {name} is bound to both {owners[name]} and {profile}, and a proxy "
                "is one profile's"
            )
        owners[name] = profile
        profiles[profile] = name
    return _Pool(proxies, profiles)


def _stored(index: int, entry: Any) -> Proxy:
    if not isinstance(entry, dict):
        raise ValueError(f"proxy {index} of the list is not an object")
    item = cast(dict[str, Any], entry)
    name = item.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"proxy {index} of the list has no name of {NAME_RULE}")
    scheme, host, port = item.get("scheme"), item.get("host"), item.get("port")
    username, password = item.get("username", ""), item.get("password", "")
    texts = (scheme, host, username, password)
    if not all(isinstance(text, str) for text in texts) or type(port) is not int:
        raise ValueError(
            f"the proxy {name} needs a scheme, host and port, and text for its username "
            "and password"
        )
    proxy = Proxy(name, str(scheme).lower(), str(host).lower(), port, str(username), str(password))
    if problem := _problem(proxy):
        raise ValueError(f"the proxy {name} is no proxy adam can use: {problem}")
    return proxy


def _fields(proxy: Proxy) -> tuple[str, str, int, str, str]:
    return proxy.scheme, proxy.host, proxy.port, proxy.username, proxy.password


def _same(one: Proxy, other: Proxy) -> bool:
    """Whether two entries are the same proxy: the same address and the same login.

    The password counts: some providers reach every address they sell through
    one host and one user name, and choose the address by the password.
    """
    return _fields(one) == _fields(other)


def _described(proxy: Proxy) -> str:
    return f"{proxy.address} with the user {proxy.username}" if proxy.username else proxy.address


def _free_name(used: set[str]) -> str:
    number = 1
    while f"p{number}" in used:
        number += 1
    return f"p{number}"
