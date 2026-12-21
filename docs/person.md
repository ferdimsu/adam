# Answer a request or watch the browser

The **desk** is a private page where you can answer a question, approve
an action or take over one browser tab. On the host, run the following
command to see open requests and wait for new ones.

```bash
adam requests one --follow
```

Use Ctrl+C to stop following. If the agent runs on a server, open an
[SSH tunnel](../DEPLOY.md#5-stay-reachable) from your laptop first.
Keep links private. Anyone holding one can act on the request until it
ends. The agent gets a separate reference that cannot open the desk.

## When a request arrives

1. Open the link. Verify the site, account and any amount yourself.
   The agent wrote the instructions and Adam does not verify them.
2. For a login or identity check, interact directly with the page.
   The agent's browser tools pause on that tab. Other tabs can stay active.
   Some requests only need a written answer or an approval.
3. Choose **Done**, approve or decline, or explain what prevented you
   from finishing. Your answer and any note go to the agent. Keep passwords
   and codes out of them. The agent gets the tab back as you leave it.

Requests expire after 15 minutes by default, including time spent working.
Only one person controls the tab at a time, though another link holder
can end the request. For file uploads, select up to ten files of up to
25 MB each. The server keeps accepted files until the page closes or at
most 30 minutes after the request ends.

## Send notifications

Edit `[handoff]` in the [operator settings](home.md). Set `notify` to a
command available **inside the daemon container**, then restart the agent.
For example, place your executable in `DIR/state/notify` and use
`notify = "/home/adam/.adam/notify"`. Keep it outside every directory the
agent can write. It runs with the daemon's access to the vault and profiles.

Adam calls it without a shell in the state folder. Standard input holds
one JSON line per event. An `opened` event includes `id`, `at`, `kind`,
`instructions`, `link`, `expires`, `profile` and `tab`. An `ended` event
includes the same ID and an outcome. Deliver links only through a private
channel. Each invocation has 30 seconds. A slow command can miss events.

The private record is `DIR/state/requests.jsonl`. Times are UTC. Your
answer is omitted. At 1 MB it rotates to `requests.jsonl.1` and carries
open requests forward.

## Watch without taking control

Set `watch = true` under `[handoff]` and run `adam restart one`. The
view-only link follows the active tab, including during handoffs.
Anyone who has the link can see what the browser displays, including
visible codes and account data.

Use the Python command in the running daemon. Set `DIR` to the folder
containing your operator settings. This example uses the root user’s
default location for agent `one`.

```bash
DIR=/srv/agents/one
docker exec one-daemon adam watch --home "$DIR/home"
```

Add `--new` to rotate the key and cut off the old link, or `--json` for a
program. The key lives in `state/watch.key`. Up to four people can watch.

## Other ways to reach the desk

The default host is `127.0.0.1`. For a private network, set `[handoff] host`
to the host's address on that network. For an authenticated HTTPS reverse
proxy, keep the loopback binding, set `base_url` to the URL people open
and forward the Host header and WebSocket connections. Apply changes
with `adam restart one`. Keep the desk off the public internet.
