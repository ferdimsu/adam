"""What the agent sees of a page: its interactive elements, each with a selector.

The script runs in the isolated world that holds page.py's library and only
reads the DOM: selectors come from ids, attributes and positions, never from
markers written into the page. It lists one document with its shadow trees;
the frames it finds are named in `frames`, for the caller to list in turn.
"""

from __future__ import annotations

import json
from typing import Any

_SNAPSHOT_JS = r"""
(() => {
  const MAX = __MAX__;
  const INTERACTIVE = [
    'a[href]', 'button', 'input:not([type=hidden])', 'textarea', 'select',
    'summary', '[contenteditable=""]', '[contenteditable=true]', '[onclick]',
    '[role=button]', '[role=link]', '[role=checkbox]', '[role=radio]',
    '[role=tab]', '[role=menuitem]', '[role=option]', '[role=switch]',
    '[role=combobox]', '[role=textbox]', '[role=searchbox]',
  ].join(',');

  const lib = globalThis.__adam;

  // How many elements a selector matches in a set of trees. A selector is
  // looked for in the document and every shadow tree in it, so that is where
  // it has to be the only match.
  const count = (trees, selector) =>
    trees.reduce((sum, tree) => sum + tree.querySelectorAll(selector).length, 0);
  const page = lib.trees(document);
  const inside = new Map();
  const treesIn = (host) => {
    if (!inside.has(host)) inside.set(host, lib.trees(host));
    return inside.get(host);
  };

  const byAttribute = (el, name) => {
    const value = el.getAttribute(name);
    if (!value || value.length > 80 || /[\n\r]/.test(value)) return null;
    return el.localName + '[' + name + '="' + value.replace(/["\\]/g, '\\$&') + '"]';
  };

  // The shortest selector that matches only this element among `trees`: an id
  // or a stable attribute when one is unique, otherwise the position path,
  // grown upwards from the element only until it is unique. The path ends at
  // the top of the element's own tree, where it may still match others.
  const selectorAmong = (el, trees) => {
    const isUnique = (selector) => count(trees, selector) === 1;
    // A frame's name is often made up anew on every load; its title is not.
    const names = el.localName === 'iframe'
      ? ['data-testid', 'title', 'aria-label', 'name']
      : ['data-testid', 'name', 'aria-label', 'href'];
    for (const name of names) {
      const selector = byAttribute(el, name);
      if (selector && isUnique(selector)) return { selector, unique: true };
    }
    let path = '';
    for (let node = el; node && node !== document.documentElement; node = node.parentElement) {
      if (node.id && isUnique('#' + CSS.escape(node.id))) {
        return { selector: '#' + CSS.escape(node.id) + (path && ' > ' + path), unique: true };
      }
      let index = 1;
      for (let s = node.previousElementSibling; s; s = s.previousElementSibling) {
        if (s.localName === node.localName) index++;
      }
      const step = CSS.escape(node.localName) + ':nth-of-type(' + index + ')';
      path = path ? step + ' > ' + path : step;
      if (isUnique(path)) return { selector: path, unique: true };
    }
    return { selector: path, unique: false };
  };

  // A selector for the element. One in a shadow tree that the page holds many
  // times over, as the button of a component used for every button, has no
  // selector of its own: its host is named first, then the element inside it.
  const selectorFor = (el) => {
    const found = selectorAmong(el, page);
    const host = el.getRootNode().host;
    if (found.unique || !host) return found.selector;
    return selectorFor(host) + ' >> ' + selectorAmong(el, treesIn(host)).selector;
  };

  const visible = (el) => {
    const box = el.getBoundingClientRect();
    if (box.width < 1 || box.height < 1) return false;
    const style = getComputedStyle(el);
    return style.visibility !== 'hidden' && style.display !== 'none';
  };

  const clip = (value, length) =>
    String(value || '').replace(/\s+/g, ' ').trim().slice(0, length);

  const describe = (el) => {
    const item = { selector: selectorFor(el), tag: el.localName };
    const type = el.getAttribute('type');
    const role = el.getAttribute('role');
    const label = clip(
      el.getAttribute('aria-label') || lib.text(el) || el.getAttribute('placeholder') ||
        el.getAttribute('title') || el.getAttribute('alt') || el.getAttribute('name'),
      80,
    );
    if (type) item.type = type;
    if (role) item.role = role;
    if (label) item.label = label;
    // The property, not the attribute: a page may write it as "Password".
    if ('value' in el && el.type !== 'password' && el.localName !== 'button') {
      const value = clip(el.value, 80);
      if (value) item.value = value;
    }
    if (el.localName === 'a') item.href = clip(el.href, 160);
    if (el.checked) item.checked = true;
    if (el.disabled) item.disabled = true;
    return item;
  };

  const frame = (el) => {
    const item = { selector: selectorFor(el) };
    const label = clip(el.getAttribute('title') || el.getAttribute('aria-label') || el.name, 80);
    if (label) item.label = label;
    if (/^https?:/.test(el.src)) item.url = clip(el.src, 160);
    return item;
  };

  // In the order of the page as it is drawn: what a shadow tree holds comes
  // where its host is.
  const found = [], frames = [];
  const list = (tree) => {
    const walker = document.createTreeWalker(tree, NodeFilter.SHOW_ELEMENT);
    for (let el = walker.nextNode(); el; el = walker.nextNode()) {
      if (el.matches(INTERACTIVE) && visible(el)) found.push(el);
      if (el.matches('iframe, frame') && visible(el)) frames.push(el);
      const root = lib.shadowOf(el);
      if (root) list(root);
    }
  };
  list(document);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    total: found.length,
    elements: found.slice(0, MAX).map(describe),
    frames: frames.slice(0, 20).map(frame),
  });
})()
"""


def snapshot_script(max_elements: int) -> str:
    return _SNAPSHOT_JS.replace("__MAX__", str(int(max_elements)))


def parse_snapshot(value: str | None) -> dict[str, Any]:
    """Decode what the script returned: a JSON string."""
    if not value:
        raise ValueError("the page returned no snapshot")
    snapshot = json.loads(value)
    # Guard against the value arriving JSON-encoded a second time.
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    snapshot["truncated"] = snapshot["total"] > len(snapshot["elements"])
    return snapshot
