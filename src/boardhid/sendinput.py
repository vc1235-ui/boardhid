"""Bench-only HID back-end: SendInput mouse primitives into one verified window.

The only legal injection path this module exposes: mouse
moves, LEFT button down/up and wheel. Keys and other buttons are refused with
SendInputRefused. Before every injected move or press it re-checks that the foreground
window is still the target window and its client rectangle is unchanged; a refusal
raises so the runner stops and releases. Button-up and release_all bypass the checks:
releasing is always safe and must never be blocked.

Relative moves are translated into absolute virtual-screen coordinates: injected
relative deltas go through the OS pointer ballistics (measured ~1.5x amplification
here even with "Enhance pointer precision" off), while absolute events land exactly,
so no system pointer setting is ever modified.
"""

import ctypes
from ctypes import wintypes

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
INPUT_MOUSE = 0
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
WHEEL_DELTA = 120


class SendInputRefused(Exception):
    """Injection was refused or the system rejected the event; release and stop.

    Deliberately NOT a RuntimeError: gateway._send_line catches RuntimeError as a
    link failure, and an injection refusal must reach the runner as itself instead
    of being relabelled transport_lost.
    """


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


# Win32 seams live at module level so tests can monkeypatch them.
def _send_input(flags, dx=0, dy=0, data=0):
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = _MOUSEINPUT(dx, dy, data, flags, 0, None)
    sent = ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
    if sent != 1:
        raise SendInputRefused(f"SendInput was refused by the system (sent {sent})")


def _foreground_window():
    return ctypes.windll.user32.GetForegroundWindow()


def _client_rect(hwnd):
    rect = wintypes.RECT()
    pt = wintypes.POINT(0, 0)
    user32 = ctypes.windll.user32
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)) or not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        raise SendInputRefused(f"window {hwnd} is gone or cannot be queried")
    return (pt.x, pt.y, rect.right - rect.left, rect.bottom - rect.top)


def _cursor_pos():
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise SendInputRefused("GetCursorPos failed")
    return (pt.x, pt.y)


def _virtual_screen():
    user32 = ctypes.windll.user32.GetSystemMetrics
    vx, vy = user32(SM_XVIRTUALSCREEN), user32(SM_YVIRTUALSCREEN)
    vw, vh = user32(SM_CXVIRTUALSCREEN), user32(SM_CYVIRTUALSCREEN)
    if vw <= 0 or vh <= 0:
        raise SendInputRefused("virtual screen metrics unavailable")
    return (vx, vy, vw, vh)


def _to_absolute(x, y):
    """Screen pixels -> the 0..65535 absolute virtual-screen space of SendInput."""
    vx, vy, vw, vh = _virtual_screen()
    mx = round((x - vx) * 65535 / (vw - 1))
    my = round((y - vy) * 65535 / (vh - 1))
    return max(0, min(65535, mx)), max(0, min(65535, my))


class SendInputBackend:
    """Applies VirtualBoard HID output events to the real desktop, bench only."""

    def __init__(self, hwnd, expected_client_rect, max_events=400):
        self.hwnd = int(hwnd)
        self.expected_client_rect = tuple(expected_client_rect)
        self.max_events = int(max_events)
        self.injected = 0
        self._left_down = False
        self._closed = False

    def apply(self, event):
        if self._closed:
            raise SendInputRefused("back-end is closed")
        kind = event.get("type")
        if kind == "move":
            self._check_window()
            cx, cy = _cursor_pos()
            mx, my = _to_absolute(cx + int(event["dx"]), cy + int(event["dy"]))
            _send_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                        dx=mx, dy=my)
            self.injected += 1
        elif kind == "button":
            button = event.get("button")
            if button != "left":
                raise SendInputRefused(f"only the left button may be injected, got {button!r}")
            if event.get("down"):
                self._check_window()
                _send_input(MOUSEEVENTF_LEFTDOWN)
                self._left_down = True
                self.injected += 1
            else:
                _send_input(MOUSEEVENTF_LEFTUP)
                self._left_down = False
                self.injected += 1
        elif kind == "wheel":
            self._check_window()
            _send_input(MOUSEEVENTF_WHEEL, data=int(event["steps"]) * WHEEL_DELTA)
            self.injected += 1
        elif kind == "release_all":
            self.release()
        else:
            raise SendInputRefused(f"refusing {kind!r} event: only mouse move/left button/wheel may be injected")

    def release(self):
        """Inject the pending LEFT button up; safe to call any time."""
        if self._left_down:
            _send_input(MOUSEEVENTF_LEFTUP)
            self._left_down = False

    def close(self):
        self.release()
        self._closed = True

    def _check_window(self):
        if self.injected >= self.max_events:
            raise SendInputRefused(f"injected event cap reached ({self.max_events})")
        if _foreground_window() != self.hwnd:
            raise SendInputRefused("foreground window is not the target bench window")
        if tuple(_client_rect(self.hwnd)) != self.expected_client_rect:
            raise SendInputRefused(
                f"client rectangle changed since arming: expected {self.expected_client_rect}, "
                f"got {tuple(_client_rect(self.hwnd))}")
