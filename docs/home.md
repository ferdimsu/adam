# Agent files and configuration

`adam create one` prints the path to **your** `adam.toml`. Its parent is
the agent folder, called `DIR` below. Run `adam doctor` to see the folder
that holds all your agents.

| Host user | Default folder for `one` |
|---|---|
| Regular user | `~/.local/share/adam/agents/one` |
| Root | `/srv/agents/one` |

Set `ADAM_AGENTS_DIR` to use another parent for all commands. Keep it
outside `/root` and temporary directories. Choose a unique name of 1–42
lowercase letters, digits or internal hyphens.

## Where to make changes

| Path inside DIR | Purpose |
|---|---|
| `adam.toml` | Edit the loop, browser, desk and manager settings here. |
| `home/AGENTS.md` | Edit the agent's role, responsibilities and constraints. |
| `home/adam.toml` | Adam generates this copy for the agent. Edits are overwritten. |
| `home/wiki/` | Read `index.md` for topics and `log.md` for recent progress. |
| `home/workspace/` | The agent's working directory, including browser downloads in `downloads/`. |
| `state/` | Private browser profiles, vault, proxy pool and request records. |
| `loop/` | The loop user's files, including its sign-in and manager history. |

Keep secrets out of both TOML files, instructions and working files.
Use the [vault](vault.md). The loop can write to the wiki, workspace and
its own user folder. See the [security model](security.md) before sharing
files or granting access.

Apply edits with `adam restart one`. This opens a new conversation.
Attach and ask the agent to read the wiki and resume. If you have not
started it yet, use `adam start one` instead.

## Choose a role

The shipped instructions describe an agent running a web business. Replace
the opening role paragraph in **`DIR/home/AGENTS.md`** with your project
brief. A line that starts with `<!-- adam:` marks where Adam's part of the
file begins, with the sections on tools, memory and handling secrets.
Write above that line. Each start replaces what is below it with the
text of the version that starts. If you edit that part, Adam leaves the
whole file alone and says so, and you take over changes from new versions
yourself. For work with customers, state which messages the agent can send, which changes it
can deploy and what needs your review. Use account permissions to enforce
those limits.

### Research

For a long math investigation, prepare a separate agent before signing in.

```bash
adam create research --loop codex --no-start
```

In its `home/AGENTS.md`, replace the opening paragraph with instructions
like these.

> You are investigating a mathematical question. Keep definitions, lemmas
> and counterexamples in the wiki. Save reproducible searches in the
> workspace. Mark each claim as proved, disproved or open. Before a break,
> log the strongest result, the failed approaches and the next test.

The [manager](manager.md) also has business-specific instructions. To keep
the wake-up reminder while skipping its assignments, edit the existing
`[manager]` table in the **top-level** `adam.toml`.

```toml
[manager]
enabled = true
max_assignments_per_day = 0
```

```bash
adam start research
adam attach research
```

Sign in and give it a question, a compute budget and a stopping condition.
For example, ask it to find a triangle-free graph requiring four colors,
verify the coloring bound independently and stop after two hours with a
report of the remaining proof obligations. The time budget in your prompt
is advisory. Monitor usage and run `adam stop research` to stop further
work, including scheduled turns.

## Settings reference

Edit existing tables in place. Keep the required `[agent]` keys `loop` and
`browser`, and the generated `[daemon]` values. Unknown keys fail validation.
Settings outside `[agent]` reach the agent in its generated copy.

| Table | Settings and defaults |
|---|---|
| `[agent]` | `loop = "claude"` or `"codex"`, `browser = "chromium"` or a [bundle or image](browser.md). Optional `seccomp` is an absolute host path outside the agents directory. |
| `[daemon]` | Keep `host = "daemon"`, `allow_remote = true` and port `8765` on the private container network. |
| `[browser]` | `profile = "default"`, `headless = false`, `window_size = [1280, 800]`, `human_speed = 1.0`, `allow_evaluate = true`. Optional `timezone`, `locale` and unauthenticated `proxy`. Adam sets `executable` and `profiles_dir` for managed agents. |
| `[browser]` limits | `max_tabs = 8` per profile, `max_profiles = 10`, `max_running_profiles = 3`. |
| `[handoff]` | [Desk](person.md) on `127.0.0.1`, first free port from 8766 on creation (8766 if removed), `timeout_minutes = 15`, `watch = false`. Optional `base_url` and `notify`. |
| `[manager]` | [Wake-ups and assignments](manager.md) with pacing, goal, model and timeout. |
| `[vault]` | `file = "~/.adam/vault.json"`, `agent_writes = true`, `max_agent_accounts = 100`, `max_agent_secrets = 500`. |
| `[proxies]` | `file = "~/.adam/proxies.json"`. |
| `[shell]` | `network = true` is required in Docker. Browser proxies do not cover the shell. |

In daemon settings, `~/.adam` points to `DIR/state` on the host. Keep
the vault and proxies there. The manager runs in the other container,
where `~/.adam` points to `DIR/loop/.adam`.
