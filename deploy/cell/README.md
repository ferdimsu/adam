# Container scripts

For everyday use, follow [Set up Adam](../../DEPLOY.md). The host command
calls `cell.sh` to manage the two containers and private network that make
up a cell. See [container architecture](../../docs/cells.md) for the manual
commands and `./cell.sh --help` for every option.

| File | Purpose |
|---|---|
| `cell.sh` | Build images, check settings and manage the containers. |
| `daemon.Dockerfile` | Package Adam with a [browser and display](../../docs/browser.md). |
| `loop.Dockerfile` | Package Adam with Claude Code and Codex. |
| `*.dockerignore` | Limit which files each build can read. |
| `adam-display` | Start the virtual display and run the daemon. |
| `adam-session`, `tmux.conf` | Create the terminal session named `agent`. |
| `adam-loop` | Wait for the daemon and start the chosen loop. |
| `preflight.py` | Check the home against the daemon image. |
| [`seccomp/`](seccomp/README.md) | Generate the system-call filter for the browser sandbox. |
