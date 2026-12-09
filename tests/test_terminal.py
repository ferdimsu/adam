"""`shown`: what others wrote, safe to print on a person's terminal."""

from __future__ import annotations

import unittest

from adam.terminal import shown


class ShownTest(unittest.TestCase):
    def test_what_a_terminal_would_obey_is_written_out(self) -> None:
        for text, expected in (
            # Escape: erase the line, then hide what follows.
            ("a\x1b[2K\x1b[8mb", "a\\x1b[2K\\x1b[8mb"),
            # Carriage return: back to the start of the line, to write over it.
            ("real\rfake", "real\\x0dfake"),
            # Right-to-left override: the text reads in another order than it is.
            ("file\u202egpj.exe", "file\\u202egpj.exe"),
            # Half a character, which cannot be printed at all.
            ("half \ud83d", "half \\ud83d"),
            # Line and paragraph separator: they break a line, as a newline does.
            ("one\u2028two\u2029three", "one\\u2028two\\u2029three"),
            # The C1 control that some terminals take for escape and [.
            ("x\x9b2Jy", "x\\x9b2Jy"),
        ):
            with self.subTest(text=text):
                self.assertEqual(shown(text), expected)

    def test_plain_text_comes_through_unchanged(self) -> None:
        for text in (
            "Log in to the shop, then press Done.",
            "Two lines,\n\tthe second indented.",
            "Größe: Übergröße, Maß",
            # A family: four emoji held together by zero-width joiners.
            "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",
            "",
        ):
            with self.subTest(text=text):
                self.assertEqual(shown(text), text)

    def test_newlines_and_tabs_are_written_out_where_they_are_not_kept(self) -> None:
        self.assertEqual(shown("a\nb\tc", keep=""), "a\\x0ab\\x09c")
        self.assertEqual(shown("a\nb\tc", keep="\n"), "a\nb\\x09c")


if __name__ == "__main__":
    unittest.main()
