import unittest

from boardhid.clock import VirtualClock


class VirtualClockTest(unittest.TestCase):
    def test_callbacks_run_in_time_order_and_see_their_own_time(self):
        clock, seen = VirtualClock(), []
        clock.call_later(30, lambda: seen.append(("c", clock.now_ms())))
        clock.call_later(10, lambda: seen.append(("a", clock.now_ms())))
        cancelled = clock.call_later(10, lambda: seen.append(("x", clock.now_ms())))
        clock.call_later(10, lambda: seen.append(("b", clock.now_ms())))
        clock.cancel(cancelled)
        clock.advance(5)
        self.assertEqual(clock.now_ms(), 5)
        clock.advance(25)
        self.assertEqual(seen, [("a", 10), ("b", 10), ("c", 30)])
        self.assertEqual(clock.now_ms(), 30)

    def test_callback_can_schedule_another_due_callback(self):
        clock, seen = VirtualClock(), []
        clock.call_later(10, lambda: (seen.append("outer"), clock.call_later(0, lambda: seen.append("inner"))))
        clock.sleep(10)
        self.assertEqual(seen, ["outer", "inner"])
