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

## Accounts, proxies and requests

The other guides show the Docker host command, which takes an agent's name,
as in `adam account set one github`. The native command takes **no agent
name**. Point it at the home with `--home` instead, from the same checkout.

```bash
uv run adam account set github --home ~/agents/one --login my-agent --site github.com --secret password
uv run adam account list --home ~/agents/one
uv run adam proxy add --home ~/agents/one < proxies.txt
uv run adam proxy list --home ~/agents/one
uv run adam requests --home ~/agents/one --follow
```

What the guides say about [accounts](vault.md), [proxies](browser.md#proxies)
and [requests](person.md) otherwise applies here too. There is no native
`create`, `restart` or `doctor`. To apply a change to `adam.toml`, stop
`serve` and `run` and start them again.

## Several homes

Native homes share `~/.adam` (including the vault and profiles) and ports
8765 and 8766 by default. Change the paths and ports before running
independent agents. Stop the loop and press Ctrl+C in the daemon terminal
when finished.
