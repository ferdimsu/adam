# Who can read and reach what

The agent acts with what Adam gives it: a browser with logins, a vault of
secrets it can have typed but not read, a workspace, and a way to call a
person. This document says what keeps it to that, in a cell and on your own
machine, who else can read what, and what is left open. Each limit is named
with what it rests on. [`cells.md`](cells.md) says how a cell is set up.

## In a cell

The loop's container is what limits the agent ([`cells.md`](cells.md)). It
gets the agent home read-only, with only `wiki/` and `workspace/` writable,
and `DIR/loop` as its user's home. It does not get `DIR/state`. `cell.sh up`
starts it as uid 1000 with no capabilities, `no-new-privileges`, at most
4096 processes, and under gVisor where Docker has it.

`adam run --contained` does not check those. From inside, it checks that the
home, `AGENTS.md` and `adam.toml` cannot be written, that `wiki/` and
`workspace/` can be, that none of the daemon's state is where `adam.toml`
puts it, and that `[shell] network` is true. It refuses to start the loop
where one of these does not hold, and refuses to start Claude Code as root.

Inside, the loop has no limits of its own: Claude Code runs with its
permission prompts skipped, Codex with its approvals and sandbox off. So
that a new cell starts without a person, Adam answers the questions each
loop would ask first: for Claude Code its welcome, whether the folder is
trusted and whether to skip the permission prompts; for Codex the trust of
the home and of Adam's hook (`--dangerously-bypass-hook-trust`). The agent
may run any command in its container and write anything its user can.
Because the loop is started without `--strict-mcp-config`, the loop user's
own MCP servers, and the connectors of the signed-in account, load beside
Adam's tools: what the account has, the agent has.

### Who can read what

- Whoever may use Docker on the host can read everything: the cell's folder
  with the vault, the browser profiles and the watch's key, the loop's
  sign-in in `DIR/loop`, and the daemon's output with the links for a
  person.
- The agent reads and writes what its container is given: the agent home
  (read-only but for `wiki/` and `workspace/`) and `DIR/loop`. That includes
  the loop's own sign-in, and the copy of a token or key that the manager
  keeps in `DIR/loop/.adam/manager/sign-in.json` where the loop was started
  with one ([`manager.md`](manager.md)). This is by design: the agent runs
  as the loop's user, and a loop must read its own credentials to call its
  model. Give
  each cell its own sign-in, never one that must not leave the cell.
- The agent does not read the vault, the proxies, the browser profiles or
  the record of requests for a person: they are not in its container. It
  uses the first three only through the tools, and the vault's secrets only
  by name ([`vault.md`](vault.md)).
- The agent can write the files a streamed loop is talked to through, so
  nothing there is a person's word ([`programs.md`](programs.md), "Who
  wrote what").
- A command named in `[handoff] notify` runs in the daemon's container, as
  the daemon, with the vault and every link. It must not lie anywhere the
  agent writes ([`person.md`](person.md)).

### The tools and the desk

The tools are published nowhere. On the cell's network the daemon goes by
the name `[daemon] host` gives (`daemon`). Its tools answer only requests
that name it as their host; a request sent by a page must also come from a
page of that name (its `Origin`). The same request to the daemon container's
address is refused with 421. This keeps out web pages that point a name of
their own at the daemon, not programs: a program writes the name into its
request. The tools ask for no password. The desk checks no host name: what
protects it is that a link cannot be guessed.

- On the cell's network the loop reaches both of the daemon's ports, the
  tools' and the desk's.
- Any program on a Linux host reaches the tools, whoever runs it: the host
  routes to a container's address on its networks. So a server that runs
  cells should run nothing else, and no accounts for other people. This
  follows from how Linux routes; check it on your own server.
- The desk is published on the host at `[handoff] host` and `port`, by
  default `127.0.0.1:8766`.

### Several cells on one server

Each cell's network is a bridge network of its own, and Docker does not
route between such networks: one cell's loop does not reach another cell's
daemon, neither the tools nor the desk, and the other daemon's name does not
resolve.

What a loop's container does reach, besides its own daemon and the
internet, is what any container reaches:

- the host machine itself, on whatever it listens on beyond its own
  `127.0.0.1`. On a server that is usually its SSH port, which a loop's
  container reaches at the network's gateway address, under gVisor too. Keep
  the server's SSH to keys, or close the host to the cells' networks.
- whatever the host can reach and passes on: the provider's metadata
  service (`169.254.169.254`), a private network of the provider's, other
  machines beside the host.

These are closed with firewall rules on the host for traffic from the
cells' networks (Docker's `DOCKER-USER` chain). `cell.sh` sets none.

The desks are published on the host's `127.0.0.1` and so are out of a
loop's reach on a Linux host. Docker Desktop is different: it gives
containers the name `host.docker.internal` for the machine's own loopback,
so there one cell's loop reaches the other cells' desks, and anything else
that listens on that machine. A desk still asks for a link nobody can
guess, but Docker Desktop is for trying a cell out, not for cells of
different people.

With Docker's usual runtime, `runc`, the loop's container shares the host's
kernel, and a flaw in it would let one cell reach the others. For agents of
different people on one server, use gVisor ([`cells.md`](cells.md),
"gVisor").

`up` sets no limit on memory, so one cell can use up the server's
([`cells.md`](cells.md), "Several cells on one server").

## Your own machine

Without a cell (`adam serve` and `adam run`, [`getting-started.md`](getting-started.md)),
the agent runs as your own user, and what holds it is Claude Code's own
permissions and sandbox, as `adam run` sets them. `adam run` starts Claude
Code in `workspace/`, with `wiki/` added as a second folder, and passes its
limits on the command line (`--settings`), not in files in the home that
the agent could change. Codex is refused here, and so is a streamed loop:
Adam has no way yet to hold either to these limits.

What `adam run` sets:

- **Permissions.** The mode is `dontAsk`: Claude Code never asks, and
  whatever is not allowed is denied. Allowed are the shell, Adam's tools,
  reading anything in the agent home, and editing in `wiki/` and
  `workspace/`. These rules govern Claude Code's own file tools only.
- **The sandbox,** for shell commands. It is on, the shell is refused rather
  than run without it when it is not available, and no command may run
  outside it. Shell commands write only to `workspace/` and `wiki/`. They
  read the agent home, and nothing else of your home folder (`~/`): not
  your keys, your other projects, your dotfiles, or `~/.adam` with the
  vault and the browser profiles. Outside your home folder they read what
  your user can read.
- **The network,** for shell commands. With `[shell] network = true` (the
  default) the sandbox's proxy lets the shell reach any host; with `false`
  it reaches none. What the proxy passes on leaves under the machine's own
  address, not through the browser's proxies.
- **Only Adam's tools.** `--strict-mcp-config` keeps the MCP servers of your
  own Claude Code configuration out of the agent's reach.
- **The gate.** Where the manager is on, it runs as a Claude Code hook, as
  your user and outside the sandbox. It is started so that a folder named
  `adam` in `workspace/` cannot run in its place ([`manager.md`](manager.md)).
- **The instructions.** `adam run` refuses to start while the home holds a
  `CLAUDE.md`, which Claude Code would read in place of `AGENTS.md`.

What this does not hold:

- The tools listen on `127.0.0.1:8765` and ask for no password. Any program
  on the machine reaches them, whoever runs it. They answer only requests
  addressed to a loopback name, which keeps web pages out, not programs.
  On Linux, Claude Code's sandbox keeps the agent's shell off the machine's
  loopback; check this on your own machine before you rely on it.
- Whatever runs as your user outside the agent, such as another program or
  another agent, reads `~/.adam`.

## The desk's links

The id in a desk link is the only credential: whoever has the link can
operate the browser, as a person at its screen, for as long as the request
is open. There is no login in front of the desk. Reach it over a private
network or an authenticated tunnel, never from the open internet, and over
HTTPS wherever the network between the person and the server is not
trusted. The agent is given a second id for each request, its reference,
which grants nothing. The watch's link works the same way for looking only.
[`person.md`](person.md) has the rest: how the links reach a person, the
record of requests, and the watch.
