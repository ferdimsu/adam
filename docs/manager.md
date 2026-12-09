# The manager and wake-ups

Left with a broad goal, such as running a business, an agent does one thing,
says what could come next, and stops: nothing in its loop tells it that no
person is coming to choose the next step. A reminder on a timer alone did not
change that. Measured on the project's first agent, before the manager
existed: over three days it woke itself 54 times, on the hour, and the
typical wake-up lasted twelve seconds.

So Adam acts when the loop wants to stop. The agent is told to set something
that wakes it before it stops, and now and then a manager hands it its next
piece of work.

## At every stop: the gate

`adam run` gives the loop a Stop hook on its command line, not in a file the
agent could change. Each time the agent ends a turn, the hook runs `adam
gate`. An empty answer lets the agent stop; a message reaches the agent as
its next one, and the turn goes on. The gate decides in this order:

1. **Is the manager due?** Not when the day's assignments are used up, nor
   within `every_minutes` of its last question; then the stop counts as rest.
2. **The manager's answer.** `work`: the agent receives `[manager]` and the
   assignment. `rest`: the stop counts as rest. A manager that fails, takes
   longer than `timeout_minutes`, or gives no readable decision counts as
   rest.
3. **The wake-up rule.** A rest with nothing to wake the agent, no background
   work running and no wake-up set, is refused once: set something that wakes
   you, within the hour. If the agent stops again right after, still without
   one, it is let stop and waits for a person. Where nothing can wake the
   agent at all, as on Codex when no waker runs, it is let stop at once, and
   a manager asked at that stop is told so.

Where `adam gate` cannot read the loop's report or its `[manager]` table, or
fails in any other way, the agent stops.

The agent is told to do an assignment as it would its operator's, and where
one is wrong, to say why and do the most useful thing instead.

### The manager's question

The manager is a fresh run of the loop's own program, without the agent's
session, in an empty temporary folder, keeping no session of its own.

- **Claude Code:** `claude -p` with the tools Read, Grep and Glob only,
  allowed to read the home and nothing else, without MCP servers or hooks. It
  reads `AGENTS.md`, `wiki/` and `workspace/` itself.
- **Codex:** `codex exec` in its read-only sandbox, without the user's
  configuration, hooks or apps. In a cell's loop container that sandbox
  cannot be relied on to start, and Codex runs no command without it. So
  Adam puts into the question the first 18,000 characters of `AGENTS.md`,
  the first 4,000 of `wiki/index.md`, the last 6,000 of `wiki/log.md` and the
  last 4,000 of `wiki/bets.md`. That is all it sees.

The question holds the time (UTC), the day's assignments, what will wake the
agent, the last eight decisions, the agent's last message, and the end of its
session: one line of at most 300 characters per message, tool call and
result, 12,000 characters in all.

Its instructions say that resting is the usual answer and open work comes
first. When nothing is open, the agent is to look at the world (numbers,
customers, the market), pick one change and write it in `wiki/bets.md` with
the date it will check it. `goal` says what the business is judged on; empty,
the manager works that out from the instructions and the wiki. It answers in
JSON: `"decision": "work"` with an assignment of two to five sentences, or
`"rest"` with a reason.

It signs in as the loop does: with the login the loop stored, or with the
token or key `adam run` was started with (`CLAUDE_CODE_OAUTH_TOKEN`,
`ANTHROPIC_API_KEY`, `CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`), which `adam run`
copies to `sign-in.json` in the manager's folder at every start: Claude Code
keeps such a variable out of hooks.

## Pacing and the record

The manager is asked at most once every `every_minutes` (120), counted from
its last question, whatever came of it. Any stop in between passes without
it, so an assignment ends in a rest. It gives at most
`max_assignments_per_day` (6) assignments per UTC day. One question may take
`timeout_minutes` (10); the loop gives the gate a minute more. `every_minutes
= 0` asks at every stop; `max_assignments_per_day = 0` never asks and leaves
only the wake-up rule.

Every stop the gate decides on is one line of JSON in `decisions.jsonl` in the manager's folder,
`~/.adam/manager/`; in a cell `/srv/agents/one/loop/.adam/manager/`. It holds
the time, the start of the agent's last message, what would wake it, the
day's assignments, the `decision` (`work`, `rest`, or `stop` where the loop's
report was unreadable) with its message, reason or error, `seconds` (how long
the gate took), and where they apply `asked`, `usd` (what the question cost),
`wake` (told to set a wake-up) and `stays_stopped` (let stop with nothing to
wake it).

On your own machine the sandbox keeps the agent out of that folder as long as
it lies in your home folder, as the default does. In a cell it lies in the
agent's own `~`: the agent can read and change the record, and with it the
pacing. When it looks for its last question, the gate passes over lines whose
time is in the future or has no time zone; nothing else in the record is
checked.

## Wake-ups

**Claude Code** wakes its agent itself: a shell command left running in the
background starts a new turn when it ends, and so does one of Claude Code's
own scheduled prompts. The gate is handed both. Under Claude Code no waker
runs, so a wake-up set with `adam wake` never comes and does not count at the
gate; the command says so.

**Codex** has no wake-ups the agent can set, and background work that ends
starts no turn. Adam wakes it instead:

```bash
adam wake --in 45m "check whether the reply came"   # 1m to 24h: 45m, 2h, 1h30m
adam wake --list                                     # the ones set, soonest first
```

The note is required, at most 500 characters; at most 20 are set at once.
They are kept in `~/.adam/wakeups.json` of the loop's user. `adam run` starts
a waker in the background, one per user, which looks at least every 15
seconds and queues a due one for Codex's session with `codex queue`:

```
[wake-up] check whether the reply came (you set this wake-up at 2030-01-01 09:00 UTC for 2030-01-01 09:45 UTC)
```

Codex starts a turn with it once the turn it is in has ended. The wake-up
leaves the file only when Codex has taken it; otherwise the waker tries again
after 15 seconds, doubling up to five minutes (one minute while Codex's
session has had no turn yet). It logs to `~/.adam/waker.log`.

### After a restart

When a cell's loop container starts again (`down` and `up`, a reboot, leaving
the shell in its terminal), `adam run` starts a new session. It does not go
on with the last conversation, and Adam starts no turn by itself: the agent
waits until a person writes to it.

- Claude Code: background commands end with the container. Adam keeps
  nothing of Claude Code's scheduled prompts.
- Codex: wake-ups survive in `~/.adam/wakeups.json`, and the waker starts
  again with the loop. A new session has had no turn, so a due wake-up waits
  for a person's first turn.

A streamed loop ([programs.md](programs.md)) goes on with its last
conversation, but Adam starts no turn there of its own either.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | the gate at every stop |
| `goal` | empty | what the business is judged on, in a sentence |
| `model` | the loop's default | the manager's model, such as `opus` |
| `every_minutes` | `120` | ask the manager at most this often |
| `max_assignments_per_day` | `6` | per UTC day |
| `timeout_minutes` | `10` | for one question |
| `folder` | `~/.adam/manager` | the record and the sign-in; outside the home |

With `enabled = false`, `adam run` gives the loop no gate and does not renew
the kept sign-in; a `sign-in.json` from an earlier start stays in the
manager's folder until you delete it. Nothing is asked or checked at a stop: the wake-up rule goes with
the manager. On Codex the waker still runs and `adam wake` still works.

The gate reads `[manager]` at every stop, so a change counts from the next
stop, `enabled = false` included. Fixed when `adam run` starts: whether there
is a gate, so `enabled = true` needs a new start; the loop's limit on it, so a
longer `timeout_minutes` is cut off at the old limit; and the `folder` the
sign-in is kept in.

## Claude Code and Codex

| | Claude Code | Codex |
|---|---|---|
| Runs | on your own machine or in a cell | in a cell only |
| What wakes the agent | the loop: background work that ends, scheduled prompts | Adam's waker, from `adam wake` |
| The manager | reads the home itself | is handed four files |
| Cost in the record | `usd` | none: Codex does not report it |
| The gate's message on screen | "Stop hook feedback" | "Blocked by hook" |
| Streamed mode | yes | no |
| Blocks in a row | the loop ends the turn after a number of them (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`) | not known |

## What it costs

Each question is a run of the model, whatever it answers. With Claude Code,
the record holds what each question cost (`usd`). Codex reports no cost.
