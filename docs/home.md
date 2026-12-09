# The agent's home

The home is one folder: what the agent is told, what it remembers, and what
it works on. What the daemon keeps of its own (browser profiles, vault,
proxies, the record of requests) lies outside it, in `~/.adam`.

## What `adam init` writes

```bash
adam init ~/agents/one                                            # your own machine
deploy/cell/cell.sh adam --cell /srv/agents/one init --contained  # a cell: /srv/agents/one/home
```

```
~/agents/one/
├── AGENTS.md     the agent's instructions   read-only to the agent
├── adam.toml     the settings               read-only to the agent
├── wiki/         its memory                 writable
│   ├── index.md
│   ├── log.md
│   └── raw/
└── workspace/    its working folder         writable
```

Without a folder, `init` uses the current one. It creates what is missing and
never changes a file that exists; where nothing is missing it says so. A
newer Adam therefore does not reach the instructions of an older home: `init`
into an empty folder and compare.

`--contained` is the only flag. It writes a home for a cell: `[daemon] host`
is `daemon`, the name the loop reaches the tools under on the cell's private
network, with `allow_remote = true`, and three passages of `AGENTS.md`
describe the container the shell runs in.

### AGENTS.md

The agent's instructions. They tell it that it runs a business on the web
for the person who operates it; that it may write only `wiki/` and
`workspace/` (in a cell also its `~`), and never a password, card number,
API key or code into either; how to keep the wiki; how to use the browser, the vault's
accounts, tabs and profiles; what its shell reaches; what the manager is; and
when to ask for a person. Where its rules get in its way, it writes the
change it wants to `wiki/proposals.md` for you.

Edit it as you like: what the business is, who you are, what the agent must
not do. Each loop reads it when it starts a session. Claude Code starts in
`workspace/` and reads `AGENTS.md` from the folder above. Codex is given
`adam.toml` as the mark of its project root, so that it reads the same file.
`adam run` refuses to start where the home has a file the loop would read
instead: `CLAUDE.md` for Claude Code, `AGENTS.override.md` for Codex. It looks
in the home only.

A change reaches the agent when the loop starts again: end it and `adam run`;
in a cell, end the loop in its terminal and type `adam-loop`, or `down` and
`up`. A loop on its terminal starts a new conversation then; a streamed one
goes on with its last ([programs.md](programs.md)). The manager reads the file
at every question, so it sees a change at once.

## The wiki

The agent starts every session knowing nothing of the earlier ones. The wiki
is its only memory, and its instructions lay it out so:

| Path | What |
|---|---|
| `index.md` | every page, one line each, under Entities, Topics, Playbooks, Sources |
| `log.md` | append-only; each entry starts `## [YYYY-MM-DD] kind \| Title`, kind one of `ingest`, `task`, `query`, `lint`, `decision` |
| `raw/` | sources exactly as captured, never edited |
| `sources/` | one summary page per item in `raw/` |
| `entities/` | people, companies, accounts, communities, products |
| `topics/` | concepts, markets, strategies, running analyses |
| `playbooks/` | how a site or workflow works: steps, selectors, pitfalls |

`init` writes `index.md`, `log.md` with a first entry, and `raw/`; the agent
makes the rest when it needs it. Pages link to each other with relative
links, and each has at least one link to it.

Before a task the agent reads the index, the pages that bear on it, the last
twenty log headings, and the playbook of any site it works on. A source worth
keeping goes into `raw/`, with a summary in `sources/`. Before it stops, it
files what it learned: facts in entity and topic pages, how it got something
done in a playbook; then the index and a log entry. When nothing else
is open, the manager may have the agent write `bets.md`: a change it makes
and the date it will check it ([manager.md](manager.md)).

It is plain Markdown. Read and edit it in any editor; what you write there is
what the agent knows in its next session.

Keep secrets out of it. The instructions forbid the agent to put passwords,
card numbers, API keys, verification codes, or credentials a person used into
the wiki or the workspace; a key a page shows once goes into the vault. The
same holds for you: the agent reads the whole home, so does the manager on
Claude Code, and on Codex parts of the wiki go to the model with every
question of the manager's. Accounts belong in the vault ([vault.md](vault.md)).
The one exception is an SSH key the agent makes for its own shell: it stays
in `workspace/ssh/`, in a cell in `~/.ssh/`.

## The workspace

`workspace/` is the loop's working directory: drafts, downloads, scripts,
exports, organised as the agent chooses. The daemon writes there in two
cases. Files the browser downloads land in `workspace/downloads/` (refused
where that folder is a symbolic link). Screenshots are saved, as PNG files,
only in the folder a `browser_run` call names in `save_files_to`; otherwise
the agent sees them and nothing is kept.

On your own machine the shell has the programs installed there and can
install only into the workspace. In a cell it has the loop's image: Debian 13
with git, curl, wget, ssh, rsync, jq, ripgrep, tmux, a compiler, Python 3,
Node.js 24, uv, and `adam`. It is not root, and its `~` keeps what it installs
for itself from one session to the next.

## What the agent can read and write

**On your own machine** (Claude Code only), `adam run` passes the limits on
the command line, not in files in the home that the agent could try to
change:

- File tools, in permission mode `dontAsk`: reading under the home, editing
  under `wiki/` and `workspace/`, the shell, and Adam's tools. Everything
  else is refused without a question.
- Shell, in Claude Code's sandbox; no command runs unsandboxed. It writes only
  `workspace/` and `wiki/`. Of your home folder it reads only the agent home;
  files outside your home folder, such as the system's, stay readable.
- `[shell] network = true` lets shell commands reach every host, under the
  machine's own address; `false`, none. The browser reaches every site
  either way.
- Only Adam's MCP server loads, not the servers of your own Claude Code
  configuration.

`adam.toml` refuses to put the vault, profiles, proxies or manager's folder
inside the home. Codex does not run here: Adam cannot yet hold it to these
limits.

**In a cell** the loop's container holds the limits, and the loop runs with
none of its own and never asks. The home is mounted read-only with `wiki/` and
`workspace/` writable on top; the daemon's state is not mounted. The cell's
`loop/` folder is the agent's `~`, and the agent reads and writes all of it:
the loop's sign-in, its history, the wake-ups, the manager's record. Both
containers write `workspace/`, as uid 1000. `adam run --contained` refuses to
start where the home, `AGENTS.md` or `adam.toml` can be written, `wiki/` or
`workspace/` cannot, the daemon's state can be seen, or `[shell] network` is
false. More in [cells.md](cells.md) and [security.md](security.md).

## adam.toml

No secrets here: the agent can read it. A table or key Adam does not know is
refused, by name. A relative path for one of the four that hold state is
read from the agent home, and must still lie outside it.

| Key | Default | Meaning |
|---|---|---|
| **`[daemon]`** | | |
| `host`, `port` | `127.0.0.1`, `8765`; host `daemon` in a cell | where the tools listen; they ask for no password |
| `allow_remote` | `false`; `true` in a cell | needed for a host other machines reach |
| **`[browser]`** | | [browser.md](browser.md) |
| `executable` | `ADAM_CHROME`, else an installed Chrome or Chromium | the browser |
| `profile` | `default` | the profile used unless the agent names one |
| `profiles_dir` | `~/.adam/profiles` | profile folders |
| `headless` | `false` | `true`: no window, and sites see `HeadlessChrome` |
| `proxy` | none | one proxy for all profiles while the pool is empty |
| `timezone`, `locale` | this machine's | what the browser reports and asks for |
| `window_size` | `[1280, 800]` | pixels |
| `human_speed` | `1.0` | pace of pointer and typing; `0` fastest |
| `allow_evaluate` | `true` | the agent may run JavaScript in pages |
| `max_tabs` | `8` | open tabs per profile |
| `max_profiles`, `max_running_profiles` | `10`, `3` | profiles that may exist, and run at once |
| **`[handoff]`** | | [person.md](person.md) |
| `host`, `port` | `127.0.0.1`, `8766` | where the desk listens |
| `base_url` | `http://host:port` | what links for a person start with |
| `timeout_minutes` | `15` | how long a request stays open |
| `notify` | empty | command run for each request |
| `watch` | `false` | view-only watch on the desk |
| **`[vault]`** | | [vault.md](vault.md) |
| `file` | `~/.adam/vault.json` | the vault |
| `agent_writes` | `true` | the agent may add accounts and generated secrets |
| `max_agent_accounts`, `max_agent_secrets` | `100`, `500` | |
| **`[proxies]`** `file` | `~/.adam/proxies.json` | the pool of proxies |
| **`[shell]`** `network` | `true` | shell commands reach other machines; must stay `true` in a cell |
| **`[manager]`** | | [manager.md](manager.md) |
| `enabled` | `true` | the gate at each stop |
| `goal` | empty | what the business is judged on |
| `model` | the loop's default | the manager's model |
| `every_minutes` | `120` | the manager is asked at most this often |
| `max_assignments_per_day` | `6` | per UTC day |
| `timeout_minutes` | `10` | for one question |
| `folder` | `~/.adam/manager` | the record of decisions, the kept sign-in |

A change to `[daemon]`, `[browser]`, `[handoff]`, `[vault]` or `[proxies]`
takes effect when the daemon starts again (`Ctrl+C` and `adam serve`; in a
cell `down` and `up`); to `[daemon]` also, and to `[shell]`, when `adam run`
starts again, since the loop is given the tools' address then. The gate
reads `[manager]` at every stop, so most of it counts from the next stop
([manager.md](manager.md) says what needs a new start).
