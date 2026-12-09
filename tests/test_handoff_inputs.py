"""What the person's browser reports becomes the right input for the page, or is refused."""

from __future__ import annotations

import unittest

from adam.handoff import inputs
from adam.handoff.inputs import ALT, CONTROL, META, SHIFT, BadInput


def key(**fields: object) -> dict[str, object]:
    return {"t": "key", "key": "a", "code": "KeyA", "keyCode": 65, "mods": 0, **fields}


class KeyTest(unittest.TestCase):
    def test_a_letter_types_itself(self) -> None:
        event = inputs.key_event(key(), down=True, mac=False)

        self.assertEqual(event["type"], "keyDown")
        self.assertEqual((event["key"], event["code"], event["text"]), ("a", "KeyA", "a"))
        self.assertEqual(event["windowsVirtualKeyCode"], 65)
        self.assertFalse(event["autoRepeat"])

    def test_its_release_types_nothing(self) -> None:
        event = inputs.key_event(key(), down=False, mac=False)

        self.assertEqual(event["type"], "keyUp")
        self.assertNotIn("text", event)

    def test_a_shifted_character_keeps_what_the_persons_layout_produced(self) -> None:
        umlaut = key(key="Ä", code="Quote", keyCode=222, mods=SHIFT)

        event = inputs.key_event(umlaut, down=True, mac=True)

        self.assertEqual((event["text"], event["modifiers"]), ("Ä", SHIFT))

    def test_named_keys_are_pressed_without_text_except_enter(self) -> None:
        tab = inputs.key_event(key(key="Tab", code="Tab", keyCode=9), down=True, mac=False)
        enter = inputs.key_event(key(key="Enter", code="Enter", keyCode=13), down=True, mac=False)

        self.assertEqual(tab["type"], "rawKeyDown")
        self.assertNotIn("text", tab)
        self.assertEqual((enter["type"], enter["text"]), ("keyDown", "\r"))

    def test_a_shortcut_types_nothing(self) -> None:
        for held in (CONTROL, META, CONTROL | SHIFT):
            chord = key(key="k", code="KeyK", keyCode=75, mods=held)
            event = inputs.key_event(chord, down=True, mac=False)
            self.assertEqual(event["type"], "rawKeyDown", held)
            self.assertEqual(event["modifiers"], held)

    def test_alt_alone_still_types_the_character_it_produced(self) -> None:
        at_sign = key(key="@", code="KeyL", keyCode=76, mods=ALT)

        event = inputs.key_event(at_sign, down=True, mac=True)

        self.assertEqual(event["text"], "@")

    def test_an_emoji_from_one_key_is_text(self) -> None:
        event = inputs.key_event(key(key="😀", code="", keyCode=0), down=True, mac=False)

        self.assertEqual(event["text"], "😀")

    def test_an_editing_shortcut_becomes_the_one_of_the_browsers_own_system(self) -> None:
        from_windows = key(mods=CONTROL, cmd="selectAll")
        from_a_mac = key(mods=META, cmd="selectAll")

        for message in (from_windows, from_a_mac):
            on_mac = inputs.key_event(message, down=True, mac=True)
            elsewhere = inputs.key_event(message, down=True, mac=False)
            self.assertEqual((on_mac["modifiers"], on_mac["commands"]), (META, ["selectAll"]))
            self.assertEqual(elsewhere["modifiers"], CONTROL)
            self.assertNotIn("commands", elsewhere)
            self.assertNotIn("text", on_mac)

    def test_redo_keeps_shift(self) -> None:
        redo = key(key="Z", code="KeyZ", keyCode=90, mods=CONTROL | SHIFT, cmd="redo")

        event = inputs.key_event(redo, down=True, mac=True)

        self.assertEqual((event["modifiers"], event["commands"]), (META | SHIFT, ["redo"]))

    def test_keypad_keys_and_held_keys_are_marked(self) -> None:
        event = inputs.key_event(
            key(key="5", code="Numpad5", keyCode=101, location=3, repeat=True), down=True, mac=False
        )

        self.assertTrue(event["isKeypad"])
        self.assertTrue(event["autoRepeat"])
        self.assertEqual(event["location"], 0)

    def test_malformed_keys_are_refused(self) -> None:
        for bad in (
            key(key=""),
            key(key=7),
            key(key="x" * 100),
            key(code=3),
            key(keyCode="65"),
            key(keyCode=-1),
            key(keyCode=True),
            key(location=9),
            key(mods=64),
            key(mods="2"),
            key(cmd="deleteEverything"),
        ):
            with self.assertRaises(BadInput, msg=bad):
                inputs.key_event(bad, down=True, mac=False)


class PointerTest(unittest.TestCase):
    def test_a_position_is_kept_inside_the_page(self) -> None:
        self.assertEqual(inputs.point({"x": 10.5, "y": 20}, (1280, 713)), (10.5, 20.0))
        self.assertEqual(inputs.point({"x": -4, "y": 5000}, (1280, 713)), (0.0, 712.0))

    def test_a_position_must_be_two_finite_numbers(self) -> None:
        for bad in ({"x": 1}, {"x": "1", "y": 2}, {"x": float("nan"), "y": 2}, {"x": True, "y": 2}):
            with self.assertRaises(BadInput, msg=bad):
                inputs.point(bad, (1280, 713))

    def test_a_move_while_dragging_names_the_button_that_is_down(self) -> None:
        self.assertEqual(inputs.held_button(0), "none")
        self.assertEqual(inputs.held_button(inputs.BUTTON_BITS["right"]), "right")
        self.assertEqual(inputs.held_button(1 | 2), "left")

    def test_a_press_carries_button_count_and_modifiers(self) -> None:
        event = inputs.mouse_event(
            "mousePressed", (3.0, 4.0), button="left", held=1, count=2, modifiers=SHIFT
        )

        self.assertEqual(
            event,
            {
                "type": "mousePressed",
                "x": 3.0,
                "y": 4.0,
                "button": "left",
                "buttons": 1,
                "clickCount": 2,
                "modifiers": SHIFT,
            },
        )

    def test_buttons_and_click_counts_are_checked(self) -> None:
        self.assertEqual(inputs.button({"button": "middle"}), "middle")
        self.assertEqual(inputs.click_count({}), 1)
        for bad in ({"button": "back"}, {}):
            with self.assertRaises(BadInput):
                inputs.button(bad)
        for bad in ({"count": 0}, {"count": 4}, {"count": 1.5}, {"count": True}):
            with self.assertRaises(BadInput):
                inputs.click_count(bad)

    def test_a_wheel_turn_is_passed_on_within_reason(self) -> None:
        event = inputs.wheel_event({"dx": -3, "dy": 1e12, "mods": CONTROL}, (5.0, 6.0), 0)

        self.assertEqual(event["type"], "mouseWheel")
        self.assertEqual((event["deltaX"], event["deltaY"]), (-3.0, 10_000.0))
        self.assertEqual(event["modifiers"], CONTROL)

    def test_inserted_text_has_a_limit(self) -> None:
        self.assertEqual(inputs.inserted_text({"text": "héllo\n"}), "héllo\n")
        for bad in ({"text": ""}, {"text": None}, {"text": "x" * (inputs.TEXT_LIMIT_CHARS + 1)}):
            with self.assertRaises(BadInput):
                inputs.inserted_text(bad)


if __name__ == "__main__":
    unittest.main()
