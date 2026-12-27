# What an agent can access

The [standard setup](../DEPLOY.md) runs each agent in two containers on
a private Docker network. Together they form a [cell](cells.md). The
[native Python setup](#your-own-machine) has different permissions.

Use a dedicated host and dedicated accounts with limited permissions.
The agent can run shell commands, use signed-in services and send data
over the network. A request to ask before spending is an instruction.
Adam does not enforce approval or check the amount.

## In a cell

The loop container limits Claude Code and Codex. Adam skips Claude Code's
permission prompts and disables Codex's own sandbox and approvals inside
it. Adam also handles initial folder and hook trust. The loop can use
its user's MCP servers and connectors from the signed-in account.

Claude Code still asks before a shell command that may delete an important
folder, or that it cannot read for certain. Nobody may be there to answer,
so Adam refuses those commands, also for subagents. The agent is told to
write the command more simply, or leave the files, and to keep working
without asking you. This catches mistakes. It is not a limit on what the
agent can delete.

Both containers run as uid 1000. The loop drops Linux capabilities, uses
`no-new-privileges` and has a limit of 4,096 processes. Adam uses gVisor
for the loop when Docker offers `runsc`. Memory has no default cap.

### Who can read what

| Who | Access |
|---|---|
| Agent loop | Reads instructions and runtime settings. Writes the wiki, workspace and its user folder, including its own credentials and history. |
| Daemon and browser | Can access the agent home, browser profiles, vault, proxy pool, request records and watch key. |
| Host root and Docker administrators | Can read both containers, their files, sign-ins, secrets and private links. |
| Anyone holding a desk link | Can operate the shared tab or answer that request while it remains open. |

Inside the loop, `adam run --contained` checks that the home, instructions
and settings are read-only, the wiki and workspace are writable, the
daemon's private files are absent at their configured paths and
`[shell] network` is enabled. It cannot verify all host protections.
The loop can read its own sign-in in `DIR/loop`. If given a model token
or API key through the environment, the enabled manager also saves a copy
in `DIR/loop/.adam/manager/sign-in.json`. Turning the manager off leaves
previous copies in place.

- Keep secrets out of instructions, settings, working files and chats.
  The [vault](vault.md#what-the-vault-protects) stores plaintext outside
  the loop. Screenshots, page content and short values can reveal secrets.
- Trust every browser build, base image, mount and daemon option you use.
  A [notification command](person.md#send-notifications) has the daemon's
  access. Keep it outside directories the agent can write.
- Treat [program messages](programs.md#who-wrote-what) and manager records
  as agent-writable data. Do not rely on them for proof of approval.

### The tools and the desk

Docker publishes only the desk, by default on `127.0.0.1` with ports
starting at 8766. The loop can reach both the tools and the desk on its
own network.

The tools require no password. They check the configured host name
(`daemon` by default) and browser Origin. These checks help keep out
web pages. A program can supply the expected headers. On Linux, other
programs on the host may also reach container addresses directly. Keep
untrusted users and services off the host.

### Several cells on one server

Each cell gets a separate Docker bridge network. Even with this separation,
consider what each agent can reach.

- Host services listening beyond loopback, including SSH, may be reachable
  from containers even under gVisor. Restrict access from those networks.
- Private networks and cloud metadata services may be reachable through the
  host. Adam installs no firewall rules to block them. Check your host and
  provider configuration.
- Docker Desktop can expose host services through `host.docker.internal`,
  including other agents' desks. Use it for your own agents only.
- Docker's usual `runc` runtime shares the host kernel. Review
  [gVisor](cells.md#gvisor) and resource limits before hosting agents
  for different people. The daemon still uses Docker's default runtime.

## Your own machine

With the [native Python package](getting-started.md), Claude Code runs as
your user. Codex and streamed mode require a cell. Native Adam starts
Claude Code in `workspace/`, adds `wiki/` and passes settings directly
on the command line.

- File tools may read the agent home and edit the workspace and wiki.
  Claude Code's `dontAsk` mode denies other requests automatically.
  `--strict-mcp-config` excludes your own configured MCP servers.
- The shell requires Claude Code's sandbox. It can write the workspace
  and wiki and read the agent home. It cannot read the rest of your home
  directory. Outside that directory it can read what your user can read.
  Keep native state under your own home.
- By default the shell can contact other machines directly. In native
  mode, `[shell] network = false` disables shell networking. The browser
  retains its own network access.
- The manager hook runs as your user outside the sandbox. The launcher
  guards against loading a workspace package named `adam` and refuses
  a home with a conflicting `CLAUDE.md`.
- Other programs on your machine can contact the unauthenticated tools
  at `127.0.0.1:8765`. Other processes running as your user can read
  `~/.adam`, including profiles and the vault.

## The desk's links

Treat [request and watch links](person.md) like credentials. The desk
has no separate login. Use a private network or SSH tunnel and HTTPS
across untrusted networks. Keep links out of shared logs and chats.
The agent receives a separate request reference that cannot open the desk.
A watch link allows viewing only and stays valid until its key is rotated.
