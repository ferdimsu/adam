# Cells

A cell is how Adam runs an agent on a server. It is one private Docker
network with two containers on it: the daemon's, with the browser, the
vault and the desk, and the loop's, with Claude Code or Codex. One script,
[`deploy/cell/cell.sh`](../deploy/cell/cell.sh), builds, starts, stops and
inspects it. [`getting-started.md`](getting-started.md) has the short way
in, and [`../DEPLOY.md`](../DEPLOY.md) the steps for an agent that deploys
Adam for someone.

On your own machine, without a cell, what keeps the agent to its home is the
loop's own sandbox, set up by `adam run` with settings only Claude Code
reads ([`security.md`](security.md), "Your own machine"). A loop without such
a sandbox cannot be run there. A cell turns this around: the loop's
container limits the agent, so the loop is started with no limits of its
own and never asks (`adam run --contained`). Claude Code and Codex both run
there.

What the loop's container is given decides what the agent can do:

- The agent home is mounted read-only, at the same path as on the host, and
  only `wiki/` and `workspace/` are mounted writable on top of it. The agent
  cannot change `AGENTS.md` or `adam.toml`, nor add files beside them.
- The daemon's state (browser profiles with their logins, the vault, the
  proxies, the record of requests for a person) is not mounted into it at
  all.
- The tools are published nowhere. The daemon joins the cell's network under
  the name `[daemon] host` gives (`daemon`), and the loop calls
  `http://daemon:8765/mcp`. The tools answer only requests addressed to
  that name. Only the desk, for a person, is published on the host.
- The container runs as uid 1000, with no capabilities, no way to gain
  privileges (`no-new-privileges`), at most 4096 processes, and, where Docker
  has gVisor, a kernel of its own (see "gVisor").

`adam run --contained` checks the first two of these from inside before it
starts the loop. It refuses when the home, `AGENTS.md` or `adam.toml` can be
written, when `wiki/` or `workspace/` cannot, when the vault, the proxies,
the browser profiles or the record of requests can be seen at the paths
`adam.toml` gives them (by default under `~/.adam` of the loop's user), or
when `[shell] network` is false (a contained loop reaches its model over the network, so its shell
cannot be kept off it).

[`security.md`](security.md) says who can read and reach what, in a cell and
on your own machine.

## A cell's folder

A cell is one folder, `DIR`, with three parts:

| Folder | What | Mounted into |
|---|---|---|
| `DIR/home` | the agent home: `AGENTS.md`, `adam.toml`, `wiki/`, `workspace/` | the daemon's, writable; the loop's, read-only but for `wiki/` and `workspace/` |
| `DIR/state` | the daemon's: browser profiles, vault, proxies, record of requests | the daemon's only, as its `~/.adam` |
| `DIR/loop` | the loop user's home: the loop's settings, its sign-in, its history, the shell's own files | the loop's only, as `/home/adam` |

Both containers' users are uid 1000, and both write `workspace/`: the daemon
its screenshots and downloads, the loop its work. On a Linux host the folders
must belong to uid 1000. `cell.sh` makes the ones that are missing and, run
as root, gives them to that user. A folder that is there already stays whose
it is, and `cell.sh` says so when the containers' user cannot write it.

A cell cannot lie under `/root`. Its home is mounted in both containers
under its own path, and inside a container `/root` is root's alone, whoever
owns the folders on the host. `cell.sh` refuses such a cell and names the
folder. `/srv/agents/NAME` is the usual place.

Do not put a cell under the system's temporary directory either: Claude
Code reads no `AGENTS.md` for a home there.

Beside the three parts a cell may have two files of its own for the
daemon's container: `DIR/daemon-image`, which names its image, and
`DIR/daemon-options`, options added to it. Both are described in
[`browser.md`](browser.md). Under gVisor, `up` also writes `DIR/resolv.conf`,
the resolvers the loop's container asks (see "gVisor"); it is mounted there
read-only. The loop can change none of these files.

## Steps

A cell needs Docker on the host. `build` fetches everything else from the
network.

```
deploy/cell/cell.sh build
deploy/cell/cell.sh adam --cell /srv/agents/one init --contained
deploy/cell/cell.sh adam --cell /srv/agents/one account set github --login my-agent --site github.com --secret password
deploy/cell/cell.sh up --cell /srv/agents/one --name one
deploy/cell/cell.sh attach --name one
```

- `build` builds both images, every time: the daemon's (`adam-daemon:chromium`
  from `daemon.Dockerfile`; [`browser.md`](browser.md)) and the loop's
  (`adam-loop:claude-code-VERSION-codex-VERSION` from `loop.Dockerfile`; see
  "The loop's image"). What has not changed is taken from Docker's cache.
  After a change to Adam, `build` again: an older Adam in an image may refuse
  a newer `adam.toml`.
- `adam --cell DIR ARGUMENTS` runs the `adam` command for the cell's home and
  state, in the daemon's image, without its display. It makes `DIR/home` and
  `DIR/state` where they are missing. `init --contained` writes a home whose
  `adam.toml` names the daemon `daemon` on the cell's network. `account set`
  puts an account into the vault ([`vault.md`](vault.md)); `proxy add` and the
  other `adam` commands work the same way.
- `up --cell DIR` checks everything first: that the loop's folders can be
  written, in the loop's image; that `[daemon] host` is a host name; and that
  the home's `adam.toml` fits the daemon's container, in the daemon's image.
  Then it creates the network, starts the daemon's container, and then the
  loop's. The loop's container waits up to three minutes for the daemon's
  port to accept connections, then starts the loop in the tmux session
  `agent`. Both containers have Docker's restart policy `unless-stopped`, so
  Docker starts them again after a reboot. `up` says which runtime the loop's
  container gets, and how many words of `DIR/daemon-options` the daemon's
  gets.
- `attach` attaches to that session. `Ctrl+B`, then `D`, leaves it without
  stopping the agent.
- `links --follow` shows the daemon's output, where the links for a person
  appear.
- `status` says what exists and runs, which image the daemon's container was
  started from, and, while the loop's container runs, its runtime and which
  program runs in the session.
- `down` stops and removes both containers, the loop's first, and the
  network. It leaves alone a container of that name that is not on the
  cell's network, and a network that `cell.sh` did not make. The cell's
  folder stays, and `up` starts the same cell again.

Options of `up`:

| Option | What |
|---|---|
| `--cell DIR` | the cell's folder |
| `--name NAME` | the network, and the containers `NAME-daemon` and `NAME-loop`; lowercase letters, digits and hyphens, at most 42 (default: `adam`) |
| `--loop LOOP` | `claude` or `codex` (default: `claude`) |
| `--seccomp FILE` | the daemon's system-call filter ([`browser.md`](browser.md)) |
| `--cpuset LIST` | pin both containers to these processors, such as `8-15` |
| `--runtime RUNTIME` | the loop's container's runtime (default: `runsc` where Docker has it) |
| `--dns LIST` | the resolvers the loop's container asks under gVisor |
| `--dry-run` | check everything, then print the commands instead of running them |
| `--settings FILE` | with `--dry-run`: check FILE in place of `DIR/home/adam.toml`, also while the cell runs |

`--dry-run` runs the checks, which start throwaway containers, and makes
`DIR/state` and `DIR/loop` where they are missing, because those checks
mount them. Arguments after `--` go to `adam run --contained` in the loop's
container: `-- --stream` starts a streamed loop
([`programs.md`](programs.md)), and arguments `adam run` does not know go on
to the loop's own program. `attach`, `links`, `status` and `down` take
`--name` (default: `adam`).

When the loop ends, the session says with which exit status and leaves a
shell in its place, so that someone can attach and look. `adam-loop` there
starts the loop again; the line above the shell gives it with the arguments
the loop had, such as `adam-loop --stream`. Leaving that shell ends the
session, and Docker starts the container, and with it the loop, again.

`docker stop` of the loop's container gives it 20 seconds, so that a
streamed loop can end in order. The daemon's container gets 60, so that the
daemon can quit its browsers and their profiles are written out.

## The loop's image

`loop.Dockerfile` builds it for the machine's own architecture: Debian 13
(trixie) with what an agent's shell needs (git, curl, ssh, rsync, jq,
ripgrep, tmux, a compiler, Python with venv, Node.js 24, uv), Claude Code and
Codex from npm, official and unmodified, and Adam. Both loops live under
`/usr/local`, outside the user's home, which is a volume.

Their versions are the build arguments `CLAUDE_CODE_VERSION` and
`CODEX_VERSION` in `loop.Dockerfile`. The image decides them, and they do
not update themselves (Claude Code through `DISABLE_AUTOUPDATER=1`, Codex
through the settings `adam run` starts it with). A new version is a change of
those two lines and a new `build`; the image's tag names both.
`ADAM_LOOP_IMAGE` names another loop image for `up`.

The image's user is `adam`, uid 1000, and `up` runs the container as uid
1000 whatever the image says. Claude Code refuses to skip its permission
prompts as root, and `adam run --contained` refuses to start Claude Code as
root.

## Signing the loop in

The loop signs in to its own provider in the attached session, the way it
does on any machine.

- Claude Code: a contained start answers Claude Code's first-start
  questions beforehand (its welcome, whether it may trust the home, whether
  to skip its permission prompts), so a new cell's session opens at the
  prompt and says "Not logged in". `/login` there signs it in.
- Codex: its first screen offers the ways to sign in. Choose "Sign in with
  Device Code". The other way ends on a page at the container's own
  `127.0.0.1`, which a browser elsewhere does not reach.

Each loop stores its sign-in under its user's home, which is `DIR/loop`.
Adam does not ask for it. One case where Adam keeps a copy: when the manager
is on and the loop was started with its sign-in in an environment variable
(`CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` for Claude Code,
`CODEX_API_KEY` or `CODEX_ACCESS_TOKEN` for Codex), `adam run` writes it into
the manager's folder, `~/.adam/manager` of the loop's user (in `DIR/loop`),
for the manager's own calls
([`manager.md`](manager.md)). A sign-in through `/login` or the device code
is not in an environment variable.

The sign-in stays in `DIR/loop` over `down` and `up`, and over a rebuilt
image.

## Several cells on one server

Each cell needs its own name (`--name`, which names the network and the two
containers), its own folder, and its own `[handoff] port` in its
`adam.toml`, because the desk's port is published on the host. After `init
--contained`, change the port (8767, 8768, and so on) before `up`. Each
cell's network is a bridge network of its own, and Docker does not route
between such networks.

```
deploy/cell/cell.sh adam --cell /srv/agents/two init --contained
# edit /srv/agents/two/home/adam.toml: port = 8767 under [handoff]
deploy/cell/cell.sh up --cell /srv/agents/two --name two --loop codex --cpuset 8-15
```

`--cpuset LIST` pins both of a cell's containers to the processors LIST, so
that cells on one server keep to processors of their own. Without it neither
is pinned, and the cells share all of the server's.

`up` sets no limit on memory: one cell can use up the server's. A bound for
the daemon's container goes into `DIR/daemon-options`
([`browser.md`](browser.md)); the loop's container has none.

What one cell's loop can reach of the server and of the other cells, and
what closes it, is in [`security.md`](security.md), "Several cells on one
server".

## gVisor

With `--runtime runc`, Docker's usual runtime, the loop's container shares
the machine's kernel with everything else on it. That is fine for one
operator's own agent. For agents of different people on one server it is
not: a flaw in the kernel would let one reach the others. gVisor's `runsc`
runtime gives a container a kernel of its own, in user space.

`up` uses `runsc` for the loop's container when `docker info` lists it, and
says which runtime it uses; `--runtime` names another. Without gVisor it
says that the loop shares the machine's kernel. The daemon's container is
started with Docker's default runtime.

gVisor is installed on the server from its own package repository and
registered with Docker by `runsc install` and a restart of Docker
(gvisor.dev, "Installation").

Under gVisor a container has a network stack of its own, and the resolver
Docker runs for the names on a network (`127.0.0.11`) is not part of it. Left
at that, no name resolves in the loop's container, the daemon's as little as
a website's, and the loop waits for a daemon it never finds. So with
`runsc`, `up` does three things it does not do otherwise:

- The daemon's container gets the second address of the cell's network and
  the loop's the third, so that both stay the same over restarts. With only
  the daemon's fixed, the loop's container can take that address when it
  starts first after a restart of Docker, and the daemon then does not start
  at all.
- The loop's container is told the daemon's name for that address
  (`--add-host`). The address alone would not do: the daemon answers only
  to its name.
- The loop's container asks resolvers of its own, from `DIR/resolv.conf`,
  which `up` writes: the ones `--dns 1.1.1.1,9.9.9.9` names, else up to
  three IPv4 resolvers this machine asks, from `/etc/resolv.conf` or, where
  that names none a container reaches (as behind systemd-resolved),
  `/run/systemd/resolve/resolv.conf`. Where neither names one a container
  reaches, `up` refuses and asks for `--dns`.

Without gVisor, `--dns` is ignored with a warning: the loop's container asks
Docker's resolver, which asks the machine's.
