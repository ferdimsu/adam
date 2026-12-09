# Contributing

Issues and pull requests are welcome. For a security problem, see
[`SECURITY.md`](SECURITY.md) instead of opening an issue.

## Set-up

Python 3.14, managed with [uv](https://docs.astral.sh/uv/). A Chrome or
Chromium for the tests that start a browser.

```bash
uv sync
uv run python -m unittest discover -s tests    # the tests
uvx basedpyright                               # types, strict
uvx ruff check src tests deploy docs           # errors and import order
```

- Many tests start a real browser with a window, which opens on your screen.
  Tests that need a browser skip themselves where none is installed.
- The code is not formatted by a formatter. Keep to the style of the file you
  are in, 100 columns, and do not run `ruff format` over it.
- `src/adam/` is the package, `deploy/cell/` the containers, `tests/` the
  tests, `docs/` the documents. `src/adam/templates/AGENTS.md` is the
  instructions an agent running inside Adam gets, not instructions for work
  on this repository: those are in the root [`AGENTS.md`](AGENTS.md).

## The suite on Linux

CI runs the suite on Linux inside the daemon's image, on its virtual display
and with the browser's own sandbox. The same from a checkout, with Docker:

```bash
deploy/cell/cell.sh build
tests/in-image.sh
```

A test that fails in the full run is run once more, alone, before it counts
as failed: a few of them wait on a real browser and can run out of time on a
slow machine.

## What a change has to keep

- **Test browsers load only pages the tests serve themselves:** `about:blank`,
  `data:` pages, and servers a test starts on `127.0.0.1`. No test reaches the
  internet.
- **No secret gets to the agent.** A change near the vault, the proxies or
  the desk's links says how it keeps their values out of tool results, logs
  and the agent's folders, and has a test for it.
- **The loop stays unmodified.** Adam starts Claude Code and Codex as
  published and talks to them through what they offer: settings, hooks, MCP,
  their own commands. No patches to either.
- **Name the versions you rely on.** A change that depends on a behaviour of
  a browser, a loop or Docker names that program's version in the docstring
  beside it.

## Pull requests

One subject per pull request, with tests. CI has to pass: the linter, the
type check, the suite on Linux and a build of both images. By contributing
you agree that your contribution is licensed under the MIT license of this
repository.
