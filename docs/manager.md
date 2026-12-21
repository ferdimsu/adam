# The manager and wake-ups

A wake-up starts a later turn. The manager decides whether to give the
agent more work **when it tries to stop**. It does not poll an idle agent
every two hours.

## How a turn ends

1. A stop hook checks the daily allowance and the time since the last
   manager question. If due, a fresh run of the same model client reviews
   the instructions, wiki and recent work. Each question uses your account.
2. The manager can assign a concrete next step or let the agent rest.
   A timeout or unreadable decision counts as rest.
3. If nothing will wake the agent, the hook can ask it once to schedule
   a wake-up within the hour. A second stop without one is allowed.
   The agent can then remain idle until you send a message.

Claude Code shows **Stop hook feedback** and Codex may show **Blocked by
hook** when the hook continues a turn. In Claude Code the manager can
read the agent home. In Codex it receives excerpts from the instructions,
wiki index, log and `bets.md`. Both see recent conversation and tool activity.

## Tuning the manager

Edit the existing `[manager]` section of the [operator settings](home.md),
then run `adam restart one`.

| Key | Default | Effect |
|---|---|---|
| `enabled` | `true` | Enables the stop hook, including the wake-up reminder. |
| `goal` | empty | What to optimize for. Otherwise inferred from instructions and wiki. |
| `model` | loop default | Model for the manager's questions. |
| `every_minutes` | `120` | Minimum time between questions. Zero asks at every eligible stop. |
| `max_assignments_per_day` | `6` | Maximum assignments per UTC day. Zero skips the manager questions and keeps the reminder. |
| `timeout_minutes` | `10` | Time allowed per question. |
| `folder` | `~/.adam/manager` | Decisions and any saved manager credentials inside the loop container. |

The manager's default instructions prioritize the business, including
looking for customer or market signals when no work is open. Changing
`goal` alone leaves those instructions in place. See the
[research setup](home.md#research) for another way to run.

## Scheduling work

**Claude Code** has scheduled prompts and can resume when a background
command finishes. Ask it to schedule a follow-up before you detach.

**Codex** uses Adam's scheduler. The following commands run **inside the
agent's workspace**. Ask Codex to run them on your behalf.

```bash
adam wake --in 45m "Check the results and record the next experiment"
adam wake --list
```

Set up to 20 wake-ups, from 1 minute to 24 hours ahead, each with a note
of up to 500 characters. Adam queues due notes after the current turn.
The scheduler retries failed deliveries. It runs even with the manager
disabled. A completed background command alone does not wake Codex.

## After a restart

Detaching leaves the session running. Restarting or rebooting starts a
new terminal conversation. **Attach and send the first message** to
resume. For example, ask the agent to read the wiki log, identify the
last unfinished task and check which jobs need to be rerun.

Background jobs end with the container. Adam does not save Claude Code's
scheduled prompts. Codex wake-ups persist in `loop/.adam/wakeups.json`,
but wait for the first turn in the new session. A
[streamed loop](programs.md) can resume its conversation, though it also
needs a message to start a turn.

## Diagnosing a quiet agent

Check `adam status one`, then attach to see whether it needs input.
The default decision record is `DIR/loop/.adam/manager/decisions.jsonl`.
Look for `asked`, `decision`, `reason`, `wake` and `stays_stopped`.
Claude Code can also report `usd`. Scheduler errors for Codex appear in
`DIR/loop/.adam/waker.log`. Treat these records as private. The agent
can modify them, so they cannot enforce a budget.
