"""Human-shaped input: the shape of paths, clicks and typing, and the CDP events sent."""

from __future__ import annotations

import math
import random
import statistics
import string
import unittest
from typing import Any

from adam.chrome.human import Box, HumanInput, Point, keystroke_delays, point_in, pointer_path

VIEWPORT = (1280, 800)
SEEDS = range(40)
ALT, CONTROL, META, SHIFT = 1, 2, 4, 8


class Recorder:
    """Stands in for the page: keeps every command and every pause asked for."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.sleeps: list[float] = []

    async def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        return {}

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def events(self, *kinds: str) -> list[dict[str, Any]]:
        return [params for _, params in self.calls if not kinds or params.get("type") in kinds]

    def keys(self) -> list[tuple[str, str, int]]:
        return [(event["type"], event["key"], event["modifiers"]) for event in self.events()]


def human(recorder: Recorder, seed: int = 1, **options: Any) -> HumanInput:
    options.setdefault("speed", 0)
    return HumanInput(recorder.send, rng=random.Random(seed), sleep=recorder.sleep, **options)


def path(start: Point, end: Point, seed: int = 1) -> list[tuple[Point, float]]:
    return pointer_path(start, end, random.Random(seed), viewport=VIEWPORT)


def length(points: list[Point]) -> float:
    return sum(math.dist((a.x, a.y), (b.x, b.y)) for a, b in zip(points, points[1:]))


def off_line(start: Point, end: Point, point: Point) -> float:
    span = math.dist((start.x, start.y), (end.x, end.y))
    cross = (end.x - start.x) * (point.y - start.y) - (end.y - start.y) * (point.x - start.x)
    return abs(cross) / span


class PointerPathTest(unittest.TestCase):
    start = Point(180, 620)
    end = Point(930, 140)

    def test_ends_exactly_on_the_target(self) -> None:
        for seed in SEEDS:
            self.assertEqual(path(self.start, self.end, seed)[-1][0], self.end)
        self.assertEqual(path(self.start, Point(400.5, 300.25))[-1][0], Point(400.5, 300.25))

    def test_a_move_to_where_the_pointer_is_has_no_points(self) -> None:
        self.assertEqual(path(self.start, self.start), [])

    def test_stays_inside_the_viewport_even_between_corners_and_edges(self) -> None:
        width, height = VIEWPORT
        for seed in range(300):
            rng = random.Random(seed)
            start = Point(rng.choice((0, width - 1, rng.randrange(width))), rng.randrange(height))
            end = Point(rng.randrange(width), rng.choice((0, height - 1, rng.randrange(height))))
            for point, _ in pointer_path(start, end, rng, viewport=VIEWPORT):
                self.assertTrue(0 <= point.x < width and 0 <= point.y < height, (seed, point))

    def test_is_curved_not_a_straight_line(self) -> None:
        for seed in SEEDS:
            points = [point for point, _ in path(self.start, self.end, seed)]
            furthest = max(off_line(self.start, self.end, point) for point in points)
            self.assertGreater(furthest, 3, seed)
            self.assertLess(furthest, 200, seed)

    def test_starts_slowly_peaks_in_the_middle_and_settles(self) -> None:
        for seed in SEEDS:
            steps = path(self.start, self.end, seed)
            total = sum(pause for _, pause in steps)
            first_tenth = last_tenth = whole = 0.0
            fastest = (0.0, 0.0)
            elapsed, previous = 0.0, self.start
            for point, pause in steps:
                stride = math.dist((previous.x, previous.y), (point.x, point.y))
                elapsed += pause
                whole += stride
                if elapsed <= total * 0.1:
                    first_tenth += stride
                if elapsed - pause >= total * 0.9:
                    last_tenth += stride
                fastest = max(fastest, (stride / pause, (elapsed - pause / 2) / total))
                previous = point
            top_speed, reached_at = fastest
            self.assertLess(first_tenth, whole * 0.08, seed)
            self.assertLess(last_tenth, whole * 0.04, seed)
            self.assertTrue(0.15 < reached_at < 0.75, (seed, reached_at))
            self.assertGreater(top_speed, 1.6 * whole / total, seed)

    def test_speed_and_timing_are_irregular(self) -> None:
        steps = path(self.start, self.end)
        pauses = [pause for _, pause in steps]
        points = [self.start] + [point for point, _ in steps]
        strides = {round(length([a, b]), 3) for a, b in zip(points, points[1:])}
        self.assertGreater(len(set(pauses)), len(pauses) * 0.9)
        self.assertGreater(len(strides), len(steps) / 3)

    def test_reports_at_a_mouse_rate(self) -> None:
        for seed in SEEDS:
            pauses = [pause for _, pause in path(self.start, self.end, seed)]
            self.assertTrue(1 / 125 <= statistics.median(pauses) <= 1 / 60, seed)
            self.assertGreater(min(pauses), 0.005, seed)
            self.assertLess(max(pauses), 0.3, seed)
            self.assertTrue(0.3 < sum(pauses) < 1.5, seed)

    def test_points_are_whole_pixels_and_never_repeat(self) -> None:
        for seed in SEEDS:
            points = [self.start] + [point for point, _ in path(self.start, self.end, seed)]
            for before, after in zip(points, points[1:]):
                self.assertNotEqual(before, after)
                self.assertEqual((after.x, after.y), (round(after.x), round(after.y)))

    def test_longer_moves_have_more_points_and_take_longer(self) -> None:
        def typical(distance: float) -> tuple[float, float]:
            paths = [path(Point(100, 400), Point(100 + distance, 400), seed) for seed in SEEDS]
            return (
                statistics.mean(len(steps) for steps in paths),
                statistics.mean(sum(pause for _, pause in steps) for steps in paths),
            )

        short, medium, far = typical(40), typical(250), typical(1000)
        self.assertLess(short[0] * 1.3, medium[0])
        self.assertLess(medium[0] * 1.3, far[0])
        self.assertLess(short[1], medium[1])
        self.assertLess(medium[1], far[1])
        self.assertLess(far[0], 150)

    def test_long_moves_sometimes_overshoot_and_come_back(self) -> None:
        start, end = Point(100, 400), Point(1000, 400)
        overshot = 0
        for seed in range(200):
            furthest = max(point.x for point, _ in path(start, end, seed))
            self.assertLess(furthest - end.x, 25, seed)
            overshot += furthest > end.x + 3
        self.assertTrue(20 <= overshot <= 110, overshot)

    def test_short_moves_do_not_overshoot(self) -> None:
        start, end = Point(100, 400), Point(220, 400)
        for seed in range(200):
            self.assertLessEqual(max(point.x for point, _ in path(start, end, seed)), end.x + 2)

    def test_same_seed_same_path_and_another_seed_another_path(self) -> None:
        self.assertEqual(path(self.start, self.end, 7), path(self.start, self.end, 7))
        self.assertNotEqual(path(self.start, self.end, 7), path(self.start, self.end, 8))


class PointInTest(unittest.TestCase):
    def test_lands_inside_with_a_margin_and_never_on_the_centre(self) -> None:
        boxes = [Box(100, 200, 120, 36), Box(10.5, 20.25, 13, 13), Box(0, 0, 600, 40)]
        for box in boxes:
            margin = min(2.6, box.width * 0.2, box.height * 0.2)
            for seed in range(300):
                point = point_in(box, random.Random(seed))
                self.assertTrue(box.x + margin <= point.x <= box.x + box.width - margin, point)
                self.assertTrue(box.y + margin <= point.y <= box.y + box.height - margin, point)
                self.assertNotEqual(
                    (point.x, point.y), (box.x + box.width / 2, box.y + box.height / 2)
                )

    def test_clusters_around_the_middle_without_always_hitting_one_spot(self) -> None:
        box = Box(100, 200, 200, 60)
        points = [point_in(box, random.Random(seed)) for seed in range(300)]
        self.assertAlmostEqual(statistics.mean(point.x for point in points), 200, delta=10)
        self.assertAlmostEqual(statistics.mean(point.y for point in points), 230, delta=4)
        self.assertGreater(len(set(points)), 150)
        central = sum(abs(point.x - 200) < 50 for point in points)
        self.assertGreater(central, 200)

    def test_tiny_boxes_still_get_a_point_inside(self) -> None:
        for box in (Box(50, 50, 1, 1), Box(50, 50, 2, 3), Box(50.5, 50.5, 0.5, 4)):
            for seed in range(50):
                point = point_in(box, random.Random(seed))
                self.assertTrue(box.x < point.x < box.x + box.width, point)
                self.assertTrue(box.y < point.y < box.y + box.height, point)
                self.assertNotEqual(
                    (point.x, point.y), (box.x + box.width / 2, box.y + box.height / 2)
                )

    def test_a_box_without_area_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            point_in(Box(10, 10, 0, 20), random.Random(1))

    def test_is_reproducible(self) -> None:
        box = Box(100, 200, 120, 36)
        self.assertEqual(point_in(box, random.Random(3)), point_in(box, random.Random(3)))


class KeystrokeDelaysTest(unittest.TestCase):
    text = "The quick brown fox jumps over the lazy dog. Then it rests, briefly, and runs on! " * 6

    def test_one_plausible_pause_per_character(self) -> None:
        delays = keystroke_delays(self.text, random.Random(1))
        self.assertEqual(len(delays), len(self.text))
        self.assertGreater(min(delays), 0.02)
        self.assertLess(max(delays), 2.5)
        self.assertTrue(0.06 < statistics.median(delays) < 0.2)

    def test_rhythm_is_uneven(self) -> None:
        delays = keystroke_delays(self.text, random.Random(1))
        self.assertGreater(len({round(delay, 4) for delay in delays}), len(delays) * 0.8)
        self.assertGreater(statistics.stdev(delays) / statistics.mean(delays), 0.3)

    def test_faster_inside_words_than_between_them(self) -> None:
        delays = keystroke_delays(self.text, random.Random(1))
        inside: list[float] = []
        starts: list[float] = []
        after_sentence: list[float] = []
        for index in range(1, len(self.text)):
            before, char = self.text[index - 1], self.text[index]
            if before in ".!":
                after_sentence.append(delays[index])
            elif before == " ":
                starts.append(delays[index])
            elif before.islower() and char.islower():
                inside.append(delays[index])
        self.assertLess(statistics.mean(inside) * 1.2, statistics.mean(starts))
        self.assertLess(statistics.mean(starts), statistics.mean(after_sentence))

    def test_has_occasional_long_pauses_inside_plain_text(self) -> None:
        delays = keystroke_delays("a" * 2000, random.Random(1))
        long = sum(delay > 0.3 for delay in delays)
        self.assertTrue(10 < long < 200, long)

    def test_is_reproducible_and_varies_with_the_seed(self) -> None:
        self.assertEqual(
            keystroke_delays(self.text, random.Random(5)),
            keystroke_delays(self.text, random.Random(5)),
        )
        self.assertNotEqual(
            keystroke_delays(self.text, random.Random(5)),
            keystroke_delays(self.text, random.Random(6)),
        )

    def test_empty_text_has_no_pauses(self) -> None:
        self.assertEqual(keystroke_delays("", random.Random(1)), [])


class PointerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.page = Recorder()

    def test_starts_somewhere_plausible_that_depends_on_the_seed(self) -> None:
        starts = {human(self.page, seed).position for seed in SEEDS}
        self.assertGreater(len(starts), 30)
        for start in starts:
            self.assertTrue(200 <= start.x <= 1080 and 100 <= start.y <= 700, start)
        small = human(self.page, viewport=(400, 300)).position
        self.assertTrue(0 < small.x < 400 and 0 < small.y < 300)

    async def test_move_sends_a_trail_of_moves_with_no_button_down(self) -> None:
        pointer = human(self.page)
        start = pointer.position
        await pointer.move(Point(900, 500))
        events = self.page.events()
        self.assertGreater(len(events), 10)
        self.assertEqual({method for method, _ in self.page.calls}, {"Input.dispatchMouseEvent"})
        for event in events:
            self.assertEqual(event["type"], "mouseMoved")
            self.assertEqual((event["button"], event["buttons"]), ("none", 0))
            self.assertTrue(0 <= event["x"] < 1280 and 0 <= event["y"] < 800)
        self.assertNotEqual((events[0]["x"], events[0]["y"]), (900, 500))
        self.assertLess(math.dist((events[0]["x"], events[0]["y"]), (start.x, start.y)), 30)
        self.assertEqual((events[-1]["x"], events[-1]["y"]), (900, 500))
        self.assertEqual(pointer.position, Point(900, 500))

    async def test_the_next_move_starts_where_the_last_one_ended(self) -> None:
        pointer = human(self.page)
        await pointer.move(Point(900, 500))
        self.page.calls.clear()
        await pointer.move(Point(300, 200))
        first = self.page.events()[0]
        self.assertLess(math.dist((first["x"], first["y"]), (900, 500)), 30)

    async def test_a_pointer_over_another_window_comes_in_over_the_edge(self) -> None:
        for seed in SEEDS:
            page = Recorder()
            pointer = human(page, seed, speed=1.0, viewport=(500, 600))
            # Left of the window and above it, as over the window that opened it.
            pointer.position = Point(-300, -40)
            await pointer.move(Point(200, 300))
            events = page.events()
            for event in events:
                self.assertTrue(0 <= event["x"] < 500 and 0 <= event["y"] < 600, event)
            # The first sample inside is as far in as the pointer goes between two samples.
            first = events[0]
            self.assertLessEqual(min(first["x"], first["y"]), 40, (seed, first))
            self.assertEqual((events[-1]["x"], events[-1]["y"]), (200, 300))
            # The time over the other window passes too, before the first event here.
            self.assertGreater(page.sleeps[0], 0.1, seed)

    async def test_a_target_outside_the_viewport_is_refused_before_anything_is_sent(self) -> None:
        pointer = human(self.page)
        for target in (Point(1280, 100), Point(-1, 100), Point(100, 800), Point(100, -5)):
            with self.assertRaises(ValueError):
                await pointer.click(target)
        self.assertEqual(self.page.calls, [])
        pointer.viewport = (1600, 900)
        await pointer.move(Point(1500, 850))
        self.assertEqual(pointer.position, Point(1500, 850))

    async def test_a_drag_holds_the_button_from_the_start_to_the_end(self) -> None:
        pointer = human(self.page)
        await pointer.drag(Point(200, 300), Point(700, 420))
        events = self.page.events()
        press = next(i for i, event in enumerate(events) if event["type"] == "mousePressed")
        self.assertTrue(all(event["buttons"] == 0 for event in events[:press]))
        self.assertEqual((events[press]["x"], events[press]["y"]), (200, 300))
        self.assertEqual((events[press]["button"], events[press]["buttons"]), ("left", 1))
        carried = events[press + 1 : -1]
        self.assertGreater(len(carried), 10)
        for event in carried:
            # The button is named on every move: without it Chrome lets go.
            self.assertEqual(
                (event["type"], event["button"], event["buttons"]), ("mouseMoved", "left", 1)
            )
        released = {"type": "mouseReleased", "x": 700, "y": 420, "button": "left"}
        self.assertEqual(events[-1], released | {"buttons": 0, "clickCount": 1})
        self.assertEqual(pointer.position, Point(700, 420))

    async def test_a_drag_takes_a_hand_s_time_and_always_lets_go(self) -> None:
        pointer = human(self.page, speed=1.0)
        await pointer.drag(Point(200, 300), Point(700, 420))
        # Gripping, carrying and steadying before the drop all take a moment.
        self.assertGreater(sum(self.page.sleeps), 0.5)
        with self.assertRaises(ValueError):
            await pointer.drag(Point(200, 300), Point(5000, 420))
        self.assertEqual(self.page.events()[-1]["type"], "mouseReleased")

        class Broken(Recorder):
            async def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                if params.get("buttons") and params["type"] == "mouseMoved":
                    raise RuntimeError("the page went away")
                return await super().send(method, params)

        broken = Broken()
        with self.assertRaises(RuntimeError):
            await human(broken).drag(Point(200, 300), Point(700, 420))
        self.assertEqual(broken.events()[-1]["type"], "mouseReleased")

    async def test_click_moves_there_then_presses_and_releases(self) -> None:
        await human(self.page).click(Point(640, 300))
        events = self.page.events()
        self.assertTrue(all(event["type"] == "mouseMoved" for event in events[:-2]))
        self.assertGreater(len(events), 5)
        self.assertEqual((events[-3]["x"], events[-3]["y"]), (640, 300))
        at = {"x": 640, "y": 300, "button": "left", "clickCount": 1}
        pressed = {"type": "mousePressed", "buttons": 1} | at
        released = {"type": "mouseReleased", "buttons": 0} | at
        self.assertEqual(events[-2:], [pressed, released])

    async def test_double_click_counts_one_then_two_at_the_same_spot(self) -> None:
        await human(self.page).click(Point(640, 300), count=2)
        presses = self.page.events("mousePressed", "mouseReleased")
        self.assertEqual(
            [(event["type"], event["clickCount"], event["buttons"]) for event in presses],
            [
                ("mousePressed", 1, 1),
                ("mouseReleased", 1, 0),
                ("mousePressed", 2, 1),
                ("mouseReleased", 2, 0),
            ],
        )
        spots = {(event["x"], event["y"], event["button"]) for event in presses}
        self.assertEqual(spots, {(640, 300, "left")})
        self.assertEqual(self.page.events()[-4:], presses)

    async def test_right_and_middle_clicks_use_their_own_button_bits(self) -> None:
        for button, bit in (("right", 2), ("middle", 4)):
            page = Recorder()
            await human(page).click(Point(640, 300), button=button)
            pressed, released = page.events("mousePressed", "mouseReleased")
            self.assertEqual((pressed["button"], pressed["buttons"]), (button, bit))
            self.assertEqual((released["button"], released["buttons"]), (button, 0))
            self.assertEqual((pressed["clickCount"], released["clickCount"]), (1, 1))

    async def test_unknown_buttons_and_counts_are_refused(self) -> None:
        pointer = human(self.page)
        with self.assertRaises(ValueError):
            await pointer.click(Point(10, 10), button="back")
        with self.assertRaises(ValueError):
            await pointer.click(Point(10, 10), count=0)
        self.assertEqual(self.page.calls, [])

    async def test_a_second_click_on_the_same_spot_does_not_move(self) -> None:
        pointer = human(self.page)
        await pointer.click(Point(640, 300))
        self.page.calls.clear()
        await pointer.click(Point(640, 300))
        kinds = [event["type"] for event in self.page.events()]
        self.assertEqual(kinds, ["mousePressed", "mouseReleased"])

    async def test_the_hold_between_press_and_release_is_short_and_varies(self) -> None:
        holds: list[float] = []
        for seed in SEEDS:
            page = Recorder()
            pointer = human(page, seed, speed=1.0)
            pointer.position = Point(640, 300)
            await pointer.click(Point(640, 300))
            settle, hold = page.sleeps
            self.assertTrue(0.02 < settle < 0.3, settle)
            holds.append(hold)
        self.assertTrue(all(0.03 < hold < 0.25 for hold in holds), holds)
        self.assertGreater(len({round(hold, 4) for hold in holds}), 30)

    async def test_scroll_turns_the_wheel_one_whole_notch_at_a_time(self) -> None:
        pointer = human(self.page, platform="win32")
        await pointer.scroll(900)
        ticks = self.page.events()
        self.assertEqual({event["type"] for event in ticks}, {"mouseWheel"})
        self.assertEqual([event["deltaY"] for event in ticks], [100] * 9)
        for event in ticks:
            self.assertEqual((event["x"], event["y"]), (pointer.position.x, pointer.position.y))
            self.assertEqual((event["deltaX"], event["button"], event["buttons"]), (0, "none", 0))

    async def test_a_notch_is_as_far_as_chrome_scrolls_for_one_on_each_platform(self) -> None:
        for platform, notch in (("darwin", 40), ("win32", 100), ("linux", 120)):
            with self.subTest(platform):
                page = Recorder()
                pointer = human(page, platform=platform)
                self.assertEqual(pointer.wheel_notch, notch)
                await pointer.scroll(-3 * notch)
                self.assertEqual([event["deltaY"] for event in page.events()], [-notch] * 3)

    async def test_scroll_turns_the_nearest_number_of_notches_and_at_least_one(self) -> None:
        for amount, notches in (
            (-1, -1), (35, 1), (100, 1), (149, 1), (151, 2), (-640, -6), (-2512.5, -25), (5000, 50)
        ):
            with self.subTest(amount):
                page = Recorder()
                await human(page, platform="win32").scroll(amount)
                deltas = [event["deltaY"] for event in page.events()]
                self.assertEqual(deltas, [100 if notches > 0 else -100] * abs(notches))
        await human(self.page).scroll(0)
        self.assertEqual(self.page.calls, [])

    async def test_how_far_a_scroll_goes_does_not_depend_on_the_seed(self) -> None:
        for seed in SEEDS:
            page = Recorder()
            await human(page, seed, platform="win32").scroll(1230)
            self.assertEqual([event["deltaY"] for event in page.events()], [100] * 12)

    async def test_scroll_at_a_point_moves_the_pointer_there_first(self) -> None:
        await human(self.page).scroll(300, at=Point(700, 450))
        kinds = [event["type"] for event in self.page.events()]
        wheel = kinds.index("mouseWheel")
        self.assertGreater(wheel, 3)
        self.assertEqual(set(kinds[:wheel]), {"mouseMoved"})
        self.assertEqual(set(kinds[wheel:]), {"mouseWheel"})
        for event in self.page.events("mouseWheel"):
            self.assertEqual((event["x"], event["y"]), (700, 450))

    async def test_scroll_pauses_unevenly_between_notches(self) -> None:
        await human(self.page, speed=1.0, platform="win32").scroll(1500)
        self.assertGreaterEqual(len(self.page.sleeps), 14)
        self.assertTrue(all(0.02 < pause < 0.5 for pause in self.page.sleeps))
        self.assertGreater(max(self.page.sleeps), 0.14)
        self.assertGreater(len({round(pause, 3) for pause in self.page.sleeps}), 8)


class KeyboardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.page = Recorder()

    async def test_a_plain_letter_is_a_key_down_with_text_then_a_key_up(self) -> None:
        await human(self.page).type("a")
        key = {"key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 0}
        down = {"type": "keyDown", "text": "a", "unmodifiedText": "a"} | key
        up = {"type": "keyUp"} | key
        self.assertEqual(
            self.page.calls, [("Input.dispatchKeyEvent", down), ("Input.dispatchKeyEvent", up)]
        )

    async def test_capitals_and_symbols_are_typed_with_shift_held(self) -> None:
        await human(self.page).type("Hi!")
        self.assertEqual(
            self.page.keys(),
            [
                ("rawKeyDown", "Shift", SHIFT),
                ("keyDown", "H", SHIFT),
                ("keyUp", "H", SHIFT),
                ("keyUp", "Shift", 0),
                ("keyDown", "i", 0),
                ("keyUp", "i", 0),
                ("rawKeyDown", "Shift", SHIFT),
                ("keyDown", "!", SHIFT),
                ("keyUp", "!", SHIFT),
                ("keyUp", "Shift", 0),
            ],
        )
        shift, capital, _, _, _, _, _, bang, _, _ = self.page.events()
        self.assertEqual(
            (shift["code"], shift["windowsVirtualKeyCode"], shift["location"]), ("ShiftLeft", 16, 1)
        )
        self.assertNotIn("text", shift)
        self.assertEqual(
            (capital["code"], capital["windowsVirtualKeyCode"], capital["text"]), ("KeyH", 72, "H")
        )
        self.assertEqual(
            (bang["code"], bang["windowsVirtualKeyCode"], bang["text"]), ("Digit1", 49, "!")
        )

    async def test_shift_stays_down_across_a_run_of_capitals(self) -> None:
        await human(self.page).type("OK?")
        self.assertEqual(
            [kind for kind, key, _ in self.page.keys() if key == "Shift"], ["rawKeyDown", "keyUp"]
        )
        self.assertEqual(self.page.keys()[0], ("rawKeyDown", "Shift", SHIFT))
        self.assertEqual(self.page.keys()[-1], ("keyUp", "Shift", 0))

    async def test_every_printable_ascii_character_has_a_real_key(self) -> None:
        text = string.digits + string.ascii_letters + string.punctuation + " "
        self.assertEqual(len(text), 95)
        await human(self.page).type(text)
        self.assertNotIn("Input.insertText", [method for method, _ in self.page.calls])
        downs = self.page.events("keyDown")
        self.assertEqual("".join(event["text"] for event in downs), text)
        for event in downs:
            self.assertEqual(event["key"], event["text"])
            self.assertEqual(event["unmodifiedText"], event["text"])
            self.assertTrue(event["code"] and event["windowsVirtualKeyCode"] > 0, event)

    async def test_key_data_matches_a_us_keyboard(self) -> None:
        expected = {
            "z": ("KeyZ", 90, 0),
            "Z": ("KeyZ", 90, SHIFT),
            "0": ("Digit0", 48, 0),
            ")": ("Digit0", 48, SHIFT),
            "@": ("Digit2", 50, SHIFT),
            "-": ("Minus", 189, 0),
            "_": ("Minus", 189, SHIFT),
            "+": ("Equal", 187, SHIFT),
            "[": ("BracketLeft", 219, 0),
            "}": ("BracketRight", 221, SHIFT),
            "\\": ("Backslash", 220, 0),
            ":": ("Semicolon", 186, SHIFT),
            '"': ("Quote", 222, SHIFT),
            "<": ("Comma", 188, SHIFT),
            ".": ("Period", 190, 0),
            "?": ("Slash", 191, SHIFT),
            "~": ("Backquote", 192, SHIFT),
            " ": ("Space", 32, 0),
        }
        await human(self.page).type("".join(expected))
        typed = {
            event["text"]: (event["code"], event["windowsVirtualKeyCode"], event["modifiers"])
            for event in self.page.events("keyDown")
        }
        self.assertEqual(typed, expected)

    async def test_characters_without_a_key_are_inserted_as_text(self) -> None:
        await human(self.page).type("né 日😀")
        self.assertEqual(
            [(method, sent.get("text"), sent.get("type")) for method, sent in self.page.calls],
            [
                ("Input.dispatchKeyEvent", "n", "keyDown"),
                ("Input.dispatchKeyEvent", None, "keyUp"),
                ("Input.insertText", "é", None),
                ("Input.dispatchKeyEvent", " ", "keyDown"),
                ("Input.dispatchKeyEvent", None, "keyUp"),
                ("Input.insertText", "日", None),
                ("Input.insertText", "😀", None),
            ],
        )

    async def test_shift_is_let_go_before_inserted_text(self) -> None:
        await human(self.page).type("AÉ")
        self.assertEqual(
            [params.get("key", params.get("text")) for _, params in self.page.calls],
            ["Shift", "A", "A", "Shift", "É"],
        )

    async def test_newlines_and_tabs_are_the_enter_and_tab_keys(self) -> None:
        await human(self.page).type("a\r\nb\tc")
        downs = self.page.events("keyDown", "rawKeyDown")
        self.assertEqual([event["key"] for event in downs], ["a", "Enter", "b", "Tab", "c"])
        enter, tab = downs[1], downs[3]
        self.assertEqual(
            (enter["type"], enter["code"], enter["windowsVirtualKeyCode"], enter["text"]),
            ("keyDown", "Enter", 13, "\r"),
        )
        self.assertEqual(
            (tab["type"], tab["code"], tab["windowsVirtualKeyCode"]), ("rawKeyDown", "Tab", 9)
        )
        self.assertNotIn("text", tab)

    async def test_typing_pauses_before_every_key_and_holds_it(self) -> None:
        text = "hello there"
        await human(self.page, speed=1.0).type(text)
        self.assertEqual(len(self.page.sleeps), 2 * len(text))
        self.assertTrue(all(0.02 < pause < 2.5 for pause in self.page.sleeps))
        self.assertGreater(len({round(pause, 4) for pause in self.page.sleeps}), 18)

    async def test_named_keys(self) -> None:
        expected = {
            "Enter": ("keyDown", "Enter", "Enter", 13),
            "Tab": ("rawKeyDown", "Tab", "Tab", 9),
            "Escape": ("rawKeyDown", "Escape", "Escape", 27),
            "Backspace": ("rawKeyDown", "Backspace", "Backspace", 8),
            "Delete": ("rawKeyDown", "Delete", "Delete", 46),
            "ArrowLeft": ("rawKeyDown", "ArrowLeft", "ArrowLeft", 37),
            "ArrowUp": ("rawKeyDown", "ArrowUp", "ArrowUp", 38),
            "ArrowRight": ("rawKeyDown", "ArrowRight", "ArrowRight", 39),
            "ArrowDown": ("rawKeyDown", "ArrowDown", "ArrowDown", 40),
            "Home": ("rawKeyDown", "Home", "Home", 36),
            "End": ("rawKeyDown", "End", "End", 35),
            "PageUp": ("rawKeyDown", "PageUp", "PageUp", 33),
            "PageDown": ("rawKeyDown", "PageDown", "PageDown", 34),
            "Space": ("keyDown", " ", "Space", 32),
            "F5": ("rawKeyDown", "F5", "F5", 116),
            "enter": ("keyDown", "Enter", "Enter", 13),
            "Esc": ("rawKeyDown", "Escape", "Escape", 27),
        }
        for name, (kind, key, code, virtual_key) in expected.items():
            page = Recorder()
            await human(page).press(name)
            down, up = page.events()
            self.assertEqual(
                (down["type"], down["key"], down["code"], down["windowsVirtualKeyCode"]),
                (kind, key, code, virtual_key),
                name,
            )
            self.assertEqual((up["type"], up["key"], up["code"]), ("keyUp", key, code), name)
            self.assertEqual((down["modifiers"], up["modifiers"]), (0, 0), name)
            self.assertNotIn("text", up)

    async def test_a_single_character_is_pressed_as_it_would_be_typed(self) -> None:
        await human(self.page).press("?")
        self.assertEqual(
            self.page.keys(),
            [
                ("rawKeyDown", "Shift", SHIFT),
                ("keyDown", "?", SHIFT),
                ("keyUp", "?", SHIFT),
                ("keyUp", "Shift", 0),
            ],
        )

    async def test_control_chord_holds_the_modifier_around_the_key_and_types_nothing(self) -> None:
        await human(self.page, platform="linux").press("Control+A")
        control = {"key": "Control", "code": "ControlLeft", "windowsVirtualKeyCode": 17}
        control["location"] = 1
        letter = {"key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": CONTROL}
        self.assertEqual({method for method, _ in self.page.calls}, {"Input.dispatchKeyEvent"})
        self.assertEqual(
            self.page.events(),
            [
                {"type": "rawKeyDown", "modifiers": CONTROL} | control,
                {"type": "rawKeyDown"} | letter,
                {"type": "keyUp"} | letter,
                {"type": "keyUp", "modifiers": 0} | control,
            ],
        )

    async def test_what_must_be_done_before_release_comes_with_the_key_down(self) -> None:
        sent_by_then: list[int] = []

        async def before_release() -> None:
            sent_by_then.append(len(self.page.calls))

        await human(self.page, platform="linux").press("Control+A", before_release=before_release)
        # Control and A are down, and nothing has come up yet.
        self.assertEqual(sent_by_then, [2])
        self.assertEqual(len(self.page.calls), 4)

    async def test_meta_chord_on_a_mac_names_the_editing_command(self) -> None:
        await human(self.page, platform="darwin").press("Meta+A")
        meta, down, up, release = self.page.events()
        self.assertEqual((meta["type"], meta["key"]), ("rawKeyDown", "Meta"))
        self.assertEqual(meta["modifiers"], META)
        self.assertEqual((meta["code"], meta["windowsVirtualKeyCode"]), ("MetaLeft", 91))
        self.assertEqual((down["type"], down["key"], down["modifiers"]), ("rawKeyDown", "a", META))
        self.assertEqual(down["commands"], ["selectAll"])
        self.assertNotIn("text", down)
        self.assertNotIn("commands", up)
        self.assertEqual(
            (release["type"], release["key"], release["modifiers"]), ("keyUp", "Meta", 0)
        )

    async def test_mac_shortcuts_carry_commands_only_on_a_mac(self) -> None:
        commands = {
            "Meta+C": "copy",
            "Meta+V": "paste",
            "Meta+X": "cut",
            "Meta+Z": "undo",
            "Meta+Shift+Z": "redo",
        }
        for chord, command in commands.items():
            mac, other = Recorder(), Recorder()
            await human(mac, platform="darwin").press(chord)
            await human(other, platform="linux").press(chord)
            self.assertEqual(mac.events("rawKeyDown")[-1].get("commands"), [command], chord)
            self.assertTrue(all("commands" not in event for event in other.events()), chord)
        await human(self.page, platform="darwin").press("Control+A")
        self.assertTrue(all("commands" not in event for event in self.page.events()))

    async def test_control_or_meta_follows_the_platform(self) -> None:
        mac, other = Recorder(), Recorder()
        await human(mac, platform="darwin").press("ControlOrMeta+A")
        await human(other, platform="win32").press("ControlOrMeta+A")
        self.assertEqual([key for _, key, _ in mac.keys()], ["Meta", "a", "a", "Meta"])
        self.assertEqual([key for _, key, _ in other.keys()], ["Control", "a", "a", "Control"])

    async def test_modifiers_go_down_in_order_and_come_up_in_reverse(self) -> None:
        await human(self.page, platform="linux").press("Control+Shift+Z")
        self.assertEqual(
            self.page.keys(),
            [
                ("rawKeyDown", "Control", CONTROL),
                ("rawKeyDown", "Shift", CONTROL | SHIFT),
                ("rawKeyDown", "Z", CONTROL | SHIFT),
                ("keyUp", "Z", CONTROL | SHIFT),
                ("keyUp", "Shift", CONTROL),
                ("keyUp", "Control", 0),
            ],
        )

    async def test_shift_chords_keep_the_text_and_named_keys_work_in_chords(self) -> None:
        await human(self.page).press("Shift+a")
        down = self.page.events("keyDown")[0]
        self.assertEqual((down["key"], down["text"], down["modifiers"]), ("A", "A", SHIFT))
        page = Recorder()
        await human(page).press("Shift+Tab")
        self.assertEqual(
            page.keys(),
            [
                ("rawKeyDown", "Shift", SHIFT),
                ("rawKeyDown", "Tab", SHIFT),
                ("keyUp", "Tab", SHIFT),
                ("keyUp", "Shift", 0),
            ],
        )
        page = Recorder()
        await human(page).press("Alt+ArrowLeft")
        self.assertEqual(page.keys()[1], ("rawKeyDown", "ArrowLeft", ALT))

    async def test_plus_can_be_the_key_of_a_chord(self) -> None:
        await human(self.page, platform="linux").press("Control++")
        self.assertEqual(
            [(key, held) for kind, key, held in self.page.keys() if kind != "keyUp"],
            [("Control", CONTROL), ("Shift", CONTROL | SHIFT), ("+", CONTROL | SHIFT)],
        )
        page = Recorder()
        await human(page).press("+")
        self.assertEqual(page.events("keyDown")[0]["text"], "+")

    async def test_unknown_keys_are_refused_before_anything_is_sent(self) -> None:
        keyboard = human(self.page)
        for key in ("Entr", "Control+", "Enter+A", "", "Control+é", "Hyper+A"):
            with self.assertRaises(ValueError, msg=key):
                await keyboard.press(key)
        self.assertEqual(self.page.calls, [])

    async def test_a_chord_pauses_between_its_keys(self) -> None:
        await human(self.page, speed=1.0).press("Control+A")
        self.assertEqual(len(self.page.sleeps), 3)
        self.assertTrue(all(0.02 < pause < 0.2 for pause in self.page.sleeps))


class ReproducibilityTest(unittest.IsolatedAsyncioTestCase):
    async def session(self, seed: int, speed: float) -> Recorder:
        page = Recorder()
        actor = human(page, seed, speed=speed)
        await actor.click(Point(300, 200))
        await actor.type("Hello, World! ¿Qué?")
        await actor.press("Control+A")
        await actor.scroll(700, at=Point(640, 400))
        await actor.click(Point(900, 600), count=2)
        return page

    async def test_same_seed_sends_the_same_events_with_the_same_pauses(self) -> None:
        first, second = await self.session(11, 1.0), await self.session(11, 1.0)
        self.assertEqual(first.calls, second.calls)
        self.assertEqual(first.sleeps, second.sleeps)

    async def test_different_seeds_differ(self) -> None:
        first, second = await self.session(11, 1.0), await self.session(12, 1.0)
        self.assertNotEqual(first.calls, second.calls)
        self.assertNotEqual(first.sleeps, second.sleeps)

    async def test_speed_zero_never_sleeps_and_sends_the_same_events(self) -> None:
        still, paced = await self.session(11, 0), await self.session(11, 1.0)
        self.assertEqual(still.sleeps, [])
        self.assertEqual(still.calls, paced.calls)
        self.assertGreater(len(paced.sleeps), 100)

    async def test_speed_scales_every_pause(self) -> None:
        normal, slow = await self.session(11, 1.0), await self.session(11, 2.5)
        self.assertEqual(len(normal.sleeps), len(slow.sleeps))
        for pause, slowed in zip(normal.sleeps, slow.sleeps):
            self.assertAlmostEqual(slowed, pause * 2.5)

    async def test_a_negative_speed_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            human(Recorder(), speed=-1)

    async def test_waits_with_asyncio_sleep_by_default(self) -> None:
        page = Recorder()
        actor = HumanInput(page.send, rng=random.Random(1), speed=0.01)
        await actor.press("Enter")
        self.assertEqual(len(page.calls), 2)


if __name__ == "__main__":
    unittest.main()
