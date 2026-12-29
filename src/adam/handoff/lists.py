"""Choosing from an open drop-down list with the keyboard, as a person can.

Chrome draws an open list in a window of its own, which takes the keys: the
page hears nothing of them going down, and is told of the choice once, by the
trusted `input` and `change` a person causes. Not on macOS, where the list is
a menu of the system's that keys sent to the page do not reach.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

# A JavaScript function of an option: whether the list shows it and lets it be chosen.
LIST_OFFERS = """(option) => {
  const drawn = (node) => getComputedStyle(node).display !== 'none';
  const group = option.parentElement;
  return !option.disabled && drawn(option) &&
    (group.localName !== 'optgroup' || (!group.disabled && drawn(group)));
}"""

# A JavaScript function of a select and one of its options: the keys that choose
# it from the open list, counted from the nearer end. Without an option, or with
# one the list does not offer: the keys that close the list with the choice as
# it was, which take the highlight back first, since Escape makes a choice of
# where it is. Null when the list is not open.
LIST_KEYS = f"""(select, option) => {{
  if (!select.isConnected || !select.matches(':open')) return null;
  const offered = [...select.options].filter({LIST_OFFERS});
  const keysTo = (option) => {{
    const above = offered.indexOf(option), below = offered.length - 1 - above;
    if (above < 0) return null;
    return above <= below
      ? ['Home', ...Array(above).fill('ArrowDown')]
      : ['End', ...Array(below).fill('ArrowUp')];
  }};
  const chosen = option && keysTo(option);
  return chosen
    ? [...chosen, 'Enter']
    : [...(keysTo(select.options[select.selectedIndex]) || []), 'Escape'];
}}"""


async def press_in_list(
    look: Callable[[bool], Awaitable[list[str] | None]],
    press: Callable[[str], Awaitable[None]],
) -> str | None:
    """Press the keys `look` asks for, for as long as it asks for the same ones.

    A list the page closes or changes meanwhile gets no more keys: they would
    go to the page, or choose something else. Returns the key that ended it:
    Enter for a choice, Escape for none, None when it was broken off. `look` is
    told whether it is asked again, about the same list.
    """
    keys = await look(False)
    if keys is None:
        return None
    for number, key in enumerate(keys):
        if number and await look(True) != keys:
            return None
        await press(key)
    return keys[-1]
