# For agents that open this repository

This is Adam: a browser, a vault, a workspace and a way to call a person,
for an unmodified agent loop (Claude Code or Codex).

**Asked to deploy it, install it or set it up?** Follow
[`DEPLOY.md`](DEPLOY.md) from the top. It says what to ask the person, the
exact commands, how to check each step, and what you must leave to the
person: the model account's sign-in, every password and card number, and
the card's spending limit.

**Asked to try it on the person's own machine?**
[`docs/getting-started.md`](docs/getting-started.md), "On your own machine".

**Asked to work on Adam's code?**

- Python 3.14, managed with uv: `uv sync`, then `uv run python -m unittest
  discover -s tests` for the tests. Many of them start a real browser with a
  window; `tests/in-image.sh` runs them in a container instead.
- Types are checked with basedpyright in strict mode: `uvx basedpyright`.
  Lint: `uvx ruff check src tests deploy docs`.
- [`CONTRIBUTING.md`](CONTRIBUTING.md) says what a change has to keep.
- `src/adam/` is the package, `deploy/cell/` the containers, `tests/` the
  tests. `src/adam/templates/AGENTS.md` is not this file: it is the
  instructions an agent running inside Adam gets.
- Test browsers load only pages served by the tests themselves.
