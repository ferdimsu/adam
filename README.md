# Adam

**Run Claude Code or Codex around the clock on your own server.**

Adam is an open-source setup for long-running agents. Give yours a
workspace for code and files, a wiki for what it learns and a browser
that keeps its logins. It can schedule its next turn or hand you a
browser tab when it needs help.

You use the unmodified Claude Code or Codex terminal and your own model
account. Adam runs on Docker. You can read the agent's notes, change its
instructions and choose which accounts it may use.

## Start an agent

On a Linux host or a Mac with Git, Python 3.11+ and Docker running,
use the same host account throughout.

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

**Run a business.** Start with a task you can check before granting more access.

> Review the last week of support requests. Group them by problem, reproduce
> the most common one and draft a fix. Save the evidence in the wiki. Leave
> replies and deployment to me.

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
