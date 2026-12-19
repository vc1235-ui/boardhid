import time
import unittest

from boardhid.gain import OperatorTakeover, check_operator
from boardhid.rawinput import (
    AliveMonitor, BOARD_MATCH, GIDC_REMOVAL, RIM_TYPEKEYBOARD, RIM_TYPEMOUSE,
    WM_INPUT_DEVICE_CHANGE, RawInputMonitor, _bind_keyboard, is_foreign_input,
)

PATH = r"\\?\HID#VID_303A&PID_1001&MI_02#instance"


class AdvKeyboardTests(unittest.TestCase):
    def test_binding_is_exact_unique_keyboard(self):
        self.assertEqual(_bind_keyboard(PATH.lower(), BOARD_MATCH,
                                        [(1, RIM_TYPEKEYBOARD, PATH)]), 1)
        for rows in ([], [(1, RIM_TYPEMOUSE, PATH)],
                     [(1, RIM_TYPEKEYBOARD, PATH), (2, RIM_TYPEKEYBOARD, PATH)],
                     [(1, RIM_TYPEKEYBOARD, PATH + "other")]):
            with self.assertRaises(OSError):
                _bind_keyboard(PATH, BOARD_MATCH, rows)

    def test_default_and_non_exact_keys_are_foreign_even_if_usage_is_unknown(self):
        monitor = RawInputMonitor(BOARD_MATCH)
        self.assertTrue(is_foreign_input(monitor._keyboard_event(1, 2, PATH, 0, 4)))
        monitor = RawInputMonitor(BOARD_MATCH, board_keyboard_path=PATH)
        monitor._board_keyboard_handle = 2
        for handle, path in [(2, ""), (None, PATH), (3, PATH), (2, PATH + "other")]:
            event = monitor._keyboard_event(1, handle, path, 0, None)
            self.assertEqual(event.source, "operator")
            self.assertTrue(is_foreign_input(event))

    def test_exact_keyboard_passes_both_live_guards(self):
        monitor = RawInputMonitor(BOARD_MATCH, board_keyboard_path=PATH)
        monitor._board_keyboard_handle = 2
        monitor._beat_ms = time.monotonic_ns() // 1_000_000
        event = monitor._keyboard_event(1, 2, PATH.lower(), 1, 4)
        self.assertEqual((event.source, event.kind), ("board", "key_up"))
        monitor._events.put(event)
        self.assertEqual(AliveMonitor(monitor).poll(), [event])
        monitor._events.put(event)
        check_operator(monitor)
        physical = monitor._keyboard_event(2, 3, PATH, 0, 4)
        monitor._events.put(physical)
        alive = AliveMonitor(monitor)
        # Existing consumers get operator input unchanged, not mistaken for board.
        self.assertTrue(any(is_foreign_input(event) for event in alive.poll()))
        self.assertEqual(alive.board_events, [])
        # The automation echo and same-key human input can arrive in one poll.
        for mixed in ([event, physical], [physical, event]):
            for entry in mixed:
                monitor._events.put(entry)
            with self.assertRaises(OperatorTakeover):
                check_operator(monitor)

    def test_removal_latches_failure_and_does_not_rebind(self):
        monitor = RawInputMonitor(BOARD_MATCH, board_keyboard_path=PATH)
        monitor._board_keyboard_handle = 2
        monitor._on_message(0, WM_INPUT_DEVICE_CHANGE, GIDC_REMOVAL, 3)
        self.assertIsNone(monitor.error)
        monitor._on_message(0, WM_INPUT_DEVICE_CHANGE, GIDC_REMOVAL, 2)
        self.assertIsNotNone(monitor.error)
        self.assertTrue(is_foreign_input(monitor._keyboard_event(1, 2, PATH, 0, 4)))
        with self.assertRaises(OSError):
            AliveMonitor(monitor).poll()
