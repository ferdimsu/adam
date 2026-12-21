# Running the Python package without Docker

For a server or Docker Desktop, follow [Set up Adam](../DEPLOY.md).
This page covers the separate native command for development.

## On your own machine

You need uv, Chrome and a signed-in Claude Code installation. Codex requires
Docker. Review [native permissions](security.md#your-own-machine) before
running an agent as your own user.

From the checkout, run these in the first terminal.

```bash
uv sync
uv run adam init ~/agents/one
uv run adam serve --home ~/agents/one
```

In a second terminal in the same checkout, start the loop.

```bash
uv run adam run --home ~/agents/one
```

The native command reads `~/agents/one/adam.toml` directly. Set
`[browser] executable` or `ADAM_CHROME` to use another compatible browser.
The default profile is separate from your personal Chrome profile.

Native homes share `~/.adam` (including the vault and profiles) and ports
8765 and 8766 by default. Change the paths and ports before running
independent agents. Stop the loop and press Ctrl+C in the daemon terminal
when finished.
