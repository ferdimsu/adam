# The browser

The agent works in a real Chromium-family browser with a window: Google
Chrome on your own machine, Debian's `chromium` in a cell, or a browser of
your own. The daemon starts it and drives it over the DevTools protocol on
`127.0.0.1`. The agent reaches it only through the daemon's tools.
`browser_run` runs up to 50 steps in one tab (`goto`, `click`, `type`,
`read`, `extract`, `screenshot`, `snapshot`, `evaluate` and more), with
pointer and keys at a person's pace (`[browser] human_speed`).
`browser_tabs`, `browser_close` and `browser_create_profile` list tabs,
close one and add a profile. Tabs have names the agent chooses, and calls on
different tabs run at once. A `type` step can type a secret by name, unseen
([vault.md](vault.md)); `human_request` hands a tab to a person
([person.md](person.md)). Downloads land in `workspace/downloads/`.

Adam starts the browser with few switches: the profile's folder, the
DevTools port, `--no-first-run`, `--no-default-browser-check`,
`--proxy-server` for a proxy, `--lang` and `--accept-lang` for `[browser]
locale`, and `about:blank` as its first page. There is no `--no-sandbox`. It
sets `TZ` for `[browser] timezone`. Behind a proxy it sets the profile's
WebRTC preference so that no UDP goes around the proxy, and on Linux it puts
a stand-in for `xdg-settings` first on the browser's `PATH`, so that links
to other programs are dropped without a dialog. Also on Linux, it starts the
browser so that no core dump is taken of it: a crashed page is reported only
once its process is gone, and a system that hands core dumps to a program
holds the process for as long as that takes. It then sizes the first
window to `[browser] window_size` (1280 by 800), and tells every page it has
the focus, so that tabs behind others can be worked in at once (a page and
the windows it opened are worked in one at a time). `[browser] headless = true` is for tests:
the browser then calls itself HeadlessChrome to every site.

## What sites see

Adam is built so that a site sees an ordinary browser used at a person's
pace, because many sites refuse a browser or input that looks automated.

- The browser is a stock one with a window, started in a way that leaves
  `navigator.webdriver` false.
- Clicks, pointer moves, scrolling and typing reach the page as the pointer
  and key events a hand produces, at a person's timing (`[browser]
  human_speed`).
- Adam reads pages from an isolated script world, so a page's own scripts do
  not see Adam's.
- Behind a proxy, WebRTC is kept from using the machine's own address, and
  `[browser] timezone` and `locale` let the browser match where the proxy is.

None of this changes what the browser is. A site that looks at the browser
itself sees stock Chromium, or the browser you supply.

## Profiles

A profile is one identity: a folder with its cookies, logins, site storage
and settings. Tabs of one profile share them; two profiles share nothing.
Each profile in use runs a browser of its own.

- Profiles live in `[browser] profiles_dir`, by default `~/.adam/profiles`;
  in a cell, `DIR/state/profiles`. Adam refuses a folder inside the agent
  home, which the agent can read.
- The agent uses `[browser] profile` (`default`) unless it names another
  that it made with `browser_create_profile`. Its instructions say to make
  one only for a second identity, and to note in the wiki what each is for.
- Under `[browser]`: `max_profiles` (10, the default included),
  `max_running_profiles` (3) and `max_tabs` (8 per profile).
- The agent cannot delete a profile. You can: delete its folder, then
  `adam proxy release PROFILE` if it had a proxy.

The folder outlasts the browser, the daemon and a cell's containers. Open
tabs do not, nor logins that last only while the browser runs. A browser
that went away is started again at the next call, which tells the agent its
page is gone. A stopping daemon asks each browser to quit, so that its
profile is written out.

## Proxies

A server's address is a datacenter's, and many sites treat such an address
badly: they refuse logins, pile up checks, or do not answer at all. A proxy
gives a profile an address of its own that sites take as they take a
person's.

There are none by default. Every profile then goes out through the
machine's own address, or through `[browser] proxy` if set: one proxy
without a login for all profiles, used only while the pool is empty.

```bash
adam proxy add --home ~/agents/one < proxies.txt
adam proxy list --home ~/agents/one
adam proxy assign PROFILE NAME --home ~/agents/one   # bind PROFILE to NAME instead
adam proxy release PROFILE --home ~/agents/one       # unbind; the proxy is free again
adam proxy remove NAME --home ~/agents/one           # one no profile is bound to
```

In a cell the same words follow `cell.sh adam --cell DIR`:

```bash
deploy/cell/cell.sh adam --cell /srv/agents/one proxy add < proxies.txt
```

`add` takes `http://user:password@host:port` (also `https://`, `socks5://`,
and `socks4://` without a login), or `host:port:user:password` or
`host:port`, taken as http. Given none, it reads them from its input, one per
line, which keeps passwords out of the shell's history. It names them `p1`,
`p2` and so on, adds none if one is refused, and prints
`added p1: http://HOST:PORT as USER` for each. `list` shows name, address,
user, and the bound profile or `free`. Neither shows a password.

Each profile is bound to one proxy for good, so that its accounts are
always seen from the same address. A profile that has none takes the first
free one when its browser starts; the default profile also takes one when the
agent creates another. A profile that finds none free is refused: it never
goes out from the machine's own address instead. `assign` takes effect at
the profile's next browser start. The daemon rereads the pool when it
changes.

The agent sees only a proxy's name. For a proxy with a login, the browser
goes through a forwarder of Adam's on `127.0.0.1`, which logs in for it.
The forwarder asks nothing of whoever connects to it: on your own machine
any program that reaches `127.0.0.1` can go out through that proxy.
`adam check` uses `[browser] proxy`, never the pool.

The pool is `[proxies] file`, by default `~/.adam/proxies.json` (in a cell,
`DIR/state/proxies.json`), passwords in clear, readable by its owner alone.
Adam refuses it when others may read it, or inside the agent home. Who can
read it: [security.md](security.md).

## The daemon's image in a cell

`deploy/cell/cell.sh build` builds `adam-daemon:chromium` from
`deploy/cell/daemon.Dockerfile`, for the machine's own architecture, in two
stages. The first is Debian 13 (trixie) with its `chromium` package, Xvfb
as a virtual display, openbox as window manager, fonts for many scripts and
for emoji, and tini. The second adds Adam, with the Python `.python-version`
names, under `/opt/adam-daemon`. The daemon lives here because it starts the
browser as its own child. Cells: [cells.md](cells.md).

The image sets `ADAM_CHROME=/usr/bin/chromium` and
`ADAM_SCREEN=1920x1080x24`. Its entrypoint, `adam-display` under tini,
starts Xvfb at that size and openbox, so that windows get the focus and
popups a place, then replaces itself with the daemon. `up` refuses a
`[browser] window_size` that does not fit the display, an `executable` the
image lacks (best left out), and an image where Adam finds no browser.

The browser keeps its own sandbox: its renderers run in namespaces of their
own. Docker's default system-call filter refuses the calls that make them,
so the daemon's container runs with `deploy/cell/seccomp/chrome.json`,
Docker's default (engine 28.0.1) plus one rule allowing `clone` and
`unshare`; [`seccomp/README.md`](../deploy/cell/seccomp/README.md) says how
it is made. It also gets 2 GB of shared memory.

Of the daemon's own files, only `DIR/state`, its user's `~/.adam`,
outlives the container: profiles, vault, proxies. `up` refuses an `adam.toml` that puts any of them
elsewhere. A stop (`docker stop`, `down`) reaches the daemon alone and gives
it 60 seconds to quit its browsers while the display is still there. The
host name, `one-daemon` for `--name one`, stays the same over restarts: the
browser ties a profile's lock to it, and under another name would take a
lock a killed container left for another machine's.

## A browser of your own

**On your own machine.** Adam runs `[browser] executable` if set, else
`ADAM_CHROME`, else the first Google Chrome or Chromium it finds (in
`/Applications` or `~/Applications` on macOS; `google-chrome`,
`google-chrome-stable`, `chromium` or `chromium-browser` on the `PATH` on
Linux). A browser of your own must take the
switches above and print its DevTools address as Chrome does.

**In a cell,** the daemon's image is built on an image of yours, with that
browser in it, instead of on the Debian stage:

```bash
ADAM_BASE_IMAGE=registry.example/browser:1.2 deploy/cell/cell.sh build
mkdir -p /srv/agents/one && echo adam-daemon:browser-1.2 > /srv/agents/one/daemon-image
deploy/cell/cell.sh adam --cell /srv/agents/one init --contained
deploy/cell/cell.sh up --cell /srv/agents/one --name one
```

`build` puts Adam on that image and does not build the Debian stage. The
result is named after the base image, its name without registry and
folders, and its tag: here `adam-daemon:browser-1.2`, or what `ADAM_IMAGE`
says. `ADAM_DAEMON_PLATFORM`, such as `linux/amd64`, builds it for a
platform other than the machine's own; it is then run for that platform
without being told again.

`DIR/daemon-image` names one cell's daemon image in its first line. `up` and
`cell.sh adam --cell DIR` use it whatever the environment says, so that a
cell whose profiles one browser made is not started on another because a
variable was not set. Without it a cell gets `adam-daemon:chromium`, or the
image the variables name.

A base image has to offer:

- Linux with glibc, and `sh`.
- A user with uid 1000 whose home is `/home/adam`: the state is mounted at
  `/home/adam/.adam`, and the cell's folders belong to uid 1000.
- An `ENTRYPOINT` that works as uid 1000, brings up what the browser needs,
  such as a display, then runs its arguments so that a stop signal reaches
  that command first. `deploy/cell/adam-display` under tini is one way; the
  build adds it to the Debian stage only, so copy it into your image, with
  bash, Xvfb and openbox, which it needs.
- `ADAM_CHROME` set to the browser's executable, or Chrome or Chromium on
  the `PATH` under one of the names above.
- Optionally `ADAM_SCREEN` (`WIDTHxHEIGHTxDEPTH`), for `up` to compare
  `[browser] window_size` with.

A browser whose sandbox needs another filter gets it with
`up --seccomp FILE`. Whatever else it needs, a mount, a variable or a bound,
goes into `DIR/daemon-options`: one word of `docker run` per line, for the
daemon's container only. Empty lines and lines starting with `#` are
skipped. Nothing is quoted: a line is one word, spaces and all. They come
last, so of an option given twice, such as `--memory`, Docker takes the
last. `up` gives its check of the home the variables and mounts among them,
so that a display or browser they name is what it checks against. `check`
starts the browser with all of them but those about the network, a name, a
restart or running in the background, which its throwaway container cannot
take.

```
# A bound on memory for the daemon's container, browser and all.
--memory=8g
# A variable the image's entrypoint reads.
--env
ADAM_SCREEN=2560x1440x24
```

`up --dry-run` shows these words in the daemon's command. Both files lie
outside what the loop's container is given, so the agent cannot change
them. Change them with the cell down: `down`, edit, `up`.
