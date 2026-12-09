# deploy/cell

A cell: Adam's daemon and an agent loop, each in a container, on a private
Docker network.

| File | What |
|---|---|
| `cell.sh` | builds, starts, stops and inspects a cell |
| `daemon.Dockerfile` | the daemon's image: browser, display, Adam |
| `loop.Dockerfile` | the loop's image: Claude Code, Codex, Adam |
| `*.dockerignore` | what each image's build may read |
| `adam-display` | the daemon's entrypoint: a virtual display, then the daemon |
| `adam-session` | the loop's entrypoint: the tmux session `agent` |
| `adam-loop` | waits for the daemon, then runs `adam run --contained` |
| `tmux.conf` | tmux settings in the loop's container |
| `preflight.py` | checks a home against the daemon's container before `up` |
| `seccomp/` | the daemon's system-call filter, and how it is made |

`cell.sh` commands:

- `build`: builds both images.
- `adam --cell DIR …`: runs `adam` for the cell's home and state.
- `up --cell DIR --name NAME`: starts the cell.
- `attach --name NAME`: attaches to the loop's session.
- `links --name NAME [--follow]`: the daemon's output, with the links.
- `status --name NAME`: what exists and runs.
- `down --name NAME`: stops and removes the containers; the folder stays.

`cell.sh --help` lists every option.

- [`docs/cells.md`](../../docs/cells.md): cells in depth.
- [`docs/browser.md`](../../docs/browser.md): the daemon's image and a
  browser of your own.
- [`docs/security.md`](../../docs/security.md): who can read and reach what.
- [`docs/programs.md`](../../docs/programs.md): a streamed loop, for
  programs.
