"""Offline tests for boardhid.gain: pointer gain measurement, the operator/monitor
guard, the move-done wait, the cursor restore policy and the quiet wait. Every seam
is a fake; nothing touches a real board, a real window, or any input injection.
"""

import unittest

from boardhid import gain
from boardhid.rawinput import RawInputEvent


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


class MeasureGainTest(unittest.TestCase):
    def test_constant_gain_measured_with_relative_moves_only(self):
        model = {"pos": [100, 200], "gain": 1.5}
        calls = []

        def send_move(dx, dy):
            calls.append((dx, dy))
            model["pos"][0] += dx * model["gain"]
            model["pos"][1] += dy * model["gain"]

        results = gain.measure_gain(send_move, lambda: tuple(model["pos"]), [1, 4], 3, 0)
        self.assertEqual([result["step"] for result in results], [1, 4])
        for result in results:
            self.assertAlmostEqual(result["gain"], 1.5, delta=0.01)
            self.assertEqual(len(result["dx_samples"]), 3)
            self.assertEqual(result["skipped_samples"], 0)
        # every measured move is immediately undone by an uncounted reverse move,
        # so samples never accumulate drift: 2 moves per sample
        self.assertEqual(len(calls), 12)
        self.assertTrue(all(dy == 0 for _, dy in calls))
        self.assertEqual(sorted(calls), sorted([(1, 0)] * 3 + [(-1, 0)] * 3
                                               + [(4, 0)] * 3 + [(-4, 0)] * 3))

    def test_guard_exception_aborts_measurement(self):
        def guard():
            raise RuntimeError("operator moved")

        with self.assertRaises(RuntimeError):
            gain.measure_gain(lambda dx, dy: None, lambda: (0, 0), [1], 2, 0, guard)

    def test_all_samples_without_screen_room_is_an_error(self):
        pos = [10, 0]
        sent = []

        def send_move(dx, dy):
            sent.append((dx, dy))
            pos[0] += dx * 1.5

        with self.assertRaises(RuntimeError) as caught:
            gain.measure_gain(send_move, lambda: tuple(pos), [40], 2, 0,
                              bounds=(100, 100))
        self.assertIn("all 2 samples skipped", str(caught.exception))
        self.assertIn("step*2 + 40", str(caught.exception))
        self.assertEqual(sent, [])          # nothing was ever sent

    def test_partially_skipped_samples_are_counted(self):
        pos = [20, 0]

        def send_move(dx, dy):
            pos[0] += dx * 1.5 + 8          # the fake drifts right on every move

        results = gain.measure_gain(send_move, lambda: tuple(pos), [10], 3, 0,
                                    bounds=(100, 100))
        result = results[0]
        self.assertEqual(result["skipped_samples"] + len(result["dx_samples"]), 3)
        self.assertGreater(result["skipped_samples"], 0)
        self.assertGreaterEqual(len(result["dx_samples"]), 1)

    def test_right_edge_hits_are_flagged_as_truncated(self):
        pos = [10, 0]

        def send_move(dx, dy):
            pos[0] += dx * 3.0

        results = gain.measure_gain(send_move, lambda: tuple(pos), [40], 1, 0,
                                    bounds=(132, 100))
        result = results[0]
        self.assertEqual(result["skipped_samples"], 0)
        self.assertEqual(result["truncated_samples"], 1)
        self.assertEqual(result["dx_median"], 120)


class CheckOperatorTest(unittest.TestCase):
    def test_operator_event_raises_takeover(self):
        event = RawInputEvent(at_ms=1, device=r"\\?\VID_1234", kind="mouse_move",
                              dx=9, dy=0, source="operator")
        monitor = _FakeMonitor(silent_ms=0, events=[event])
        with self.assertRaises(gain.OperatorTakeover):
            gain.check_operator(monitor)

    def test_injected_event_raises_takeover(self):
        event = RawInputEvent(at_ms=1, device="", kind="mouse_down",
                              target="mouse:left", source="injected")
        monitor = _FakeMonitor(silent_ms=0, events=[event])
        with self.assertRaises(gain.OperatorTakeover):
            gain.check_operator(monitor)

    def test_board_events_pass(self):
        events = [RawInputEvent(at_ms=1, device=r"\\?\VID_303A&PID_1001", kind="mouse_move",
                                dx=5, dy=0, source="board"),
                  RawInputEvent(at_ms=2, device=r"\\?\VID_303A&PID_1001", kind="mouse_down",
                                target="mouse:left", source="board")]
        monitor = _FakeMonitor(silent_ms=10, events=events)
        self.assertIsNone(gain.check_operator(monitor))

    def test_dead_monitor_raises_runtime_error_not_takeover(self):
        monitor = _FakeMonitor(error=OSError("thread died"))
        with self.assertRaises(RuntimeError) as caught:
            gain.check_operator(monitor)
        self.assertNotIsInstance(caught.exception, gain.OperatorTakeover)

    def test_silent_monitor_raises_runtime_error(self):
        monitor = _FakeMonitor(silent_ms=501)
        with self.assertRaises(RuntimeError):
            gain.check_operator(monitor)

    def test_board_keyboard_event_raises_takeover(self):
        # behaviour change (requested): board-sourced keyboard events are foreign
        # input too - a human typing on the board's own keyboard must abort the
        # measurement. Board mouse events are the measurement itself and still
        # pass (see test_board_events_pass).
        event = RawInputEvent(at_ms=1, device=r"\\?\VID_303A&PID_1001", kind="key_down",
                              target="key:226", source="board")
        monitor = _FakeMonitor(silent_ms=0, events=[event])
        with self.assertRaises(gain.OperatorTakeover):
            gain.check_operator(monitor)


class _ScriptedGateway:
    """poll() hands out the scripted batches in order and counts the calls: when a
    batch holds the done ack, a double-poll loop consumes it with the stop-only
    scan and never sees it (the MED-N1 regression this catches)."""

    def __init__(self, batches):
        self._batches = list(batches)
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self._batches:
            return self._batches.pop(0)
        return []


class WaitMoveDoneTest(unittest.TestCase):
    """MED-N1: poll() returns and clears its events, so the ack scan and the
    gateway-stop check must read the SAME single poll per iteration."""

    def _run(self, batches, monitor=None):
        gateway = _ScriptedGateway(batches)
        gain.wait_move_done(gateway, 7, monitor if monitor is not None else _FakeMonitor(),
                            timeout_s=0.05, sleep=lambda _ms: None)
        return gateway

    def test_done_in_the_first_batch_returns_after_one_poll(self):
        gateway = self._run([[{"kind": "ack", "seq": 7, "phase": "done"}]])
        self.assertEqual(gateway.polls, 1)   # no second poll that could lose an ack

    def test_rejected_ack_is_seen_in_its_batch(self):
        gateway = _ScriptedGateway([[{"kind": "ack", "seq": 7, "phase": "rejected"}]])
        with self.assertRaises(RuntimeError) as caught:
            gain.wait_move_done(gateway, 7, _FakeMonitor(), timeout_s=0.05,
                                sleep=lambda _ms: None)
        self.assertIn("rejected", str(caught.exception))
        self.assertEqual(gateway.polls, 1)

    def test_gateway_stop_is_seen_in_its_batch(self):
        gateway = _ScriptedGateway([[{"kind": "device", "state": "stopped",
                                      "reason": "link_lost"}]])
        with self.assertRaises(RuntimeError) as caught:
            gain.wait_move_done(gateway, 7, _FakeMonitor(), timeout_s=0.05,
                                sleep=lambda _ms: None)
        self.assertIn("link_lost", str(caught.exception))
        self.assertEqual(gateway.polls, 1)

    def test_foreign_acks_are_ignored_until_ours_shows_up(self):
        gateway = self._run([
            [{"kind": "ack", "seq": 9, "phase": "done"}],
            [{"kind": "ack", "seq": 7, "phase": "done"}]])
        self.assertEqual(gateway.polls, 2)

    def test_operator_input_during_the_wait_aborts(self):
        event = RawInputEvent(at_ms=1, device="d", kind="mouse_move", dx=3, dy=0,
                              source="operator")
        monitor = _FakeMonitor(silent_ms=0, events=[event])
        gateway = _ScriptedGateway([])
        with self.assertRaises(gain.OperatorTakeover):
            gain.wait_move_done(gateway, 7, monitor, timeout_s=0.05,
                                sleep=lambda _ms: None)


class RestoreCursorPolicyTest(unittest.TestCase):
    def test_operator_takeover_keeps_the_cursor(self):
        self.assertFalse(gain.should_restore_cursor(gain.OperatorTakeover("moved")))

    def test_other_errors_and_clean_runs_restore(self):
        self.assertTrue(gain.should_restore_cursor(RuntimeError("boom")))
        self.assertTrue(gain.should_restore_cursor(None))


class WaitCursorQuietTest(unittest.TestCase):
    def test_settles_after_movement(self):
        positions = iter([(0, 0), (5, 0), (9, 0), (9, 0), (9, 0), (9, 0)])

        def cursor_pos():
            try:
                return next(positions)
            except StopIteration:
                return (9, 0)

        self.assertTrue(gain.wait_cursor_quiet(cursor_pos, 40))

    def test_timeout_when_the_cursor_keeps_moving(self):
        x = [0]

        def cursor_pos():
            x[0] += 10
            return (x[0], 0)

        self.assertFalse(gain.wait_cursor_quiet(cursor_pos, 40, timeout_ms=100))

    def test_zero_settle_still_runs_the_guard(self):
        ran = []

        def guard():
            ran.append(True)

        self.assertTrue(gain.wait_cursor_quiet(lambda: (0, 0), 0, guard))
        self.assertEqual(ran, [True])
