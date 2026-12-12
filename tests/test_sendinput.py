"""Offline tests for the SendInput back-end with every Win32 seam mocked: no
desktop access, no real injection happens here."""

import unittest


class SendInputBackendTest(unittest.TestCase):
    def setUp(self):
        from boardhid import sendinput as si

        self.si = si
        self._orig = {name: getattr(si, name) for name in
                      ("_send_input", "_foreground_window", "_client_rect",
                       "_cursor_pos", "_virtual_screen")}
        self.sent = []
        si._send_input = lambda flags, dx=0, dy=0, data=0: self.sent.append(
            {"flags": flags, "dx": dx, "dy": dy, "data": data})
        si._foreground_window = lambda: 42
        si._client_rect = lambda hwnd: (10, 20, 560, 360)
        si._cursor_pos = lambda: (1000, 500)
        si._virtual_screen = lambda: (0, 0, 1920, 1080)

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(self.si, name, fn)

    def _backend(self, **kwargs):
        return self.si.SendInputBackend(42, (10, 20, 560, 360), **kwargs)

    def test_refuses_key_events_and_other_buttons(self):
        backend = self._backend()
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "key", "key": 4, "down": True})
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "button", "button": "right", "down": True})
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "text", "text": "hi"})
        self.assertEqual(self.sent, [])

    def test_refuses_when_foreground_is_wrong(self):
        self.si._foreground_window = lambda: 999
        backend = self._backend()
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "move", "dx": 5, "dy": 0})
        self.assertEqual(self.sent, [])

    def test_refuses_when_client_rect_changed(self):
        self.si._client_rect = lambda hwnd: (10, 20, 560, 361)
        backend = self._backend()
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "move", "dx": 5, "dy": 0})
        self.assertEqual(self.sent, [])

    def test_move_is_injected_as_absolute_virtual_screen_coords(self):
        backend = self._backend()
        # relative (120, -3) from cursor (1000, 500) -> absolute (1120, 497)
        backend.apply({"type": "move", "dx": 120, "dy": -3})
        self.assertEqual(len(self.sent), 1)
        flags = self.si.MOUSEEVENTF_MOVE | self.si.MOUSEEVENTF_ABSOLUTE | self.si.MOUSEEVENTF_VIRTUALDESK
        self.assertEqual(self.sent[0]["flags"], flags)
        self.assertEqual(self.sent[0]["dx"], round(1120 * 65535 / 1919))
        self.assertEqual(self.sent[0]["dy"], round(497 * 65535 / 1079))

    def test_move_and_left_button_are_injected(self):
        backend = self._backend()
        backend.apply({"type": "move", "dx": 120, "dy": -3})
        backend.apply({"type": "button", "button": "left", "down": True})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(backend.injected, 2)
        self.assertTrue(backend._left_down)
        backend.release()
        self.assertEqual(self.sent[-1]["flags"], self.si.MOUSEEVENTF_LEFTUP)
        self.assertFalse(backend._left_down)

    def test_release_works_even_when_checks_fail(self):
        backend = self._backend()
        backend.apply({"type": "button", "button": "left", "down": True})
        self.si._foreground_window = lambda: 999
        backend.apply({"type": "button", "button": "left", "down": False})  # up is always allowed
        self.si._foreground_window = lambda: 42
        backend.apply({"type": "button", "button": "left", "down": True})
        backend.close()  # releases in every exit path
        ups = [s for s in self.sent if s["flags"] == self.si.MOUSEEVENTF_LEFTUP]
        self.assertEqual(len(ups), 2)
        self.assertFalse(backend._left_down)
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "move", "dx": 1, "dy": 1})

    def test_event_cap_stops_injection(self):
        backend = self._backend(max_events=1)
        backend.apply({"type": "move", "dx": 1, "dy": 1})
        with self.assertRaises(self.si.SendInputRefused):
            backend.apply({"type": "move", "dx": 1, "dy": 1})
        self.assertEqual(len(self.sent), 1)
