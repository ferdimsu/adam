# Set up Adam

Use Bash on a Linux server or a Mac running Docker Desktop.
Run commands **on the machine that will host Adam** unless a step says
otherwise. If a coding agent helps, it should follow [AGENTS.md](AGENTS.md).
The operator handles sign-in, secrets and spending limits.

## 1. Check the host

Start with a machine you control. For one agent, allow about 4 CPUs, 8 GB
of RAM and 15 GB of free disk for the build. Review the [security model](docs/security.md)
before giving an agent access to real accounts. The loop can run commands
without approval and use the signed-in account's connectors.

```bash
git --version
python3 --version
docker info
```

You need Git, Python 3.11 or newer and access to a local Docker daemon.
On a fresh server, install Git and Python with your system package manager
and follow the Docker Engine instructions for
[Ubuntu](https://docs.docker.com/engine/install/ubuntu/) or
[Debian](https://docs.docker.com/engine/install/debian/).
The installer checks Python and Docker and leaves system packages alone.

**On Linux, work as root or as the user with uid 1000.** The containers
write as uid 1000, and `id -u` prints yours. From an account with any other
uid, use `sudo` for `./install.sh` and every `adam` command. Your agents
then live in `/srv/agents`. Changing a folder's owner by hand isn't enough,
because the host command writes there too. Docker Desktop on a Mac has no
such requirement.

## 2. Install once

```bash
git clone https://github.com/ferdimsu/adam
cd adam
./install.sh
./adam doctor
```

Keep the checkout. The installer links `adam` to it from `~/.local/bin`
or, as root, `/usr/local/bin`. If another `adam` is installed or the folder
is missing from `PATH`, use `./adam` from the checkout throughout this guide.
Keep using the same host user so Adam finds the same agents. The remaining
examples assume `adam` is on `PATH`.

## 3. Create and check an agent

```bash
adam create one
```

On a terminal, `create` asks about the loop, browser and optional proxy file.
Press Enter for Claude Code, Chromium and no proxies. It builds the images,
tests the browser, prints your [settings path](docs/home.md) and starts the
agent. Check the result.

```bash
adam status one
adam doctor one
```

Expect both `loop: running` and `daemon: running` in the status.
The doctor reads a local test page on a temporary browser profile. This
checks the browser independently of internet access, proxy logins and model sign-in.

### For scripts and coding agents

Choose **one** creation command in place of `adam create one`. Any option
skips the questions. Piped input also selects defaults for omitted options.

```bash
adam create one --defaults
adam create one --loop codex --port 8766
adam create one --loop codex --browser /opt/my-browser/chrome --proxies /srv/proxies.txt
```

Use a new name for each agent. Add `--no-start` to edit the instructions
before the first session, then run `adam start one`. Supply a
[compatible browser and proxy file](docs/browser.md) on the host before
creation. If the proxy import fails, fix the file and run
`adam proxy add one < /srv/proxies.txt` before starting.

## 4. Sign in and give it a task

**Operator only.** Run `adam attach one` on the host. In Claude Code,
enter `/login`. In Codex, choose **Sign in with Device Code**. Follow the
provider's instructions yourself. Give the agent a goal, a stopping
condition and any actions you want to reserve for yourself.

Press **Ctrl+B**, release, then press **D** to detach. Reattach any time
with the same command. A model sign-in is enough to start. Website
[accounts](docs/vault.md) and payment cards are optional.

## 5. Stay reachable

Run `adam requests one --follow` in another host terminal to see private
links when the agent needs help. Anyone with a link can answer or control
the shared tab while the request is open.

**On your laptop**, if Adam runs on a server, open an SSH tunnel and
leave it running. Replace `user@server` with your SSH destination. Use
the agent's `[handoff] port` in both places if it differs from 8766.

```bash
ssh -N -L 8766:127.0.0.1:8766 user@server
```

Open the link on your laptop. For local Docker, open it directly.
[The desk](docs/person.md) also supports notifications and a live view.

## Everyday commands

| Command | Effect |
|---|---|
| `adam status` | List managed agents, container states and versions. |
| `adam logs one --follow` | Follow daemon output. Keep it private because it can contain desk links. |
| `adam stop one` | Stop the agent and keep its files. |
| `adam start one` | Start a stopped agent with saved settings. |
| `adam restart one` | Check and apply settings. Starts a fresh conversation. |
| `adam update one` | Move a running agent to the checkout's version. Without a name, all running agents. |

After a restart, an update or a reboot, attach and send a message to
resume work. [What survives a restart](docs/manager.md#after-a-restart).

## Updating

A running agent keeps its version until you update or restart it. A
stopped one starts on the version in the checkout.
Choose a version in the checkout, then move one agent and watch it work
before you move the rest.

```bash
git pull --ff-only
adam status
adam update one
adam update
```

An update builds the new version and checks it while the agent still
runs. It then stops the agent, which ends its current turn, background
jobs and open requests for a person, and starts the new version. If that
does not come up, Adam starts the old containers again as they were and
prints the reason. If it cannot put changed settings back, as on a full
disk, it leaves the old containers stopped, as they would run on the newer
settings. `adam start one` tries again. `adam update` without a name stops
at the first agent that fails.

Sign-ins, browser profiles, the vault, the wiki and the workspace stay.
Your text in [`AGENTS.md`](docs/home.md#choose-a-role) stays too, while
Adam's part follows the version that starts. A version that cannot do
that yet, such as 0.1.0, may be left with the newer text when an update goes
back to it.

To return to an earlier release later, check it out with
`git checkout TAG` and update again. This works for releases that have
`adam update`, as long as they can read the vault and proxy files the
newer one wrote.

Old images stay on disk. List them with `docker images 'adam-*'` and
remove those you no longer need with `docker image rm`. Docker refuses
to remove an image that a container uses.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `adam create` is unknown | Run `./adam --help` in the checkout. The native Python command has different subcommands. |
| Name already exists | Check `adam status` and the [agents folder](docs/home.md). Existing manual deployments still use [cell.sh](docs/cells.md). |
| Browser check fails | Check the Linux executable, dependencies and display size. Keep the browser sandbox enabled. |
| Agent appears idle | Attach to check sign-in and the last turn. A running container can be waiting for input. |
| Desk link fails | Check the tunnel, the assigned port and whether the request expired. |
