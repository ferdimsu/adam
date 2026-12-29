"""What can be done with one page: open addresses, look at it, act on it.

Looking is passive: everything Adam reads is evaluated in an isolated
JavaScript world, which the page's own scripts cannot see, and `Runtime.enable`
is never called. Acting goes through `HumanInput`, with real pointer and key
events on an element that is in view and on top; an action that cannot be
carried out fails at once with a `PageError`, and input the page did not
receive is caught afterwards (see `_watch`). A selector reaches into frames as
`frame >> selector`, and into shadow trees, closed ones included.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import random
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Concatenate, NamedTuple, NoReturn, TypeIs
from urllib.parse import urlsplit

from .cdp import CDPError, ConnectionClosed, Session, TargetClosed
from .human import Box, HumanInput, Point, point_in
from .snapshot import parse_snapshot, snapshot_script
from .steps import FRAME_SEPARATOR, Condition, join_frames, split_frames

_LIFECYCLE = {
    "load": "load",
    "domcontentloaded": "DOMContentLoaded",
    "networkidle": "networkIdle",
}
_SELECTOR_STATES = ("visible", "hidden", "attached")
_FORMATS = ("markdown", "text", "html")

_WORLD_NAME = "adam"
_OBJECT_GROUP = "adam"
# A navigation in flight destroys a world as soon as it is made; by the third
# try the new document is there.
_WORLD_TRIES = 3
_WORLD_RETRY_SECONDS = 0.05
# Chrome ends a script that runs longer than this, before the command times out.
_EVALUATE_LIMIT_MS = 20_000

_POLL_SECONDS = 0.1
# Back, reload, and navigations that input starts.
_NAVIGATION_SECONDS = 30.0
# From a navigation being asked for by the page to Chrome starting it.
_REQUEST_SECONDS = 2.0
# For a tab the page opened to appear, and to be gone again once closed.
_NEW_TAB_SECONDS = 1.0
# For how long after an action's input a window that opens is still taken for its
# doing: as long as Chrome lets a page open windows on the strength of an input.
_LATE_TAB_SECONDS = 5.0
# What a tab can show. A window opened to an address of any other scheme, a link
# to another program such as slack:, never shows a page.
_PAGE_SCHEMES = frozenset({"http", "https", "about", "data", "blob", "file"})
# From Chrome aborting the navigation of a tab that is closing to its saying the tab is gone.
_CLOSING_SECONDS = 0.3
_SCROLL_POLL_SECONDS = 0.04
_SCROLL_SETTLE_SECONDS = 2.0
_WHEEL_ROUNDS = 3
# Spots tried when the pointer must leave a box to scroll the page.
_AIM_TRIES = 6
# Farther than this a person takes the scroll bar or the End key, and the page jumps.
_WHEEL_SCREENS = 12
# Points tried on an element before it counts as covered.
_HIT_TRIES = 4
_TYPE_AHEAD_TRIES = 2
_VALUE_ECHO_LIMIT = 200
# From a press on a button to the file chooser it opens.
_CHOOSER_SECONDS = 3.0
# For a frame to take the pointer once it is in the page, and then the focus.
_FRAME_POINTER_SECONDS = 3.0
_FRAME_FOCUS_SECONDS = 1.0
# For a page to say whether it takes what is carried over it, and to hear of the drop.
_DROP_SECONDS = 2.0
# How many frames a snapshot looks into, and how deep into frames inside frames.
_SNAPSHOT_FRAMES = 12
_SNAPSHOT_DEPTH = 3
# How many closed shadow trees of one document are opened, and how often at
# most a document is searched for them while something is waited for.
_CLOSED_ROOTS = 200
_CLOSED_SEARCH_SECONDS = 1.0
# How long a page has to show that it received input, before the input counts
# as lost. Chrome counts an event when it hands it to the page, before it
# answers that the event was sent (Chrome 158), so this is for a
# page too busy to answer at all.
_RECEIVED_SECONDS = 1.0
# Keys that a list of suggestions the browser shows under a field, of earlier
# entries or saved addresses, takes for itself while it is open.
_SUGGESTION_KEY = re.compile(
    r"(arrow)?(up|down|left|right)|page(up|down)|esc(ape)?|enter|return|del(ete)?|tab",
    re.IGNORECASE,
)

_FRAME_CHANGED = (
    "A frame changed or went away while it was being used. Take a snapshot to see the "
    "page as it is now, then try again."
)
_CHOOSER_NOTE = (
    "This opened a file chooser, which was closed again without a file. To give it "
    "files, use the upload step on the same element."
)
_NEW_TAB_NOTE = (
    'This opened a new window, which is now your tab "{tab}": pass "tab": "{tab}" to work '
    "in it. This tab stays as it is. A window that hands a result back to this page, as a "
    "sign-in does, may close itself when it is done; then carry on here. Otherwise close it "
    "with browser_close once you no longer need it."
)
_NO_ROOM_NOTE = (
    "This opened a new window, which was closed again: as many tabs are open as are "
    "allowed. Close a tab you no longer need with browser_close, then do this again. Going "
    "to its address in another tab is no substitute where the window hands a result back "
    "to this page, as a sign-in does."
)
_APP_LINK_NOTE = (
    "This opened a window for a link to another program, which this browser does not "
    "open; the window was closed. Use the site in the browser instead."
)
_STUCK_NOTE = (
    "This opened a new window, which was closed again because it did not answer: most "
    "likely it showed a dialog the moment it opened, before it could be taken up, and such "
    "a dialog cannot be answered from here. Try once more; if it ends the same way, tell "
    "your operator which page does it."
)
_CLOSED_TAB_NOTE = "This opened a new tab, which was closed again."
_MOVED_ON_NOTE = (
    "The page moved on by itself as the text went in, so Enter was not pressed."
)
_NOT_RECEIVED = (
    "{doing} did not reach the page: the browser took the input, but the page received "
    "none of it. Do the step once more: the first input after the browser has started is "
    "sometimes lost. If it fails again, the browser itself is probably showing something "
    "over this tab, a dialog or prompt of its own that screenshots do not show, and until "
    "it is gone no click or key gets through: open the page again in a new tab and close "
    "this one. A "
    "person you hand the tab to sees and reaches no more of it than you do, so do not "
    "ask for one; if a new tab ends the same way, tell your operator which page does it."
)

_LIBRARY = r"""
(() => {
  if (globalThis.__adam) return;
  const lib = {};
  const squash = (text) => String(text ?? '').replace(/\s+/g, ' ').trim();

  // Shadow trees. An open one is the host's `shadowRoot`. A closed one is hidden
  // from every script, ours included, so page.py asks Chrome for it and hands it in.
  const closedRoots = new WeakMap();
  const shadowOf = (el) => el.shadowRoot || closedRoots.get(el) || null;
  lib.shadowOf = shadowOf;

  lib.adopt = (roots) => {
    const fresh = roots.filter((root) => !closedRoots.has(root.host));
    for (const root of fresh) closedRoots.set(root.host, root);
    return fresh.length;
  };

  // A document or an element, and every shadow tree in it: where a selector is looked for.
  const trees = (top) => {
    const found = [top];
    const own = top.nodeType === Node.ELEMENT_NODE && shadowOf(top);
    if (own) found.push(...trees(own));
    const walker = document.createTreeWalker(top, NodeFilter.SHOW_ELEMENT);
    for (let el = walker.nextNode(); el; el = walker.nextNode()) {
      const root = shadowOf(el);
      if (root) found.push(...trees(root));
    }
    return found;
  };
  lib.trees = trees;

  const within = (top, selector) =>
    trees(top).flatMap((tree) => [...tree.querySelectorAll(selector)]);

  // Every element a selector means. A selector that comes as a list leads
  // inwards: each part is looked for inside what the part before it matched.
  const all = (selector) => {
    try {
      let found = [document];
      for (const part of Array.isArray(selector) ? selector : [selector]) {
        found = [...new Set(found.flatMap((top) => within(top, part)))];
      }
      return found;
    } catch { return null; }
  };

  // The slot a node is shown in. A slot in a closed tree does not give itself away.
  const slotOf = (node) => {
    if (node.assignedSlot) return node.assignedSlot;
    const root = node.parentElement && closedRoots.get(node.parentElement);
    if (!root) return null;
    return [...root.querySelectorAll('slot')]
      .find((slot) => slot.assignedNodes().includes(node)) || null;
  };

  // The element around a node as the page is drawn: its slot, its parent, or
  // the host of the shadow tree it is at the top of.
  const around = (node) =>
    slotOf(node) || node.parentElement || (node.parentNode && node.parentNode.host) || null;

  const holds = (el, node) => {
    for (; node; node = around(node)) if (node === el) return true;
    return false;
  };

  // What is on top at a point. Each tree answers with its own element there,
  // which for a shadow tree's content is the host, so the question goes inwards.
  // A host's own words are drawn where a slot of its shadow tree puts them,
  // inside a button there for one. Text is no element, so a point on it is
  // answered with the host.
  const slotAt = (host, x, y) => {
    const range = document.createRange();
    for (const node of host.childNodes) {
      if (node.nodeType !== Node.TEXT_NODE) continue;
      range.selectNodeContents(node);
      const on = [...range.getClientRects()].some((box) =>
        x >= box.left && x <= box.right && y >= box.top && y <= box.bottom);
      if (on) return slotOf(node);
    }
    return null;
  };

  const topAt = (x, y) => {
    let el = document.elementFromPoint(x, y);
    for (let root; el && (root = shadowOf(el)); ) {
      const inner = root.elementFromPoint(x, y);
      if (!inner || inner === el || inner.getRootNode() !== root) return slotAt(el, x, y) || el;
      el = inner;
    }
    return el;
  };

  const activeNow = () => {
    let active = document.activeElement;
    for (let root; active && (root = shadowOf(active)) && root.activeElement; ) {
      active = root.activeElement;
    }
    return active;
  };

  const shown = (el) => {
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && el.checkVisibility({ visibilityProperty: true });
  };

  // The element a selector means: the first match a person can see, else the first match.
  const pick = (selector) => {
    const found = all(selector);
    if (found === null) return { invalid: true };
    if (!found.length) return { missing: true };
    return { el: found.find(shown) || found[0], matches: found.length };
  };

  const name = (el) => {
    let tag = '<' + el.localName;
    if (el.id) tag += ' id="' + el.id + '"';
    else if (el.classList.length) {
      tag += ' class="' + [...el.classList].slice(0, 3).join(' ') + '"';
    }
    const label = squash(el.innerText || firstWords(el) || el.getAttribute('aria-label'));
    return tag + '>' + (label ? ' "' + label.slice(0, 40) + '"' : '');
  };

  // The first words an element shows where innerText has none: those a slot or
  // a shadow tree brings in. Only enough to tell the element by, so that
  // naming a host that holds half the page does not mean reading all of it.
  const firstWords = (el) => {
    let text = '';
    const walk = (node) => {
      if (text.length >= 60) return;
      if (node.nodeType === Node.TEXT_NODE) text += node.nodeValue.replace(/\s+/g, ' ');
      if (node.nodeType !== Node.ELEMENT_NODE || NOT_CONTENT.has(node.localName)) return;
      const inside = node.localName === 'slot'
        ? node.assignedNodes({ flatten: true }) : (shadowOf(node) || node).childNodes;
      for (const child of inside) walk(child);
    };
    walk(el);
    return text;
  };

  const whyHidden = (el) => {
    const style = getComputedStyle(el);
    if (style.display === 'none') return 'it has display: none';
    if (style.visibility !== 'visible') return 'it has visibility: ' + style.visibility;
    if (!el.checkVisibility()) return 'an element around it is not displayed';
    return 'it has no size';
  };

  // The part of an element's box that is on screen: inside the window and
  // inside every ancestor that clips what it holds.
  const seen = (el) => {
    const rect = el.getBoundingClientRect();
    let left = Math.max(rect.left, 0), top = Math.max(rect.top, 0);
    let right = Math.min(rect.right, innerWidth), bottom = Math.min(rect.bottom, innerHeight);
    let position = getComputedStyle(el).position;
    for (let node = around(el); node; node = around(node)) {
      if (position === 'fixed') break;
      if (node === document.body || node === document.documentElement) break;
      const style = getComputedStyle(node);
      // An absolutely positioned box is clipped only by the ancestors it is placed in.
      if (position === 'absolute' && style.position === 'static') continue;
      position = style.position;
      if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
      if (!node.clientWidth && !node.clientHeight) continue;
      const box = node.getBoundingClientRect();
      left = Math.max(left, box.left + node.clientLeft);
      top = Math.max(top, box.top + node.clientTop);
      right = Math.min(right, box.left + node.clientLeft + node.clientWidth);
      bottom = Math.min(bottom, box.top + node.clientTop + node.clientHeight);
    }
    if (right - left < 1 || bottom - top < 1) return null;
    return { x: left, y: top, width: right - left, height: bottom - top };
  };

  const scroller = () => document.scrollingElement || document.documentElement;

  const isFrame = (el) => el.localName === 'iframe' || el.localName === 'frame';

  // Where a frame shows its document: its box without border and padding.
  const frameInside = (el) => {
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    const px = (value) => parseFloat(value) || 0;
    return {
      x: rect.x + el.clientLeft + px(style.paddingLeft),
      y: rect.y + el.clientTop + px(style.paddingTop),
      width: el.clientWidth - px(style.paddingLeft) - px(style.paddingRight),
      height: el.clientHeight - px(style.paddingTop) - px(style.paddingBottom),
    };
  };

  // Whether the pointer is over the element, or over a label of it.
  lib.hovered = (selector) => {
    const { el } = pick(selector);
    if (!el) return null;
    return el.matches(':hover') || [...(el.labels || [])].some((label) => label.matches(':hover'));
  };

  // What has come of a drag of the kind Chrome runs itself (see `drag` in
  // page.py). Chrome tells each document the drag passes over; these listeners
  // only count, and no script of the page can see them.
  const drag = { watching: false };
  lib.watchDrag = () => {
    Object.assign(drag, { started: false, overs: 0, dropped: false, ended: false });
    if (drag.watching) return;
    drag.watching = true;
    addEventListener('dragstart', () => { drag.started = true; }, true);
    addEventListener('dragover', () => { drag.overs += 1; }, true);
    addEventListener('drop', () => { drag.dropped = true; }, true);
    addEventListener('dragend', () => { drag.ended = true; }, true);
  };
  lib.dragState = () => ({ ...drag });

  // The element itself, for Chrome to be asked about.
  lib.element = (selector) => pick(selector).el || null;

  lib.frame = (selector) => {
    const found = pick(selector);
    if (!found.el) return found;
    return isFrame(found.el) ? { shown: shown(found.el) } : { other: name(found.el) };
  };

  lib.measure = (selector) => {
    const found = pick(selector);
    if (!found.el) return found;
    const el = found.el;
    const result = {
      name: name(el),
      frame: isFrame(el),
      viewport: [innerWidth, innerHeight],
      origin: [scrollX, scrollY],
      disabled: el.matches(':disabled'),
      // Pressing these opens a list or a dialog that the system draws, outside the page.
      opens: el.localName === 'select' && !el.multiple && el.size <= 1 ? 'list'
        : el.localName === 'input' && el.type === 'file' ? 'files' : null,
      many: el.localName === 'input' && el.multiple,
    };
    if (!shown(el)) return { ...result, hidden: whyHidden(el) };
    if (isFrame(el)) result.inner = frameInside(el);
    const rect = el.getBoundingClientRect();
    const part = seen(el);
    const fits = part !== null &&
      part.width >= Math.min(rect.width, innerWidth) - 1 &&
      part.height >= Math.min(rect.height, innerHeight) - 1;
    // How far the page must move to put the element in the middle of the window.
    const inside = rect.top >= 0 && rect.bottom <= innerHeight;
    const across = rect.top <= 0 && rect.bottom >= innerHeight;
    let dy = 0;
    if (!inside && !across) {
      dy = rect.height >= innerHeight ? rect.top : rect.top + rect.height / 2 - innerHeight / 2;
    }
    const room = dy > 0 ? scroller().scrollHeight - innerHeight - scrollY : scrollY;
    return {
      ...result,
      box: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
      seen: part,
      fits,
      dy: Math.sign(dy) * Math.min(Math.abs(dy), Math.max(room, 0)),
    };
  };

  // For each point: null when the element (or its label) is on top there, else what is.
  lib.hit = (selector, points) => {
    const { el } = pick(selector);
    if (!el) return null;
    return points.map(([x, y]) => {
      const top = topAt(x, y);
      if (!top) return 'nothing';
      if (holds(el, top)) return null;
      const label = top.closest('label');
      return label && label.control === el ? null : name(top);
    });
  };

  lib.reveal = (selector) => {
    const { el } = pick(selector);
    if (el) el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  };

  // Every scroll offset a wheel at this point could change.
  lib.scrolls = (x, y) => {
    const offsets = [scrollX, scrollY];
    for (let node = topAt(x, y); node; node = around(node)) {
      offsets.push(node.scrollLeft, node.scrollTop);
    }
    return offsets.join(',');
  };

  // What a wheel turned at a point would move: a box that scrolls on its own
  // (or a frame), the page, or nothing.
  const wheelTaker = (x, y, dy) => {
    for (let node = topAt(x, y); node; node = around(node)) {
      if (node === document.body || node === document.documentElement) break;
      if (node.localName === 'iframe') return 'box';
      if (!/auto|scroll/.test(getComputedStyle(node).overflowY)) continue;
      const room = dy > 0
        ? node.scrollHeight - node.clientHeight - node.scrollTop : node.scrollTop;
      if (room >= 1) return 'box';
    }
    const room = dy > 0 ? scroller().scrollHeight - innerHeight - scrollY : scrollY;
    return room >= 1 ? 'page' : 'nothing';
  };

  // The pointer's place and some others (given as shares of the window), each
  // with what a wheel moves there.
  lib.wheelSpots = (x, y, shares, dy) => ({
    viewport: [innerWidth, innerHeight],
    spots: [
      [x, y],
      ...shares.map(([sx, sy]) => [Math.round(sx * innerWidth), Math.round(sy * innerHeight)]),
    ].map(([sx, sy]) => ({ x: sx, y: sy, takes: wheelTaker(sx, sy, dy) })),
  });

  lib.extent = () => ({
    scroll_y: Math.round(scrollY),
    page_height: scroller().scrollHeight,
    viewport_height: innerHeight,
  });

  lib.nudge = (dy) => scrollBy({ top: dy, behavior: 'instant' });

  lib.jump = (to) => scrollTo({
    top: to === 'top' ? 0 : scroller().scrollHeight, behavior: 'instant',
  });

  lib.where = () => ({ url: location.href, title: document.title });

  // Where the window is on the screen, and how large it is outside and in.
  lib.placement = () => [screenX, screenY, outerWidth, outerHeight, innerWidth, innerHeight];

  // The HTTP status the document arrived with; 0 when it did not come over HTTP.
  lib.status = () => {
    const [entry] = performance.getEntriesByType('navigation');
    return (entry && entry.responseStatus) || null;
  };

  lib.presence = (selector) => {
    const found = all(selector);
    if (found === null) return { invalid: true };
    return { attached: found.length > 0, visible: found.some(shown) };
  };

  lib.shows = (text) => {
    const body = document.body;
    if (!body) return false;
    const wanted = squash(text);
    return squash(body.innerText).includes(wanted) ||
      (composed(body) && squash(markdown(body, true)).includes(wanted));
  };

  // Whether the element took the keyboard focus, and what its field holds now.
  lib.focus = (selector, caretToEnd) => {
    const { el } = pick(selector);
    if (!el) return null;
    const active = activeNow();
    const label = el.closest('label');
    const focused = !!active && active !== document.body &&
      (holds(el, active) || (!!label && label.control === active));
    if (!focused) return { focused, active: active ? name(active) : null };
    const text = typeof active.value === 'string';
    if (caretToEnd && text) {
      // Some field types (email, number) have no caret to place.
      try { active.setSelectionRange(active.value.length, active.value.length); } catch {}
    }
    return { focused, value: text && active.type !== 'password' ? active.value : null };
  };

  // How many presses, releases, keys and edits have reached this document.
  // Chrome counts each such event it dispatches here (performance.eventCounts),
  // whatever the page's own scripts do with it, and never one that a script
  // dispatched; nothing needs to listen for them.
  const INPUTS = [
    'pointerdown', 'pointerup', 'mousedown', 'mouseup', 'click', 'auxclick', 'dblclick',
    'contextmenu', 'keydown', 'keypress', 'keyup', 'beforeinput', 'input',
    'compositionstart', 'compositionend',
  ];
  // What takes a press at a point here, or without a point the keys: another
  // document ('frame'), a field the browser may show suggestions of its own
  // for ('field', keys only), or this document.
  const OTHER_DOCUMENT = new Set(['iframe', 'frame', 'object', 'embed', 'fencedframe']);
  const receiver = (point) => {
    const el = point ? topAt(point[0], point[1]) : activeNow();
    if (el && OTHER_DOCUMENT.has(el.localName)) return 'frame';
    if (!point && el && (el.localName === 'input' || el.localName === 'textarea')) return 'field';
    return 'document';
  };
  lib.receiver = receiver;

  lib.inputs = (point) => {
    const counts = performance.eventCounts;
    if (!counts) return null;
    const count = INPUTS.reduce((sum, type) => sum + (counts.get(type) || 0), 0);
    return { count, receiver: receiver(point) };
  };

  const unusable = (el) => el.matches(':disabled');

  // The option of a select that a value or a visible label means.
  lib.option = (selector, value) => {
    const found = pick(selector);
    if (!found.el) return found;
    const el = found.el;
    if (el.localName !== 'select') return { other: name(el) };
    const options = [...el.options];
    const wanted = squash(value);
    const option = options.find((o) => o.value === value) ||
      options.find((o) => squash(o.label) === wanted) ||
      options.find((o) => squash(o.label).toLowerCase() === wanted.toLowerCase());
    if (!option) {
      return { options: options.slice(0, 30).map((o) => o.value + ' (' + squash(o.label) + ')') };
    }
    if (unusable(el) || unusable(option)) return { disabled: true };
    return {
      index: option.index,
      value: option.value,
      label: squash(option.label),
      chosen: option.selected && el.selectedOptions.length === 1,
    };
  };

  // Chrome's type-ahead, played through: a key typed into a closed select
  // within a second of the last one adds to what was typed, and the select
  // moves to the next option whose label starts with that, looking from the
  // chosen one on and around; the same first key again steps to the next
  // option with that initial. Returns each key with the option it leads to,
  // or null when typing the label does not end on the option.
  const keysTo = (el, target) => {
    const labels = [...el.options].map((o) =>
      unusable(o) ? '' : (o.label || o.text).replace(/^[\s ]+/, '').toLowerCase());
    const keys = [];
    let chosen = el.selectedIndex, typed = '', repeated = '';
    for (const key of labels[target]) {
      if (chosen === target) break;
      if (!/[a-z0-9]/.test(key)) return null;
      typed += key;
      let start = typed, from = chosen + 1;
      if (key === repeated) start = key;
      else if (typed.length > 1) [repeated, from] = ['', chosen];
      else repeated = key;
      for (let step = 0; step < labels.length; step++) {
        const index = (from + step) % labels.length;
        if (labels[index].startsWith(start)) { chosen = index; break; }
      }
      keys.push([key, chosen]);
    }
    return chosen === target ? keys : null;
  };

  // When a key was last typed into each select, which remembers it for a second.
  const typedInto = new WeakMap();
  const TYPE_AHEAD_MEMORY_MS = 1100;

  // Where a closed select stands for choosing by keyboard: the option chosen
  // now, the keys from there to the wanted one, and for how long the select
  // would still add them to keys typed before. Null when keys would not reach
  // the select at all. `typed` says a key has just been typed into it.
  lib.typeAhead = (selector, target, typed) => {
    const { el } = pick(selector);
    if (!el || el.localName !== 'select' || el.multiple || el.size > 1) return null;
    if (el.selectedIndex < 0 || !shown(el)) return null;
    if (!typed) el.focus({ preventScroll: true });
    if (activeNow() !== el) return null;
    const rest = typedInto.has(el)
      ? Math.max(0, typedInto.get(el) + TYPE_AHEAD_MEMORY_MS - performance.now()) : 0;
    if (typed) typedInto.set(el, performance.now());
    return { chosen: el.selectedIndex, keys: keysTo(el, target), rest };
  };

  lib.choose = (selector, index) => {
    const { el } = pick(selector);
    if (!el || el.localName !== 'select') return;
    el.selectedIndex = index;
    el.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };

  lib.extract = (selector, fields, limit) => {
    const rows = all(selector);
    if (rows === null) return { invalid: selector };
    const get = (el, what) => {
      if (!el) return null;
      if (what === 'text') return squash(textOf(el));
      if (what === 'html') return htmlOf(el);
      const attribute = what.slice(1);
      if (!el.hasAttribute(attribute)) return null;
      // Addresses come back whole, so they can be opened as they are.
      const whole = attribute === 'href' || attribute === 'src' ? el[attribute] : null;
      return typeof whole === 'string' ? whole : el.getAttribute(attribute);
    };
    try {
      return {
        rows: rows.slice(0, limit).map((row) => Object.fromEntries(
          Object.entries(fields).map(([key, spec]) => [
            key,
            typeof spec === 'string'
              ? get(row, spec) : get(within(row, spec.selector)[0], spec.get),
          ]),
        )),
      };
    } catch (error) {
      if (error instanceof DOMException && error.name === 'SyntaxError') {
        const bad = Object.values(fields).find((spec) => {
          if (typeof spec === 'string') return false;
          try { document.querySelector(spec.selector); return false; } catch { return true; }
        });
        return { invalid: bad ? bad.selector : selector };
      }
      throw error;
    }
  };

  const NOT_CONTENT = new Set([
    'script', 'style', 'noscript', 'template', 'head', 'svg', 'canvas', 'video', 'audio',
    'object', 'embed', 'input', 'option', 'optgroup', 'datalist',
  ]);
  const MARKS = {
    strong: '**', b: '**', em: '*', i: '*', code: '`', kbd: '`', samp: '`', del: '~~', s: '~~',
  };

  // What an element shows, as markdown; `plain` leaves the marks out. Unlike
  // innerText it follows the page as it is drawn, through shadow trees and slots.
  const markdown = (root, plain = false) => {
    const tidy = (text) => text.replace(/[^\S\n]+/g, ' ').replace(/ ?\n ?/g, '\n')
      .replace(/\n{2,}/g, '\n').trim();

    // Gathers the blocks of one container; loose text collects in `line` until a block ends it.
    const writer = () => {
      const w = { blocks: [], line: '' };
      w.end = () => {
        const text = tidy(w.line);
        w.line = '';
        if (text) w.blocks.push(text);
      };
      w.put = (block) => {
        w.end();
        if (block) w.blocks.push(block);
      };
      return w;
    };

    const inside = (el, w) => {
      for (const node of (shadowOf(el) || el).childNodes) walk(node, w);
    };

    const blocksOf = (el) => {
      const w = writer();
      inside(el, w);
      w.end();
      return w.blocks;
    };

    const inline = (el) => squash(blocksOf(el).join(' '));

    const wrap = (el, open, close, w) => {
      const text = inline(el);
      if (!text) return;
      const raw = el.textContent;
      w.line += (/^\s/.test(raw) ? ' ' : '') + open + text + close + (/\s$/.test(raw) ? ' ' : '');
    };

    const link = (el, w) => {
      const href = (el.getAttribute('href') || '').trim();
      if (plain || !href || href === '#' || /^javascript:/i.test(href)) inside(el, w);
      else wrap(el, '[', '](' + el.href + ')', w);
    };

    // Whether an element that is no item holds items of the list it is in, not
    // only of one inside it. Each element is looked through once in a read.
    const holding = new Map();
    const shownIn = (el) => el.localName === 'slot'
      ? el.assignedNodes({ flatten: true }) : (shadowOf(el) || el).childNodes;
    const holdsItems = (el) => {
      if (!holding.has(el)) {
        holding.set(el, [...shownIn(el)].some((node) => node.nodeType === Node.ELEMENT_NODE &&
          !NOT_CONTENT.has(node.localName) && drawn(node) &&
          (node.localName === 'li' || (!/^(ul|ol)$/.test(node.localName) && holdsItems(node)))));
      }
      return holding.get(el);
    };

    // Its items, also those inside a wrapper or a slot, and whatever else it
    // shows between them: pages often put the list below an item beside it.
    const list = (el) => {
      const lines = [], between = writer();
      let number = el.localName === 'ol' ? el.start : 0;
      let indent = '';
      const add = (mark, text) => lines.push(mark + text.replace(/\n/g, '\n' + ' '.repeat(mark.length)));
      const flush = () => {
        between.end();
        for (const block of between.blocks.splice(0)) add(indent, block);
      };
      const gather = (nodes) => {
        for (const node of nodes) {
          if (node.nodeType === Node.ELEMENT_NODE) {
            if (!drawn(node)) continue;
            if (node.localName === 'li') {
              flush();
              const mark = plain ? '' : el.localName === 'ol' ? number++ + '. ' : '- ';
              const text = blocksOf(node).join('\n');
              if (text) add(mark, text);
              indent = ' '.repeat(mark.length);
              continue;
            }
            if (node.localName === 'slot' || (!/^(ul|ol)$/.test(node.localName) && holdsItems(node))) {
              gather(shownIn(node));
              continue;
            }
          }
          walk(node, between);
        }
      };
      gather((shadowOf(el) || el).childNodes);
      flush();
      return lines.join('\n');
    };

    const table = (el) => {
      const rows = [...el.rows].filter((row) => row.checkVisibility())
        .map((row) => [...row.cells].map((cell) => inline(cell).replace(/\|/g, '\\|')))
        .filter((cells) => cells.length);
      if (!rows.length) return '';
      if (plain) return rows.map((cells) => cells.join('\t')).join('\n');
      const width = Math.max(...rows.map((cells) => cells.length));
      const line = (cells) =>
        '| ' + Array.from({ length: width }, (_, i) => cells[i] ?? '').join(' | ') + ' |';
      const lines = [line(rows[0]), line(Array(width).fill('---')), ...rows.slice(1).map(line)];
      const caption = el.caption ? inline(el.caption) : '';
      return (caption ? caption + '\n\n' : '') + lines.join('\n');
    };

    // An element with `display: contents`, as every slot has, is given no box
    // of its own, which checkVisibility takes for not being there.
    const drawn = (el) => el.checkVisibility() || getComputedStyle(el).display === 'contents';

    const walk = (node, w) => {
      if (node.nodeType === Node.TEXT_NODE) {
        const parent = node.parentElement;
        if (!parent || getComputedStyle(parent).visibility === 'visible') {
          w.line += node.nodeValue.replace(/\s+/g, ' ');
        }
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const tag = node.localName;
      if (NOT_CONTENT.has(tag) || !drawn(node)) return;
      const heading = /^h([1-6])$/.exec(tag);
      if (heading) {
        const text = inline(node);
        w.put(text && (plain ? '' : '#'.repeat(Number(heading[1])) + ' ') + text);
        return;
      }
      switch (tag) {
        case 'br': w.line += '\n'; return;
        case 'hr': w.put(plain ? '' : '---'); return;
        case 'pre': {
          const text = node.innerText.replace(/\s+$/, '');
          w.put(plain ? text : '```\n' + text + '\n```');
          return;
        }
        case 'ul': case 'ol': w.put(list(node)); return;
        case 'table': w.put(table(node)); return;
        case 'blockquote':
          w.put(
            plain ? blocksOf(node).join('\n\n') : blocksOf(node).join('\n\n').split('\n')
              .map((line) => line ? '> ' + line : '>').join('\n'),
          );
          return;
        case 'textarea': w.line += node.value; return;
        case 'select':
          w.line += [...node.selectedOptions].map((o) => squash(o.label)).join(', ');
          return;
        case 'img': {
          const alt = squash(node.alt);
          if (alt) {
            w.line += plain
              ? alt : '![' + alt + '](' + (/^https?:/.test(node.src) ? node.src : '') + ')';
          }
          return;
        }
        case 'iframe':
          // Its document is out of reach from here, but its address can be opened.
          w.put(!plain && /^https?:/.test(node.src) ? '[iframe](' + node.src + ')' : '');
          return;
        case 'slot':
          for (const assigned of node.assignedNodes({ flatten: true })) walk(assigned, w);
          return;
      }
      const block = !/^(inline|contents|ruby)/.test(getComputedStyle(node).display);
      if (block) w.end();
      if (tag === 'a') link(node, w);
      else if (MARKS[tag] && !plain) wrap(node, MARKS[tag], MARKS[tag], w);
      else inside(node, w);
      if (block) w.end();
    };

    const w = writer();
    walk(root, w);
    w.end();
    return w.blocks.join('\n\n');
  };

  // Whether what an element shows is spread over more than one tree, so that
  // innerText and outerHTML give only a part of it.
  const composed = (el) =>
    el.localName === 'slot' || el.querySelector('slot') !== null || trees(el).length > 1;

  const textOf = (el) => composed(el) ? markdown(el, true) : el.innerText ?? el.textContent;
  lib.text = (el) => squash(textOf(el));

  // An element's HTML with its shadow trees written out, as templates.
  const htmlOf = (el) => {
    const roots = trees(el).slice(1);
    if (!roots.length || !el.getHTML) return el.outerHTML;
    const quoted = (value) => value.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
    const tag = [...el.attributes].map((a) => ' ' + a.name + '="' + quoted(a.value) + '"');
    return '<' + el.localName + tag.join('') + '>' + el.getHTML({ shadowRoots: roots }) +
      '</' + el.localName + '>';
  };

  lib.read = (selector, format, limit) => {
    let root = document.body || document.documentElement;
    if (selector !== null) {
      const found = pick(selector);
      if (!found.el) return found;
      root = found.el;
    } else if (format === 'html') {
      root = document.documentElement;
    }
    let content;
    if (format === 'html') {
      content = htmlOf(root);
    } else if (format === 'text') {
      content = textOf(root).replace(/\n{3,}/g, '\n\n').trim();
    } else {
      content = markdown(root);
    }
    let cut = content.slice(0, limit);
    // Half of a character pair cannot travel on its own.
    if (/[\ud800-\udbff]$/.test(cut)) cut = cut.slice(0, -1);
    return { content: cut, truncated: cut.length < content.length };
  };

  // What an element holds, whole: a field's value, else the text it shows.
  lib.held = (selector) => {
    const found = pick(selector);
    if (!found.el) return found;
    const el = found.el;
    const field = ['input', 'textarea', 'select'].includes(el.localName);
    return { value: field ? el.value : textOf(el).trim() };
  };

  globalThis.__adam = lib;
})()
"""


class PageError(Exception):
    """An action on the page that could not be carried out.

    `code` is one of SELECTOR_NOT_FOUND, NOT_VISIBLE, NOT_CLICKABLE, TIMEOUT,
    NAVIGATION_FAILED, EVALUATION_FAILED, INPUT_NOT_RECEIVED, INVALID. The
    message is written for the model that asked for the action.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ClosedByPage(TargetClosed):
    """The input an action sent made the page close its own window, as a sign-in
    window does once it is done. The input was taken; nothing more can be done there."""


class Picture(NamedTuple):
    """A screenshot as PNG, and whether all of what was asked for is on it."""

    png: bytes
    whole: bool


def _action[**P, T](
    method: Callable[Concatenate[Page, P], Awaitable[T]],
) -> Callable[Concatenate[Page, P], Awaitable[T]]:
    """Marks an action on the page; the tabs open when it starts are not its doing."""

    @functools.wraps(method)
    async def acting(self: Page, *args: P.args, **kwargs: P.kwargs) -> T:
        # The decorator is Page's own, only defined outside the class to wrap its methods.
        # Before the turn, which goes by how many windows belong together.
        await self.take_up_late_tabs()
        async with self._turn():  # pyright: ignore[reportPrivateUsage]
            # A file chooser from before, such as one a person answered, is not this action's.
            self._chooser = None  # pyright: ignore[reportPrivateUsage]
            self._sending = False  # pyright: ignore[reportPrivateUsage]
            async with self._late:  # pyright: ignore[reportPrivateUsage]
                # Not while another call is dealing with a late window.
                self._acting = True  # pyright: ignore[reportPrivateUsage]
            try:
                await self._note_tabs()  # pyright: ignore[reportPrivateUsage]
                self._begun = self._departures  # pyright: ignore[reportPrivateUsage]
                self._begun_in = self._shown  # pyright: ignore[reportPrivateUsage]
                return await method(self, *args, **kwargs)
            except TargetClosed as error:
                sending = self._sending  # pyright: ignore[reportPrivateUsage]
                if sending and await self._closed_itself():  # pyright: ignore[reportPrivateUsage]
                    raise ClosedByPage(str(error)) from error
                raise
            finally:
                self._acting = False  # pyright: ignore[reportPrivateUsage]

    return acting


@dataclass(frozen=True)
class _Doc:
    """One document of the page that is not its own: that of a frame inside it."""

    session: Session
    frame: str


# One document on the way to an element: the document (None: the page's own),
# the selector's parts for it, and where its top left corner is in the window.
type _Level = tuple[_Doc | None, list[str], tuple[float, float]]


@dataclass(frozen=True)
class _Place:
    """Where a selector leads once the frames it names are entered."""

    # None: the page's own document, whichever that is by now.
    doc: _Doc | None
    # The parts of the selector that are for that document: the last one, and
    # before it those naming elements, not frames, that it is looked for inside.
    selector: list[str]
    # Whether every frame on the way is displayed.
    shown: bool = True


@dataclass(frozen=True)
class _Aim:
    """Where input goes to act on an element, and the documents on the way there."""

    point: Point
    levels: list[_Level]


@dataclass(frozen=True)
class _Mark:
    """How many inputs one document had received, as counted in its isolated world."""

    doc: _Doc
    world: int
    count: int


@dataclass(frozen=True)
class _Watch:
    """How much input the documents an action sends it to had received before it began.

    No marks: nothing is watched, because it could not be told (see `_watch`).
    """

    marks: list[_Mark]
    # The main frame's changes of address by then.
    commits: int


class Page:
    """One page of the browser, driven through its CDP session.

    Results that are dictionaries gain `dialogs` for the JavaScript dialogs the
    action opened, `new_tab` (`new_tabs`) for the tabs it opened, and
    `file_chooser` for a file chooser it opened that `upload` did not answer.
    While `close_new_tabs` is on, a new tab is handed to `adopt`, or closed when
    there is no room for it; while it is off, as while a person has the page,
    new tabs are left alone. A tab open before the action began is never touched.
    """

    def __init__(
        self,
        session: Session,
        human: HumanInput,
        *,
        rng: random.Random | None = None,
        drain: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """`drain` waits until Chrome has handled all input sent, for a `human`
        whose events are sent without waiting for each one's answer."""
        self._session = session
        self._human = human
        self._rng = rng if rng is not None else random.Random()
        self._drain = drain
        self._starting = asyncio.Lock()
        self._unsubscribe: Callable[[], None] | None = None
        self._changed = asyncio.Event()
        self._tasks: set[asyncio.Future[Any]] = set()
        self._main_frame = ""
        # The isolated world of each document, by session and frame.
        self._worlds: dict[tuple[str, str], int] = {}
        # The closed shadow trees each of those worlds was handed, by Chrome's
        # number for the tree, and when its document was last searched for them.
        # By session too: each process numbers its worlds and trees from one.
        self._closed: dict[tuple[str, int], tuple[set[int], float]] = {}
        # The sessions of the frames that live in a process of their own, by
        # frame, and how to stop listening to each.
        self._frame_sessions: dict[str, Session] = {}
        self._frame_listeners: dict[str, Callable[[], None]] = {}
        # The file chooser the page asked for last, and the session it asked on.
        self._chooser: tuple[Session, dict[str, Any]] | None = None
        # Loader ids of the main frame's documents, oldest first, and how far each has loaded.
        self._documents: list[str] = []
        self._lifecycle: dict[str, set[str]] = {}
        # Counts every change of the main frame's address, also within a document.
        self._commits = 0
        self._within_document = False
        self._requested = False
        self._loading = False
        # Counts what sets the main frame off to load a document, and the documents
        # it shows, but no change of address within one; and what that stood at
        # when the running action began.
        self._departures = 0
        self._begun = 0
        # The loader of the document the main frame shows, and of the one it
        # showed when the running action began.
        self._shown = ""
        self._begun_in = ""
        # The loader of a navigation that has started but not yet shown its document.
        self._upcoming: str | None = None
        self._dialogs: list[dict[str, str]] = []
        # Both off while a person has the page: they answer its dialogs
        # themselves, and a tab they open, such as a sign-in window, stays.
        self.accept_dialogs = True
        self._close_new_tabs = True
        # Takes up a tab this page opened, by its target id, and returns the name
        # it goes by from now on; None when there is no room for it. A new tab is
        # taken up rather than closed because a sign-in window hands its result
        # back to this page.
        self.adopt: Callable[[str], Awaitable[str | None]] | None = None
        # What every action in the page, and every screenshot of it, runs inside
        # of: where the page comes forward among the windows it shares with others.
        self.turn: Callable[[], AbstractAsyncContextManager[None]] | None = None
        # Whether the page is told it has the focus whatever its window has (see `_ready`).
        self._emulating_focus = True
        # The addresses of the tabs the page has opened since the running action began.
        self._opened: list[str] = []
        # The tabs opened from this page that were there when that action began.
        self._tabs_before: frozenset[str] = frozenset()
        # What became of the tabs opened, for the next result that reports them.
        self._new_tabs: list[dict[str, Any]] = []
        # Whether the running action has begun to send its input.
        self._sending = False
        # Whether an action is running, and until when after its input a window
        # that opens is still its doing.
        self._acting = False
        self._late_until = 0.0
        # Whether a window has opened since then that is somebody else's doing,
        # and when the last one opened.
        self._others_opened = False
        self._opened_at = 0.0
        # Held while the windows that opened after an action are dealt with.
        self._late = asyncio.Lock()
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "Page.javascriptDialogOpening": self._on_dialog,
            "Page.frameNavigated": self._on_navigated,
            "Page.navigatedWithinDocument": self._on_navigated_within,
            "Page.lifecycleEvent": self._on_lifecycle,
            "Page.frameRequestedNavigation": self._on_requested,
            "Page.frameClearedScheduledNavigation": self._on_request_cleared,
            "Page.frameStartedNavigating": self._on_started_navigating,
            "Page.frameStartedLoading": self._on_started_loading,
            "Page.frameStoppedLoading": self._on_stopped_loading,
            "Page.windowOpen": self._on_window_open,
            "Page.fileChooserOpened": lambda params: self._on_chooser(
                self._session, params
            ),
        }

    @property
    def session(self) -> Session:
        return self._session

    def close(self) -> None:
        """Stop following the page's events. The page itself stays open."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for stop in self._frame_listeners.values():
            stop()
        self._frame_listeners.clear()
        self._frame_sessions.clear()

    @property
    def close_new_tabs(self) -> bool:
        """Whether the tabs the page opens are dealt with here (see the class)."""
        return self._close_new_tabs

    @close_new_tabs.setter
    def close_new_tabs(self, on: bool) -> None:
        self._close_new_tabs = on
        if not on:
            # Whoever has the page now opens the next window, also one that
            # comes only after they gave the page back.
            self._late_until = 0.0
            self._opened.clear()

    @_action
    async def goto(
        self, url: str, *, wait_until: str = "load", timeout_ms: int = 30_000
    ) -> dict[str, Any]:
        if wait_until not in _LIFECYCLE:
            raise PageError(
                "INVALID",
                f"wait_until must be one of {', '.join(_LIFECYCLE)}, not {wait_until!r}.",
            )
        await self._ready()
        deadline = time.monotonic() + timeout_ms / 1000
        try:
            reply = await self._session.send(
                "Page.navigate", {"url": url}, timeout=timeout_ms / 1000
            )
        except TimeoutError:
            await self._stop_loading()
            raise PageError(
                "TIMEOUT", f"{url} did not answer within {timeout_ms} ms."
            ) from None
        except CDPError as error:
            # Without a code it is not Chrome refusing the address: the page itself is gone.
            if error.code is None:
                raise
            raise PageError(
                "NAVIGATION_FAILED", f"Could not open {url}: {error}."
            ) from None
        if reply.get("isDownload"):
            raise PageError(
                "NAVIGATION_FAILED",
                f"{url} is a file to download, not a page; downloads are not handled yet.",
            )
        if problem := reply.get("errorText"):
            if problem == "net::ERR_ABORTED":
                await self._confirm_there()
            raise PageError("NAVIGATION_FAILED", f"Could not open {url}: {problem}.")
        # No loader: the address changed within the document that is already there.
        if loader := reply.get("loaderId"):
            if not await self._loaded(loader, _LIFECYCLE[wait_until], deadline):
                raise PageError(
                    "TIMEOUT",
                    f"{url} did not finish loading within {timeout_ms} ms (waiting for "
                    f"{wait_until}). The page may be usable all the same: try "
                    'wait_until "domcontentloaded" or a longer timeout_ms.',
                )
        status = await self._call("status") if "loaderId" in reply else None
        return await self._reported({"status": status, **await self.location()})

    @_action
    async def back(self) -> dict[str, Any]:
        await self._ready()
        history = await self._session.send("Page.getNavigationHistory")
        index = history["currentIndex"]
        if index == 0:
            raise PageError(
                "NAVIGATION_FAILED", "There is no earlier page to go back to."
            )
        before = self._commits
        await self._session.send(
            "Page.navigateToHistoryEntry",
            {"entryId": history["entries"][index - 1]["id"]},
        )
        await self._arrive(before, "Going back")
        return await self._reported(await self.location())

    @_action
    async def reload(self) -> dict[str, Any]:
        await self._ready()
        before = self._commits
        await self._session.send("Page.reload")
        await self._arrive(before, "Reloading")
        return await self._reported(await self.location())

    async def location(self) -> dict[str, Any]:
        try:
            return await self._call("where")
        except PageError:
            # In the middle of a navigation there is no document to ask.
            history = await self._session.send("Page.getNavigationHistory")
            entry = history["entries"][history["currentIndex"]]
            return {"url": entry["url"], "title": entry["title"]}

    @_action
    async def snapshot(self, max_elements: int = 100) -> dict[str, Any]:
        """The page's interactive elements, those inside its frames included.

        An element in a frame is listed with a selector that leads through the
        frame, and `frames` says which frames there are.
        """
        result = await self._listed(None, max_elements)
        elements: list[dict[str, Any]] = result["elements"]
        frames: list[dict[str, Any]] = []
        waiting = [(None, "", frame, 1) for frame in result.pop("frames")]
        while waiting and len(frames) < _SNAPSHOT_FRAMES:
            doc, prefix, frame, depth = waiting.pop(0)
            selector = prefix + frame.pop("selector")
            entry = {"selector": selector, **frame}
            frames.append(entry)
            try:
                inside = await self._frame_of(
                    doc, split_frames(selector[len(prefix) :]), quoted=selector
                )
                listed = await self._listed(
                    inside, max(max_elements - len(elements), 0)
                )
            except PageError as error:
                entry["unreadable"] = str(error)
                continue
            lead = f"{selector} {FRAME_SEPARATOR} "
            for element in listed["elements"]:
                element["selector"] = lead + element["selector"]
            elements += listed["elements"]
            result["total"] += listed["total"]
            entry |= {
                "url": listed["url"],
                "title": listed["title"],
                "elements": listed["total"],
            }
            if depth < _SNAPSHOT_DEPTH:
                waiting += [
                    (inside, lead, inner, depth + 1) for inner in listed["frames"]
                ]
        if frames:
            result["frames"] = frames
        result["truncated"] = result["total"] > len(elements)
        return await self._reported(result)

    async def _listed(self, doc: _Doc | None, max_elements: int) -> dict[str, Any]:
        await self._open_closed(doc)
        value = await self._evaluate(snapshot_script(max_elements), doc=doc)
        try:
            return parse_snapshot(value)
        except ValueError as error:
            raise PageError(
                "EVALUATION_FAILED", f"The page could not be listed: {error}."
            ) from None

    @_action
    async def click(
        self, selector: str, *, button: str = "left", count: int = 1
    ) -> dict[str, Any]:
        aim = await self._aim(selector, "clicked", enabled=True)
        watch = await self._watch(aim=aim)
        before = self._commits
        try:
            await self._human.click(aim.point, button=button, count=count)
        except ValueError as error:
            raise PageError("INVALID", str(error)) from None
        await self._require_received(watch, f"The click on {_quote(selector)}", aim=aim)
        return await self._after_input({"selector": selector}, before)

    @_action
    async def hover(self, selector: str) -> dict[str, Any]:
        point = await self._target(selector, "hovered")
        await self._human.move(point)
        await self._input_handled()
        return await self._reported({"selector": selector})

    @_action
    async def type(
        self,
        selector: str,
        text: str,
        *,
        clear: bool = False,
        submit: bool = False,
        echo: bool = True,
    ) -> dict[str, Any]:
        """Type into a field. Without `echo` the result does not say what the field holds."""
        aim = await self._aim(selector, "typed into", enabled=True)
        # One look before the click and one after the text: whether any of it arrived.
        watch = await self._watch(aim=aim)
        before = self._commits
        await self._human.click(aim.point)
        place = await self._enter(selector)
        shown = self._shown
        try:
            await self._require_focus(selector, place, caret_to_end=not clear)
        except PageError as error:
            # A field that did not take the focus may never have been told of the click.
            if error.code == "INVALID":
                await self._require_received(
                    watch, f"The click on {_quote(selector)}", aim=aim
                )
            raise
        typed_into = self._mark(place.doc)
        if clear:
            await self._human.press("ControlOrMeta+A")
            await self._human.press("Backspace")
        await self._human.type(text)
        await self._require_received(
            watch,
            f"Typing into {_quote(selector)}",
            aim=aim,
            keys=(place.doc, ""),
        )
        result: dict[str, Any] = {"selector": selector}
        if echo and (value := await self._value_now(place)) is not None:
            result["value"] = value[:_VALUE_ECHO_LIMIT]
        if submit:
            # The main frame's document last, with nothing waited for before the key.
            if (
                typed_into is None
                or await self._input_count(typed_into) is None
                or self._shown != shown
            ):
                # A form can send itself with its last character: Enter would
                # go to whatever came after it.
                result["message"] = _MOVED_ON_NOTE
            else:
                await self._human.press("Enter")
        return await self._after_input(result, before)

    async def _value_now(self, place: _Place) -> str | None:
        """What the field typed into holds; None where it does not say.

        The text is in by now, so a frame that went with it is no failure.
        """
        try:
            focus = await self._call("focus", place.selector, False, doc=place.doc)
        except (PageError, TimeoutError):
            return None
        return focus.get("value") if focus else None

    async def site(self, selector: str) -> str:
        """The host name of the document an element is in: the page's, or that of its frame."""
        place = await self._enter(selector)
        where = await self._call("where", doc=place.doc)
        url: str = where["url"]
        return urlsplit(url).hostname or ""

    @_action
    async def press(self, key: str) -> dict[str, Any]:
        await self._ready()
        before = self._commits
        self._sending = True
        # The count is read as the key goes down, not before it. A read waits
        # for the page's current task to finish, so a key sent once the count
        # is in would never go down while the page's scripts are busy, where
        # a person's key does as often as they are (Chrome 158).
        # The read is sent first and the key straight after it, and the page
        # mostly takes them in that order, a busy one often not. The key
        # comes up only once the count is in, so a key the page received adds
        # to the count either way.
        watching = asyncio.ensure_future(self._watch(key=key))
        watching.add_done_callback(lambda done: done.cancelled() or done.exception())
        await asyncio.sleep(0)

        async def counted() -> None:
            await asyncio.wait([watching])

        try:
            await self._human.press(key, before_release=counted)
        except BaseException as error:
            watching.cancel()
            if isinstance(error, ValueError):
                raise PageError("INVALID", str(error)) from None
            raise
        # A change of address since before the key, not since the count, is the key's doing.
        watch = _Watch((await watching).marks, before)
        await self._require_received(watch, f"The key {_quote(key)}", keys=(None, key))
        return await self._after_input({"key": key}, before)

    @_action
    async def upload(self, selector: str, files: list[str]) -> dict[str, Any]:
        """Give files to a file field, or to the button that asks for them.

        The file chooser the press opens is answered with the files; a file field
        that is not displayed is given them directly. `files` are full paths on
        this machine.
        """
        place = await self._enter(selector)
        measured = await self._call("measure", place.selector, doc=place.doc)
        _require_match(selector, measured)
        before = self._commits
        if measured["opens"] == "files" and "hidden" in measured:
            if measured["disabled"]:
                raise PageError(
                    "NOT_CLICKABLE", f"{_quote(selector)} is a disabled file field."
                )
            _require_room(selector, files, many=measured["many"])
            await self._give_files(place, files)
        else:
            aim = await self._aim(selector, "pressed", enabled=True, for_files=True)
            watch = await self._watch(aim=aim)
            await self._human.click(aim.point)
            if not await self._until(
                lambda: self._chooser is not None, _CHOOSER_SECONDS
            ):
                await self._require_received(
                    watch, f"The press on {_quote(selector)}", aim=aim
                )
                raise PageError(
                    "INVALID",
                    f"Pressing {_quote(selector)} did not open a file chooser. Use the "
                    "selector of the file field itself (input[type=file]), or of the "
                    "button that asks for the file.",
                )
            assert self._chooser is not None
            (session, chooser), self._chooser = self._chooser, None
            _require_room(selector, files, many=chooser.get("mode") == "selectMultiple")
            if "backendNodeId" not in chooser:
                raise PageError(
                    "INVALID",
                    f"{_quote(selector)} asks for files without a file field, through the "
                    "browser's own file picker, which cannot be answered from here.",
                )
            await _set_files(session, files, backendNodeId=chooser["backendNodeId"])
        return await self._after_input(
            {"selector": selector, "files": len(files)}, before
        )

    async def _give_files(self, place: _Place, files: list[str]) -> None:
        held = await self._evaluate(
            f"__adam.element({json.dumps(place.selector)})", doc=place.doc, held=True
        )
        session = place.doc.session if place.doc else self._session
        try:
            if "objectId" not in held:
                _no_match(join_frames(place.selector))
            await _set_files(session, files, objectId=held["objectId"])
        finally:
            await self._release_objects(session)

    @_action
    async def drag(
        self,
        selector: str,
        *,
        onto: str | None = None,
        dx: float | None = None,
        dy: float | None = None,
    ) -> dict[str, Any]:
        """Pick an element up, carry it, and drop it: on another element, or a distance away.

        Both ends must be in the window at once: nothing scrolls while the
        button is down. Where Chrome runs the drag, for an element the page
        marked `draggable`, the result says whether it was `dropped`.
        """
        if (onto is None) == (dx is None and dy is None):
            raise PageError("INVALID", "drag needs either onto, or dx and/or dy.")
        aim = await self._aim(selector, "dragged", enabled=True)
        start = aim.point
        source = target = (await self._enter(selector)).doc
        if onto is not None:
            # Measured where it is: scrolling to it would move the element being held.
            measured = await self._measure(onto)
            target = measured["levels"][-1][0]
            if measured["seen"] is None:
                raise PageError(
                    "NOT_VISIBLE",
                    f"{_quote(onto)} is not in the window together with {_quote(selector)}, "
                    "and a drag cannot go farther than the window shows. Scroll until both "
                    "are visible, or make the window's content smaller.",
                )
            end = point_in(Box(**measured["seen"]), self._rng)
        else:
            end = Point(round(start.x + (dx or 0)), round(start.y + (dy or 0)))
            width, height = self._human.viewport
            if not (0 <= end.x < width and 0 <= end.y < height):
                raise PageError(
                    "INVALID",
                    f"Carrying {_quote(selector)} by ({dx or 0:g}, {dy or 0:g}) from "
                    f"({start.x:g}, {start.y:g}) would leave the {width}x{height} window.",
                )
        if end == start:
            raise PageError("INVALID", "The drag would end where it starts.")
        before = self._commits
        for doc in {source, target}:
            await self._call("watchDrag", doc=doc)
        watch = await self._watch(aim=aim)
        chrome_runs_it = False

        async def arrived() -> None:
            """Hold the thing over the place until the page has said whether it takes it."""
            nonlocal chrome_runs_it
            await self._input_handled()
            chrome_runs_it = (await self._call("dragState", doc=source))["started"]
            if not chrome_runs_it:
                return
            # Chrome takes the drag over a moment after the page started it, and
            # the moves it was sent before that told the page nothing. So the
            # pointer is moved a pixel aside and back, as a hand does before it
            # lets go, until the page has been asked at this place.
            asked = (await self._call("dragState", doc=target))["overs"]
            aside = Point(
                end.x + (1 if end.x + 1 < self._human.viewport[0] else -1), end.y
            )

            async def answered() -> bool:
                await self._human.move(aside)
                await self._human.move(end)
                await self._input_handled()
                return (await self._call("dragState", doc=target))["overs"] > asked

            await self._poll(answered, int(_DROP_SECONDS * 1000))

        await self._human.drag(start, end, before_drop=arrived)
        await self._require_received(watch, f"The drag of {_quote(selector)}", aim=aim)
        moved = [round(end.x - start.x), round(end.y - start.y)]
        result: dict[str, Any] = {"selector": selector, "moved": moved}
        if chrome_runs_it:

            async def over() -> bool:
                return (await self._call("dragState", doc=source))["ended"]

            await self._poll(over, int(_DROP_SECONDS * 1000))
            result["dropped"] = (await self._call("dragState", doc=target))["dropped"]
        return await self._after_input(result, before)

    @_action
    async def select(self, selector: str, value: str) -> dict[str, Any]:
        """Choose an option by its value or its visible label.

        The native list is drawn outside the page, so the option is typed (see
        `_type_ahead`); one that typing cannot reach is set from the isolated
        world, with events the page can tell from a person's.
        """
        before = self._commits
        try:
            await self._human.move(await self._target(selector, "chosen from"))
        except PageError as error:
            if error.code not in ("NOT_VISIBLE", "NOT_CLICKABLE"):
                raise
        # Chrome hands pointer moves to the page with its next frame, a script at once.
        await self._input_handled()
        place = await self._enter(selector)
        option = await self._call("option", place.selector, value, doc=place.doc)
        _require_match(selector, option)
        if "other" in option:
            raise PageError(
                "INVALID",
                f"{_quote(selector)} is {option['other']}, not a <select>. "
                "Use click and type on it instead.",
            )
        if "options" in option:
            raise PageError(
                "INVALID",
                f"{_quote(selector)} has no option with the value or label {_quote(value)}. "
                f"Its options are: {', '.join(option['options'])}.",
            )
        if option.get("disabled"):
            raise PageError(
                "NOT_CLICKABLE",
                f"{_quote(selector)} or the option {_quote(value)} is disabled.",
            )
        if not option["chosen"] and not await self._type_ahead(place, option["index"]):
            await self._call("choose", place.selector, option["index"], doc=place.doc)
        return await self._after_input(
            {"selector": selector, "value": option["value"], "label": option["label"]},
            before,
        )

    async def _type_ahead(self, place: _Place, index: int) -> bool:
        """Choose an option of a closed select by typing the start of its label.

        Chrome's type-ahead never opens the list; arrow keys would on macOS, and
        Enter sends the form. False when the keyboard cannot make the choice.
        """
        for _ in range(_TYPE_AHEAD_TRIES):
            state = await self._call(
                "typeAhead", place.selector, index, False, doc=place.doc
            )
            if state is None or state["keys"] is None:
                return False
            # What was typed into this select a moment ago would count as the start of this.
            await asyncio.sleep(state["rest"] / 1000)
            for key, leads_to in state["keys"]:
                self._sending = True
                await self._human.type(key)
                state = await self._call(
                    "typeAhead", place.selector, index, True, doc=place.doc
                )
                if state is None:
                    return False
                if state["chosen"] != leads_to:
                    # A pause too long, or a page that does things of its own: look again.
                    break
            else:
                return True
        return False

    @_action
    async def scroll(
        self,
        *,
        selector: str | None = None,
        direction: str | None = None,
        amount: float = 1,
        to: str | None = None,
    ) -> dict[str, Any]:
        if sum(given is not None for given in (selector, direction, to)) != 1:
            raise PageError(
                "INVALID", "scroll needs exactly one of selector, direction and to."
            )
        result: dict[str, Any] = {}
        if selector is not None:
            await self._into_view(selector)
            result["selector"] = selector
        elif direction is not None:
            if direction not in ("up", "down"):
                raise PageError(
                    "INVALID", f"direction must be up or down, not {direction!r}."
                )
            await self._scroll_by(direction, amount)
        elif to in ("top", "bottom"):
            await self._scroll_to(to)
        else:
            raise PageError("INVALID", f"to must be top or bottom, not {to!r}.")
        return await self._reported(result | await self._call("extent"))

    @_action
    async def wait(
        self,
        *,
        selector: str | None = None,
        state: str = "visible",
        text: str | None = None,
        url_contains: str | None = None,
        ms: int | None = None,
        timeout_ms: int = 10_000,
    ) -> dict[str, Any]:
        if sum(given is not None for given in (selector, text, url_contains, ms)) != 1:
            raise PageError(
                "INVALID",
                "wait needs exactly one of selector, text, url_contains and ms.",
            )
        if ms is not None:
            await asyncio.sleep(ms / 1000)
            return await self._reported({"waited_ms": ms})
        started = time.monotonic()
        if selector is not None:
            result = await self._wait_for_selector(selector, state, timeout_ms)
        elif text is not None:
            result = await self._wait_for_text(text, timeout_ms)
        else:
            assert url_contains is not None
            result = await self._wait_for_url(url_contains, timeout_ms)
        result["waited_ms"] = round((time.monotonic() - started) * 1000)
        return await self._reported(result)

    @_action
    async def read(
        self,
        *,
        selector: str | None = None,
        format: str = "markdown",
        max_chars: int = 20_000,
    ) -> dict[str, Any]:
        if format not in _FORMATS:
            raise PageError(
                "INVALID",
                f"format must be one of {', '.join(_FORMATS)}, not {format!r}.",
            )
        if max_chars < 1:
            raise PageError("INVALID", "max_chars must be at least 1.")
        place = (
            await self._enter(selector) if selector is not None else _Place(None, [])
        )
        await self._open_closed(place.doc)
        content = await self._call(
            "read",
            None if selector is None else place.selector,
            format,
            max_chars,
            doc=place.doc,
        )
        if selector is not None:
            _require_match(selector, content)
        return await self._reported(content)

    async def held(self, selector: str) -> str:
        """What an element holds, uncut: the value of a field, else the text it shows."""
        await self.take_up_late_tabs()
        place = await self._enter(selector)
        await self._open_closed(place.doc)
        found = await self._call("held", place.selector, doc=place.doc)
        _require_match(selector, found)
        return found["value"]

    async def extract(
        self, selector: str, fields: dict[str, Any], limit: int = 50
    ) -> list[dict[str, Any]]:
        for name, spec in fields.items():
            if not _is_field_spec(spec):
                raise PageError(
                    "INVALID",
                    f'The field {_quote(name)} must be "text", "html", "@attribute", or '
                    '{"selector": sub_selector, "get": one of those}.',
                )
        await self.take_up_late_tabs()
        place = await self._enter(selector)
        found = await self._call(
            "extract", place.selector, fields, limit, doc=place.doc
        )
        if found.get("rows") == [] and await self._open_closed(place.doc):
            found = await self._call(
                "extract", place.selector, fields, limit, doc=place.doc
            )
        if "invalid" in found:
            raise PageError(
                "INVALID", f"{_quote(found['invalid'])} is not a valid CSS selector."
            )
        return found["rows"]

    async def screenshot(
        self, selector: str | None = None
    ) -> Picture:
        """What the window shows, or the part of it that shows an element.

        Never more than that: for a picture that reaches beyond the window
        Chrome changes the size of the view, and the page hears a `resize`
        that no person caused (`captureBeyondViewport`, Chrome 156).
        """
        await self.take_up_late_tabs()
        async with self._turn():
            await self._ready()
            params: dict[str, Any] = {"format": "png"}
            whole = True
            if selector is not None:
                measured = await self._into_view(selector)
                box, seen = measured["box"], measured["seen"]
                left, top = measured["origin"]
                whole = _same(box, seen)
                params["clip"] = {
                    "x": seen["x"] + left,
                    "y": seen["y"] + top,
                    "width": seen["width"],
                    "height": seen["height"],
                    "scale": 1,
                }
            reply = await self._session.send("Page.captureScreenshot", params)
        return Picture(base64.b64decode(reply["data"]), whole)

    @_action
    async def evaluate(self, expression: str) -> Any:
        """The value of a JavaScript expression, evaluated in the isolated world.

        It sees the document but not the variables of the page's own scripts.
        """
        value = await self._evaluate(expression, ours=False)
        await self._settle()
        # Reported with `take_new_tabs`: the value is the expression's own.
        await self._take_up_new_tabs()
        return value

    async def holds(self, condition: Condition) -> bool:
        match condition.kind:
            case "exists":
                return (await self._presence(condition.value))["attached"]
            case "missing":
                return not (await self._presence(condition.value))["attached"]
            case "url_contains":
                return condition.value in (await self.location())["url"]
            case "text":
                return await self._shows(condition.value)
            case _:
                raise PageError(
                    "INVALID", f"Unknown kind of condition: {condition.kind!r}."
                )

    def take_dialogs(self) -> list[dict[str, str]]:
        """The dialogs accepted since the last result that reported any."""
        taken, self._dialogs = self._dialogs, []
        return taken

    def take_new_tabs(self) -> dict[str, Any]:
        """The tabs opened since the last result that reported any, as a result reports them."""
        taken, self._new_tabs = self._new_tabs, []
        if not taken:
            return {}
        return {"new_tab": taken[0]} if len(taken) == 1 else {"new_tabs": taken}

    @property
    def emulates_focus(self) -> bool:
        """Whether the page is told it has the focus whatever its window has."""
        return self._emulating_focus

    async def emulate_focus(self, enabled: bool) -> None:
        """Tell the page it has the focus whatever its window has, or stop telling it so.

        Turned off, the page reports its window's real focus and visibility, and
        gets a blur if it lost the focus meanwhile (Chrome 158, with a window).
        """
        if enabled == self._emulating_focus:
            return
        self._emulating_focus = enabled
        if self._unsubscribe is not None:
            await self._session.send(
                "Emulation.setFocusEmulationEnabled", {"enabled": enabled}
            )

    async def bring_to_front(self) -> None:
        """Make the page's tab the one its window shows, and its window the one in front.

        It takes the focus from the window that had it, which gets a blur, as
        when a person clicks from one window to another; for a page already in
        front it changes nothing (Chrome 158, with a window).
        """
        await self._session.send("Page.bringToFront")

    @property
    def pointer(self) -> Point:
        """Where the pointer is, in the page's viewport; outside it while it is elsewhere."""
        return self._human.position

    def put_pointer(self, at: Point) -> None:
        """Have the pointer be at `at` in the page's viewport, or outside it.

        Outside, it is over another window, and the next move comes in from there.
        """
        self._human.position = at

    async def screen_origin(self) -> Point | None:
        """Where the page's viewport begins on the screen; None while the page cannot say.

        The window's frame is taken to be as wide at the bottom as at the sides,
        and the rest of it at the top, which is exact for a window with no border.
        """
        try:
            left, top, outer_width, outer_height, width, height = await self._call(
                "placement"
            )
        except (PageError, CDPError, TimeoutError):
            return None
        if outer_width <= 0 or outer_height <= 0:
            return None
        side = max(outer_width - width, 0) / 2
        return Point(left + side, top + max(outer_height - height - side, 0))

    def _turn(self) -> AbstractAsyncContextManager[None]:
        return self.turn() if self.turn is not None else contextlib.nullcontext()

    async def start(self) -> None:
        """Follow the page's events from now on, not only from its first action.

        For a window another page opened: a dialog or a file chooser it opens
        before anyone acts in it must be answered too.
        """
        await self._ready()

    # Setting up and following the page's events.

    async def _ready(self) -> None:
        if self._unsubscribe is not None:
            return
        async with self._starting:
            if self._unsubscribe is not None:
                return
            unsubscribe = self._session.subscribe(self._on_event)
            try:
                await self._session.send("Page.enable")
                await self._session.send(
                    "Page.setLifecycleEventsEnabled", {"enabled": True}
                )
                # A window that is not in front of the others must still show
                # focus rings and carets, and fire focus events, as it does for
                # the person who is looking at it. Not so for one that shares
                # the focus with windows it opened (see `ChromeBrowser`).
                await self._session.send(
                    "Emulation.setFocusEmulationEnabled",
                    {"enabled": self._emulating_focus},
                )
                # Never the system's own file dialog, which nothing here could close.
                await self._session.send(
                    "Page.setInterceptFileChooserDialog", {"enabled": True}
                )
                tree = await self._session.send("Page.getFrameTree")
            except BaseException:
                unsubscribe()
                raise
            frame = tree["frameTree"]["frame"]
            self._main_frame = frame["id"]
            self._note_document(frame["loaderId"])
            self._unsubscribe = unsubscribe

    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if handler := self._handlers.get(method):
            handler(params)
            self._changed.set()

    def _on_dialog(self, params: dict[str, Any]) -> None:
        if not self.accept_dialogs:
            return
        dialog = {"type": params["type"], "message": params["message"]}
        answer: dict[str, Any] = {"accept": True}
        if params["type"] == "prompt":
            answer["promptText"] = dialog["answer"] = params.get("defaultPrompt", "")
        self._dialogs.append(dialog)
        # The page's scripts stand still until the dialog is answered.
        self._spawn(self._session.send("Page.handleJavaScriptDialog", answer))

    def _on_chooser(self, session: Session, params: dict[str, Any]) -> None:
        self._chooser = (session, params)

    def _on_frame_event(
        self, session: Session, method: str, params: dict[str, Any]
    ) -> None:
        """What a frame in a process of its own reports; only its file choosers matter here."""
        if method == "Page.fileChooserOpened":
            self._on_chooser(session, params)
            self._changed.set()

    def _on_navigated(self, params: dict[str, Any]) -> None:
        frame = params["frame"]
        if "parentId" in frame:
            return
        self._main_frame = frame["id"]
        self._worlds.clear()
        self._closed.clear()
        self._commits += 1
        self._departures += 1
        self._shown = frame["loaderId"]
        # The input went to the document before this one, which opens no more windows.
        self._late_until = 0.0
        self._within_document = False
        self._upcoming = None
        self._note_document(frame["loaderId"])
        if params.get("type") == "BackForwardCacheRestore":
            # A page that comes back whole from the cache does not load again.
            self._lifecycle[frame["loaderId"]].update(_LIFECYCLE.values())

    def _on_navigated_within(self, params: dict[str, Any]) -> None:
        if params.get("frameId") == self._main_frame:
            self._commits += 1
            self._within_document = True

    def _on_lifecycle(self, params: dict[str, Any]) -> None:
        if params.get("frameId") == self._main_frame:
            self._lifecycle.setdefault(params["loaderId"], set()).add(params["name"])
            while len(self._lifecycle) > 8:
                del self._lifecycle[next(iter(self._lifecycle))]

    def _on_requested(self, params: dict[str, Any]) -> None:
        if (
            params.get("frameId") == self._main_frame
            and params.get("disposition") == "currentTab"
        ):
            self._requested = True
            self._departures += 1

    def _on_request_cleared(self, params: dict[str, Any]) -> None:
        if params.get("frameId") == self._main_frame:
            self._requested = False

    def _on_started_navigating(self, params: dict[str, Any]) -> None:
        if params.get("frameId") != self._main_frame:
            return
        if params.get("navigationType") == "sameDocument" or "loaderId" not in params:
            return
        self._upcoming = params["loaderId"]
        self._departures += 1
        self._note_document(params["loaderId"])

    def _on_started_loading(self, params: dict[str, Any]) -> None:
        if params.get("frameId") == self._main_frame:
            self._loading = True
            self._requested = False
            self._departures += 1

    def _on_stopped_loading(self, params: dict[str, Any]) -> None:
        if params.get("frameId") != self._main_frame:
            return
        self._loading = False
        if self._upcoming in self._documents:
            # The navigation ended without a document (a download, an empty answer).
            self._documents.remove(self._upcoming)
        self._upcoming = None

    def _on_window_open(self, params: dict[str, Any]) -> None:
        self._opened_at = time.monotonic()
        if self.close_new_tabs and (self._acting or self._opened_at < self._late_until):
            self._opened.append(params.get("url", ""))
        else:
            self._others_opened = True
        if self.close_new_tabs and self.adopt is not None and self._emulating_focus:
            # The window this opens will be driven too, and takes the focus from
            # this page as from a person's: the page is told the truth from now
            # on, early enough for its blur to come a few milliseconds after the
            # window opens, as without a driver (Chrome 158).
            self._emulating_focus = False
            self._spawn(
                self._session.send(
                    "Emulation.setFocusEmulationEnabled", {"enabled": False}
                )
            )

    def _note_document(self, loader: str) -> None:
        if loader in self._documents:
            self._documents.remove(loader)
        self._documents.append(loader)
        del self._documents[:-8]
        self._lifecycle.setdefault(loader, set())

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        # Someone else may have answered first, or the page may be gone.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())

    async def _until(self, done: Callable[[], bool], seconds: float) -> bool:
        """Wait for page events to make `done` true; False when they do not in time."""
        deadline = time.monotonic() + seconds
        while not done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._require_there()
            self._changed.clear()
            try:
                # In slices, so that a lost connection or a closed tab is noticed.
                async with asyncio.timeout(min(remaining, 0.25)):
                    await self._changed.wait()
            except TimeoutError:
                pass
        return True

    def _require_there(self) -> None:
        """Raise when the tab or the whole browser has gone: no event will come from it."""
        if self._session.connection.closed:
            raise ConnectionClosed("The connection to Chrome was lost while waiting.")
        if self._session.closed:
            raise TargetClosed(
                "The tab was closed, or it crashed, while waiting for its page."
            )

    async def _confirm_there(self) -> None:
        """Give Chrome a moment to say that the tab is gone, and raise if it does.

        Chrome first ends the navigation of a tab that is closing, as aborted,
        and only then reports the tab as closed.
        """
        deadline = time.monotonic() + _CLOSING_SECONDS
        while time.monotonic() < deadline:
            self._require_there()
            await asyncio.sleep(0.02)

    def _reached(self, loader: str, wanted: str) -> bool:
        """Whether the document of a navigation, or one that replaced it, has loaded so far."""
        if loader in self._documents and self._documents[-1] != loader:
            loader = self._documents[-1]
        return wanted in self._lifecycle.get(loader, ())

    async def _loaded(self, loader: str, wanted: str, deadline: float) -> bool:
        while True:
            reached = await self._until(
                lambda: self._reached(loader, wanted), deadline - time.monotonic()
            )
            if not reached or not self._requested:
                return reached
            # The document sent the page on while it loaded: where that leads is what counts.
            await self._until(
                lambda: not self._requested,
                min(_REQUEST_SECONDS, deadline - time.monotonic()),
            )
            self._requested = False

    def _arrived(self, before: int) -> bool:
        if self._commits == before:
            return False
        return self._within_document or "load" in self._lifecycle.get(
            self._documents[-1], ()
        )

    async def _arrive(self, before: int, doing: str) -> None:
        if not await self._until(lambda: self._arrived(before), _NAVIGATION_SECONDS):
            raise PageError(
                "TIMEOUT",
                f"{doing} did not finish loading within {_NAVIGATION_SECONDS:g} seconds.",
            )

    async def _stop_loading(self) -> None:
        try:
            await self._session.send("Page.stopLoading", timeout=5.0)
        except ConnectionClosed:
            raise
        except CDPError, TimeoutError:
            pass

    async def _settle(self) -> None:
        """Let a navigation that the last input started finish loading."""
        try:
            # The page's answer arrives after the events it sent while handling the input.
            await self._evaluate("0")
        except PageError:
            pass
        if self._requested:
            await self._until(lambda: not self._requested, _REQUEST_SECONDS)
            self._requested = False
        # A document that was there before the action and still loads, as one with
        # a picture that never comes, is no reason to wait.
        if self._loading and (self._departures != self._begun or self._upcoming):
            await self._until(lambda: not self._loading, _NAVIGATION_SECONDS)

    async def _note_tabs(self) -> None:
        tabs = frozenset(tab["targetId"] for tab in await self._tabs())
        if self._others_opened or not self._opened:
            self._opened.clear()
            self._others_opened = False
            self._tabs_before = tabs
        # Otherwise one more has opened since the late ones were dealt with: it
        # is new, and stays so until the end of this action.

    async def take_up_late_tabs(self, *, leave: bool = False) -> None:
        """Deal with the tabs the last action opened only once it was over.

        A page often opens a window a moment after the click, when its server
        has answered. Where somebody else, such as a person who had the page,
        opened one as well since, nothing says whose is whose: all are left alone.
        `take_new_tabs` tells what became of them. With `leave`, those that
        cannot be adopted are left open, for a person who is to have the page.
        """
        async with self._late:
            if self._acting:
                return  # What opens now is that action's to deal with.
            if self._session.closed:
                self._opened.clear()
            await self._take_up_new_tabs(leave=leave)

    async def _tabs(self) -> list[dict[str, Any]]:
        """The tabs that were opened from this page and are still there."""
        targets = (await self._session.connection.send("Target.getTargets"))[
            "targetInfos"
        ]
        return [
            target
            for target in targets
            if target["type"] == "page"
            and target.get("openerId") == self._session.target_id
        ]

    async def _take_up_new_tabs(self, *, leave: bool = False) -> None:
        """Deal with the tabs the running action opened, and note each for its result.

        A tab is told apart from others by the page it was opened from, so the
        tabs another page opens at the same time are never taken for this one's.
        """
        opened = tuple(self._opened)
        if not opened or not self.close_new_tabs:
            self._opened.clear()
            return
        # Until its first page arrives a window shows no address, and one opened
        # to a link to another program never gets one (Chrome 158).
        only_links = all(_leaves_the_browser(url) for url in opened)
        closing: dict[str, dict[str, Any]] = {}
        # Each is dealt with once it is adopted or closed. Whatever is left when
        # this is cut short, as by a call that is cancelled, waits for the next action.
        for tab in await self._appeared(len(opened)):
            url: str = tab.get("url", "")
            address = url or (opened[0] if len(opened) == 1 else "")
            if not leave and (_leaves_the_browser(url) if url else only_links):
                closing[tab["targetId"]] = _closed(address, _APP_LINK_NOTE)
                continue
            try:
                name = await self.adopt(tab["targetId"]) if self.adopt is not None else None
            except ConnectionClosed:
                raise
            except CDPError:
                # It closed again before it could be taken up.
                self._tabs_before |= {tab["targetId"]}
                continue
            except TimeoutError:
                if leave:
                    self._tabs_before |= {tab["targetId"]}
                    continue
                closing[tab["targetId"]] = _closed(address, _STUCK_NOTE)
                continue
            if name is not None:
                self._tabs_before |= {tab["targetId"]}
                note = _NEW_TAB_NOTE.format(tab=name)
                self._new_tabs.append({"tab": name, "url": address, "message": note})
                continue
            if leave:
                self._tabs_before |= {tab["targetId"]}
                continue
            note = _NO_ROOM_NOTE if self.adopt is not None else _CLOSED_TAB_NOTE
            closing[tab["targetId"]] = _closed(address, note)
        await self._close_targets(list(closing))
        self._new_tabs += closing.values()
        self._tabs_before |= set(closing)
        # Others may have opened meanwhile.
        del self._opened[: len(opened)]

    async def _appeared(self, count: int) -> list[dict[str, Any]]:
        """The tabs opened since the action began, once there are `count` or a moment has passed.

        A tab shows up a moment after the page asks for it. Fewer may come: a
        page can open an address in a window it opened before. None, where one
        of them may be somebody else's.
        """
        deadline = self._opened_at + _NEW_TAB_SECONDS
        while True:
            tabs = await self._tabs()
            if self._others_opened:
                return []
            new = [tab for tab in tabs if tab["targetId"] not in self._tabs_before]
            if len(new) >= count or time.monotonic() > deadline:
                return new
            await asyncio.sleep(0.02)

    async def _close_targets(self, target_ids: list[str]) -> None:
        """Close tabs this page opened, and wait the moment until they are gone."""
        for target_id in target_ids:
            await self._close_target(target_id)
        deadline = time.monotonic() + _NEW_TAB_SECONDS
        while target_ids and time.monotonic() < deadline:
            left = {tab["targetId"] for tab in await self._tabs()}
            if left.isdisjoint(target_ids):
                return
            await asyncio.sleep(0.02)

    async def _closed_itself(self) -> bool:
        """Whether the page's tab has closed, rather than crashed, and the browser lives on."""
        connection = self._session.connection
        if connection.closed:
            return False
        try:
            targets = (await connection.send("Target.getTargets"))["targetInfos"]
        except CDPError:
            return False
        return all(target["targetId"] != self._session.target_id for target in targets)

    async def _close_target(self, target_id: str) -> None:
        try:
            await self._session.connection.send(
                "Target.closeTarget", {"targetId": target_id}
            )
        except ConnectionClosed:
            raise
        except CDPError:
            pass

    async def _after_input(self, result: dict[str, Any], before: int) -> dict[str, Any]:
        if self._sending and self._shown == self._begun_in:
            self._late_until = time.monotonic() + _LATE_TAB_SECONDS
        await self._settle()
        if self._commits != before:
            result |= await self.location()
        return await self._reported(result)

    async def _reported(self, result: dict[str, Any]) -> dict[str, Any]:
        """A result, with what else the action brought about: dialogs, a new tab."""
        if self._dialogs:
            result["dialogs"] = self.take_dialogs()
        if self._chooser is not None:
            self._chooser = None
            result["file_chooser"] = _CHOOSER_NOTE
        await self._take_up_new_tabs()
        return result | self.take_new_tabs()

    # Evaluating in the isolated worlds.

    async def _call(
        self, function: str, *arguments: Any, doc: _Doc | None = None
    ) -> Any:
        packed = ", ".join(json.dumps(argument) for argument in arguments)
        expression = f"__adam.{function}({packed})"
        result = await self._evaluate(expression, doc=doc)
        # What a selector did not find may be in a shadow tree that is closed.
        if _is_object(result) and result.get("missing"):
            if await self._open_closed(doc, waiting=True):
                result = await self._evaluate(expression, doc=doc)
        return result

    async def _open_closed(self, doc: _Doc | None, *, waiting: bool = False) -> bool:
        """Hand a document's closed shadow trees to the library; True if there were new ones.

        The document's description can be megabytes, so it is asked for when the
        page is listed or read and when a selector finds nothing. `waiting` is for
        callers that ask again and again: they get one search a second.
        """
        await self._ready()
        at = doc or self._main()
        try:
            world = await self._context(at)
            searched_in = (at.session.session_id, world)
            known, searched = self._closed.get(searched_in, (set[int](), 0.0))
            if waiting and time.monotonic() - searched < _CLOSED_SEARCH_SECONDS:
                return False
            reply = await at.session.send(
                "Runtime.evaluate",
                {
                    "expression": "document",
                    "contextId": world,
                    "objectGroup": _OBJECT_GROUP,
                },
            )
            # Names closed shadow trees too; needs no `DOM.enable` and starts no
            # events (Chrome 158).
            tree = await at.session.send(
                "DOM.describeNode",
                {"objectId": reply["result"]["objectId"], "depth": -1, "pierce": True},
            )
            self._closed[searched_in] = (known, time.monotonic())
            fresh = [root for root in _closed_roots(tree["node"]) if root not in known]
            fresh = fresh[: _CLOSED_ROOTS - len(known)]
            if not fresh:
                return False
            held = await asyncio.gather(
                *(
                    at.session.send(
                        "DOM.resolveNode",
                        {
                            "backendNodeId": root,
                            "executionContextId": world,
                            "objectGroup": _OBJECT_GROUP,
                        },
                    )
                    for root in fresh
                )
            )
            _value(
                await at.session.send(
                    "Runtime.callFunctionOn",
                    {
                        "functionDeclaration": "function(...roots) { return __adam.adopt(roots); }",
                        "executionContextId": world,
                        "arguments": [
                            {"objectId": one["object"]["objectId"]} for one in held
                        ],
                        "returnByValue": True,
                    },
                )
            )
            known.update(fresh)
            return True
        except TargetClosed:
            if at.session is self._session:
                raise
            return False
        except (CDPError, KeyError) as error:
            # Without a code it is not Chrome's answer: the page or the browser is gone.
            if isinstance(error, CDPError) and error.code is None:
                raise
            # The document changed under the search. Whoever asked looks again anyway.
            if isinstance(error, CDPError) and (
                _never_ran(error) or _world_gone(error)
            ):
                self._worlds.pop((at.session.session_id, at.frame), None)
            return False
        finally:
            await self._release_objects(at.session)

    async def _evaluate(
        self,
        expression: str,
        *,
        ours: bool = True,
        doc: _Doc | None = None,
        held: bool = False,
    ) -> Any:
        """The value of an expression in the page's document, or in that of a frame.

        `held` gives back Chrome's handle on the value in place of the value;
        the caller releases it with `_release_objects`.
        """
        await self._ready()
        for attempt in range(_WORLD_TRIES):
            if attempt:
                await asyncio.sleep(_WORLD_RETRY_SECONDS)
            at = doc or self._main()
            try:
                if not ours:
                    return await self._run_given(expression)
                return await self._run(expression, at, held)
            except TargetClosed:
                if at.session is self._session:
                    raise
                raise PageError("EVALUATION_FAILED", _FRAME_CHANGED) from None
            except CDPError as error:
                # Without a code it is not Chrome's answer: the page or the browser is gone.
                if error.code is None:
                    raise
                if _never_ran(error) or _world_gone(error):
                    self._worlds.pop((at.session.session_id, at.frame), None)
                if _never_ran(error) or (ours and _world_gone(error)):
                    continue
                if _world_gone(error):
                    raise PageError(
                        "EVALUATION_FAILED",
                        "The page went to another address while the expression was running.",
                    ) from None
                raise PageError(
                    "EVALUATION_FAILED", f"The expression failed: {error}."
                ) from None
        if doc is not None:
            raise PageError("EVALUATION_FAILED", _FRAME_CHANGED)
        raise PageError(
            "EVALUATION_FAILED",
            "The page kept changing its address, so it could not be read. "
            "Wait for it to settle and try again.",
        )

    def _main(self) -> _Doc:
        return _Doc(self._session, self._main_frame)

    async def _run(self, expression: str, doc: _Doc, held: bool = False) -> Any:
        params: dict[str, Any] = {
            "expression": expression,
            "contextId": await self._context(doc),
            "awaitPromise": True,
        }
        params |= {"objectGroup": _OBJECT_GROUP} if held else {"returnByValue": True}
        reply = await doc.session.send("Runtime.evaluate", params)
        if held:
            _value(reply)
            return reply["result"]
        return _value(reply)

    async def _run_given(self, expression: str) -> Any:
        """Evaluate an expression the caller handed in, the way the DevTools console would.

        Console mode allows `await` at the top and declaring a name again in a
        later call, but it hands back a promise unresolved, so that is awaited
        in a second step.
        """
        context = await self._context(self._main())
        started = time.monotonic()
        held = False
        try:
            reply = await self._session.send(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "contextId": context,
                    "replMode": True,
                    "awaitPromise": True,
                    "objectGroup": _OBJECT_GROUP,
                    "timeout": _EVALUATE_LIMIT_MS,
                },
            )
            result = reply.get("result", {})
            held = "objectId" in result
            if "exceptionDetails" not in reply and held:
                if result.get("subtype") == "promise":
                    reply = await self._session.send(
                        "Runtime.awaitPromise",
                        {"promiseObjectId": result["objectId"], "returnByValue": True},
                    )
                else:
                    reply = await self._session.send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": result["objectId"],
                            "functionDeclaration": "function() { return this; }",
                            "returnByValue": True,
                        },
                    )
            return _value(reply)
        except TimeoutError:
            raise PageError(
                "TIMEOUT",
                "The expression did not finish in time; Chrome gave no answer.",
            ) from None
        except CDPError as error:
            if (time.monotonic() - started) * 1000 < _EVALUATE_LIMIT_MS or _world_gone(
                error
            ):
                raise
            raise PageError(
                "TIMEOUT",
                f"The expression ran longer than {_EVALUATE_LIMIT_MS // 1000} seconds and "
                "was stopped.",
            ) from None
        finally:
            if held:
                await self._release_objects(self._session)

    async def _release_objects(self, session: Session) -> None:
        try:
            await session.send(
                "Runtime.releaseObjectGroup",
                {"objectGroup": _OBJECT_GROUP},
                timeout=5.0,
            )
        except CDPError, TimeoutError:
            pass

    async def _context(self, doc: _Doc) -> int:
        key = (doc.session.session_id, doc.frame)
        if key not in self._worlds:
            made = await doc.session.send(
                "Page.createIsolatedWorld",
                {"frameId": doc.frame, "worldName": _WORLD_NAME},
            )
            world = made["executionContextId"]
            _value(
                await doc.session.send(
                    "Runtime.evaluate", {"expression": _LIBRARY, "contextId": world}
                )
            )
            self._worlds[key] = world
        return self._worlds[key]

    # Entering frames.

    async def _enter(self, selector: str) -> _Place:
        """Go through the frames a selector names, to the document its last part is for."""
        *leading, last = split_frames(selector)
        doc: _Doc | None = None
        shown = True
        # The parts since the last frame: elements the next part is looked for inside.
        around: list[str] = []
        for part in leading:
            local = [*around, part]
            found = await self._call("frame", local, doc=doc)
            _require_found(local, found)
            if "other" in found:
                around = local
                continue
            shown = shown and found["shown"]
            doc = await self._frame_of(doc, local)
            around = []
        return _Place(doc, [*around, last], shown)

    async def _frame_of(
        self, doc: _Doc | None, local: list[str], *, quoted: str | None = None
    ) -> _Doc:
        """The document a frame shows; `local` is the frame's selector in `doc`.

        `quoted` is what a message calls the frame, where that is more than `local`.
        """
        selector = join_frames(local) if quoted is None else quoted
        held = await self._evaluate(
            f"__adam.element({json.dumps(local)})", doc=doc, held=True
        )
        session = doc.session if doc else self._session
        try:
            if "objectId" not in held:
                _no_match(selector)
            node = (
                await session.send("DOM.describeNode", {"objectId": held["objectId"]})
            )["node"]
        except TargetClosed:
            if session is self._session:
                raise
            raise PageError("EVALUATION_FAILED", _FRAME_CHANGED) from None
        except CDPError as error:
            if error.code is None:
                raise
            raise PageError("EVALUATION_FAILED", _FRAME_CHANGED) from None
        finally:
            await self._release_objects(session)
        frame = node.get("frameId")
        if not frame:
            if node.get("nodeName", "").lower() not in ("iframe", "frame"):
                _require_frame(
                    selector, {"other": f"<{node.get('nodeName', '').lower()}>"}
                )
            raise PageError(
                "EVALUATION_FAILED",
                f"The frame {_quote(selector)} shows no document yet. Wait for it, then "
                "try again.",
            )
        # A frame of the same site is part of the document's own process.
        if "contentDocument" in node:
            return _Doc(session, frame)
        return _Doc(await self._host(frame, selector), frame)

    async def _host(self, frame: str, selector: str) -> Session:
        """The session through which a frame of another process is reached.

        A frame of another site is a target of its own, named after the frame.
        A frame can also be back in a process already attached to: a frame of
        the page's own site inside one of another site is part of the page.
        """
        if (own := await self._frame_session(frame)) is not None:
            return own
        for session in (self._session, *self._frame_sessions.values()):
            if session.closed:
                continue
            try:
                tree = (await session.send("Page.getFrameTree"))["frameTree"]
            except TargetClosed:
                if session is self._session:
                    raise
                continue
            if _in_tree(tree, frame):
                return session
        raise PageError(
            "EVALUATION_FAILED",
            f"The frame {_quote(selector)} is not ready yet. Wait for it, then try again.",
        )

    async def _frame_session(self, frame: str) -> Session | None:
        """The session of a frame that is a target of its own; None if it is not one."""
        known = self._frame_sessions.get(frame)
        if known is not None and not known.closed:
            return known
        for gone in [
            id for id, session in self._frame_sessions.items() if session.closed
        ]:
            del self._frame_sessions[gone]
            self._frame_listeners.pop(gone)()
        connection = self._session.connection
        # Chrome can only be asked for a target once it has listed it.
        listed = (await connection.send("Target.getTargets"))["targetInfos"]
        if not any(target["targetId"] == frame for target in listed):
            return None
        try:
            session = await connection.attach(frame)
        except CDPError as error:
            if error.code is None:
                raise
            return None
        try:
            # Its file choosers are reported on this session, and only while Page is on.
            await session.send("Page.enable")
            await session.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        except TargetClosed:
            raise PageError("EVALUATION_FAILED", _FRAME_CHANGED) from None
        self._frame_sessions[frame] = session
        self._frame_listeners[frame] = session.subscribe(
            functools.partial(self._on_frame_event, session)
        )
        return session

    # Finding elements and bringing them into view.

    async def _measure(
        self, selector: str, *, or_hidden: bool = False
    ) -> dict[str, Any]:
        """Where an element is in the window, through whatever frames it is in.

        `box` and `seen` are in the window's coordinates, `seen` cut to what every
        frame on the way shows; `levels` has one `_Level` per document, the page's
        own first. An element not displayed is an error, or with `or_hidden` what
        the page said of it. A frame that CSS scales or turns is not accounted for.
        """
        parts = split_frames(selector)
        doc: _Doc | None = None
        left = top = 0.0
        window: dict[str, Any] | None = None
        clip: dict[str, float] | None = None
        levels: list[_Level] = []
        # The parts since the last frame: elements the next part is looked for inside.
        around: list[str] = []
        for depth, part in enumerate(parts, start=1):
            local = [*around, part]
            measured: dict[str, Any] = await self._call("measure", local, doc=doc)
            _require_found(local, measured)
            if depth < len(parts) and not measured["frame"]:
                around = local
                continue
            if "hidden" in measured:
                if or_hidden and depth == len(parts):
                    return measured
                raise PageError(
                    "NOT_VISIBLE",
                    f"{_quote(join_frames(local))} matches {measured['name']}, which is not "
                    f"visible: {measured['hidden']}.",
                )
            if window is None:
                window = measured
                width, height = measured["viewport"]
                self._human.viewport = (int(width), int(height))
            levels.append((doc, local, (left, top)))
            whole = _shifted(measured["seen"], left, top)
            seen = whole if doc is None else _overlap(whole, clip)
            if depth == len(parts):
                box, (left, top) = measured["box"], levels[-1][2]
                return {
                    **measured,
                    "box": _shifted(box, left, top),
                    "seen": seen,
                    "fits": measured["fits"] and _same(seen, whole),
                    "viewport": window["viewport"],
                    "origin": window["origin"],
                    "levels": levels,
                }
            inner = _shifted(measured["inner"], left, top)
            # The page measures the inside of every frame it shows.
            assert inner is not None
            clip = _overlap(seen, inner)
            left, top = inner["x"], inner["y"]
            doc = await self._frame_of(doc, local)
            around = []
        raise AssertionError(
            "A selector has at least one part, and the last one returns."
        )

    async def _into_view(self, selector: str) -> dict[str, Any]:
        """Scroll until the element is on screen: the frame it is in first, then inside that."""
        parts = split_frames(selector)
        measured: dict[str, Any] = {}
        in_frame = False
        for depth in range(1, len(parts) + 1):
            path = join_frames(parts[:depth])
            if (
                depth < len(parts)
                and not (await self._measure(path, or_hidden=True))["frame"]
            ):
                # An element the next part is looked for inside: only what is
                # found in it has to be on screen.
                continue
            if not in_frame:
                measured = await self._wheel_into_view(path)
                in_frame = True
                continue
            measured = await self._measure(path)
            if not measured["fits"]:
                # The wheel would have to find the frame under the pointer first.
                doc, local, _ = measured["levels"][-1]
                await self._call("reveal", local, doc=doc)
                await self._scroll_settled()
                measured = await self._measure(path)
        if measured["seen"] is None:
            raise PageError(
                "NOT_VISIBLE",
                f"{_quote(selector)} matches {measured['name']}, but it cannot be scrolled "
                "into view: the elements around it cut it off.",
            )
        return measured

    async def _wheel_into_view(self, selector: str) -> dict[str, Any]:
        """Bring an element of the page's own document on screen, with the wheel if that does it."""
        measured = await self._measure(selector)
        heading = 0.0
        for _ in range(_WHEEL_ROUNDS):
            distance = measured["dy"]
            if (
                abs(distance) < 1
                or abs(distance) > _WHEEL_SCREENS * measured["viewport"][1]
            ):
                break
            # The wheel turns in whole notches: once past the place, it gets no closer.
            if distance * heading < 0:
                break
            heading = distance
            await self._wheel(distance)
            before, measured = measured, await self._measure(selector)
            if measured["origin"] == before["origin"]:
                break
        if not measured["fits"]:
            # The wheel moves what is under the pointer; a box that scrolls
            # inside the page, or a page too long to wheel through, needs this.
            await self._call("reveal", measured["levels"][-1][1])
            await self._scroll_settled()
            measured = await self._measure(selector)
        return measured

    async def _target(
        self,
        selector: str,
        purpose: str,
        *,
        enabled: bool = False,
        for_files: bool = False,
    ) -> Point:
        """Where to act on an element, once it is in view and nothing lies over it."""
        aim = await self._aim(selector, purpose, enabled=enabled, for_files=for_files)
        return aim.point

    async def _aim(
        self,
        selector: str,
        purpose: str,
        *,
        enabled: bool = False,
        for_files: bool = False,
    ) -> _Aim:
        """`_target`, with the documents on the way to the element."""
        measured = await self._into_view(selector)
        if enabled and measured["disabled"]:
            raise PageError(
                "NOT_CLICKABLE",
                f"{_quote(selector)} matches {measured['name']}, which is disabled and "
                f"cannot be {purpose}.",
            )
        if enabled and measured["opens"] == "list":
            raise PageError(
                "INVALID",
                f"{_quote(selector)} is a <select>, whose list of options is drawn outside "
                "the page. Use the select action with the value or label of the option.",
            )
        if enabled and measured["opens"] == "files" and not for_files:
            raise PageError(
                "INVALID",
                f"{_quote(selector)} is a file field. Use the upload step on it, with the "
                "files to give it.",
            )
        box = Box(**measured["seen"])
        points = [point_in(box, self._rng) for _ in range(_HIT_TRIES)]
        # A point is free when nothing lies over the element there, nor over
        # any of the frames it is in.
        covers: list[str | None] = [None] * len(points)
        for doc, part, (left, top) in measured["levels"]:
            local = [[point.x - left, point.y - top] for point in points]
            found = await self._call("hit", part, local, doc=doc)
            if found is None:
                _no_match(selector)
            covers = [cover or other for cover, other in zip(covers, found)]
        for point, cover in zip(points, covers):
            if cover is None:
                if len(measured["levels"]) > 1:
                    await self._reach(selector, point, box, measured["levels"][-1])
                return _Aim(point, measured["levels"])
        raise PageError(
            "NOT_CLICKABLE",
            f"{_quote(selector)} cannot be {purpose}: it is covered by {covers[0]}. "
            "Close or remove what covers it, or act on that element instead.",
        )

    async def _reach(
        self,
        selector: str,
        point: Point,
        box: Box,
        level: _Level,
    ) -> None:
        """Move the pointer onto an element in a frame and wait until the frame has it."""
        # A frame of another process takes no input until Chrome has drawn it once;
        # until then a move or press there goes to the page around it (Chrome 158).
        doc, part, _ = level
        aside = Point(point.x + (1 if point.x < box.x + box.width / 2 else -1), point.y)
        await self._human.move(point)

        async def arrived() -> bool:
            await self._input_handled()
            if await self._call("hovered", part, doc=doc):
                return True
            await self._human.move(aside)
            await self._human.move(point)
            return False

        if not await self._poll(arrived, int(_FRAME_POINTER_SECONDS * 1000)):
            raise PageError(
                "NOT_CLICKABLE",
                f"{_quote(selector)} does not take the pointer: its frame may still be "
                "loading. Wait a moment, then try again.",
            )

    async def _require_focus(
        self, selector: str, place: _Place, *, caret_to_end: bool
    ) -> None:
        focus = await self._call("focus", place.selector, caret_to_end, doc=place.doc)
        if place.doc is not None:
            # The focus moves to a frame of another process a moment after the press.
            deadline = time.monotonic() + _FRAME_FOCUS_SECONDS
            while focus and not focus["focused"] and time.monotonic() < deadline:
                await asyncio.sleep(_POLL_SECONDS / 4)
                focus = await self._call(
                    "focus", place.selector, caret_to_end, doc=place.doc
                )
        if focus is None:
            _no_match(selector)
        if not focus["focused"]:
            holder = (
                f"; the focus is on {focus['active']}" if focus.get("active") else ""
            )
            raise PageError(
                "INVALID",
                f"{_quote(selector)} did not take the keyboard focus when clicked{holder}. "
                "Use the selector of the input field itself.",
            )

    # Telling whether input reached the page.

    async def _watch(
        self, *, aim: _Aim | None = None, key: str | None = None
    ) -> _Watch:
        """How much input the documents an action sends it to have received so far.

        Chrome answers input as usual even when the tab passes none of it on, as
        while a dialog of the browser's own covers it. `aim` is where a press will
        land; without it the keys are watched, and `key` is the one about to be
        pressed. Nothing is watched where the input may go to another document or
        to the browser's suggestions under a field.
        """
        docs: list[_Doc | None] = [None]
        point: list[float] | None = None
        if aim is not None:
            docs = [doc for doc, _, _ in aim.levels]
            left, top = aim.levels[-1][2]
            point = [aim.point.x - left, aim.point.y - top]
        marks: list[_Mark] = []
        for index, doc in enumerate(docs):
            try:
                found = await self._call("inputs", point, doc=doc)
            except PageError:
                continue
            mark = self._mark(doc, found["count"]) if _is_object(found) else None
            if mark is None:
                continue
            if index == len(docs) - 1 and _elsewhere(found["receiver"], key):
                marks = []
                break
            marks.append(mark)
        # Every action that sends input looks here right before it does, `press` as it does.
        self._sending = True
        return _Watch(marks, self._commits)

    def _mark(self, doc: _Doc | None, count: int = 0) -> _Mark | None:
        """A document as it is now, to tell later whether it is still there."""
        at = doc or self._main()
        world = self._worlds.get((at.session.session_id, at.frame))
        return _Mark(at, world, count) if world is not None else None

    async def _require_received(
        self,
        watch: _Watch,
        doing: str,
        *,
        aim: _Aim | None = None,
        keys: tuple[_Doc | None, str] | None = None,
    ) -> None:
        """Raise INPUT_NOT_RECEIVED when no input since `watch` reached the page.

        Only where that is certain, since a wrong alarm would break what works:
        not when a watched document was replaced, the page moved on, or the input
        may have gone elsewhere (see `_went_elsewhere`).
        """
        if await self._received(watch) or await self._went_elsewhere(aim, keys):
            return
        deadline = time.monotonic() + _RECEIVED_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(_POLL_SECONDS)
            if await self._received(watch):
                return
        raise PageError("INPUT_NOT_RECEIVED", _NOT_RECEIVED.format(doing=doing))

    async def _received(self, watch: _Watch) -> bool:
        """Whether input reached a document watched since `watch`, or that is unknown.

        False only when every document is still the one watched and has had
        no input since.
        """
        if not watch.marks:
            return True
        counts = [await self._input_count(mark) for mark in watch.marks]
        # After the counts, whose answers come after the events the page sent before.
        if self._commits != watch.commits or self._requested or self._loading:
            return True
        return any(count != mark.count for count, mark in zip(counts, watch.marks))

    async def _went_elsewhere(
        self, aim: _Aim | None, keys: tuple[_Doc | None, str] | None
    ) -> bool:
        """Whether input may have gone to a document not watched, as it stands now.

        `keys` is the document the keys went to and the key pressed, "" for typed
        text. Unlike `_watch`, this looks into closed shadow trees too.
        """
        try:
            if aim is not None:
                doc, _, (left, top) = aim.levels[-1]
                await self._open_closed(doc)
                local = [aim.point.x - left, aim.point.y - top]
                if _elsewhere(await self._call("receiver", local, doc=doc), None):
                    return True
            if keys is not None:
                doc, key = keys
                await self._open_closed(doc)
                if _elsewhere(await self._call("receiver", None, doc=doc), key):
                    return True
        except PageError:
            return True
        return False

    async def _input_count(self, mark: _Mark) -> int | None:
        """A document's count of inputs now; None once it is not the document marked."""
        try:
            # In the world the mark was read in, which goes with its document.
            reply = await mark.doc.session.send(
                "Runtime.evaluate",
                {
                    "expression": "__adam.inputs(null).count",
                    "contextId": mark.world,
                    "returnByValue": True,
                },
            )
            return _value(reply)
        except ConnectionClosed:
            raise
        except CDPError, PageError:
            return None

    # Scrolling.

    async def _scroll_mark(self) -> str:
        position = self._human.position
        return await self._call("scrolls", position.x, position.y)

    async def _input_handled(self) -> None:
        if self._drain is not None:
            await self._drain()

    async def _scroll_settled(self) -> str:
        """Wait out the glide Chrome gives a wheel scroll; returns where things stand."""
        await self._input_handled()
        deadline = time.monotonic() + _SCROLL_SETTLE_SECONDS
        mark = await self._scroll_mark()
        while time.monotonic() < deadline:
            await asyncio.sleep(_SCROLL_POLL_SECONDS)
            previous, mark = mark, await self._scroll_mark()
            if mark == previous:
                break
        return mark

    async def _wheel(self, distance: float) -> bool:
        """Turn the wheel to scroll the page by about `distance`; whether anything moved."""
        await self._aim_wheel(distance)
        before = await self._scroll_mark()
        await self._human.scroll(distance)
        return await self._scroll_settled() != before

    async def _aim_wheel(self, distance: float) -> None:
        """Take the pointer off a box that would scroll in place of the page.

        The wheel moves what is under the pointer. When that is a box with its
        own scroll bar while the page itself could move, the pointer goes to a
        spot over the page first, as a hand would.
        """
        position = self._human.position
        shares = [
            [self._rng.uniform(0.15, 0.85), self._rng.uniform(0.15, 0.85)]
            for _ in range(_AIM_TRIES)
        ]
        found = await self._call("wheelSpots", position.x, position.y, shares, distance)
        width, height = found["viewport"]
        self._human.viewport = (int(width), int(height))
        here, *others = found["spots"]
        inside = self._human.inside(position)
        if inside and here["takes"] != "box":
            return
        # A pointer still over another window comes over the page in any case.
        spots = [spot for spot in others if spot["takes"] == "page"] or (
            [] if inside else others
        )
        if spots:
            await self._human.move(Point(spots[0]["x"], spots[0]["y"]))

    async def _scroll_by(self, direction: str, amount: float) -> None:
        extent = await self._call("extent")
        distance = (
            amount * extent["viewport_height"] * (1 if direction == "down" else -1)
        )
        if not await self._wheel(distance):
            # The pointer rests on something that swallows the wheel.
            await self._call("nudge", distance)
            await self._scroll_settled()

    async def _scroll_to(self, to: str) -> None:
        for _ in range(_WHEEL_ROUNDS):
            extent = await self._call("extent")
            distance = _distance_to(to, extent)
            if (
                abs(distance) < 1
                or abs(distance) > _WHEEL_SCREENS * extent["viewport_height"]
            ):
                break
            if not await self._wheel(distance):
                break
        if abs(_distance_to(to, await self._call("extent"))) >= 1:
            await self._call("jump", to)
            await self._scroll_settled()

    # Waiting.

    async def _poll(
        self, check: Callable[[], Awaitable[bool]], timeout_ms: int
    ) -> bool:
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                if await check():
                    return True
            except PageError as error:
                # A page between two documents has nothing to check yet.
                if error.code != "EVALUATION_FAILED":
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(_POLL_SECONDS, remaining))

    async def _presence(self, selector: str) -> dict[str, bool]:
        try:
            place = await self._enter(selector)
        except PageError as error:
            # Where the frame is not there, neither is what is in it.
            if error.code != "SELECTOR_NOT_FOUND":
                raise
            return {"attached": False, "visible": False}
        presence = await self._call("presence", place.selector, doc=place.doc)
        if presence.get("attached") is False and await self._open_closed(
            place.doc, waiting=True
        ):
            presence = await self._call("presence", place.selector, doc=place.doc)
        _require_match(selector, presence)
        presence["visible"] = presence["visible"] and place.shown
        return presence

    async def _shows(self, text: str) -> bool:
        if await self._call("shows", text):
            return True
        return await self._open_closed(None, waiting=True) and bool(
            await self._call("shows", text)
        )

    async def _wait_for_selector(
        self, selector: str, state: str, timeout_ms: int
    ) -> dict[str, Any]:
        if state not in _SELECTOR_STATES:
            raise PageError(
                "INVALID",
                f"state must be one of {', '.join(_SELECTOR_STATES)}, not {state!r}.",
            )
        last: dict[str, bool] = {}

        async def check() -> bool:
            last.update(await self._presence(selector))
            return not last["visible"] if state == "hidden" else last[state]

        if not await self._poll(check, timeout_ms):
            if not last:
                found = "the page could not be read"
            elif not last["attached"]:
                found = "no element matches it"
            elif last["visible"]:
                found = "it is still visible"
            else:
                found = "it is in the page but hidden"
            raise PageError(
                "TIMEOUT",
                f"Waited {timeout_ms} ms for {_quote(selector)} to be {state}, but {found}.",
            )
        return {"selector": selector, "state": state}

    async def _wait_for_text(self, text: str, timeout_ms: int) -> dict[str, Any]:
        async def check() -> bool:
            return await self._shows(text)

        if not await self._poll(check, timeout_ms):
            raise PageError(
                "TIMEOUT",
                f"Waited {timeout_ms} ms for the text {_quote(text)}, but the page does not "
                "show it.",
            )
        return {"text": text}

    async def _wait_for_url(self, part: str, timeout_ms: int) -> dict[str, Any]:
        seen: dict[str, str] = {}

        async def check() -> bool:
            seen.update(await self.location())
            return part in seen["url"]

        if not await self._poll(check, timeout_ms):
            raise PageError(
                "TIMEOUT",
                f"Waited {timeout_ms} ms for the address to contain {_quote(part)}, but it "
                f"is {seen.get('url', 'unknown')}.",
            )
        return {"url": seen["url"]}


def _closed(address: str, note: str) -> dict[str, Any]:
    """How a result reports a tab the page opened that was closed again."""
    return {"url": address, "closed": True, "message": note}


def _leaves_the_browser(url: str) -> bool:
    """Whether an address is a link to another program, which no tab shows."""
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        return False
    return bool(scheme) and scheme not in _PAGE_SCHEMES


def _elsewhere(receiver: str, key: str | None) -> bool:
    """Whether input that the library's `receiver` names is beyond the document's sight.

    It is when a frame takes it, and when it is a key that a list of
    suggestions the browser shows under a field may take for itself.
    """
    if receiver == "frame":
        return True
    pressed = (key or "").rpartition("+")[2]
    return receiver == "field" and _SUGGESTION_KEY.fullmatch(pressed) is not None


def _require_match(selector: str, reply: dict[str, Any]) -> None:
    if reply.get("invalid"):
        raise PageError("INVALID", f"{_quote(selector)} is not a valid CSS selector.")
    if reply.get("missing"):
        _no_match(selector)


def _no_match(selector: str) -> NoReturn:
    raise PageError(
        "SELECTOR_NOT_FOUND",
        f"No element matches {_quote(selector)}. Take a snapshot to see what is on the "
        "page, or wait for the element first if it appears later.",
    )


def _require_found(local: list[str], reply: dict[str, Any]) -> None:
    """`_require_match` for the parts of a selector that are for one document."""
    if reply.get("missing") and len(local) > 1:
        outer, inner = _quote(join_frames(local[:-1])), _quote(local[-1])
        raise PageError(
            "SELECTOR_NOT_FOUND",
            f"No element inside {outer} matches {inner}. {outer} is not a frame, so "
            f"{inner} is looked for in that element and its shadow tree. Take a snapshot "
            "to see what is on the page, or wait for the element first if it appears later.",
        )
    _require_match(join_frames(local), reply)


def _require_frame(selector: str, found: dict[str, Any]) -> None:
    _require_match(selector, found)
    if "other" in found:
        raise PageError(
            "INVALID",
            f"{_quote(selector)} is {found['other']}, not a frame. Before "
            f'"{FRAME_SEPARATOR}" goes the selector of an <iframe>; a snapshot lists the '
            "frames of the page.",
        )


def _require_room(selector: str, files: list[str], *, many: bool) -> None:
    if len(files) > 1 and not many:
        raise PageError(
            "INVALID",
            f"{_quote(selector)} takes one file, not {len(files)}. Give it one, or use a "
            "separate upload step for each.",
        )


async def _set_files(session: Session, files: list[str], **node: Any) -> None:
    try:
        await session.send("DOM.setFileInputFiles", {"files": files, **node})
    except CDPError as error:
        if error.code is None:
            raise
        raise PageError("INVALID", f"The files were not taken: {error}.") from None


def _closed_roots(node: dict[str, Any]) -> list[int]:
    """Chrome's numbers for the closed shadow trees of a document, outermost first.

    A frame's document is not looked into: its trees are that document's.
    """
    found: list[int] = []
    waiting = [node]
    while waiting:
        node = waiting.pop()
        for root in node.get("shadowRoots", []):
            if root.get("shadowRootType") == "closed":
                found.append(root["backendNodeId"])
            waiting.append(root)
        waiting += node.get("children", [])
    return found


def _in_tree(tree: dict[str, Any], frame: str) -> bool:
    return tree["frame"]["id"] == frame or any(
        _in_tree(child, frame) for child in tree.get("childFrames", ())
    )


def _shifted(
    box: dict[str, float] | None, left: float, top: float
) -> dict[str, float] | None:
    """A box of a frame's document, as the window sees it."""
    if box is None:
        return None
    return {**box, "x": box["x"] + left, "y": box["y"] + top}


def _same(one: dict[str, float] | None, other: dict[str, float] | None) -> bool:
    if one is None or other is None:
        return one is other
    return all(
        abs(one[side] - other[side]) < 0.5 for side in ("x", "y", "width", "height")
    )


def _overlap(
    one: dict[str, float] | None, other: dict[str, float] | None
) -> dict[str, float] | None:
    """The part two boxes share; None when they share less than a pixel."""
    if one is None or other is None:
        return None
    left, top = max(one["x"], other["x"]), max(one["y"], other["y"])
    right = min(one["x"] + one["width"], other["x"] + other["width"])
    bottom = min(one["y"] + one["height"], other["y"] + other["height"])
    if right - left < 1 or bottom - top < 1:
        return None
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def _is_object(value: object) -> TypeIs[dict[str, Any]]:
    # What the page sends is JSON, where the keys of an object are always strings.
    return isinstance(value, dict)


def _is_field_spec(spec: object) -> bool:
    if _is_object(spec):
        return (
            set(spec) == {"selector", "get"}
            and isinstance(spec["selector"], str)
            and _is_field_get(spec["get"])
        )
    return _is_field_get(spec)


def _is_field_get(value: object) -> bool:
    return isinstance(value, str) and (
        value in ("text", "html") or (value.startswith("@") and len(value) > 1)
    )


def _distance_to(to: str, extent: dict[str, Any]) -> float:
    end = (
        0 if to == "top" else max(extent["page_height"] - extent["viewport_height"], 0)
    )
    return end - extent["scroll_y"]


def _never_ran(error: CDPError) -> bool:
    text = str(error)
    return "Cannot find context" in text or "No frame" in text


def _world_gone(error: CDPError) -> bool:
    text = str(error)
    return "context was destroyed" in text or "navigated or closed" in text


def _value(reply: dict[str, Any]) -> Any:
    """What an evaluation came to; raises when the script threw."""
    if details := reply.get("exceptionDetails"):
        raise PageError("EVALUATION_FAILED", _exception_text(details))
    result = reply["result"]
    # NaN, Infinity and big integers have no JSON form; their spelling is the next best thing.
    return result.get("value", result.get("unserializableValue"))


def _exception_text(details: dict[str, Any]) -> str:
    thrown = details.get("exception", {})
    described = thrown.get("description") or thrown.get("value")
    if described is None:
        return f"The expression failed: {details.get('text', 'unknown error')}."
    return f"The expression failed: {str(described).splitlines()[0]}"


def _quote(text: str) -> str:
    return json.dumps(
        text if len(text) <= 120 else text[:120] + "…", ensure_ascii=False
    )
