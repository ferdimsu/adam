# Accounts and secrets

Give an agent dedicated accounts with the least access its job needs.
You can start with no website accounts and add one when a task requires it.

## Add an account

**Run these yourself** in a host terminal. Here `one` is the agent,
`github` is the account name and `password` is the name of a secret.

```bash
adam account set one github --login my-agent --site github.com --secret password
adam account list one
```

Type the password at the hidden prompt. Over SSH, use an interactive
terminal. With piped input, Adam reads one value per line in the order
of the `--secret` arguments. Never put a secret value in the command,
the instructions or the conversation.

The agent can now ask Adam to type `github.password`. The daemon checks
the host of the document containing the field, including an embedded
frame. It accepts the named site and its subdomains. It ignores port and
scheme. The allowed site can receive the value in **any** field.

## Change or remove access

| Command | Effect |
|---|---|
| `adam account set one github --secret password` | Prompt for a replacement password. |
| `adam account set one github --site github.com --site example.org` | Replace the entire list of permitted sites. |
| `adam account set one github --remove-secret password` | Delete that secret. |
| `adam account list one --json` | Show metadata and secret names without values. |
| `adam account remove one github` | Immediately delete the account and its secrets from the vault. |

Changes apply at the next use. Removing a vault entry leaves browser
cookies and external accounts intact. To revoke access, end active
sessions and revoke credentials at the provider too.

## Cards and approvals

A card is optional. For a card intended for forms served by Stripe, the
operator could run this command.

```bash
adam account set one card --site stripe.com --secret number --secret expiry --secret cvc
```

That permission covers **every merchant** using a form hosted on that
domain or a subdomain. Adam can ask you to approve a purchase, but it
does not enforce approval or check the amount. Use a dedicated card
with a limit you set at the issuer.

## What the vault protects

The default file is `DIR/state/vault.json`, in plaintext with mode
`0600`. The daemon can read it. The loop container has no mount for it.
Root, Docker administrators and anyone with a copy of the state folder
can read secrets. Protect backups accordingly.

The daemon redacts recognized values in text returned by tools. There
are limits.

- Screenshots, downloads and transformed or truncated values can reveal
  secrets. Values shorter than six characters, including many CVCs, are
  never redacted.
- A page can display or transmit what Adam types. Page JavaScript can
  read filled fields. Set `[browser] allow_evaluate = false` to disable the
  agent's JavaScript evaluation step.
- An unreadable vault prevents typing and also prevents text redaction.

See the [security model](security.md) for what the loop can access.

## What the agent can add

By default the agent can create accounts, edit the login or description
of its own accounts, generate secrets and save a value from a permitted
page. It cannot change allowed sites, replace or delete secrets, or delete
accounts. Set `[vault] agent_writes = false` to disable additions.
The default limits are 100 agent-created accounts and 500 agent-added
secrets. Use [the desk](person.md) for one-time codes.
