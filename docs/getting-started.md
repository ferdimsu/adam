# Getting started

Two ways in. On your own machine, to see what Adam is before you rent
anything: no containers, the Chrome you already have. On a server, to run an
agent for real: a cell, which is two containers that keep the agent to its
limits.

Either way the agent's loop is not Adam's. It is Claude Code or Codex,
unmodified, signed in by you.

## On your own machine

You need [uv](https://docs.astral.sh/uv/), Google Chrome, and Claude Code,
installed and signed in.

```bash
git clone https://github.com/ferdimsu/adam && cd adam
uv tool install .                  # puts `adam` on your PATH
adam init ~/agents/one             # the agent's home
adam serve --home ~/agents/one     # terminal 1: the browser, the vault, the desk
adam run --home ~/agents/one       # terminal 2: the agent, in Claude Code
```

Then tell the agent what its business is.

- `adam init` writes the home: the agent's instructions (`AGENTS.md`), its
  settings (`adam.toml`), its memory (`wiki/`) and its workspace
  (`workspace/`). It can read the first two and write the last two.
- `adam serve` is the daemon. It opens Chrome when the agent first uses the
  browser, on a profile of the agent's own under `~/.adam/profiles`, never on
  yours. `Ctrl+C` stops it and closes the browser.
- `adam run` starts Claude Code in the workspace with Adam's tools. Claude
  Code's own permissions and sandbox hold the agent: its file tools write
  only `wiki/` and `workspace/`, and its shell reads nothing else of your
  home folder. The first time, Claude Code asks whether you trust the folder.
- `adam check --home ~/agents/one` starts the browser once on a temporary
  profile and reads a page, to see that part work before anything else.

What the daemon keeps is outside the home, where the agent's shell cannot
read it: `~/.adam` holds the browser profiles, the vault, the proxies and
the record of requests. A second home on the same machine shares that folder
and the two ports (8765 for the tools, 8766 for the desk) unless you change
them in its `adam.toml`.

Another Chromium-family browser: set `ADAM_CHROME` to its executable, or
`[browser] executable` in `adam.toml`.

Codex runs only in a cell. Adam cannot yet hold it to the home's limits with
Codex's own sandbox, and says so if you ask for it here.

## On a server

A fresh Linux server with Docker, and a terminal on it as root.

```bash
git clone https://github.com/ferdimsu/adam && cd adam
deploy/cell/cell.sh build                                         # two images, a few minutes
deploy/cell/cell.sh adam --cell /srv/agents/one init --contained  # the agent's home
deploy/cell/cell.sh up --cell /srv/agents/one --name one          # start it
deploy/cell/cell.sh attach --name one                             # its terminal
```

In the terminal, sign in on the loop's first screen (Claude Code: `/login`),
then tell the agent what its business is. `Ctrl+B`, then `D`, leaves the terminal and the agent
running. Docker brings both containers back after a reboot.

- The agent's folder can be anywhere but under `/root`: the containers run as
  uid 1000, which cannot enter it.
- Codex instead of Claude Code: `--loop codex` on `up`. On its first screen
  choose "Sign in with Device Code".
- Where Docker has gVisor (`runsc`), `up` uses it for the loop's container by
  itself.
- `deploy/cell/cell.sh status --name one` says what runs; `down --name one`
  stops and removes the containers and keeps the folder.

Everything a cell can do is in [`cells.md`](cells.md).

## Talking to it

You talk to the agent on its terminal, as you would to Claude Code or Codex
anywhere else. On your own machine that is the terminal `adam run` is in. In
a cell:

```bash
deploy/cell/cell.sh attach --name one
```

`Ctrl+B`, then `D`, leaves the terminal and the agent running; the same
command brings you back.

A program can talk to the agent too, in place of a terminal: that is for
building on top of Adam, and [`programs.md`](programs.md) describes it.

## When it needs you

The agent calls for a person when it meets a login, a check or a decision
that is yours. Each call makes a link to a page, the desk, where you see the
tab it is stuck in and work it yourself, then press Done.

```bash
adam requests --home ~/agents/one --follow                           # your own machine
deploy/cell/cell.sh adam --cell /srv/agents/one requests --follow    # a cell
```

Both print each request with its link as it comes.

To have the links sent to you instead, name a command under `[handoff]
notify` in `adam.toml`. The daemon runs it when a request is made and again
when it ends, with one line of JSON on its input: for a new request the
link, the agent's instructions and when it expires. What the command does
with it is yours: a message to your phone, a mail. More in
[`person.md`](person.md).

## Reaching the desk

The desk listens on `127.0.0.1`, port 8766, so nobody else reaches it. On
your own machine the links open as they are. For a server, three ways:

**An SSH tunnel** (nothing to set up):

```bash
ssh -L 8766:127.0.0.1:8766 you@server
```

While it is open, the links work in the browser on your machine.

**A private network address.** If the server is on a private network with
your devices, such as a VPN, set `[handoff] host` in `adam.toml` to the
server's address there. The desk then listens on that address only, and the
links start with it. The agent's tools stay on `127.0.0.1`.

**Your own reverse proxy,** for a hostname with HTTPS. Leave `host` as it is,
point the proxy at `127.0.0.1:8766`, and set `[handoff] base_url` to the
address people open, so that the links start with it. The proxy has to pass
WebSocket connections and the `Host` header through. In nginx:

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }
server {
    # your listen, server_name and certificate lines
    location / {
        proxy_pass http://127.0.0.1:8766;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 1h;
    }
}
```

A link admits whoever has it, until its request ends: there is no login in
front of the desk. Keep the links to yourself, and put nothing on the open
internet that you would not want found.

These settings take effect when the daemon starts again: `Ctrl+C` and `adam
serve`, or `down` and `up` in a cell. [`home.md`](home.md) lists every
setting and when a change to it counts.
