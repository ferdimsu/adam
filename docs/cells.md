# Container architecture

For installation and everyday use, follow [Set up Adam](../DEPLOY.md).
This reference is for contributors and operators who use
[`cell.sh`](../deploy/cell/cell.sh) directly.

A **cell** is one agent's folder, two containers and a private Docker
network. The host command in [deploy/agents.py](../deploy/agents.py)
manages cells by name. Existing deployments created directly with
`cell.sh` stay under manual management. Use one interface per agent.

## What runs where

- **NAME-loop** runs Claude Code or Codex in a tmux session named `agent`.
  It calls the provider directly and connects to the daemon's MCP tools
  at `http://daemon:8765/mcp`.
- **NAME-daemon** runs Adam, the browser, display, vault and desk. Docker
  publishes only the desk, on the host's loopback interface by default.
- Each container runs as uid 1000. The loop can run shell commands without
  permission prompts. Read the [security model](security.md) for what it
  can reach, including other services on the host.

| Host folder | Daemon | Loop |
|---|---|---|
| `DIR/home` | Read and write | Read only except `wiki/` and `workspace/` |
| `DIR/state` | Mounted at `/home/adam/.adam` | No mount |
| `DIR/loop` | No mount | Mounted at `/home/adam` |

Both containers see the home at its absolute host path. Keep it outside
`/root`, which uid 1000 cannot traverse, and temporary directories, where
Claude Code may ignore project instructions. When run as root, `cell.sh`
gives new writable folders to uid 1000. Existing ownership stays unchanged.

Managed deployments keep [operator settings](home.md) in `DIR/adam.toml`.
The host command checks the `adam.folder` labels on existing containers
and generates `DIR/home/adam.toml` on start. A manually created cell reads
its home settings directly.

## Manual deployments

Run from the checkout. Use a dedicated folder and a unique name. In these
examples `manual` is separate from agents managed by the host CLI.

The examples assume **root on a Linux server**. As a regular user (uid 1000
on Linux, any user on a Mac), choose a folder in your home folder instead,
such as `dir="$HOME/adam-cells/manual"`, and use it wherever these guides
say `/srv/agents/manual`.

```bash
cell=deploy/cell/cell.sh
dir=/srv/agents/manual
"$cell" build
"$cell" adam --cell "$dir" init --contained
"$cell" check --cell "$dir"
"$cell" up --cell "$dir" --name manual
"$cell" attach --name manual
```

For Codex, add `--loop codex` to each manual `up`. For another agent on
the same host, change `[handoff] port` in its home settings before `up`.

| Command | Behavior |
|---|---|
| `build` / `built` | Build both images / check that both are present. |
| `adam --cell DIR …` | Run the Python CLI against the home and state without starting a display. |
| `check --cell DIR` | Validate settings with temporary writable folders and read a data page in a disposable browser. |
| `up --cell DIR --name NAME` | Check mounts, settings, images and network, then start the daemon and loop. |
| `status --name NAME` | Inspect the containers, network, image, runtime and terminal session. |
| `links --name NAME --follow` | Follow private daemon logs and desk links. |
| `ready --name NAME` | Wait until the loop runs and reaches the daemon, or fail with their last output. |
| `down --name NAME` | Stop the loop before the daemon, remove containers and network, keep the folder. |
| `images` | Print the names of this checkout's two images. |

`up --dry-run` runs checks in temporary containers and prints the commands.
It can create missing state and loop folders. With `--settings FILE`, it
checks proposed settings even while the agent runs. Treat the output as
sensitive if you supply private environment variables or mounts.

### Updating a cell

Build the new version, set the running containers aside, and start new ones
in their place. `init --instructions` brings Adam's part of `AGENTS.md` up
to date. Repeat the options of your last `up`.

```bash
"$cell" build &&
"$cell" down --keep --name manual &&
"$cell" adam --cell "$dir" init --instructions &&
"$cell" up --cell "$dir" --name manual &&
"$cell" ready --name manual
```

If the cell has a `daemon-image` file, write the new daemon image's name
there before `init`. Otherwise the cell keeps its old daemon. Put the old
name back if you return to the old containers.

If all of that succeeds, run `"$cell" forget --name manual` to remove the old
containers. If that fails, keep the new cell and run `forget` again. If a
step from `down --keep` to `ready` fails, go back. Remove the new containers
and bring back the old ones, still stopped:

```bash
"$cell" restore --stopped --name manual
```

Put back the old `daemon-image` and settings if you changed them. Then
bring back the old version's part of `AGENTS.md` and start the old
containers on their old images:

```bash
"$cell" adam --cell "$dir" init --instructions &&
"$cell" restore --name manual &&
"$cell" ready --name manual
```

Leave out the first of these commands when you go back to a version that
does not know it, such as 0.1.0. Adam's part of `AGENTS.md` may then stay
the newer version's.

If `down --keep` says that containers are set aside already, an earlier
update was left open. If the cell works, run `forget` and start over.
Otherwise go back as above.

### Signing the loop in

Attach and use `/login` in Claude Code or **Sign in with Device Code** in
Codex. Both save credentials in `DIR/loop`. For the effect of environment
credentials on the manager, see [security](security.md#who-can-read-what).

The loop waits up to three minutes for the daemon. Both containers use
`unless-stopped`. After a reboot, [resume the session](manager.md#after-a-restart).
For a program controlling Claude Code, see [streamed mode](programs.md).

## Images

The [loop image](../deploy/cell/loop.Dockerfile) pins both model clients
in its build arguments. Both images are named after Adam's version and a
hash of the files they are built from, such as `adam-loop:0.1.0-3f9a2c1b4d5e`,
so a new version never replaces the images an older cell runs on. Names
you choose yourself need a new tag for each version. The
[daemon image](../deploy/cell/daemon.Dockerfile) runs Debian Chromium on
Xvfb with Openbox. Its entrypoint uses tini to signal the daemon first.
The daemon has up to 60 seconds to close browsers before shutdown.

For manual builds, `ADAM_BASE_IMAGE` selects a [browser base](browser.md#custom-base-images).
`ADAM_DAEMON_PLATFORM` selects the daemon platform. `ADAM_IMAGE` and
`ADAM_LOOP_IMAGE` set the output names. The first line of `DIR/daemon-image`
overrides the daemon image for a manual cell. For managed agents, use
`adam browser set` instead.

## Daemon options

Advanced operators can put extra Docker arguments in `DIR/daemon-options`.
Each line is one literal argument. Empty lines and lines beginning with
`#` are ignored. For example, to limit the daemon's memory and set the
stock display size, use the following file.

```text
--memory=8g
--env
ADAM_SCREEN=2560x1440x24
```

Treat this file like a privileged script. Keep it outside the agent home
and ensure only the operator can edit it. Preflight sees environment
variables and mounts. The browser check filters out options for persistent
containers such as names, networking and restart policies.

The daemon gets 2 GB of shared memory and a [seccomp filter](../deploy/cell/seccomp/README.md)
that allows Chromium's namespace sandbox. For a different filter, pass
`--seccomp FILE` to manual `check` and `up`. A managed agent saves this
in `[agent] seccomp`.

## Several cells on one server

By default there is no memory cap. A daemon memory limit leaves the loop
unlimited. Manual `up --cpuset 0-3` restricts both containers to the
specified CPUs. Each cell has a separate bridge network. Review
[host and network access](security.md#several-cells-on-one-server)
before sharing infrastructure.

## gVisor

When Docker lists `runsc`, Adam uses it for the loop. Otherwise the loop
uses Docker's default runtime and typically shares the host kernel. Manual
`up --runtime` selects a runtime. The daemon keeps Docker's default.

Under gVisor, Adam assigns fixed addresses to the daemon and loop so
either can start first after a reboot. The loop gets a host entry for
the daemon and a read-only `DIR/resolv.conf` with up to three IPv4
resolvers from the host. If none are reachable, supply them to manual
`up` with `--dns 1.1.1.1,9.9.9.9`. Other runtimes use Docker's resolver.
