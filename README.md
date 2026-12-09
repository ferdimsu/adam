# Adam

**Give Claude Code or Codex a browser, a vault and a card, and let it run a business.**

Adam is a harness for always-on agents. It brings no agent loop of its own:
it runs the unmodified Claude Code or Codex you already use, on your own
server, signed in with your own account. What it adds is what such an agent
needs to operate a business instead of a repository: a workspace of its own
to build in, a wiki it keeps as its memory, a real browser whose logins last,
a vault for passwords and a card, a way to call you when only a person will
do, and a manager that keeps it from sitting idle.

MIT licensed, on one Linux server with Docker. Unlike a hosted agent, the
harness is yours: the browser, the proxies, the agent's instructions and the
code itself are all open to change. It runs on stock Chromium out of the box,
and on any Chromium-family browser and proxies you supply.

## Why

Coding agents got good at long, open-ended work, and every model release
makes them better at it. An agent that can write and deploy software can also
set up a shop, answer its customers and fix what breaks at three in the
morning.

The first signs are there. In Andon Labs'
[Make Me a Million-Bench](https://andonlabs.com/evals/mmm-bench), models got
$1,000 and three days to come up with a business, build it and sell to real
customers, with no human help, and Claude Fable 5.2 made eleven sales. None
of the businesses turned a profit in that time, but every model release gets
further at this kind of work. Adam bets on that curve: it leaves the model in
the harness it already works best in, its own coding loop, and adds what a
business needs around it.

What an agent lacks for that is not intelligence. It lacks an office: accounts, a
browser that stays logged in, money it may spend within a limit, a memory
that outlives the conversation, and someone to ask. Adam is that office, and
nothing more. It is less a piece of software than a recipe: the provider's
own loop, a real browser and a few rules, put together so that they run a
business. Every improvement to Claude Code or Codex reaches your agent when
you update the loop: there is nothing of Adam's to port.

## Start

**Let your coding agent do it.** Tell the agent you already work with:

> Let's deploy https://github.com/ferdimsu/adam

It follows [`DEPLOY.md`](DEPLOY.md), asks you which server and which loop,
sets everything up and checks each step. It runs commands as root on your
server, so read the guide first if you want to know which. Three things stay
with you: signing
in to your model account, typing passwords and card details (your proxies'
passwords included, if you use proxies), and choosing the card's limit.

**Or by hand,** on a fresh Linux server with Docker, as root:

```bash
git clone https://github.com/ferdimsu/adam && cd adam
deploy/cell/cell.sh build                                         # two images, a few minutes
deploy/cell/cell.sh adam --cell /srv/agents/one init --contained  # the agent's home
deploy/cell/cell.sh up --cell /srv/agents/one --name one          # start it
deploy/cell/cell.sh attach --name one                             # its terminal
```

Sign in on the loop's own first screen, then tell the agent what its
business is. `Ctrl+B`, then `D`, leaves it running. Codex instead of Claude
Code: `--loop codex` on `up`.

Give it an account and a card, and see when it needs you:

```bash
deploy/cell/cell.sh adam --cell /srv/agents/one account set github --login my-agent --site github.com --secret password
deploy/cell/cell.sh adam --cell /srv/agents/one account set card --site stripe.com --secret number --secret expiry --secret cvc
deploy/cell/cell.sh adam --cell /srv/agents/one requests --follow
```

**Or try it on your own machine first,** with the Chrome you have and no
containers:

```bash
uv tool install .                # in the cloned repository; puts `adam` on your PATH
adam init ~/agents/one
adam serve --home ~/agents/one   # terminal 1
adam run --home ~/agents/one     # terminal 2
```

[`docs/getting-started.md`](docs/getting-started.md) walks through both, and
through talking to the agent and reaching its desk.

## What is in it

- **Your loop, unmodified.** Claude Code or Codex as published, started with
  Adam's tools, instructions and settings, and one hook.
- **A workspace of its own.** The agent is a coding agent first. In a cell it
  has a Linux container of its own with a shell, git, Python and Node, where it
  writes scripts, builds and deploys software, and keeps its working files.
- **A wiki for a memory.** Every session starts knowing nothing, so the agent
  keeps an LLM wiki: plain Markdown pages with an index, a log and the sources
  it read, written once and kept current. What it learned about your
  business, your customers and each site's quirks is there after every
  restart, and you can read it too.
- **A browser of its own.** A real Chromium window the agent works through
  tools, with input at a person's pace. Each profile keeps its logins across
  restarts.
- **A vault.** The agent names a secret and Adam types it, only into pages of
  that account's own sites. The agent works with the name and does not need
  the value. It can also make accounts of its own for sites it signs up to.
  The vault is a file outside the agent's reach; it is not encrypted.
- **A card.** An account like any other, typed only on the payment sites you
  name. For a payment provider that means every shop that uses its form, and
  a screenshot or a short value such as the CVC can still reach the model:
  use a card with a limit.
- **A call for a person.** A link to one browser tab, on your own device,
  for the steps only you can do. The page behind the link is the desk.
- **A manager.** A second run of the model that hands the agent its next
  piece of work when it would otherwise stop.
- **Wake-ups.** The agent comes back by itself at a time it set, and under
  Claude Code also when background work of its own ends.
- **A cell.** Daemon and loop each in a container. The agent can write to its
  wiki, its workspace and its own user's folder. The vault, the browser's
  profiles and its own instructions are out of its reach.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/adam-dark.svg">
  <img src="docs/assets/adam-light.svg" width="100%" alt="You talk to the loop, which is Claude Code or Codex, unmodified. The loop reaches the daemon's tools, which drive the browser and the vault. Model calls go from the loop straight to the provider. The desk sends you a link when the agent needs a person.">
</picture>

Model calls go from the loop straight to the provider. Adam is not in
between, and the sign-in is the loop's own.

## Your own browser and proxies

Out of the box a cell runs Debian's Chromium from your server's own address.
That is enough for your own tools and for many sites. But a server's address
is a datacenter's, and plenty of sites treat such an address badly: logins
are refused, checks pile up, and sometimes not even a search engine answers.
An agent that works on the web all day needs a good network as much as a
good browser. Adam takes both from you.

```bash
ADAM_BASE_IMAGE=my-browser:1 deploy/cell/cell.sh build            # any Chromium-family image
echo adam-daemon:my-browser-1 > /srv/agents/one/daemon-image     # this agent runs on it
deploy/cell/cell.sh adam --cell /srv/agents/one proxy add < proxies.txt
```

Each browser profile takes one free proxy the first time it is used and keeps
it, so its logins keep coming from one address. What a browser image
has to offer is in [`docs/browser.md`](docs/browser.md).

## The manager

Left alone with a broad goal, an agent stalls. We measured it on our own
first agent: over three days it woke itself 54 times, on the hour, and the
typical wake-up lasted twelve seconds: restart the timer, back to sleep, no
look at the business. [Vending-Bench](https://arxiv.org/abs/2502.15840)
(Backlund and Petersson, 2025), which has models run a simulated vending
business over long runs, reports the same: on average every model it tested
eventually stagnated.

A reminder on a timer was not enough: that agent had one. What changed it
is a rule outside the agent, where the loop decides to stop. A fresh run of
the model reads the agent's home and its recent work and answers with the
next piece of work, or lets it rest; and an agent that would stop with
nothing set to wake it is sent back once to set that first. It is paced
against busywork (asked at most every two hours, six assignments a day),
every decision is written to a file, and `enabled = false` turns it off. More in [`docs/manager.md`](docs/manager.md).

## What you need

- A Linux server with Docker. 4 processors and 8 GB of memory are enough for
  one agent; a build wants 15 GB of free disk.
- A Claude Code or Codex sign-in, by subscription or API key. The agent's
  and the manager's use counts against it, under your provider's terms.
- For anything that costs money: a card with a spending limit.
- If you want them: a Chromium-family browser image of your own, and proxies.

## Status and documents

Early.

| To | Read |
|---|---|
| start, on your machine or a server | [`docs/getting-started.md`](docs/getting-started.md) |
| deploy, yourself or through an agent | [`DEPLOY.md`](DEPLOY.md) |
| run several agents, or use gVisor | [`docs/cells.md`](docs/cells.md) |
| read the agent's wiki and see its workspace | [`docs/home.md`](docs/home.md) |
| manage accounts, secrets and the card | [`docs/vault.md`](docs/vault.md) |
| answer the agent's requests, watch its browser | [`docs/person.md`](docs/person.md) |
| bring your own browser, add profiles and proxies | [`docs/browser.md`](docs/browser.md) |
| pace the manager, or turn it off | [`docs/manager.md`](docs/manager.md) |
| build a program on top of the agent | [`docs/programs.md`](docs/programs.md) |
| know who can read and reach what | [`docs/security.md`](docs/security.md) |

Issues and pull requests are welcome: see
[`CONTRIBUTING.md`](CONTRIBUTING.md). A security problem goes through
[`SECURITY.md`](SECURITY.md).

## License

MIT: see [`LICENSE`](LICENSE). Two files are not Adam's: the system-call
filters in [`deploy/cell/seccomp/`](deploy/cell/seccomp/) come from the Moby
project under the Apache License 2.0, with its license and notice beside
them.
