"""Putting the display's own pointer out of the way. Its effect on pages needs a
desktop, and is not tested here (see `adam.chrome.display`)."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

from adam.chrome.display import park_pointer


class ParkPointerTest(unittest.TestCase):
    def test_without_a_display_there_is_nothing_to_move(self) -> None:
        environment = {name: value for name, value in os.environ.items() if name != "DISPLAY"}
        with mock.patch.dict(os.environ, environment, clear=True):
            self.assertFalse(park_pointer())

    def test_only_on_linux(self) -> None:
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.dict(os.environ, {"DISPLAY": ":99"}),
        ):
            self.assertFalse(park_pointer())

    def test_a_display_that_cannot_be_opened_is_left_alone(self) -> None:
        with (
            mock.patch.object(sys, "platform", "linux"),
            mock.patch.dict(os.environ, {"DISPLAY": ":99"}),
            mock.patch("ctypes.CDLL", side_effect=OSError("no libX11")),
        ):
            self.assertFalse(park_pointer())


if __name__ == "__main__":
    unittest.main()
