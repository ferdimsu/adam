# Deploying Adam

This guide is written for a coding agent. A person told you something like
"Let's deploy https://github.com/ferdimsu/adam", and you are to set it up for
them. Read all of it before you run anything. If you are a person, it works
for you too; [`docs/getting-started.md`](docs/getting-started.md) is the
shorter read.

## What you are setting up

Adam gives an agent loop (Claude Code or Codex, unmodified) a browser, a
vault, a workspace and a way to call a person. On a server it runs as a
**cell**: two Docker containers on a private network of their own.

- `NAME-daemon`: the browser, the vault, and the desk, the page through
  which a person helps the agent.
- `NAME-loop`: the agent loop, in a terminal session a person can attach to.

A cell lives in one folder, `/srv/agents/NAME`. Everything is done with one
script, `deploy/cell/cell.sh`. You are done when both containers run, the
browser check passes, and the person knows the three things that are theirs
to do.

## What stays with the person

These are rules, not preferences. The agent you deploy will act in the
person's name and with their money, so the things that prove who they are
must pass through their hands only.

1. **The model account's sign-in.** The loop signs in on its own terminal:
   Claude Code with `/login`, Codex with "Sign in with Device Code" on its
   first screen. Give the person the command to open that terminal. Do not
   open it yourself, and do not ask them for a token, a code or a callback
   address.
2. **Every password, card number and other secret.** The vault's command
   asks for each value on the person's terminal and does not show it. Give
   them the command. Never ask them to tell you a secret, never put one in
   a command line, a file or your messages. On the server, stay out of
   `/srv/agents/NAME/state` (the vault, the proxies, the browser's logins)
   and `/srv/agents/NAME/loop` (the loop's sign-in). `/srv/agents/NAME/home`
   you may read, and its `adam.toml` you may edit.
3. **The card's spending limit.** A dedicated card with a limit is what
   bounds the damage an agent can do. Whether there is a card and what its
   limit is are the person's decisions. Recommend one; do not choose it.
4. **Proxies' passwords,** if they use proxies: they put the list in a file
   on the server themselves. You may pass that file to a command, and see
   that it is there and how many lines it has; do not print it. A proxy's
   address and login name are not secret, and `proxy list` shows them; its
   password is.

If the person offers you any of these anyway, say that you will not take
it, and give them the command instead.

## 1. Ask first

Ask these together, in one message. Use the default where they have no
preference.

| Question | Default |
|---|---|
| Which server, and how do you get in: the user to log in as (root, or one with `sudo`), and a key file or port if it needs one? | none: ask |
| Which loop: Claude Code or Codex? | Claude Code |
| What should the agent be called? One lowercase word. | `one` |
| Do they have proxies for the browser? If so, they put the list in a file on the server and tell you its path. | no |

A server is a fresh Linux machine. Ubuntu 24.04 and Debian 13 are what this
guide is written for. 4 processors and 8 GB of memory are enough for one
agent. Docker, the two images and the build's cache want 15 GB of free disk.
For a smaller machine, tell the person it is below this, and go on only if
they want to.

If you are not on the server yourself, you reach it over SSH with a key:
`ssh -o BatchMode=yes USER@HOST true` must succeed without asking anything.
If it does not, ask the person to set up key access. Never ask for the
server's password.

If the person has no server and wants to try Adam on their own machine
first, that is a different path without containers:
`docs/getting-started.md`, "On your own machine". Stop here and follow that.

## 2. Check the server

Every command from here on runs on the server, as root. If you log in as
another user, put `sudo` in front of each command, and `sudo bash FILE` for
a block you copied over; the same goes for reading the build's log, and for
every command in your hand-over (`ssh -t USER@SERVER sudo /opt/adam/…`).

If you come in over SSH, do not paste the blocks into `ssh HOST '…'`: their
`$1`, quotes and angle brackets do not survive a second shell. Write each
block to a file, copy it over (to a folder such as `adam-deploy` in your
home folder there), and run it with `bash FILE </dev/null`. Put `set -e` at
the top of each, so that a line that fails stops the rest; only the block of
checks below goes without it, since its lines find nothing on a fresh server. Do not pipe a script into `ssh HOST
bash -s` either: a command inside it may read the rest of the script as its
own input. Leave the files there, and name the folder in your hand-over.

```bash
. /etc/os-release && echo "$PRETTY_NAME"; uname -m; nproc; free -g | sed -n 2p; df -h / | tail -1
command -v docker && docker info --format '{{.ServerVersion}}' && docker ps --all
ls -d /opt/adam /srv/agents/NAME 2>/dev/null
ss -ltnH | awk '{print $4}' | grep -E ':(8765|8766)$'
```

Go on if it is a Debian or Ubuntu release, `x86_64` or `aarch64`, with
15 GB free, and nothing of Adam's is there: no Docker, or one whose `docker
ps --all` lists no container, and the last two lines print nothing (no
folder of Adam's, nothing on the two ports). Otherwise the
server is not fresh: tell the person what you found and ask before you
change anything.

## 3. Install Docker, if it is missing

From Docker's own package repository, with its key checked against the
fingerprint Docker publishes. On Ubuntu:

```bash
export DEBIAN_FRONTEND=noninteractive
apt-get update -q && apt-get install -y -q ca-certificates curl gnupg git
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
found="$(gpg --show-keys --with-colons /etc/apt/keyrings/docker.asc | awk -F: '$1=="fpr"{print $10; exit}')"
[ "$found" = 9DC858229FC7DD38854AE2D88D81803C0EBFCD88 ] || { echo "Docker's key has another fingerprint: $found"; exit 1; }
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" > /etc/apt/sources.list.d/docker.list
apt-get update -q && apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin
docker run --rm hello-world
```

It runs for about a minute. Over SSH, start it the way step 4 starts the
build if your connection may cut a long command off.

On Debian, the same with `debian` in place of `ubuntu` in both addresses.
On anything else, follow Docker's own installation page for that system.

**Check:** `docker run --rm hello-world` prints "Hello from Docker!".

## 4. Get Adam and build its images

```bash
command -v git >/dev/null || apt-get install -y git
git clone https://github.com/ferdimsu/adam /opt/adam
```

If the address asks for a name or a password, stop: put no token on the
server, and tell the person.

The build takes a few minutes and fetches
Debian packages, Chromium, Node.js, Claude Code and Codex. Start it with
`deploy/cell/cell.sh build`, detached, so that neither your connection nor your own limit on how long a
command may run cuts it off:

```bash
cd /opt/adam
nohup sh -c 'deploy/cell/cell.sh build; echo "EXIT=$?"' > /var/log/adam-build.log 2>&1 &
```

Then look every minute or so, with a command that returns at once, until
the last line starts with `EXIT=`:

```bash
tail -n 2 /var/log/adam-build.log
```

Without an `EXIT=` line after 15 minutes, read more of the log's end before
you do anything else.

**Check:** the log ends with `EXIT=0`, and this prints two lines:

```bash
docker images --format '{{.Repository}}:{{.Tag}}' | grep -E '^adam-(daemon|loop):'
```

## 5. Make the cell and start it

With `NAME` the agent's name:

```bash
cd /opt/adam
deploy/cell/cell.sh adam --cell /srv/agents/NAME init --contained
deploy/cell/cell.sh up --cell /srv/agents/NAME --name NAME
```

For Codex, add `--loop codex` to `up`.

The folder must not be under `/root`: the containers run as uid 1000, which
cannot enter it. `cell.sh` refuses and says so.

`/srv/agents` need not exist beforehand. `init` lists the six files it
created. `up` checks the home and the folders before it starts anything, and
says what to change if a check fails: do what it says rather than working
around it.

**Check:** `up` ends with `Created the network NAME.`, `Started
NAME-daemon.`, `Started NAME-loop.` and
two lines on how to attach and where the links are. Before that it says
which runtime the loop's container gets. With `runc` it adds that the loop
shares the machine's kernel: that is right for one person's own agent, and
nothing to act on. Pass the sentence on in your hand-over.

## 6. Verify

Wait 20 seconds after `up`, then run all four. Each has one right answer.

**1. Both containers run.**

```bash
cd /opt/adam
deploy/cell/cell.sh status --name NAME
docker inspect --format '{{.Name}} restarts={{.RestartCount}}' NAME-daemon NAME-loop
```

Both `NAME-loop` and `NAME-daemon` are `Up`, the daemon's port reads
`127.0.0.1:8766->8766/tcp`, then come `network NAME: present`, the daemon's
image, the loop's runtime, and last `session agent: claude` (or `codex`).
Both restart counts are 0 (`docker inspect` writes the names with a slash
in front).

**2. The browser works.**

```bash
docker exec NAME-daemon adam check --home /srv/agents/NAME/home 'data:text/html,<title>ok</title><h1>the browser works</h1>'
```

It prints JSON with `"completed": true` and, near its end, `"title": "ok"`.
That is the browser, its display and its sandbox, working in the container.
The same command without the address at its end loads `https://example.com/`
from the server's own address and ends with `"title": "Example Domain"`:
the browser reaches the internet. That check does not go through the proxies of step 7.

**3. The loop waits for its sign-in.**

```bash
docker exec NAME-loop tmux capture-pane -p -t agent | grep -v '^[[:space:]]*$' | tail -n 8
```

The loop's screen, without its empty lines. Before the person has signed
in, Claude Code shows `Not logged in · run /login`, and Codex its sign-in
choices. Either is right at this point. "waiting … for the daemon" means it
is still starting: look again in a few seconds. A shell prompt with an exit
status means the loop ended: read what it printed above the prompt.

Claude Code's screen also says `bypass permissions on`. That is how a cell
starts it: there the container is what limits the agent, not the loop's own
prompts. Codex is started the same way and shows nothing of it on its
sign-in screen. Once signed in, either loop shows its prompt, waiting for a
message, in place of the sign-in.

**4. Nothing is open to the outside.**

```bash
ss -ltnH | awk '{print $4}' | grep -E ':(8765|8766)$'
```

Only `127.0.0.1:8766`. The desk is not on a public address, and the tools'
port is not published at all.

If the two containers are up but something else is wrong,
`deploy/cell/cell.sh links --name NAME` shows the daemon's output. Its
warning that the tools and the desk listen on `0.0.0.0` is about the inside
of the container; what the server publishes is what `ss` just showed.

The guide sets up no firewall, and the cell needs none to be closed from
outside. After a reboot Docker starts both containers again by itself; you
need not reboot to prove it.

## 7. Optional parts

Only what the person asked for.

**Proxies.** The person puts their list in a file on the server, one proxy a
line, as `http://user:password@host:port` or `host:port:user:password`. Then,
before or after `up` (the daemon reads the pool each time it needs it):

```bash
deploy/cell/cell.sh adam --cell /srv/agents/NAME proxy add < /path/to/their/file
deploy/cell/cell.sh adam --cell /srv/agents/NAME proxy list
```

`add` prints a line for each, `added p1: http://HOST:PORT as USER`, and
neither it nor `list` shows a password. Each browser profile takes one
proxy the first time it is used and keeps it, so that its accounts are
always seen from the same address. That makes the number of proxies the
number of profiles the agent can have: a profile that finds none free is
refused.

Nothing here tests a proxy's login. What you can see is whether each
address answers from the server, for every `HOST` and `PORT` that `list`
shows:

```bash
timeout 5 bash -c '</dev/tcp/HOST/PORT' && echo reachable || echo "no answer"
```

Tell the person about any that does not answer: a browser profile bound to
it loads nothing. `proxy remove NAME` takes a free one out of the pool. Tell
them to delete their file once the list is settled.

**More than one agent.** Each needs its own name, its own folder, and its
own desk port: after `init --contained`, change `port` under `[handoff]` in
`/srv/agents/NAME/home/adam.toml` (8767, 8768, and so on) before `up`.

**A browser of their own.** Adam builds on any image that has a
Chromium-family browser: `docs/browser.md`, "A browser of your own".

**gVisor.** For agents of different people on one server. Once `docker info`
lists the runtime `runsc`, `up` uses it for the loop's container by itself:
`docs/cells.md`, "gVisor".

## 8. Hand over

Tell the person, in one message, what you set up and what is theirs now.
Fill in the name, and write `ssh USER@SERVER` the way it works for them: if
you needed a key file, a port or another program to get in, so do they. You
may run the third command's `requests` once without `--follow` to see that
it answers (`No request for a person is open.`); the first two are the
person's alone. For Codex, the first item reads: on its first screen choose
"Sign in with Device Code" (the first choice ends on a page inside the
container, which the person's browser does not reach)
and follow what it says.

> Adam is running on SERVER as the agent NAME. Three things are yours:
>
> **1. Sign it in.** Open its terminal, type `/login`, and follow what it
> says. `Ctrl+B`, then `D`, leaves the terminal with the agent running.
>
> ```
> ssh -t USER@SERVER /opt/adam/deploy/cell/cell.sh attach --name NAME
> ```
>
> Then tell it, in that terminal, what its business is.
>
> **2. Give it what it may use.** Each command asks for the secret and does
> not show it. These two are examples, an account and a card: put in your
> own names and sites. For the card I recommend a dedicated one with a
> spending limit; whether, and how high, is yours to decide.
>
> ```
> ssh -t USER@SERVER /opt/adam/deploy/cell/cell.sh adam --cell /srv/agents/NAME account set github --login YOU --site github.com --secret password
> ssh -t USER@SERVER /opt/adam/deploy/cell/cell.sh adam --cell /srv/agents/NAME account set card --site stripe.com --secret number --secret expiry --secret cvc
> ```
>
> **3. Be reachable.** When the agent needs you, it makes a link. Keep this
> open to see the links, and the tunnel so that they work in your browser:
>
> ```
> ssh -t -L 8766:127.0.0.1:8766 USER@SERVER /opt/adam/deploy/cell/cell.sh adam --cell /srv/agents/NAME requests --follow
> ```

Add what applies: the proxies you loaded, a second agent's name and port,
the build's log (`/var/log/adam-build.log`), anything a check showed that
they should know. Say plainly what you did not do or could not verify. `docs/getting-started.md` has the other ways to
reach the desk (a private network address, a reverse proxy, a command that
sends the links).

After the person has signed in, you can check that the loop is past its
sign-in with the `capture-pane` command from step 6. Do not type into that
session.

## When something fails

| What you see | What it means |
|---|---|
| `cell.sh: the cell lies under /root …` | Put the cell under `/srv/agents`. |
| `… cannot be written by the … container's user` (from `cell.sh` or `preflight`) | The folder was made by another user. `chown -R 1000:1000` it on the server: `/home/adam` in the message is `/srv/agents/NAME/loop` there, `/home/adam/.adam` is `/srv/agents/NAME/state`, other paths are the same. |
| `cell.sh: the container … runs already` | A cell of that name is up. `down --name NAME` first, or give the new cell another `--name`. |
| Docker says a port `is already allocated` | Another cell or program has the desk's port. Give this cell its own `[handoff] port` in its `adam.toml`. |
| The loop's screen shows a shell prompt and an exit status | The loop ended. Its message is above the prompt; `adam-loop` in that session starts it again. |
| The browser check fails with a sandbox or namespace error | The server restricts user namespaces beyond what the cell's system-call filter allows for. Tell the person; do not switch the browser's sandbox off. |
| A build step cannot reach the network | Try the build again once. If it fails the same way, tell the person which address it could not reach. |

When a step fails in a way this table does not cover, stop and tell the
person what you ran and what it printed. Do not loosen a check, publish a
port, or run the containers as root to get past it.

## Later

- **Update:** `cd /opt/adam && git pull && deploy/cell/cell.sh build`, then
  `deploy/cell/cell.sh down --name NAME` and `deploy/cell/cell.sh up --cell
  /srv/agents/NAME --name NAME` with the options of the first `up` (`--loop
  codex` for a Codex cell: the folder does not remember the loop). The
  folder, with the sign-in, the vault and the agent's memory, stays.
- **Stop:** `deploy/cell/cell.sh down --name NAME`. The folder stays.
- **Remove for good:** `down`, then delete `/srv/agents/NAME`. That deletes
  the vault and the agent's memory. Only on the person's word.
