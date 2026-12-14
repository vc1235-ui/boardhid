"""Offline tests for boardhid.rawinput (classification, usage map, structure sizes, device
enumeration, degraded platforms) plus a SendInput-backed live class that only runs when
BOARDHID_BENCH=1 is set. The live cases inject exactly the two sanctioned things: one
cancelling +/-2 px relative mouse move pair and one F24 tap (VK 0x87, usage 115).
"""

import ctypes
import dataclasses
import os
import threading
import time
import unittest
from ctypes import wintypes

from boardhid import rawinput as R

BOARD_MATCH = "VID_303A&PID_1001"
BOARD_PATH = r"\\?\HID#VID_303A&PID_1001&COL02#8&2B4F9A1&0&0000#{884b96c3-11ef-11e2-9db0-000c29774cc3}"
RAZER_PATH = r"\\?\HID#VID_1532&PID_0098&MI_01&COL01#8&11B3F5D&0&0000#{884b96c3-11ef-11e2-9db0-000c29774cc3}"


class ClassifyTest(unittest.TestCase):
    def test_board_path_is_the_board_regardless_of_case(self):
        self.assertEqual(R.classify(BOARD_PATH, BOARD_MATCH, "operator"), "board")
        self.assertEqual(R.classify(BOARD_PATH.lower(), BOARD_MATCH.lower(), "operator"), "board")

    def test_empty_device_path_is_whatever_injected_names(self):
        self.assertEqual(R.classify("", BOARD_MATCH, "bench"), "bench")
        self.assertEqual(R.classify("", BOARD_MATCH, "operator"), "operator")

    def test_any_other_real_device_is_the_operator(self):
        for path in (RAZER_PATH, r"\\?\ROOT#FEIZHI_VIRTUAL_MOUSE#0000#{a1b2c3}", "VID_046D&PID_C52E&MI_00"):
            self.assertEqual(R.classify(path, BOARD_MATCH, "bench"), "operator", path)

    def test_empty_board_match_never_claims_a_device(self):
        self.assertEqual(R.classify(BOARD_PATH, "", "operator"), "operator")
        self.assertEqual(R.classify("", "", "operator"), "operator")


class UsageMapTest(unittest.TestCase):
    def test_f13_to_f24_map_to_usages_104_to_115(self):
        for offset in range(12):  # F13-F24: usage 104-115 per the HID usage tables
            self.assertEqual(R.usage_of(0x7C + offset, False), 104 + offset, hex(0x7C + offset))
        self.assertEqual(R.usage_of(0x70, False), 58)  # F1 still maps
        self.assertEqual(R.usage_of(0x7B, False), 69)  # F12 still maps
        self.assertEqual(R.usage_of(0x41, False), 4)   # A still maps

    def test_modifier_vkeys_map_to_the_hid_modifier_usages(self):
        # USB HID Keyboard/Keypad usage IDs 224-231 run LeftCtrl..RightGUI in the order
        # Ctrl, Shift, Alt, GUI; the assertions below pin that exact HID usage-table order.
        self.assertEqual(R.usage_of(0x10, False), 225)  # VK_SHIFT, left
        self.assertEqual(R.usage_of(0x10, True), 229)   # VK_SHIFT, right (extended flag)
        self.assertEqual(R.usage_of(0x11, False), 224)  # VK_CONTROL, left
        self.assertEqual(R.usage_of(0x11, True), 228)   # VK_CONTROL, right
        self.assertEqual(R.usage_of(0x12, False), 226)  # VK_MENU, left
        self.assertEqual(R.usage_of(0x12, True), 230)   # VK_MENU, right

    def test_unknown_vkey_is_none(self):
        self.assertIsNone(R.usage_of(0xFF, False))
        self.assertIsNone(R.usage_of(0x13, False))  # Pause is left out


class RawInputEventTest(unittest.TestCase):
    def test_immutable_with_defaults(self):
        event = R.RawInputEvent(at_ms=5, device="", kind="mouse_move", dx=2, dy=-2, source="bench")
        self.assertEqual((event.target, event.steps), ("", 0))
        self.assertEqual(event.as_report(),
                         {"t_ms": 5, "device": "", "kind": "mouse_move", "target": "",
                          "dx": 2, "dy": -2, "steps": 0, "source": "bench"})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            event.dx = 0


class RimTypeConstantsTest(unittest.TestCase):
    def test_values_are_the_winuser_h_ones(self):
        # winuser.h defines RIM_TYPEMOUSE = 0, RIM_TYPEKEYBOARD = 1; an early reference
        # implementation had the two swapped, which made the monitor "see no input".
        # Pin the winuser.h values here so the offline suite catches such a swap.
        self.assertEqual(R.RIM_TYPEMOUSE, 0)
        self.assertEqual(R.RIM_TYPEKEYBOARD, 1)
        self.assertEqual(R.RIM_TYPEHID, 2)


class MouseButtonConstantsTest(unittest.TestCase):
    def test_values_are_the_winuser_h_ones(self):
        # winuser.h: RI_MOUSE_{LEFT,RIGHT,MIDDLE}_BUTTON_DOWN = 0x0001/0x0004/0x0010,
        # RI_MOUSE_BUTTON_4_DOWN = 0x0040, RI_MOUSE_BUTTON_5_DOWN = 0x0100, and each up
        # bit is its down bit << 1. The first table listed 0x0002 (LEFT up) as right
        # down, so every left release was also tallied as a press: the real board's one
        # press counted as two in bench --board (passive observation, 2026-12-12).
        self.assertEqual(R.BUTTONS, {0x0001: "left", 0x0004: "right", 0x0010: "middle",
                                     0x0040: "button4", 0x0100: "button5"})

    def test_no_up_bit_reads_as_another_buttons_down_bit(self):
        self.assertFalse({bit << 1 for bit in R.BUTTONS} & set(R.BUTTONS))


class PlatformTest(unittest.TestCase):
    # importing boardhid.rawinput at module load already proved the import itself never raises
    def test_off_platform_paths_stay_inert(self):
        saved = R._AVAILABLE
        try:
            R._AVAILABLE = False  # simulate non-Windows / 32-bit Python
            self.assertEqual(R.devices(), [])
            with self.assertRaises(OSError):
                R.RawInputMonitor(BOARD_MATCH).start()
        finally:
            R._AVAILABLE = saved

    @unittest.skipUnless(R._AVAILABLE, "RAWINPUT structures only exist on 64-bit Windows")
    def test_x64_structure_sizes_match_the_sdk(self):
        self.assertEqual(
            (ctypes.sizeof(R.RAWINPUTHEADER), ctypes.sizeof(R.RAWKEYBOARD),
             ctypes.sizeof(R.RAWMOUSE), ctypes.sizeof(R.RAWINPUT)),
            (24, 16, 24, 48))

    def test_unstarted_monitor_is_inert(self):
        monitor = R.RawInputMonitor(BOARD_MATCH)
        self.assertEqual(monitor.poll(), [])
        self.assertIsNone(monitor.error)
        self.assertGreaterEqual(monitor.silent_for_ms(1000), 1000)  # beat never ran: reads as dead


@unittest.skipUnless(R._AVAILABLE, "device enumeration needs 64-bit Windows")
class DeviceEnumerationTest(unittest.TestCase):
    def test_board_interfaces_are_listed(self):
        listing = R.devices()
        self.assertTrue(listing, "no keyboards/mice enumerated at all")
        for path, name in listing:
            self.assertTrue(path and name, (path, name))
        board = [(path, name) for path, name in listing if BOARD_MATCH in path.upper()]
        if not board:
            self.skipTest("Cardputer Adv (VID_303A&PID_1001) is not attached right now")
        self.assertEqual(len(board), 2, board)  # Col01 keyboard and Col02 mouse
        names = " | ".join(name for _, name in board).upper()
        self.assertIn("COL01", names)
        self.assertIn("COL02", names)
        self.assertNotEqual(board[0][0], board[1][0], board)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]


class _BrokenApi:
    """Stand-in for _Api whose every attribute touch raises, for the swallowed-callback-
    exception regression test (ctypes would otherwise hide the failure and return 0)."""

    @property
    def user32(self):
        raise RuntimeError("api broken on purpose")


class CallbackErrorTest(unittest.TestCase):
    def test_callback_failure_is_recorded_as_first_error(self):
        monitor = R.RawInputMonitor(BOARD_MATCH)
        monitor._api = _BrokenApi()
        self.assertEqual(monitor._on_message(None, R.WM_INPUT, 0, 0), 0)  # WM_INPUT's normal return
        self.assertIsNotNone(monitor.error)
        self.assertIsInstance(monitor.error, RuntimeError)
        self.assertIn("broken on purpose", str(monitor.error))
        # a second failure must not overwrite the first one
        first = monitor.error
        monitor._on_message(None, R.WM_INPUT, 0, 0)
        self.assertIs(monitor.error, first)
        # the thread never ran, so the monitor still reads as dead, not merely quiet
        self.assertGreaterEqual(monitor.silent_for_ms(1000), 1000)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]


class _KEYINPUT(ctypes.Structure):
    # the union must be as large as the system's INPUT (MOUSEINPUT is its biggest member,
    # 40 bytes total on x64) or SendInput rejects the cbSize as invalid
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


@unittest.skipUnless(os.environ.get("BOARDHID_BENCH") == "1",
                     "injects real input via SendInput; set BOARDHID_BENCH=1 to include")
class LiveMonitorTest(unittest.TestCase):
    """Real SendInput on the real desktop. Only the two sanctioned injections: a
    cancelling +2/-2 px relative mouse move pair and one F24 tap."""

    def setUp(self):
        self.monitor = R.RawInputMonitor(BOARD_MATCH, injected="test-bench")
        self.monitor.start()  # waits until the window listens; raises when setup failed
        self.assertIsNone(self.monitor.error)

    def tearDown(self):
        self.monitor.stop()

    def _collect(self, predicate, count, timeout_s=3.0):
        """Poll until the filter caught `count` events (or time ran out). Ambient operator
        input carries a device path and simply never matches these filters."""
        deadline = time.monotonic() + timeout_s
        seen = []
        while time.monotonic() < deadline:
            seen.extend(self.monitor.poll())
            caught = [e for e in seen if predicate(e)]
            if len(caught) >= count:
                return seen, caught
            time.sleep(0.02)
        return seen, [e for e in seen if predicate(e)]

    def test_10_injected_relative_moves_arrive_with_raw_deltas(self):
        from boardhid.sendinput import MOUSEEVENTF_MOVE, _send_input

        _send_input(MOUSEEVENTF_MOVE, dx=2)
        _send_input(MOUSEEVENTF_MOVE, dx=-2)  # cancels the first: the cursor ends where it was
        seen, moves = self._collect(
            lambda e: e.device == "" and e.kind == "mouse_move" and e.source == "test-bench", 2)
        self.assertEqual([m.dx for m in moves[:2]], [2, -2], [e.as_report() for e in seen])
        for move in moves[:2]:
            self.assertEqual((move.dy, move.target, move.steps), (0, "", 0), move.as_report())
        print(f"[live] monitor saw the injected moves: {[m.as_report() for m in moves[:2]]}")
        now = time.monotonic_ns() // 1_000_000
        self.assertLess(self.monitor.silent_for_ms(now), 5000)  # alive, not merely quiet
        self.assertIsNone(self.monitor.error)

    def test_20_f24_tap_arrives_as_usage_115(self):
        # The package's injection path refuses keys by design, so the test taps F24 directly:
        # no normal application binds it, nothing can react.
        for flags in (0, 2):  # 0 = key down, 2 = KEYEVENTF_KEYUP
            inp = _KEYINPUT()
            inp.type = 1  # INPUT_KEYBOARD
            inp.ki = _KEYBDINPUT(wVk=0x87, wScan=0, dwFlags=flags, time=0, dwExtraInfo=None)
            sent = ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_KEYINPUT))
            self.assertEqual(sent, 1, "SendInput refused the F24 tap")
        seen, taps = self._collect(lambda e: e.target == "key:115", 2)
        self.assertEqual([t.kind for t in taps[:2]], ["key_down", "key_up"], [e.as_report() for e in seen])
        for tap in taps[:2]:
            self.assertEqual((tap.device, tap.source), ("", "test-bench"), tap.as_report())
        print(f"[live] monitor saw the F24 tap: {[t.as_report() for t in taps[:2]]}")


class _FakeMonitor:
    def __init__(self, error=None, silent_ms=0, events=None):
        self.error = error
        self._silent_ms = silent_ms
        self._events = list(events or [])
        self.started = False
        self.stopped = False

    def start(self):
        if self.error is not None:
            raise self.error
        self.started = True

    def stop(self):
        self.stopped = True

    def poll(self):
        events, self._events = self._events, []
        return events

    def silent_for_ms(self, now_ms):
        return self._silent_ms


class ForeignInputTest(unittest.TestCase):
    """is_foreign_input is the one policy for "which events must stop the run";
    AliveMonitor and gain.check_operator both read it."""

    def test_operator_and_injected_events_are_foreign(self):
        for source in ("operator", "injected"):
            move = R.RawInputEvent(at_ms=1, device="d", kind="mouse_move", dx=1, dy=0,
                                   source=source)
            self.assertTrue(R.is_foreign_input(move), source)
            key = R.RawInputEvent(at_ms=2, device="", kind="key_down", target="key:4",
                                  source=source)
            self.assertTrue(R.is_foreign_input(key), source)

    def test_board_keyboard_events_are_foreign(self):
        # the host only ever sends mouse ops: a board key event is a human on the board
        for kind in ("key_down", "key_up"):
            event = R.RawInputEvent(at_ms=1, device=r"\\?\VID_303A&PID_1001", kind=kind,
                                    target="key:226", source="board")
            self.assertTrue(R.is_foreign_input(event), kind)

    def test_board_mouse_events_are_not_foreign(self):
        for kind in ("mouse_move", "mouse_down", "mouse_up", "mouse_wheel"):
            event = R.RawInputEvent(at_ms=1, device=r"\\?\VID_303A&PID_1001", kind=kind,
                                    source="board")
            self.assertFalse(R.is_foreign_input(event), kind)

    def test_objects_without_a_source_are_not_foreign(self):
        self.assertFalse(R.is_foreign_input(object()))

    def test_board_event_with_none_kind_is_not_foreign_and_does_not_raise(self):
        # a kind of None must not blow up .startswith inside is_foreign_input
        event = R.RawInputEvent(at_ms=1, device="d", kind=None, source="board")
        self.assertFalse(R.is_foreign_input(event))
        self.assertFalse(R.is_foreign_input(type("E", (), {"source": "board", "kind": None})()))


class AliveMonitorTest(unittest.TestCase):
    def test_monitor_error_fails_closed(self):
        monitor = _FakeMonitor(error=OSError("thread died"))
        with self.assertRaises(OSError):
            R.AliveMonitor(monitor).poll()

    def test_silence_beyond_limit_fails_closed(self):
        monitor = _FakeMonitor(silent_ms=501)
        with self.assertRaises(OSError):
            R.AliveMonitor(monitor).poll()

    def test_raised_limit_accepts_the_same_silence(self):
        monitor = _FakeMonitor(silent_ms=501)
        events = R.AliveMonitor(monitor, silent_limit_ms=600).poll()
        self.assertEqual(events, [])

    def test_board_events_pass_through_and_are_tallied(self):
        board_move = R.RawInputEvent(at_ms=1, device=r"\\?\VID_303A&PID_1001", kind="mouse_move",
                                     dx=5, dy=0, source="board")
        operator_key = R.RawInputEvent(at_ms=2, device=r"\\?\VID_1234&PID_0001", kind="key_down",
                                       target="key:4", source="operator")
        monitor = _FakeMonitor(silent_ms=10, events=[board_move, operator_key])
        alive = R.AliveMonitor(monitor)
        events = alive.poll()
        self.assertEqual(len(events), 2)
        self.assertEqual([event.kind for event in alive.board_events], ["mouse_move"])
        self.assertEqual(alive.board_events[0].source, "board")

    def test_board_keyboard_event_stops_as_operator(self):
        # the host only ever sends mouse ops: a key event on the board's own
        # interface can only be a human on the board's physical keyboard
        board_key = R.RawInputEvent(at_ms=3, device=r"\\?\VID_303A&PID_1001&MI_02",
                                    kind="key_down", target="key:226", source="board")
        monitor = _FakeMonitor(silent_ms=10, events=[board_key])
        with self.assertRaises(OSError) as caught:
            R.AliveMonitor(monitor).poll()
        self.assertIn("key_down", str(caught.exception))
        self.assertIn("key:226", str(caught.exception))

    def test_module_constants_keep_their_values(self):
        self.assertEqual(R.BOARD_MATCH, "VID_303A&PID_1001")
        self.assertEqual(R.SILENT_LIMIT_MS, 500)


@unittest.skipUnless(R._AVAILABLE, "needs 64-bit Windows")
class MonitorLifecycleTest(unittest.TestCase):
    """stop() must end the monitor thread (WM_CLOSE -> WM_DESTROY -> PostQuitMessage
    so GetMessageW returns), not leak it together with its hidden window; the window
    class is unregistered as well. start() is one-shot per instance. No input
    injection anywhere: only hidden windows and Raw Input registration."""

    @staticmethod
    def _class_registered(name):
        info = R.WNDCLASSEX()
        info.cbSize = ctypes.sizeof(R.WNDCLASSEX)
        return bool(ctypes.windll.user32.GetClassInfoExW(None, name, ctypes.byref(info)))

    def test_stop_joins_the_thread_and_leaves_nothing_behind(self):
        class_names = []
        monitor = R.RawInputMonitor(BOARD_MATCH)
        monitor.start()
        class_names.append(monitor._class_name)
        self.assertIsNone(monitor.error)
        self.assertIsNotNone(monitor._window)
        thread = monitor._thread
        self.assertTrue(thread.is_alive())
        # the startup liveness gap is closed inside start(): the first reading is small
        self.assertLess(monitor.silent_for_ms(time.monotonic_ns() // 1_000_000), 500)

        monitor.stop()
        self.assertIsNone(monitor._window)
        deadline = time.monotonic() + 2.0
        while thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(thread.is_alive(), "monitor thread did not exit within 2 s of stop()")
        self.assertGreaterEqual(monitor.silent_for_ms(time.monotonic_ns() // 1_000_000), 1000)

        # nothing is left behind: fresh instances start and stop cleanly, their window
        # classes are unregistered, and no "raw-input" thread remains in the process
        for _ in range(3):
            fresh = R.RawInputMonitor(BOARD_MATCH)
            fresh.start()
            class_names.append(fresh._class_name)
            self.assertIsNone(fresh.error)
            fresh.stop()
            self.assertFalse(fresh._thread.is_alive())
        self.assertEqual([t for t in threading.enumerate() if t.name == "raw-input"], [])
        self.assertEqual([name for name in class_names if self._class_registered(name)], [])

        # twenty more cycles: neither threads nor window classes accumulate
        for _ in range(20):
            cycled = R.RawInputMonitor(BOARD_MATCH)
            cycled.start()
            class_names.append(cycled._class_name)
            cycled.stop()
        leftover_threads = [t for t in threading.enumerate() if t.name == "raw-input"]
        leftover_classes = [name for name in class_names if self._class_registered(name)]
        print(f"[lifecycle] after {len(class_names)} start/stop cycles: "
              f"threads left={len(leftover_threads)}, classes left={len(leftover_classes)}")
        self.assertEqual(leftover_threads, [])
        self.assertEqual(leftover_classes, [])

    def test_second_start_on_the_same_instance_raises(self):
        monitor = R.RawInputMonitor(BOARD_MATCH)
        monitor.start()
        self.assertIsNone(monitor.error)
        thread = monitor._thread
        with self.assertRaises(RuntimeError):
            monitor.start()
        self.assertIs(monitor._thread, thread)   # no second thread was ever spawned
        monitor.stop()
        self.assertFalse(thread.is_alive())
        with self.assertRaises(RuntimeError):
            monitor.start()                      # one-shot holds even after stop()


class _StuckUser32:
    """user32 whose GetMessageW never wakes until quit is set: the window is built,
    Raw Input registers, the timer runs - but no message is ever dispatched, so the
    monitor never beats. Everything else just succeeds; WM_CLOSE posts are recorded."""

    def __init__(self):
        self._quit = threading.Event()
        self.posted = []

    def RegisterClassExW(self, _wndclass):
        return 1

    def CreateWindowExW(self, *_args):
        return 1234                              # a fake but truthy window handle

    def RegisterRawInputDevices(self, *_args):
        return 1

    def SetTimer(self, *_args):
        return 1

    def GetMessageW(self, *_args):
        self._quit.wait()                        # never wakes on its own
        return 0

    def TranslateMessage(self, *_args):
        return 0

    def DispatchMessageW(self, *_args):
        return 0

    def PostMessageW(self, window, message, wparam, lparam):
        self.posted.append((window, message, wparam, lparam))
        return 1

    def PostQuitMessage(self, _code):
        self._quit.set()

    def DefWindowProcW(self, *_args):
        return 0


class _StuckKernel32:
    def GetModuleHandleW(self, _name):
        return 4321


class _StuckApi:
    def __init__(self):
        self.user32 = _StuckUser32()
        self.kernel32 = _StuckKernel32()

    def device_name(self, _handle):
        return ""


@unittest.skipUnless(R._AVAILABLE, "needs 64-bit Windows")
class StartHeartbeatTimeoutTest(unittest.TestCase):
    """A start() whose monitor never beats must reclaim the window and thread before
    raising (or record the leftover in the raised error), and a later stop() must
    stay safe. Failures recorded while start() waits must come out of start()."""

    def test_heartbeat_timeout_cleans_up_before_raising(self):
        api = _StuckApi()
        monitor = R.RawInputMonitor(BOARD_MATCH)
        original_api, original_join = R._Api, R._JOIN_TIMEOUT_S
        R._Api = lambda: api
        R._JOIN_TIMEOUT_S = 0.5
        try:
            with self.assertRaises(TimeoutError) as caught:
                monitor.start()
        finally:
            R._Api, R._JOIN_TIMEOUT_S = original_api, original_join
        message = str(caught.exception)
        self.assertIn("no heartbeat", message)
        # the fake loop ignores WM_CLOSE, so the leftover is recorded, not hidden
        self.assertIn("did not exit", message)
        self.assertTrue(monitor._thread.is_alive())
        self.assertIsNone(monitor._window)
        self.assertEqual([(window, msg) for window, msg, _, _ in api.user32.posted],
                         [(1234, R.WM_CLOSE)])
        monitor.stop()                           # safe afterwards: handle already dropped
        api.user32._quit.set()                   # release the fake loop; the daemon
        monitor._thread.join(5.0)                # thread then exits on its own
        self.assertFalse(monitor._thread.is_alive())

    def test_error_recorded_during_the_beat_wait_is_raised_not_swallowed(self):
        # the gate between the beat wait and the return: a failure recorded while
        # start() waits must come out of start(), never as a half-alive return
        api = _StuckApi()
        monitor = R.RawInputMonitor(BOARD_MATCH)
        original_api, original_join = R._Api, R._JOIN_TIMEOUT_S
        R._Api = lambda: api
        R._JOIN_TIMEOUT_S = 0.5
        try:
            def inject_error():
                time.sleep(0.2)
                if monitor.error is None:
                    monitor.error = RuntimeError("injected during the beat wait")
            threading.Thread(target=inject_error, daemon=True).start()
            with self.assertRaises(RuntimeError) as caught:
                monitor.start()
        finally:
            R._Api, R._JOIN_TIMEOUT_S = original_api, original_join
        self.assertIn("injected during the beat wait", str(caught.exception))
        api.user32._quit.set()                   # release the fake loop
        monitor.stop()                           # safe afterwards
        self.assertFalse(monitor._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
