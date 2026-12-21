"""Check an agent home against the daemon's container it is about to run in.

`cell.sh up` and `cell.sh check` run this inside the daemon's image, without the display:

    python preflight.py HOME STATE

HOME is the agent home and STATE the folder that outlives the container
(browser profiles, vault, proxies). On success it prints one line for the
script: the name the daemon goes by on the cell's network, and where on the
host to publish the handoff desk. Otherwise it says on stderr what has to
change, and exits with 1.

In a cell the tools are published nowhere: the loop's container reaches them
on the cell's network, by the name `[daemon] host` of the home gives, which
must therefore be a host name.
"""

from __future__ import annotations

import ipaddress
import os
import re
import sys
from pathlib import Path

from adam.chrome.launcher import ChromeError, find_chrome
from adam.config import Config, ConfigError, load_config
from adam.home import WIKI, WORKSPACE

# The image's variable for the size of its display: width x height x depth.
SCREEN_VARIABLE = "ADAM_SCREEN"
# One label of a host name: what Docker can give a container as a name on a
# network, and what every resolver reads as a name rather than a number.
_LABEL = re.compile(r"(?!\d+$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE)
_SCREEN = re.compile(r"(\d+)x(\d+)(x\d+)?")


def problems(
    config: Config,
    state: Path,
    *,
    screen: tuple[int, int] | None = None,
    no_browser: str | None = None,
) -> list[str]:
    """What in `adam.toml` cannot work in this container, each with its remedy.

    `screen`: the size of the image's display, when the image states one.
    `no_browser`: why Adam finds no browser of the image's own, when it finds none.
    """
    browser = config.browser
    found: list[str] = []
    if not config.shell.network:
        found.append(
            "[shell] network must be true in a cell: the loop needs the network to reach "
            "its model and the daemon."
        )
    if browser.executable is not None:
        if not os.access(browser.executable, os.X_OK):
            found.append(
                f"[browser] executable is {str(browser.executable)!r}, and this image has "
                "no program there. The image names its own browser: leave executable out."
            )
    elif no_browser is not None:
        found.append(f"This image has no browser Adam can start. {no_browser}")
    if screen is not None and not browser.headless:
        width, height = browser.window_size
        if width > screen[0] or height > screen[1]:
            found.append(
                f"[browser] window_size is {width} x {height}, but the image's display is "
                f"{screen[0]} x {screen[1]}: choose a size within it."
            )
    for table, path in (
        ("[browser] profiles_dir", config.profiles_folder),
        ("[vault] file", config.vault_file),
        ("[proxies] file", config.proxies_file),
    ):
        if state != path and state not in path.parents:
            found.append(
                f"{table} leads to {path}, which is lost when the container goes. Only "
                f"{state} outlives it: use a path under ~/.adam."
            )
    for folder in (state, config.home / WORKSPACE, config.home / WIKI):
        if not os.access(folder, os.W_OK):
            found.append(
                f"{folder} cannot be written by the container's user (uid {os.getuid()}). "
                f"On the host, give it to that user: chown -R {os.getuid()} <that folder>."
            )
    if not is_host_name(config.daemon.host):
        found.append(
            f"[daemon] host is {config.daemon.host!r}. On the cell's network the tools are "
            "reached by name, and that name is the daemon's there: it must be one host "
            'name such as "daemon", not an address and not localhost. Set, under '
            '[daemon]:\n    host = "daemon"\n    allow_remote = true'
        )
    if _published(config.handoff.host, 1) is None:
        found.append(
            f"[handoff] host is {config.handoff.host!r}. The desk's port is published on "
            "that address of the host machine, which takes an IP address such as 127.0.0.1."
        )
    return found


def publishing(config: Config) -> tuple[str, str]:
    """The daemon's name on the cell's network, and where on the host the desk is published.

    The second as Docker writes it: an address and a port.
    """
    desk = _published(config.handoff.host, config.handoff.port)
    assert desk is not None
    return config.daemon.host, desk


def is_host_name(host: str) -> bool:
    """Whether `host` is one label of a host name, other than localhost."""
    return _LABEL.fullmatch(host) is not None and host.lower() != "localhost"


def screen_size(stated: str | None) -> tuple[int, int] | None:
    """Width and height of a display stated as `1920x1080x24`, None when it is not one."""
    if stated is None or (match := _SCREEN.fullmatch(stated.strip())) is None:
        return None
    return int(match[1]), int(match[2])


def _published(host: str, port: int) -> str | None:
    if host == "localhost":
        host = "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"


def main(arguments: list[str]) -> int:
    home, state = (Path(argument) for argument in arguments)
    try:
        config = load_config(home)
    except (ConfigError, OSError) as error:
        print(f"preflight: {error}", file=sys.stderr)
        return 1
    screen = screen_size(os.environ.get(SCREEN_VARIABLE))
    no_browser = None
    try:
        find_chrome()
    except ChromeError as error:
        no_browser = str(error)
    if found := problems(config, state.resolve(), screen=screen, no_browser=no_browser):
        for problem in found:
            print(f"preflight: {problem}", file=sys.stderr)
        return 1
    print(*publishing(config))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
