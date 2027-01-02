"""The agent home: instructions, configuration, the wiki and the workspace.

```
<home>/
├── adam.toml     daemon configuration          (read-only to the agent)
├── AGENTS.md     the agent's instructions       (read-only to the agent)
├── wiki/         the agent's long-term memory   (writable)
└── workspace/    the agent's working directory  (writable)
```
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from datetime import date
from importlib import resources
from pathlib import Path

from .config import CONFIG_FILE, Config

# The agent's instructions, under the name most agent loops look for.
INSTRUCTIONS = "AGENTS.md"
# The only two places the agent may write.
WIKI = "wiki"
WORKSPACE = "workspace"

# A home for a cell (`adam init --contained`), whose loop runs in a container
# of its own, differs from the packaged templates in a few places only, so
# that the text both share has one source. Each change replaces the part of a
# template that starts at the first text and ends where the second begins
# with a file from templates/contained/; where the two texts are the same,
# the file goes in before it.
CONTAINED_CHANGES: dict[str, tuple[tuple[str, str, str], ...]] = {
    CONFIG_FILE: (
        ("# They ask for no password,", "\n[browser]\n", "daemon.toml"),
        ("network = true\n", "\n[manager]\n", "network.toml"),
    ),
    INSTRUCTIONS: (
        ("- `../AGENTS.md`", "- `../AGENTS.md`", "where.md"),
        ("it lives in `workspace/ssh/`", "\n## Memory: the wiki\n", "ssh.md"),
        ("## Shell\n", "\n## Your manager\n", "shell.md"),
    ),
}

# AGENTS.md has two parts. The operator's comes first: what the agent is for,
# and rules of their own. Adam's begins at this heading, below a line that
# names the kind of home and a hash of that line and the part as Adam wrote
# them, so that a later Adam replaces its own part and never an edit of it.
_ADAMS_PART = re.compile(r"^## Where you work\n", re.MULTILINE)
_MARK = re.compile(r"^<!-- adam:(contained|home) ([0-9a-f]{12}) ([^\r\n]*) -->\n", re.MULTILINE)
# Adam's part as it was written before there was such a line: by 0.1.0, and
# by the versions after it that told more about closing tabs.
_UNMARKED = {
    "ccd56f9cbd56": "contained",
    "1ba0d5f86cd8": "home",
    "b88fdd30ca1c": "contained",
    "1db5850e9549": "home",
}


def init_home(home: Path, today: date | None = None, *, contained: bool = False) -> list[Path]:
    """Create whatever is missing in `home`. Existing files are never overwritten;
    `refresh_instructions` brings Adam's part of AGENTS.md up to date.

    `contained` writes a home for a cell: the loop reaches the daemon on the
    cell's private network, and the agent is told about the container its
    shell runs in.
    """
    created: list[Path] = []

    def write(relative: str, content: str) -> None:
        path = home / relative
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        created.append(path)

    stamp = (today or date.today()).isoformat()
    write(CONFIG_FILE, _template(CONFIG_FILE, contained=contained))
    write(INSTRUCTIONS, "".join(_instructions(contained=contained)))
    write(f"{WIKI}/index.md", _template("index.md"))
    write(f"{WIKI}/log.md", _template("log.md").replace("{date}", stamp))
    write(f"{WIKI}/raw/.gitkeep", "")
    write(f"{WORKSPACE}/.gitkeep", "")
    return created


def refresh_instructions(home: Path) -> bool | None:
    """Bring Adam's part of the home's AGENTS.md up to this version's.

    True where it was replaced, None where it is up to date already, and False
    where the file stays as it is, because Adam's part of it is not as Adam
    wrote it. The operator's part is kept to the letter.
    """
    path = home / INSTRUCTIONS
    # Only a plain file: no link is followed, and no pipe waited for.
    if not path.is_file() or path.is_symlink():
        return False
    try:
        text = path.read_bytes().decode()
    except UnicodeDecodeError:
        return False
    marks = list(_MARK.finditer(text))
    lines = len(re.findall(r"^[ \t]*<!--[ \t]*adam\b", text, re.MULTILINE | re.IGNORECASE))
    if len(marks) == lines == 1:
        own, part = text[: marks[0].start()], text[marks[0].end() :]
        kind, written, note = marks[0].groups()
        if _hash(f"{kind} {note}\n{part}") != written:
            return False
    elif lines == 0 and len(starts := list(_ADAMS_PART.finditer(text))) == 1:
        own, part = text[: starts[0].start()], text[starts[0].start() :]
        if (known := _UNMARKED.get(_hash(part))) is None:
            return False
        kind = known
    else:
        return False
    new = own + _instructions(contained=kind == "contained")[1]
    if new == text:
        return None
    with tempfile.NamedTemporaryFile(dir=home, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(new.encode())
            os.fchmod(file.fileno(), path.stat().st_mode & 0o777)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def uncontained(config: Config) -> list[str]:
    """What, as seen from here, keeps a contained loop from being kept to its limits.

    With `adam run --contained` the place the loop runs in holds the limits,
    so it must show the home read-only apart from `wiki/` and `workspace/`,
    and the daemon's own state not at all. Each problem comes with what to
    change. Nothing is found where all is in order.
    """
    home = config.home
    problems: list[str] = []
    for path in (home / INSTRUCTIONS, home / CONFIG_FILE):
        if os.access(path, os.W_OK):
            problems.append(f"{path} can be written to here; mount it read-only.")
    if os.access(home, os.W_OK):
        problems.append(
            f"{home} itself can be written to here, so the agent could add files to it; "
            "mount the home read-only, with only wiki/ and workspace/ writable."
        )
    for folder, what in ((WIKI, "the agent's memory"), (WORKSPACE, "where the agent works")):
        if not os.access(home / folder, os.W_OK):
            problems.append(
                f"{home / folder} cannot be written to here; mount it writable: it is {what}."
            )
    for what, path in (
        ("vault", config.vault_file),
        ("pool of proxies", config.proxies_file),
        ("browser profiles", config.profiles_folder),
        ("record of requests for a person", config.requests_file),
    ):
        if path.exists():
            problems.append(
                f"the {what} at {path} can be seen here, and a contained loop must not be "
                "able to read it: leave it out of the loop's container."
            )
    if not config.shell.network:
        problems.append(
            "[shell] network = false cannot be held: a contained loop reaches its model and "
            "its tools over the network, so its shell cannot be kept off it. Set it to true "
            f"in {home / CONFIG_FILE}, or run without --contained."
        )
    return problems


def _instructions(*, contained: bool) -> tuple[str, str]:
    """AGENTS.md as it ships: the operator's part, and Adam's below its line."""
    text = _template(INSTRUCTIONS, contained=contained)
    (start,) = (match.start() for match in _ADAMS_PART.finditer(text))
    part = text[start:]
    kind = "contained" if contained else "home"
    note = (
        "Write your own instructions above this line. An update of Adam replaces "
        "what is below it, unless you edited that."
    )
    return text[:start], f"<!-- adam:{kind} {_hash(f'{kind} {note}\n{part}')} {note} -->\n{part}"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _template(name: str, *, contained: bool = False) -> str:
    text = _read("templates", name)
    if contained:
        for start, end, piece in CONTAINED_CHANGES.get(name, ()):
            if text.count(start) != 1:
                raise ValueError(f"the template {name} has {start!r} not exactly once")
            begin = text.index(start)
            text = text[:begin] + _read("templates", "contained", piece) + text[text.index(end, begin) :]
    return text


def _read(*parts: str) -> str:
    return resources.files("adam").joinpath(*parts).read_text()
