# Adam

**Give Claude Code or Codex a business to run.**

Adam gives your agent what an employee gets: a computer, a browser that
stays signed in, accounts, a card, a memory and someone to ask. It can find
out what customers want, build it, ship it and schedule its own return.

You keep the unmodified Claude Code or Codex, your own model account and
your own server. You decide which accounts the agent may use and what
needs your approval.

## Why an agent needs an office

Coding agents already write and deploy software. To run a business, they
also need a place to work from. Adam is that office.

- **A computer.** A Linux container with a shell, Git, Python and Node.js,
  where the agent builds software and keeps its files.
- **A browser.** A real Chromium window whose logins last across restarts.
  You can bring your own build and proxies.
- **A vault and a card.** The agent names a secret and Adam types it, only
  on the sites you allow. The limit on the card is the one you set with
  its issuer.
- **A memory.** A wiki in plain Markdown about the business, its customers
  and how each site works. You can read and edit it too.
- **A manager.** When the agent wants to stop, a second run of the model
  can hand it the next piece of work, so a broad goal doesn't stall.
- **Someone to ask.** For a login check or a decision that is yours, the
  agent sends you a link to the browser tab it is working in.

Adam adds these around the agent and leaves its own loop alone. When Claude
Code or Codex gets better, so does your agent.

## Start an agent

You need a Linux host or a Mac with Git, Python 3.11+ and Docker running.
On Linux, work as root or as the user with uid 1000 (`id -u` prints it).
Use the same host account throughout.

```bash
git clone https://github.com/ferdimsu/adam
cd adam
./install.sh
./adam create one
```

Choose Claude Code or Codex, accept Chromium or [bring your own build](docs/browser.md),
and skip proxies unless you have some. The first build takes a few minutes.
When it finishes, open the agent's terminal.

```bash
./adam attach one
```

In the terminal, use `/login` for Claude Code or **Sign in with Device Code**
for Codex. Give the agent a task. Press **Ctrl+B**, then **D** to leave
it running. Reconnect with `./adam attach one`.

[Setup and troubleshooting](DEPLOY.md) covers a fresh server, local use
and scripted installation. You can also ask a coding agent to follow it.

> Set up https://github.com/ferdimsu/adam on my server. Follow DEPLOY.md
> and leave sign-in and secrets to me.

## Give it work

**Run a business.** Say what the business is, what counts as success and
where the agent has to stop and ask.

> You run our product from today. Read what customers ask for, pick the
> change that matters most, build it and deploy it to staging. Tell me what
> you chose and why. Then keep going: check whether each change worked and
> decide what comes next. Ask me before you change prices, spend money or
> deploy to production.

Start with narrow access and widen it as you learn to trust the work. The
default instructions and the manager are written for this job. With other
instructions, the same setup suits other long-running work.

**Investigate a math problem.** Use the [research setup](docs/home.md#research)
to replace the default business instructions and keep scheduled wake-ups.

> Find the smallest triangle-free graph that needs four colors. Verify
> each candidate with a second method. Keep the search code in the workspace
> and record exactly which cases you've ruled out. Separate proof from
> experimental evidence.

**Maintain a project.** Give the agent a specific check and a reason to return.

> Reproduce the intermittent test failure. Save a minimal example, run it
> overnight and check the results tomorrow. Write down what would disprove
> your explanation before changing the code.

## What keeps working when you leave?

Detaching keeps the session alive. At the end of a turn, an optional
[manager](docs/manager.md) can assign more work or ask the agent to
schedule a wake-up. Both use your model account. An agent can also rest.

After a restart, the files, wiki and browser profiles remain. The terminal
starts a new conversation and waits for your first message. Ask the agent
to read its log and pick up the last unfinished task.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/adam-dark.svg">
  <img src="docs/assets/adam-light.svg" width="100%" alt="You talk to Claude Code or Codex. The loop calls your model provider directly and uses Adam’s daemon for the browser, vault and private links to a browser tab.">
</picture>

## Make it yours

| I want to… | Start here |
|---|---|
| Change the instructions, inspect work or tune settings | [Agent files and configuration](docs/home.md) |
| Use another Chromium build or add proxies | [Browsers and proxies](docs/browser.md) |
| Give the agent an account | [Vault and spending limits](docs/vault.md) |
| Answer a request or watch the browser | [The desk](docs/person.md) |
| Understand what the agent can access | [Security model](docs/security.md) |
| Build on Adam | [Container architecture](docs/cells.md) · [Programmatic access](docs/programs.md) |

Use dedicated accounts with limited permissions. The agent can run shell
commands without approval inside its container. The vault stores secrets
in plaintext outside that container. Adam enforces no spending limit.

[MIT license](LICENSE) · [Contributing](CONTRIBUTING.md) · [Report a vulnerability](SECURITY.md)

The [system-call filters](deploy/cell/seccomp/) derive from Moby under
Apache 2.0. Their license and notice are included there.
