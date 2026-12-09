# Accounts, secrets and the card

The vault holds the accounts the agent may use: a login name, the sites the
account belongs to, and secrets such as a password or a card number. The
agent names a secret, `github.password`; the daemon types its value into the
page. The agent is never given the value.

## How it is kept from the agent

The agent's `accounts_list` tool tells it each account's name, what it is
for, its login, its sites, the names of its secrets, and whether you or it
made the account. Never a value.

To use a secret, the agent gives its name in a `type` step of `browser_run`:
`{"do": "type", "selector": "#password", "secret": "github.password"}`.
The daemon then:

- asks for the host of the document the field is in. For a field in a frame
  that is the frame's host, so a card form a payment provider embeds counts
  as the provider's site.
- types the value only if that host is one of the account's sites or a
  subdomain of one: `github.com` covers `gist.github.com`, not
  `github.com.example.org`. The scheme and the port are not looked at.
  Otherwise the step fails with `WRONG_SITE`, and nothing is typed.
- types it without echo: the step's result names the secret, not what the
  field holds.
- replaces every secret's value that turns up in a tool's text answer with
  its name, `[secret github.password]`. A number of 8 digits or more is also
  found with spaces or hyphens between its digits.

This keeps secrets out of the conversation in the normal course of work. It
does not stop an agent that sets out to read a field it has filled:

- Screenshots are pictures and are not changed. A password field shows
  dots; a card number field usually shows the digits.
- Values shorter than 6 characters are never replaced, since they would be
  found all over ordinary text: a card's CVC and an expiry such as `12/28`
  come back in clear wherever a page or a snapshot shows them.
- An `evaluate` step runs the agent's own JavaScript in the page. A value
  it changes on the way, reversed for example, is not recognised.
  `[browser] allow_evaluate = false` switches these steps off.
- The check is on the site, not on the field. On an account's own site the
  agent can type a secret into any field, including one the site then
  shows to others.
- Files a page has the browser download land in `workspace/downloads/` as
  they are; nothing in them is replaced.
- A value cut in two where an answer is shortened (an extract field at
  2,000 characters, an evaluate value at 20,000) is not recognised.
- While the vault cannot be read, after a hand edit that breaks it or
  leaves it readable to others, nothing is typed from it, and answers are
  passed on without values replaced.

What bounds the damage lies outside the vault: accounts of the agent's own,
keys with narrow rights, a card with a limit.

## The commands

On your own machine:

```bash
adam account set github --home ~/agents/one --login my-agent --site github.com --secret password
adam account set card --home ~/agents/one --site stripe.com --secret number --secret expiry --secret cvc
adam account list --home ~/agents/one
adam account remove github --home ~/agents/one
```

In a cell, the same after `deploy/cell/cell.sh adam --cell /srv/agents/one`:

```bash
deploy/cell/cell.sh adam --cell /srv/agents/one account set github --login my-agent --site github.com --secret password
```

From another machine, run it with `ssh -t`, so that it has a terminal to ask
on.

`account set` asks for each `--secret`'s value in turn, `Value of
github.password (not shown):`, and does not show what you type. No value
goes on the command line. Where the input is not a terminal, as when a
program pipes them in, the values are read from it, one per line, in the
order of the `--secret` names.

- `set` on a new account needs at least one `--site`. A site may be given
  as a host name or an address (`https://github.com/login` is stored as
  `github.com`). Account names are 1 to 32 lower-case letters, digits and
  hyphens, starting with a letter or digit; secret names 1 to 32 lower-case
  letters, digits and underscores, starting with a letter.
- `set` on an existing account changes only what you give and keeps the
  rest, what the agent added included. `--site` replaces all of the
  account's sites, so give every one again. `--secret` replaces that
  secret's value. `--remove-secret NAME` deletes one secret. `--about` is a
  line telling the agent what the account is for.
- `list` shows each account's name, what it is for, its login, its sites,
  its secrets by name, and what of it the agent made and when. `--json`
  prints the same for a program. Never a value.
- `remove NAME` deletes the account and its secrets. It asks nothing, and
  Adam keeps no copy to undo it from.

The daemon reads the vault again whenever the file has changed: a change
takes effect at the agent's next use, without a restart.

## The card

A card is an account like any other, with its number, expiry and CVC as
secrets. They are typed only into pages on the sites you name: with
`--site stripe.com`, into fields in pages and frames from `stripe.com` or a
subdomain such as `js.stripe.com`, and nowhere else. That is every shop
whose card form Stripe serves, not one shop: the site binds the card to the
provider, not to a merchant. A shop whose card fields are its own is refused
until you add its site.

Adam sets no spending limit. Nothing in the code looks at an amount, and
nothing makes the agent ask before it pays: its `AGENTS.md` names the
approval of a purchase among the things a person is asked for
(`human_request` with the kind `approve`), and it is the agent that decides
to ask. The limit is the card issuer's. Use a
dedicated card with a limit you choose.

## Where the vault is kept, and who can read it

The vault is one JSON file: `~/.adam/vault.json` on your own machine,
`/srv/agents/one/state/vault.json` in a cell, or where `[vault] file` says.
It is not encrypted. Every value is in it in clear. The file is written
with mode 0600, and its folder is made with 0700; the daemon and `adam
account` refuse a vault that other users may read, and say `chmod 600`. The
daemon looks at the mode when the file's content has changed, not between.
`adam.toml` is refused when it puts the vault inside the agent home.

- In a cell, the vault lies in the cell's state folder, which is mounted
  into the daemon's container and the one `cell.sh adam` runs, never into
  the loop's. `adam run --contained` refuses to start where the vault, at
  the path `adam.toml` names, can be seen.
- On your own machine, the agent runs as your user, so the file's mode does
  not keep it out. What does is Claude Code's sandbox, as `adam run` sets it
  up: shell commands may read nothing of your home folder but the agent
  home, and the file tools only the agent home. A vault file you put
  outside your home folder is not covered by the shell's rule.
- Whoever is root on the machine, or may use Docker on a server with cells,
  reads every secret. So does a backup of the state folder.

[security.md](security.md) has the whole of who can read what.

## What the agent may add

Unless `[vault] agent_writes = false`, the agent can add to the vault:

- `accounts_create`: an account of its own, for a site it signs up to. A
  site that would cover strangers' sites is refused: a top-level domain,
  part of an IP address, `co.uk` and the like, and hosts such as
  `github.io` or `vercel.app`. Your own `--site` is not checked this way.
- `accounts_change`: the login or description of an account it made.
- `secrets_generate`: a random secret of 8 to 64 characters (20 by
  default), letters and digits with or without symbols, on any account. The
  agent is told its name, never its value.
- a `keep` step: stores what an element of a page shows, an API key or a
  backup code, as a new secret, 6 to 4,096 characters. The page must be on
  the account's sites, and the value must not equal, hold or be part of a
  secret the vault has.

It cannot replace or delete a secret, delete an account, or change any
account's sites, and of yours it can change nothing but add secrets. It may
hold at most 100 accounts and 500 secrets that it added
(`max_agent_accounts`, `max_agent_secrets`); `adam account list` marks what it added. Only you
remove them.

The vault has no one-time codes: a code from an authenticator or a text
message needs a person, through `human_request`.
