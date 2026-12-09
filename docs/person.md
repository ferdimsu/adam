# Answering the agent, watching its browser

The agent calls for a person when a step is yours: a login, a check it
cannot pass, an identity document, an approval, a decision. You answer on
the desk, a page of the daemon's. How the links reach you and how you reach
the desk from another machine is in [Getting started](getting-started.md),
"When it needs you" and "Reaching the desk". Who can read what is in
[security.md](security.md).

## How the agent asks

The agent calls `human_request` with a kind and instructions. The kind
decides how the page reads:

| Kind | For | Buttons |
|---|---|---|
| `authenticate` | a login | Done, I couldn't do it |
| `captcha` | a challenge it tried | Done, I couldn't do it |
| `identify` | an identity check or document | Done, I couldn't do it |
| `approve` | yes or no, such as a purchase | Approve, Decline |
| `decide` | a question | Send answer, I can't answer |
| `other` | anything else | Done, I couldn't do it |

Its `AGENTS.md` tells it to ask only when stuck, to bring the page to the
exact step first, to say what an approval costs, and never to ask you for a
password or a code. The instructions are the agent's words: nothing checks
them against the page.

By default the agent hands over one tab, which its browser tools then
refuse until you finish; with `use_browser` false you only answer.

A request lives for `[handoff] timeout_minutes`, 15 by default, from when it
is made; the time does not stop while you work. It ends `done` (the first
button), `failed` (the second, or the tab or browser closed or crashed: the
note says which), `expired`, or `cancelled` (withdrawn, as when the daemon
stops).

The tool call waits about 45 seconds, then returns `waiting`, and the agent
calls `human_wait` until the end. Then it gets the outcome, your note (up to
4,000 characters; for `decide`, your answer) and, with a tab, its address
and title. It gets the tab back as you leave it. It is never given the link,
only a short `id` that opens nothing.

Whoever has the link can work the tab until the request ends: there is no
login in front of the desk.

## On the desk's page

The page shows the instructions, how many minutes the link still works, and
the tab live. Click the picture to use the page; your keyboard works while
it has the blue frame. On a phone, tap, swipe and pinch, and type in the
text box below the picture. The page's dialogs and drop-down lists appear
as questions and lists, and the view follows the page into a window it
opens.

When the page asks for a file, you choose one on your device: up to 25 MB,
10 at once. It is kept on the server until the page it was given to is gone, at
most 30 minutes after the request ends; a file no page took is deleted when the
request ends. A file picker opened by script, without a file field, cannot
be used.

Press Done or the second button, with a note if you like; `decide` requires
the answer. One person at a time works the page: a second window is told the
request is open elsewhere, and gets the live view once the first closes or
has been silent for 15 seconds. Its Done and second buttons still work, so
whoever has the link can end the request. An ended request's link says how it ended for at least an hour,
until the daemon restarts.

## Seeing the requests

```bash
adam requests --home ~/agents/one --follow
deploy/cell/cell.sh adam --cell /srv/agents/one requests --follow
```

`requests` shows the open requests with their links, oldest first. `--all`
also shows the ended ones and how they ended, `--json` prints the record's
lines as they are, for a program (each open request's line, or with `--all`
every line), and `--follow` keeps printing what is added until `Ctrl+C`.

The record is `requests.jsonl` beside the vault: `~/.adam/requests.jsonl`
locally, `/srv/agents/one/state/requests.jsonl` in a cell. Only its owner
may read it (0600), uid 1000 in a cell, and the loop's container does not
see it. A request makes one line when it is made, with `event` (`opened`),
`id`, `at`, `kind`, `instructions` (cut at 4,000 characters), `link`,
`expires`, `profile` and `tab` (both `null` without a browser), and one when
it ends, with `event` (`ended`), `id`, `at` and `outcome`. Times are UTC.
Your note is not in it. Past 1 MB the file is moved to `requests.jsonl.1`
and the new one starts with the requests still open. A request whose daemon
was killed has no end line; `--all` says so once its time is past.

A command that `[handoff] notify` in `adam.toml` names is run for each
line, opened and ended, one at a time, with the line on its input: split like a command
line, without a shell, in the record's folder, for at most 30 seconds. The
request does not wait for it; a failure is noted in the daemon's output, and
once it is 100 lines behind, newer lines are not given to it until it has
caught up. In a cell it runs in the daemon's container, in the state folder,
which is `/home/adam/.adam` there (`/srv/agents/one/state` on the host). So
it must be there: in the daemon's image, in the state folder, named by its
path in the container (`/home/adam/.adam/…`), or in `/srv/agents/one/home`
outside `workspace/` and `wiki/`, which has the same path inside. Never in
`workspace/` or `wiki/`, or anywhere else the agent writes: the command runs
as the daemon, with the vault, the browser profiles and every link, and the
agent would change what it does.

## Watching the browser

With `watch = true` under `[handoff]` in `adam.toml` (off unless set; the
daemon must start again), the desk also serves a view-only watch: a page
that shows, live, the page the agent is working on, and follows it from tab
to tab and into the windows its pages open. During a request for a person it
shows the tab the person is in.

```bash
deploy/cell/cell.sh adam --cell /srv/agents/one watch
deploy/cell/cell.sh adam --cell /srv/agents/one watch --json
deploy/cell/cell.sh adam --cell /srv/agents/one watch --new
```

Locally: `adam watch --home ~/agents/one`, with the same flags. The first
prints the link (it starts with `[handoff] base_url`, as the links for a
person do), the second the same as JSON for a program, and the third
replaces the link's key and prints the new link: whoever has the old one is
cut off within a second, while the daemon runs. The key is in `watch.key`
beside the vault, readable only by its owner; the daemon makes it when it
starts with the watch on, and the loop's container does not see it. Up to
four people watch at once.

Nothing done on the watch page reaches the browser: the desk takes from it
only acknowledgements of pictures, heartbeats, and whether it is in sight.
Whoever has the link sees what the browser shows, as a person at its screen
would: a password the agent types shows as dots, as the page draws it, but
a key, a code or an address a page shows in clear is seen. Give the link to
whom you would let look over the agent's shoulder. While the watch is on,
the page of a request for a person says so in a line.

Filming takes the browser processor time while the page shown changes, at
most five pictures a second, and nothing while no watcher's page is in
sight: a watch page in a tab behind another pauses it.

## Settings

Under `[handoff]` in `adam.toml`, read when the daemon starts.

| Name | Default | What it does |
|---|---|---|
| `host` | `"127.0.0.1"` | Where the desk listens; `0.0.0.0` needs `base_url` |
| `port` | `8766` | The desk's port, apart from `[daemon] port` |
| `base_url` | `http://host:port` | What the links start with |
| `timeout_minutes` | `15` | How long a request lives |
| `notify` | `""` (none) | A command run with each line of the record |
| `watch` | `false` | Serve the view-only watch |
