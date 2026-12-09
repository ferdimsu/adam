# Fixture site

Local pages with known content for testing the Chrome driver. Served by
`tests/fixture_site.py`:

```python
from fixture_site import FixtureSite

with FixtureSite() as site:
    site.url                      # "http://127.0.0.1:PORT"
    site.page("form.html")        # full URL; also "long.html#target", "echo?q=1"
```

Every page is plain HTML with inline script and style, loads nothing from
outside, and has `<title>Fixture: NAME</title>` and an `<h1>` (`#title`
unless noted). Content is fixed: no random values, no dates. The ids below are
checked by `tests/test_fixture_site.py`, so they are safe to rely on.

`window.__events` and the other `window.__*` names live in the page's own
JavaScript world. A script evaluated in an isolated world cannot see them;
read the DOM mirror named next to each one instead.

## `/echo` (dynamic)

Answers GET (query string) and POST (`application/x-www-form-urlencoded`) with
a page listing the fields it was sent, in order, HTML-escaped.

- `#method`: `GET` or `POST`. `#count`: number of fields.
- `#fields`: a table with one `tr.field[data-name="NAME"]` per field, holding
  `th.name` and `td.value`. A repeated name gives repeated rows.
- `#back`: link to `form.html`.
- A POST with another content type is answered 400, a POST to any other path
  404, an unknown page 404 (`<h1 id="title">Not Found</h1>`).

## `/account` (dynamic)

Where the forms of `signup.html` and `login.html` are sent, by POST. The
answer is a page "Fixture: Account" whose `#result` says what happened:

- a sign-up (`action=signup`, `email`, `password`, `confirm`): "Account
  created for EMAIL.", or "The passwords differ.", "There is already an
  account for EMAIL.", "Give an email and a password."
- a login (`action=login`, `email`, `password`): "Welcome, EMAIL." or "Wrong
  email or password."
- anything else, and a GET: "No form was sent."

Accounts last as long as the site runs. `FixtureSite.signups` gives the
fields of every sign-up as they were sent, so a test can see what a browser
typed.

## `index.html` (also `/`)

- `#title` "Fixture site", `#intro`, headings `#pages-heading`, `#button-heading`.
- `#pages`: a list of links, one per page: `#link-form`, `#link-delayed`,
  `#link-long`, `#link-list`, `#link-events`, `#link-iframe`, `#link-shadow`,
  `#link-info`, `#link-dialogs`, `#link-covered`, `#link-article`. The
  account pages (`signup.html`, `login.html`, `keys.html`) are not linked:
  more links would move `#change`, which the handoff tests click where it is.
- `#link-new-tab`: opens `article.html` in a new tab (`target="_blank"`).
- `#change`: a button. `#message` reads "Not clicked yet", then "Clicked";
  `#click-count` counts the clicks from 0.

## `form.html`

`#form` posts to `/echo`:

| Id | Field | Name | Notes |
|---|---|---|---|
| `#name` | text | `name` | empty |
| `#city` | text | `city` | prefilled "Lisbon", for testing `clear` |
| `#password` | password | `password` | |
| `#message` | textarea | `message` | |
| `#country` | select | `country` | values `""`, `de`, `fr`, `jp`; labels "Choose a country", "Germany", "France", "Japan" |
| `#subscribe` | checkbox | `subscribe` | value `yes`, unchecked |
| `#plan-free`, `#plan-pro`, `#plan-team` | radio | `plan` | values `free` (checked), `pro`, `team`; inside `#plan` |
| `#submit` | submit button | | |

Current values, updated on every `input` and `change`: `#live-name`,
`#live-city`, `#live-password-length`, `#live-message`, `#live-country`
(the option value), `#live-subscribe` (`yes`/`no`), `#live-plan`, all inside
the table `#live`. `#country-events` lists the events the select received, in
order: "input change" after one choice.

`#search` is a second form that sends `#query` (name `q`) to `/echo` with GET;
its button is `#search-submit`. The URL becomes `/echo?q=...`.

## `signup.html` and `login.html`

`#form` posts to `/account`. Sign-up: `#email` (text), `#password` and
`#confirm` (password fields), `#submit`. Login: `#email`, `#password`,
`#submit`.

## `keys.html`

What a site shows once after a sign-up, all inside `#keys`:

- `#api-key`: a `<code>` holding `fx_live_4hT9qL2mZ8vR1nW6`.
- `#webhook-secret`: a read-only text field whose value is `whsec_P7d3Kc9Xb2Lq`.
- `#backup-codes`: a list of `#backup-code-1` (`4821-9037`) and
  `#backup-code-2` (`6604-1259`).
- `#pin`: `1234`, too short to be kept as a secret.

## `delayed.html`

Everything changes once, 600 ms after the script runs:

- `#status`: "Loading", then "Ready".
- `#appears`: not in the DOM, then added inside `#slot`.
- `#reveals`: in the DOM but hidden (`hidden` attribute), then visible.
- `#disappears`: visible, then removed from the DOM.
- `#hides`: visible, then `display: none` (still in the DOM).
- `#load-more`: a button. 600 ms after its first click `#loaded` is added
  inside `#more-slot`. `#load-count` counts its clicks.

## `long.html`

About 6700 pixels tall: eight sections `#section-1` to `#section-8`, 900
pixels each except the last.

- `#top` at the top, `#middle` (heading of section 4), `#end` at the very end.
- `#target`: a paragraph about 6500 pixels down, in the last screen.
- `#bottom-button` below it; `#bottom-status` reads "Bottom button not
  clicked", then "Bottom button clicked".
- `#scroll-y`: the rounded `scrollY`, updated on scroll, inside the fixed
  `#position` label in the top right corner.
- `#scroll-box`: a 160 pixel high box in section 4 that scrolls on its own.
  `#box-button` is at its end, out of view until the box itself is scrolled;
  `#box-status` reads "Box button not clicked", then "Box button clicked".

## `list.html`

`#cards` holds 12 `li.card`, ids `#card-1` to `#card-12`, each with
`data-sku` (`SKU-001` ...), `h2.title`, `a.link` (`href="article.html?item=N"`,
text "Details for item N"), `span.price` (`$24.00`) and `span.stock`
("In stock" or "Sold out"; items 4 and 8 are sold out). `#count` reads "12".
First card: "Walnut desk organiser", `$24.00`. Last: "Bamboo phone dock",
`$15.30`.

## `events.html`

Records `mousemove`, `mousedown`, `mouseup`, `click`, `dblclick`,
`contextmenu`, `wheel`, `keydown`, `keyup` and `input`, wherever on the page
they happen.

- `#target`: a 480 by 200 pixel button. `#target-clicks` counts its clicks.
- `#field`: a text input. `#field-value` mirrors its value.
- `#count-TYPE` for each type above (`#count-mousemove` ...), `#count-total`,
  `#count-untrusted` (events with `isTrusted` false), `#last-event` (type of
  the latest event), all inside the table `#counts`.
- `window.__events`: one object per event, in order. `#log` mirrors it as text,
  one JSON object per line, for scripts in an isolated world.
- `#reset` (or `window.__resetEvents()`) clears the events, counts, log, field
  and target clicks; the click on `#reset` itself is cleared too.

Fields of an event object:

| Events | Fields |
|---|---|
| all | `type`, `isTrusted`, `timeStamp`, `target` (`#id`, or the tag name when the element has no id) |
| mouse and wheel | `clientX`, `clientY`, `screenX`, `screenY`, `button`, `buttons`, `detail`, `altKey`, `ctrlKey`, `metaKey`, `shiftKey` |
| wheel | also `deltaX`, `deltaY`, `deltaMode` |
| keyboard | `key`, `code`, `keyCode`, `repeat`, `altKey`, `ctrlKey`, `metaKey`, `shiftKey` |
| input | `inputType`, `data`, `value` (the field's value after the event) |

The page fits in one screen, so the wheel does not move it. It cancels
`contextmenu`, so a right click leaves no browser menu open.

## `iframe.html` and `iframe-inner.html`

- Outer page: `#title`, `#outer-text`, the frame `#frame` (name `inner`, 600
  by 240 pixels, showing `iframe-inner.html`), and `#frame-message`: "none",
  then "clicked N" when the button in the frame is clicked.
- Inner page: `#inner-title` (its `<h1>`), `#inner-text`, `#inner-button`,
  `#inner-input`, and `#inner-status`: "Not clicked", then "Clicked N".

## `shadow.html`

- Ordinary page: `#title`, `#light-text`, the host `#host`, and
  `#light-status`: the number of clicks on the shadow button, from 0.
- Inside the open shadow root of `#host` (which `document.querySelector` does
  not reach, and the driver's selectors do): `#shadow-text`, `#shadow-button`,
  `#shadow-input`, and `#shadow-status`: "Not clicked", then "Clicked N".

## `info.html`

A table `#info` with `#webdriver` (`true` or `false`), `#language`,
`#languages` (comma separated), `#timezone`, `#user-agent`, `#viewport`
(`WIDTHxHEIGHT` of the window's inside) and `#cookie` (`document.cookie`, or
"(none)" when it is empty).

- `#set-cookie` stores `fixture=on` for a day (so it outlives the browser
  session) and refreshes `#cookie`.
- `#clear-cookie` deletes it.

## `dialogs.html`

| Button | Dialog | Result element |
|---|---|---|
| `#alert-button` | `alert("Fixture alert")` | `#alert-result`: "closed" |
| `#confirm-button` | `confirm("Fixture confirm?")` | `#confirm-result`: "accepted" or "dismissed" |
| `#prompt-button` | `prompt("Fixture prompt", "default answer")` | `#prompt-result`: "answer: TEXT" or "dismissed" |

Each result reads "not shown" at first. `#dialog-count` counts the dialogs
that have been closed.

- `dialogs.html?auto=alert` (or `confirm`, `prompt`) opens that dialog while
  the page is still loading.
- `#arm-beforeunload` makes the page ask before it is left;
  `#beforeunload-state` reads "off", then "armed". `#leave` is a link to
  `index.html` to leave by.

## `covered.html`

- `#covered`: a button in the middle of `#stage`, entirely under `#overlay`.
  `#covered-status` reads "Not clicked", then "Clicked".
- A click at the button's position lands on `#overlay`; `#overlay-clicks`
  counts those.
- `#remove-overlay`: a button outside the stage that removes `#overlay`;
  `#overlay-status` reads "present", then "removed".
- `#hidden-button` has `display: none`; `#invisible-button` has
  `visibility: hidden` (it keeps its box). `#hidden-status` counts clicks on
  either, and stays 0 unless a script clicks them.

## `article.html`

Everything is inside `#article`. In order:

- `#headline` (`<h1>`): "Keeping a tidy desk".
- `#lead`: "A tidy desk is *mostly* a matter of habit. The [fixture
  index](index.html) lists the other pages, and this sentence has **strong
  words** in it." The link is `#source-link`.
- `#steps-heading` (`<h2>`) "Three steps", `#steps-intro`, and the ordered
  list `#steps`: "Clear the surface", "Sort the papers", "Wipe the desk".
- `#points-heading` (`<h2>`) "Things to keep" and the unordered list
  `#points`: "A notebook", "One pen", "A lamp".
- `#facts-heading` (`<h2>`) "Time needed" and the table `#facts`: header
  "Task", "Minutes"; rows "Clearing" 5, "Sorting" 10, "Wiping" 2.
- `#closing`: "That is the whole routine."

Four things in the article must not appear when it is read as Markdown. Each
contains the text `must-not-be-read`: a `<style>`, a `<script>`,
`#hidden-attribute` (`hidden`) and `#hidden-style` (`display: none`).
