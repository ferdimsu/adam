"""Adam's configuration: `adam.toml` in the agent home.

The agent can read its whole home, so nothing secret belongs in the file, and
nothing the browser stores (cookies, logins) may live under the home either.
"""

from __future__ import annotations

import ipaddress
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from .chrome.launcher import ChromeOptions
from .vault import AGENT_ACCOUNTS, AGENT_SECRETS

CONFIG_FILE = "adam.toml"
# Adam's own folder in the home folder of the user it runs as, outside every
# agent home: where the defaults below keep the browser profiles, the vault,
# the pool of proxies and the manager's folder, and where the agent's
# wake-ups are kept (`adam.wakeups`). In a cell's loop container it is the
# loop's user's, on the volume that is that user's home folder.
OWN_FOLDER = "~/.adam"
# The daemon's record of requests for a person, beside the vault (`adam.handoff.record`).
REQUESTS_FILE = "requests.jsonl"
# The key in the view-only watch's link, beside the vault (`adam.handoff.watch`).
WATCH_KEY_FILE = "watch.key"

_PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_KIND_WORDS: dict[Any, str] = {
    str: "text",
    bool: "true or false",
    int: "a whole number",
    int | float: "a number",
}


class ConfigError(Exception):
    """The configuration is missing or invalid; the message says how to fix it."""


@dataclass(frozen=True)
class DaemonConfig:
    """Where the agent reaches its tools. Nothing there asks who is calling."""

    host: str = "127.0.0.1"
    port: int = 8765
    # Must be set to listen on an address other machines can reach.
    allow_remote: bool = False

    @property
    def url(self) -> str:
        return f"{_address(self.host, self.port)}/mcp"


@dataclass(frozen=True)
class BrowserConfig:
    executable: str | None = None
    profile: str = "default"
    profiles_dir: str = "~/.adam/profiles"
    headless: bool = False
    proxy: str | None = None
    timezone: str | None = None
    locale: str | None = None
    window_size: tuple[int, int] = (1280, 800)
    human_speed: float = 1.0
    allow_evaluate: bool = True
    # Tabs one profile's browser may have open, and profiles that may exist
    # and run at once: each tab and each running browser costs memory.
    max_tabs: int = 8
    max_profiles: int = 10
    max_running_profiles: int = 3

    def profiles_folder(self, home: Path) -> Path:
        """Where profile folders live; a relative `profiles_dir` is read from `home`."""
        profiles = Path(self.profiles_dir).expanduser()
        if not profiles.is_absolute():
            profiles = home / profiles
        return profiles.resolve()

    def profile_dir(self, home: Path) -> Path:
        """The folder of the profile the agent uses unless it names another."""
        return self.profiles_folder(home) / self.profile

    def chrome_options(self, profile_dir: Path) -> ChromeOptions:
        return ChromeOptions(
            profile_dir=profile_dir,
            executable=Path(self.executable).expanduser() if self.executable else None,
            headless=self.headless,
            proxy=self.proxy,
            timezone=self.timezone,
            locale=self.locale,
            window_size=self.window_size,
        )


@dataclass(frozen=True)
class HandoffConfig:
    """Where a person reaches the handoff desk: a listener of its own, apart from the tools."""

    host: str = "127.0.0.1"
    port: int = 8766
    # None: the address the desk listens on.
    base_url: str | None = None
    timeout_minutes: float = 15
    # A command line the daemon runs, as its own user, when a request is made
    # and when it ends; empty: none. Only the operator may set it: the agent
    # can read adam.toml but not change it.
    notify: str = ""
    # Whether the desk also serves the view-only watch of the agent's browser.
    watch: bool = False

    @property
    def notify_command(self) -> tuple[str, ...]:
        """`notify` as the words of a command line, as a shell would split them; none if empty."""
        return tuple(shlex.split(self.notify))


@dataclass(frozen=True)
class VaultConfig:
    """Where the accounts the agent may use are kept, with their secrets."""

    file: str = "~/.adam/vault.json"
    # Whether the agent may add accounts and secrets of its own, and how many.
    agent_writes: bool = True
    max_agent_accounts: int = AGENT_ACCOUNTS
    max_agent_secrets: int = AGENT_SECRETS

    def path(self, home: Path) -> Path:
        """The vault file; a relative `file` is read from `home`."""
        path = Path(self.file).expanduser()
        if not path.is_absolute():
            path = home / path
        return path.resolve()


@dataclass(frozen=True)
class ProxiesConfig:
    """Where the pool of proxies the profiles go out through is kept, with their passwords."""

    file: str = "~/.adam/proxies.json"

    def path(self, home: Path) -> Path:
        """The pool's file; a relative `file` is read from `home`."""
        path = Path(self.file).expanduser()
        if not path.is_absolute():
            path = home / path
        return path.resolve()


@dataclass(frozen=True)
class ShellConfig:
    """What the agent's shell commands may do beyond the files they may touch."""

    # Whether they may reach other machines. The browser reaches every site
    # either way, so this keeps nothing from leaving: it decides whether the
    # agent can fetch code and packages, push, and work on a server over ssh.
    network: bool = True


@dataclass(frozen=True)
class ManagerConfig:
    """Who decides, each time the agent wants to stop, whether it goes on and with what."""

    enabled: bool = True
    # What the business is judged on; empty: the manager works it out from the wiki.
    goal: str = ""
    # The model the manager thinks with; empty: the loop's own default.
    model: str = ""
    # The manager is asked at most this often; any other stop passes unasked.
    every_minutes: float = 120
    # Most assignments in one day (UTC); past them the manager is not asked.
    max_assignments_per_day: int = 6
    # How long the manager may think about one stop before the agent may stop anyway.
    timeout_minutes: float = 10
    # Where the record of decisions and the loop's sign-in for the manager are kept.
    folder: str = "~/.adam/manager"

    def path(self, home: Path | None = None) -> Path:
        """The folder; a relative `folder` is read from `home`."""
        path = Path(self.folder).expanduser()
        if not path.is_absolute() and home is not None:
            path = home / path
        return path.resolve()


@dataclass(frozen=True)
class Config:
    home: Path
    daemon: DaemonConfig
    browser: BrowserConfig
    handoff: HandoffConfig
    vault: VaultConfig = VaultConfig()
    proxies: ProxiesConfig = ProxiesConfig()
    shell: ShellConfig = ShellConfig()
    manager: ManagerConfig = ManagerConfig()

    @property
    def vault_file(self) -> Path:
        return self.vault.path(self.home)

    @property
    def proxies_file(self) -> Path:
        return self.proxies.path(self.home)

    @property
    def requests_file(self) -> Path:
        """The daemon's record of requests for a person, beside the vault and out of the agent's reach."""
        return self.vault_file.parent / REQUESTS_FILE

    @property
    def watch_key_file(self) -> Path:
        """The key in the watch's link, beside the vault and out of the agent's reach."""
        return self.vault_file.parent / WATCH_KEY_FILE

    @property
    def profile_dir(self) -> Path:
        return self.browser.profile_dir(self.home)

    @property
    def profiles_folder(self) -> Path:
        return self.browser.profiles_folder(self.home)

    @property
    def handoff_base_url(self) -> str:
        """What the links for a person start with."""
        return self.handoff.base_url or _address(self.handoff.host, self.handoff.port)


def own_folder() -> Path:
    """`OWN_FOLDER` of the user this runs as."""
    return Path(OWN_FOLDER).expanduser()


def load_daemon_config(home: Path) -> DaemonConfig:
    return _daemon(_read(home).get("daemon", {}))


def load_shell_config(home: Path) -> ShellConfig:
    return _shell(_read(home).get("shell", {}))


def load_manager_config(home: Path) -> ManagerConfig:
    config = _manager(_read(home).get("manager", {}), home)
    # Pin the folder, so that it means the same wherever the gate runs from.
    return replace(config, folder=str(config.path(home.resolve())))


def load_config(home: Path) -> Config:
    tables = _read(home)
    known = {"daemon", "browser", "handoff", "vault", "proxies", "shell", "manager"}
    if unknown := sorted(set(tables) - known):
        raise ConfigError(f"Unknown tables in {CONFIG_FILE}: {', '.join(unknown)}.")
    config = Config(
        home=home.resolve(),
        daemon=_daemon(tables.get("daemon", {})),
        browser=_browser(tables.get("browser", {})),
        handoff=_handoff(tables.get("handoff", {})),
        vault=_vault(tables.get("vault", {})),
        proxies=_proxies(tables.get("proxies", {})),
        shell=_shell(tables.get("shell", {})),
        manager=_manager(tables.get("manager", {}), home),
    )
    _check_profile_outside_home(config)
    _check_vault_outside_home(config)
    _check_proxies_outside_home(config)
    _check_listeners_apart(config)
    return config


def _daemon(values: Mapping[str, Any]) -> DaemonConfig:
    config = _build(DaemonConfig, "daemon", values)
    _expect_listener("daemon", config.host, config.port)
    _expect("daemon", "allow_remote", config.allow_remote, bool)
    if not config.allow_remote and not is_loopback(config.host):
        raise ConfigError(
            f"[daemon] host is {config.host!r}, which other machines can reach. The agent's "
            "tools at /mcp ask for no password: anyone who can connect there can drive the "
            "browser with all its logins. Keep host on 127.0.0.1; to let a person reach the "
            "handoff page from another device, change [handoff] host instead. If the tools "
            "really must listen there, set allow_remote = true under [daemon]."
        )
    return config


def _browser(values: Mapping[str, Any]) -> BrowserConfig:
    values = dict(values)
    size = values.get("window_size", (1280, 800))
    # isinstance leaves the type of the items unknown; the check below looks at each.
    sides = cast(list[Any] | tuple[Any, ...], size) if isinstance(size, list | tuple) else None
    if not (
        sides is not None
        and len(sides) == 2
        and all(isinstance(side, int) and not isinstance(side, bool) and side > 0 for side in sides)
    ):
        raise ConfigError("[browser] window_size must be two positive whole numbers, like [1280, 800].")
    values["window_size"] = tuple(sides)
    config = _build(BrowserConfig, "browser", values)
    for key in ("executable", "proxy", "timezone", "locale"):
        _expect("browser", key, getattr(config, key), str, optional=True)
    for key in ("profile", "profiles_dir"):
        _expect("browser", key, getattr(config, key), str)
    for key in ("headless", "allow_evaluate"):
        _expect("browser", key, getattr(config, key), bool)
    _expect("browser", "human_speed", config.human_speed, int | float)
    if not _PROFILE_NAME.fullmatch(config.profile):
        raise ConfigError(
            f"[browser] profile must be a plain folder name (letters, digits, '.', '_', '-'), "
            f"not {config.profile!r}."
        )
    if config.human_speed < 0:
        raise ConfigError("[browser] human_speed must be 0 or more.")
    for key in ("max_tabs", "max_profiles", "max_running_profiles"):
        value = getattr(config, key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ConfigError(f"[browser] {key} must be a whole number, 1 or more.")
    return config


def _handoff(values: Mapping[str, Any]) -> HandoffConfig:
    config = _build(HandoffConfig, "handoff", values)
    _expect_listener("handoff", config.host, config.port)
    _expect("handoff", "base_url", config.base_url, str, optional=True)
    _expect("handoff", "timeout_minutes", config.timeout_minutes, int | float)
    if config.base_url is not None:
        parts = urlsplit(config.base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError(
                f"[handoff] base_url must be an http or https address, not {config.base_url!r}."
            )
    elif is_every_address(config.host):
        raise ConfigError(
            f"[handoff] host is {config.host!r}, every address of this machine, so links for "
            "a person cannot be built from it: set base_url under [handoff] to the address "
            f"their device reaches, such as http://192.168.1.20:{config.port}."
        )
    if not config.timeout_minutes > 0:
        raise ConfigError("[handoff] timeout_minutes must be more than 0.")
    _expect("handoff", "notify", config.notify, str)
    _expect("handoff", "watch", config.watch, bool)
    try:
        words = config.notify_command
    except ValueError as error:
        raise ConfigError(
            f"[handoff] notify cannot be read as a command line ({error}): {config.notify!r}."
        ) from None
    if config.notify.strip() and not (words and words[0]):
        raise ConfigError(f"[handoff] notify names no program to run: {config.notify!r}.")
    return config


def _vault(values: Mapping[str, Any]) -> VaultConfig:
    config = _build(VaultConfig, "vault", values)
    _expect("vault", "file", config.file, str)
    _expect("vault", "agent_writes", config.agent_writes, bool)
    for key in ("max_agent_accounts", "max_agent_secrets"):
        value = getattr(config, key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ConfigError(f"[vault] {key} must be a whole number, 0 or more.")
    return config


def _check_vault_outside_home(config: Config) -> None:
    """Refuse a vault the agent could read: it holds the secrets in clear."""
    home, vault = config.home, config.vault_file
    if home in vault.parents:
        raise ConfigError(
            f"[vault] file puts the vault at {vault}, inside the agent home {home}. The "
            "agent can read everything in its home, and the vault holds passwords: choose "
            "a file outside it, such as ~/.adam/vault.json."
        )


def _proxies(values: Mapping[str, Any]) -> ProxiesConfig:
    config = _build(ProxiesConfig, "proxies", values)
    _expect("proxies", "file", config.file, str)
    return config


def _shell(values: Mapping[str, Any]) -> ShellConfig:
    config = _build(ShellConfig, "shell", values)
    _expect("shell", "network", config.network, bool)
    return config


def _manager(values: Mapping[str, Any], home: Path) -> ManagerConfig:
    config = _build(ManagerConfig, "manager", values)
    _expect("manager", "enabled", config.enabled, bool)
    for key in ("goal", "model", "folder"):
        _expect("manager", key, getattr(config, key), str)
    _expect("manager", "timeout_minutes", config.timeout_minutes, int | float)
    _expect("manager", "every_minutes", config.every_minutes, int | float)
    if config.every_minutes < 0:
        raise ConfigError("[manager] every_minutes must be 0 or more.")
    # As read from the file: it may be anything.
    days = getattr(config, "max_assignments_per_day")
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        raise ConfigError("[manager] max_assignments_per_day must be a whole number, 0 or more.")
    if not config.timeout_minutes > 0:
        raise ConfigError("[manager] timeout_minutes must be more than 0.")
    root, folder = home.resolve(), config.path(home.resolve())
    if folder == root or root in folder.parents:
        raise ConfigError(
            f"[manager] folder puts the manager's folder at {folder}, inside the agent home "
            f"{root}. It keeps what signs the agent's loop in, and the agent can read "
            "everything in its home: choose a folder outside it, such as ~/.adam/manager."
        )
    return config


def _check_proxies_outside_home(config: Config) -> None:
    """Refuse a pool the agent could read: it holds the proxies' passwords in clear."""
    home, proxies = config.home, config.proxies_file
    if home in proxies.parents:
        raise ConfigError(
            f"[proxies] file puts the pool of proxies at {proxies}, inside the agent home "
            f"{home}. The agent can read everything in its home, and the pool holds the "
            "proxies' passwords: choose a file outside it, such as ~/.adam/proxies.json."
        )


def _check_profile_outside_home(config: Config) -> None:
    """Refuse a profile the agent could read: it holds the identity's cookies and logins."""
    home = config.home
    profile = config.profiles_folder
    if profile == home or home in profile.parents:
        raise ConfigError(
            f"[browser] profiles_dir puts browser profiles in {profile}, inside the agent "
            f"home {home}. The agent can read everything in its home, and a profile holds "
            "cookies and logins: choose a folder outside it, such as ~/.adam/profiles."
        )


def _check_listeners_apart(config: Config) -> None:
    if config.daemon.port == config.handoff.port:
        raise ConfigError(
            f"[daemon] and [handoff] both have port {config.daemon.port}. The handoff desk "
            "needs a port of its own, so that the agent's tools are not served with it."
        )


def is_loopback(host: str) -> bool:
    """Whether only this machine can reach `host`."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_every_address(host: str) -> bool:
    """Whether `host` stands for every address of this machine, such as 0.0.0.0."""
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _address(host: str, port: int) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _expect_listener(table: str, host: object, port: object) -> None:
    _expect(table, "host", host, str)
    _expect(table, "port", port, int)
    if not (isinstance(port, int) and 0 < port < 65536):
        raise ConfigError(f"[{table}] port must be between 1 and 65535, not {port}.")


def _read(home: Path) -> dict[str, Any]:
    path = home / CONFIG_FILE
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(
            f"No {CONFIG_FILE} in {home.resolve()}. Create the agent home with `adam init`, or name "
            "one with --home."
        ) from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path} is not valid TOML: {error}") from None


def _build[T](kind: type[T], table: str, values: Mapping[str, Any]) -> T:
    # The values come from the file as they are, and a table there may be anything else.
    if not isinstance(values, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigError(f"[{table}] in {CONFIG_FILE} must be a table.")
    known = {field.name for field in fields(kind)}  # type: ignore[arg-type]
    if unknown := sorted(set(values) - known):
        raise ConfigError(
            f"Unknown keys in [{table}] of {CONFIG_FILE}: {', '.join(unknown)}."
        )
    return kind(**values)


def _expect(table: str, key: str, value: object, kind: Any, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    # TOML booleans are not numbers here, though Python's bool is an int.
    if isinstance(value, bool) and kind is not bool:
        valid = False
    else:
        valid = isinstance(value, kind)
    if not valid:
        raise ConfigError(f"[{table}] {key} must be {_KIND_WORDS[kind]}, not {value!r}.")
