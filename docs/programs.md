# Talking to the agent from a program

In a cell the loop usually runs on a terminal, in the tmux session a person
attaches to. Streamed, it runs in its streaming mode for programs instead,
and other processes in the loop's container talk to the agent with three
commands: `adam say`, `adam interrupt` and `adam replies`. A web chat behind
`docker exec`, a script, or a person in a second shell can be such a
process. Only Claude Code has a streaming mode here, and only in a cell
(`adam run --contained --stream`).

## Starting a streamed loop

Sign the loop in on its terminal once first ([`cells.md`](cells.md),
"Signing the loop in"). Without a sign-in, a streamed Claude Code answers
every message with "Not logged in". The sign-in stays in the cell's folder. Then start the cell again with
`--stream` after `--`:

```
deploy/cell/cell.sh down --name one
deploy/cell/cell.sh up --cell /srv/agents/one --name one -- --stream
```

The session then shows a few lines of Adam's supervisor, which starts the
loop and stays beside it. The agent is talked to from anywhere in the loop's
container:

```
docker exec one-loop adam say "check the inbox"
echo "a longer message" | docker exec -i one-loop adam say
docker exec one-loop adam replies --follow
docker exec one-loop adam replies --json --follow --since 120
docker exec one-loop adam interrupt
```

`one-loop` is the loop's container of the cell `--name one`. The messages
and what the loop printed are kept in Adam's folder of the loop's user,
`DIR/loop/.adam`: `inbox/`, `interrupts/` and `events.jsonl`.

- A start goes on with the last conversation Claude Code had in
  `workspace/` (`--continue`). That is the streamed loop's last one, unless
  something else ran `claude` there since, such as the agent itself.
  `-- --stream --fresh` starts a new one. Further arguments after `--stream`
  that `adam run` does not know go to Claude Code.
- One supervisor runs per user, which in a cell means one per loop's
  container. A second `adam run --contained --stream` is refused.
- When the loop ends, the session's shell says how to start it again with
  the same arguments (`adam-loop --stream`).
- `docker stop` gives the supervisor time to end the loop in order. It
  closes the loop's input, waits four seconds, and then ends the loop's
  processes. Claude Code finishes a running turn when its input closes, so
  a turn longer than that is cut off. The container has 20 seconds in all.
- `--stream` with `--loop codex` is refused.

## Saying something

`adam say` takes the message from its words, or from its input where it has
none, and prints the message's id. A message is UTF-8 text, not empty, of
at most 1,000,000 bytes. Where no streamed loop runs in the container, `adam
say` fails and keeps nothing.

A message said while the agent works is taken into that turn at its next
tool call, or starts a turn once the turn has ended. Several said during one
turn are answered in that one turn, not one by one, so turns cannot be
counted per message.

## Delivery: at least once

The supervisor hands the inbox's messages to the loop in the order they
were said. Each waits in `inbox/handed/` from being handed over until
Claude Code says it took it into the conversation: Claude Code echoes the
message's uuid (`--replay-user-messages`), and the supervisor then removes
the file. A message the loop never took, because it ended or was ended
first, is handed over again at the next start, under the same uuid, before
the newer ones. So a message arrives at least once, and twice where the loop
took it and ended before saying so.

An inbox file the supervisor cannot read as a message (not a plain file, not
JSON, no `"text"`, too long) is renamed with `.broken` added and left there,
and the next message is handed over.

## Ids

`adam say --id ID` keeps the message under an id the program chose, of the
form the printed ids have: 20 digits (nanoseconds since 1970), a hyphen and
6 lower-case hexadecimal digits, such as `01796381199317582085-71a874`.
Where a message with that id waits in the inbox or in `handed/`, or is noted
as said in the events, nothing is kept and the id is printed all the same.
A program that lost the answer says the message again under the same id,
and the agent gets it once.

The loop is given the message under the uuid
`uuid5(c0e2d33e-6fda-44f1-b152-32b37aaab2b1, ID + ".json")`, which a program
can work out beforehand. The sign that Claude Code took the message is a
`user` event with that `uuid` and `isReplay` true in the events.

The id printed means "kept, or known already", not "delivered": what is
known is read from the inbox and the events file, which the agent can
write.

## Interrupting

`adam interrupt` stops the turn the agent is working on, as Esc does in the
loop's own window: the tool call that runs is cancelled, the turn ends, and
the next message is answered in the same conversation. Where no turn runs,
nothing happens. It prints the request's id.

It goes in among the messages in the order it was given and withdraws
none: a message handed over before it and not yet taken into the turn is
answered after it, in a turn of its own (Claude Code names such messages as
still queued in its answer). To change course, interrupt, then say what to
do instead.

The supervisor notes it in `events.jsonl` once sent (`"adam":
"interrupted"`, with the id `adam interrupt` printed and `"sent": true`, or
`"sent": false` and why). A request left from before the supervisor started
is dropped unsent: the turn it was meant for ended with the loop before.
`adam interrupt` fails, and keeps nothing, where no streamed loop runs, or
where the loop that runs has no way to stop a turn.

It is no emergency stop. The request lies in the loop user's folder, and
which loop runs is read from `events.jsonl`, both of which the agent can
write, so an agent that set out to could keep its turns from being stopped.
Against such an agent, stop its container (`docker stop one-loop`, or
`down`).

## Reading replies

`adam replies` prints what is kept in `events.jsonl` (and in
`events.jsonl.1`, see below), one or more lines per event a person reads, each `[N HH:MM:SS] what`. These
are the agent's texts and its tool calls, texts that reach the agent other
than tool results (such as the manager's), the messages handed over ("you:
…"), interrupts, the end of each turn, and the supervisor's notes of the
loop starting and ending and of inbox files it could not read.
Control characters in them are written out, so that the agent's text
cannot move the reader's cursor or redraw lines above.

| Option | What |
|---|---|
| `--follow` | keep printing as the agent goes on, until stopped |
| `--json` | the lines as they are kept, for a program |
| `--partial` | with `--json`: also the loop's partial output, as the agent writes |
| `--since N` | start after the line numbered N, to go on where a reader left off |

A kept line is JSON with a running number (`n`), the time it was read
(`at`), and either the loop's own line (`event`), unchanged, or a note of the
supervisor's (`adam`):

```
{"n": 17, "at": "2030-01-01T07:21:03.123456Z", "event": {...}}
```

The supervisor's notes are `started` (with the loop's name and process
id), `said` (a message handed over, noted right before it is written to the
loop, with its id and text, and `"again": true` where an earlier start had
handed it over already), `interrupted`, `broken` (an inbox file it could not
read) and `ended` (with the loop's exit status). A line of the loop's that
is not a JSON object is kept as a string under `text`.

The numbers only grow, also over restarts, and may skip one where a line
could not be written. Past 20,000,000 bytes the file is moved to
`events.jsonl.1`, replacing the one there, and a new one is started;
`adam replies` reads both, and `--follow` goes on across the move. A reader
takes only complete lines.

## Who wrote what

Neither the inbox nor `events.jsonl` says who wrote what. The agent runs as
the loop's user and can write both, and the loop's input too: a message in
the inbox, and a "you:" line in `adam replies`, are not the person's word.
A program that shows the conversation keeps its own record of what the
person said, and never takes a line there as the person's approval.
Approvals that matter go through the desk (requests for a person,
[`person.md`](person.md)), which runs in the daemon's container.

## Other machine-readable surfaces

These run outside the agent's reach: the commands in the daemon's image,
with the cell's state, and `notify` in the daemon's container. In a cell,
call them as `deploy/cell/cell.sh adam --cell /srv/agents/one …`.

- `adam requests --json`: the record of requests for a person, one JSON
  line each, with `--all` for the ended ones and `--follow` for what comes.
  [`person.md`](person.md).
- `[handoff] notify` in `adam.toml`: a command the daemon runs for each
  line added to that record, with the line on its input.
  [`person.md`](person.md).
- `adam watch --json`: the link of the view-only watch of the browser, as
  `{"link": …}`. [`person.md`](person.md).
- `adam account list --json`: the vault's accounts, without their secrets.
  [`vault.md`](vault.md).
