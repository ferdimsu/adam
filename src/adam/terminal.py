"""Text that others wrote, made safe to print on a person's terminal.

What the agent writes, and what a page tells it, ends up in lines a person
reads in a terminal: the instructions of a request, the replies of a streamed
loop. A terminal obeys control characters in what it prints, so such text
could erase the lines above it, draw lines of its own in their place, hide
what follows, or set the clipboard. `shown` writes those characters out
instead.
"""

from __future__ import annotations

import unicodedata

# The zero-width joiner holds an emoji of several parts together and moves nothing.
_HARMLESS = "\u200d"
# Line and paragraph separator: not control characters by category, yet they break a line.
_BREAKS = "\u2028\u2029"


def shown(text: str, *, keep: str = "\n\t") -> str:
    """`text` with its control characters written out, except those in `keep`.

    Written out as `\\x1b` or `\\u202e` are: control characters, among them
    escape and carriage return; characters that format without showing, such
    as the ones that turn the direction of the text; halves of a character
    that cannot be printed at all; and the two separators that break a line.
    """
    if text.isascii() and text.isprintable():
        return text
    return "".join(_one(character, keep) for character in text)


def _one(character: str, keep: str) -> str:
    if character in keep or character in _HARMLESS:
        return character
    if unicodedata.category(character) not in ("Cc", "Cf", "Cs") and character not in _BREAKS:
        return character
    number = ord(character)
    if number < 0x100:
        return f"\\x{number:02x}"
    return f"\\u{number:04x}" if number < 0x10000 else f"\\U{number:08x}"
