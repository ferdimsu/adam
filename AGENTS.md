# Working with Adam

Adam runs Claude Code or Codex with a persistent workspace, wiki, browser,
vault and a way to ask a person for help.

## Installing or deploying

Use [the shared setup guide](DEPLOY.md). For an explicit request to try
the native Python package without Docker, see [local development](docs/getting-started.md).

- Ask together for missing details. Where should Adam run, how do you reach
  it, which loop and name, which browser, and is there a proxy file on the
  host? Defaults are Claude Code, `one`, Chromium and no proxies.
- Check access, resources, Docker and existing agents before changing the
  host. Use SSH keys for remote access. Ask before changing an existing
  installation, installing system packages or interrupting other work.
- Use the noninteractive creation options in the guide. Label commands for
  the host and the operator's laptop separately. Allow time for the build.
- Leave model sign-in and `adam attach` to the operator. Never request a
  password, token, login code, callback link, card number or other secret.
  Give the operator the vault commands to run. Only they choose a spending
  limit. Accept a proxy file path and pass it to Adam without reading it.
- Stay out of `state/` and `loop/`. Keep logs and request links private.
  Never disable the browser sandbox or expose a port to fix a failed check.
- Verify with `adam status NAME` and `adam doctor NAME`. Report the host,
  name, selected loop and browser, settings path, checks and anything still
  unverified. Give the operator the exact attach, sign-in, request and SSH
  tunnel instructions for their port. Let them send the first message.

## Developing Adam

- Read [CONTRIBUTING.md](CONTRIBUTING.md). Use Python 3.14 with uv.
- Run `uv sync`, then `uv run python -m unittest discover -s tests`.
  Many tests open a browser window. Use `tests/in-image.sh` for Docker.
  Test browsers load only pages served by the tests themselves.
- Run `uvx basedpyright` in strict mode and `uvx ruff check src tests deploy docs`.
- The host command is `deploy/agents.py`, container scripts are under
  `deploy/cell/`, and the Python package is in `src/adam/`.
  `src/adam/templates/AGENTS.md` is for the deployed agent.
