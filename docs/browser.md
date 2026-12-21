# Browsers and proxies

Adam ships with Chromium. You can choose a compatible Chromium build for
each agent, including a custom or stealth build. Adam launches it with a
profile directory and a DevTools port, then connects to the WebSocket
address it prints. A Playwright package or a remote browser URL alone
won't work.

## A browser of your own

**On the host**, put the complete Linux distribution in a dedicated
directory outside the agents folder. Match the container's CPU architecture.
Use the actual executable inside that folder, with its supporting files
beside it. Adam mounts the entire directory read-only in the daemon. Keep
unrelated files and secrets out of it.

Choose one of these paths.

**New agent** with a browser already at `/opt/my-browser/chrome`

```bash
adam create one --loop codex --browser /opt/my-browser/chrome
```

**Existing agent** switching to that same browser

```bash
adam browser set one /opt/my-browser/chrome
adam restart one
```

**Return to stock Chromium**

```bash
adam browser set one chromium
adam restart one
```

`browser set` tests the candidate on a temporary profile before saving it.
Your running agent keeps its current browser until restart. A restart
starts a new conversation, so save work first and send a message afterward.
Run `adam doctor one` to repeat the offline check of the saved settings.

### What happens to logins?

Each browser selection has separate profiles. Switching back to the same
path, image reference or `chromium` reuses its previous profiles. Replacing
a binary at the **same path** or reusing an image tag also reuses those
profiles. Use a new path or tag for an incompatible build.

A profile holds cookies and site data. Tabs and session-only logins can
disappear on restart. The default profile is `default`. The agent can
create additional profiles for separate identities. The agent's vault,
workspace, wiki and proxy pool stay with the agent across browser changes.

### Compatibility checklist

- Supply an absolute path to an executable file. Symlinks are refused.
  A macOS app cannot run in the Linux container.
- The build must run as uid 1000 with the browser sandbox enabled and
  the libraries in the stock image. It must accept Chrome's
  `--user-data-dir` and `--remote-debugging-port` arguments.
- If the build needs a launcher, put it inside the bundle. Forward Adam's
  arguments unchanged. This minimal example exercises the installed
  Chromium through a launcher. Save it as `/opt/my-browser/launch`, make
  it executable and use that path with `adam browser set`.

```sh
#!/bin/sh
exec /usr/bin/chromium "$@"
```

The check verifies that Adam can start the browser and read a page.
Test your actual sites separately. A third-party browser runs alongside
the vault and persistent profiles, so use only a build you trust.

## Proxies

Keep credentials out of commands and chat. On the host, create a private
file with one proxy per line in either format.

```text
http://user:password@host:port
host:port:user:password
```

Pass `--proxies /srv/proxies.txt` at creation or add them later.

```bash
adam proxy add one < /srv/proxies.txt
adam proxy list one
```

The list shows names, addresses, usernames and assignments. Remove the
source file once you have verified the import. The pool persists in
`state/proxies.json` in plaintext. If an initial import fails, fix the
file and repeat `adam proxy add` before starting the agent.

With a nonempty pool, each profile takes a free proxy when its browser
starts and keeps it by profile name. If none are available, Adam refuses
a new binding. An empty pool uses the optional `[browser] proxy` setting
or a direct connection. Assignments apply at the next browser launch.

| Command | Action |
|---|---|
| `adam proxy assign one default p2` | Bind the default profile to proxy p2. |
| `adam proxy release one default` | Release its assignment. |
| `adam proxy remove one p2` | Remove an unused proxy. |

A proxy covers the browser only. Shell commands and model calls leave
directly. The offline doctor check does not test proxy authentication.

## Custom base images

If the browser needs its own libraries or desktop session, supply a
trusted **base** image. Adam adds its daemon during the build. If the
image works with the default filter and needs no extra mounts, select
it at creation.

```bash
adam create one --browser image:registry.example/browser:1.2
```

The base must provide Linux with glibc and `sh`, uid 1000 with home
`/home/adam`, and an entrypoint that starts the display as that user and
executes the supplied command. Stop signals must reach the daemon before
the display exits so it can flush browser profiles. Set `ADAM_CHROME` to
the browser launcher inside the image. Optional `ADAM_SCREEN` gives the
display size, for example `1920x1080x24`. See the
[stock image](../deploy/cell/daemon.Dockerfile) for a working example.

### Images that require additional settings

Creation tests the browser even with `--no-start`. If your image needs a
custom filter, mounts or environment variables to launch, first run
`adam create one --no-start` with stock Chromium. In the new agent folder,
set `[agent] seccomp` in [adam.toml](home.md) to the absolute path of a
filter outside the agents folder, or add [daemon options](cells.md#daemon-options)
as needed. Then select the image and start the agent.

```bash
adam browser set one image:registry.example/browser:1.2
adam start one
```

These settings belong to the agent. Review them before switching back
to stock Chromium.
