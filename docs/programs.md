# Talk to an agent from a program

Streamed mode lets a program send messages to Claude Code and read its
replies. It requires a [manual deployment](cells.md#manual-deployments).
Keep it separate from agents created with `adam create`. The host command
manages terminal sessions and cannot select streamed mode. Codex currently
supports terminal sessions only.

## Start a streamed loop

Use the `manual` example in the container guide. Attach, sign in to
Claude Code once, then detach. When ready to end the terminal session,
restart that cell from the checkout with `--stream` after `--`. If you
aren't root, replace `/srv/agents/manual` on this page with the
[folder you chose](cells.md#manual-deployments).

```bash
deploy/cell/cell.sh down --name manual
deploy/cell/cell.sh up --cell /srv/agents/manual --name manual -- --stream
```

The supervisor resumes the last Claude Code conversation in `workspace/`
with `--continue`. Use `-- --stream --fresh` for a new conversation.
Only one supervisor runs per loop user. If it exits, the attached shell
shows the command to start it again.

## Send and receive

Run these commands on the Docker host. The `adam` after the container
name is the Python command inside the loop.

```bash
docker exec manual-loop adam say "Check the inbox and draft replies"
docker exec manual-loop adam replies --follow
```

`say` accepts nonempty UTF-8 text up to 1,000,000 bytes. To read from
standard input, omit the message and use `docker exec -i`. A message
during a turn can reach Claude Code at the next tool call or start another
turn. One turn can answer several messages.

### Delivery and retries

`say` prints an ID after storing the message or recognizing a previous
submission. If no streamed loop runs, it fails without queuing anything.

For retries, choose an ID with `say --id ID`. Use 20 decimal digits
(nanoseconds since 1970), a hyphen and six lowercase hex digits, such as
`01796381199317582085-71a874`. Reuse it for the same message if you lose
the acknowledgement. Adam checks the inbox, handed messages and retained
events for that ID.

Delivery is **at least once**. The supervisor moves pending messages to
`inbox/handed/` in order. Claude Code acknowledges receipt with a
`user` event containing `isReplay: true` and the message UUID. It is
`uuid5(c0e2d33e-6fda-44f1-b152-32b37aaab2b1, ID + ".json")`.
After a crash, unacknowledged messages are replayed before newer ones.
A message may arrive twice if the loop ended before acknowledging it.
Malformed inbox entries get a `.broken` suffix and are skipped.

### Read replies

```bash
docker exec manual-loop adam replies --json --follow --since 120
```

By default `replies` prints readable events with control characters
escaped. Use `--json` for newline-delimited records, `--partial` with
`--json` for partial output, `--follow` to wait for new events and
`--since N` to resume after event N.

The supervisor stores messages, interruptions and events under
`DIR/loop/.adam/` in `inbox/`, `interrupts/` and `events.jsonl`.
Each event has a sequence number `n`, a timestamp `at` and either a
Claude Code `event`, unparsed `text` or an `adam` supervisor event.

```json
{"n":17,"at":"2030-01-01T07:21:03.123456Z","adam":"interrupted","id":"01796381199317582085-71a874","sent":true}
```

Supervisor events include `started`, `said`, `interrupted`, `broken` and
`ended`. A repeated handoff carries `again: true`. Numbers increase across
restarts and may have gaps. Above 20,000,000 bytes the file rotates to
`events.jsonl.1`, replacing the previous archive. Readers follow rotation
and consume only complete lines.

### Interrupt a turn

```bash
docker exec manual-loop adam interrupt
```

This requests the equivalent of Esc and prints an ID. Check the
`interrupted` event for `sent` and any failure reason. Pending messages
remain queued. Send new instructions after interrupting to change course.
Stale interrupts from a previous supervisor are discarded.

For an emergency stop, use `deploy/cell/cell.sh down --name manual`.
The supervisor gives the loop four seconds to finish after closing its
input. A running turn may be cut short.

## Who wrote what

The agent can write the inbox, events and loop input. Store your own
record of human messages. Never infer approval from a transcript. Use
[the desk](person.md) for decisions that require a person.

## Other machine-readable commands

For the manual cell, run these from the checkout. The request and watch
commands can reveal private links. Keep output out of shared logs.

```bash
cell=deploy/cell/cell.sh
dir=/srv/agents/manual
"$cell" adam --cell "$dir" requests --all --json
"$cell" adam --cell "$dir" watch --json
"$cell" adam --cell "$dir" account list --json
```

`requests --follow` streams changes. For push delivery, configure
[`notify`](person.md#send-notifications). The watch must be enabled first.
Account listings include [secret names](vault.md) without their values.
