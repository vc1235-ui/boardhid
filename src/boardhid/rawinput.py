"""Windows Raw Input through ctypes: which device every key and mouse event comes from,
without intercepting any. This is the takeover primitive behind the runner's cursor
heuristic: an event from the board's interfaces is the program's own hand, every other
event - any real keyboard/mouse, any other software injection - is the operator, so the
host can yield the moment a human touches their own devices.

The monitor runs a plain hidden window (message-only windows are not given raw input)
and a message loop on its own thread and puts labelled events in a queue; poll() drains
it. Sizes of the RAWINPUT structures are checked against the Windows SDK x64 layout at
import, so a wrong packing fails loudly here instead of misreading keys.

Nothing to see off Windows or in 32-bit Python: devices() is empty and
RawInputMonitor.start() raises OSError.
"""
from __future__ import annotations

import argparse
import ctypes
import itertools
import queue
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

WM_INPUT, WM_CLOSE, WM_DESTROY = 0x00FF, 0x0010, 0x0002
WM_INPUT_DEVICE_CHANGE, GIDC_REMOVAL = 0x00FE, 2
RIDEV_DEVNOTIFY = 0x00002000
RIDEV_INPUTSINK = 0x00000100
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
# SDK values (winuser.h): mouse 0, keyboard 1, HID 2. An early reference implementation
# had the two swapped: every mouse packet (dwType 0) was then parsed as a key and dropped
# on VKey 0, so the monitor "saw no input". Pinning the winuser.h values here lets the
# offline suite catch such a swap without any device attached.
RIM_TYPEMOUSE, RIM_TYPEKEYBOARD, RIM_TYPEHID = 0, 1, 2
RI_KEY_BREAK, RI_KEY_E0 = 1, 2
RI_MOUSE_WHEEL = 0x0400
MOUSE_MOVE_ABSOLUTE = 0x0001
BUTTONS = {  # button-down bit (winuser.h RI_MOUSE_*_BUTTON_DOWN) -> name. The up bit
    # is the down bit shifted left once, so 0x0002 is LEFT up, never right down.
    0x0001: "left", 0x0004: "right", 0x0010: "middle", 0x0040: "button4", 0x0100: "button5",
}

BOARD_MATCH = "VID_303A&PID_1001"  # the board's USB interface paths (see devices())
SILENT_LIMIT_MS = 500              # a monitor thread silent longer than this is treated as dead
_JOIN_TIMEOUT_S = 5.0              # stop() joins the monitor thread with this bound

# Virtual-key code, as a US layout reads it, -> USB Keyboard/Keypad usage ID. Left and right modifiers share a
# code and are told apart by the extended flag. Pause arrives as an odd sequence and is left out.
_USAGE = {
    **{0x41 + offset: 4 + offset for offset in range(26)},  # A-Z
    **{0x30 + offset: 30 + offset for offset in range(10)},  # 1-9, 0
    0x0D: 40, 0x1B: 41, 0x08: 42, 0x09: 43, 0x20: 44, 0xBD: 45, 0xBB: 46, 0xDB: 47, 0xDD: 48, 0xDC: 49,
    0xE2: 50, 0xBA: 51, 0xDE: 52, 0xC0: 53, 0xBC: 54, 0xBE: 55, 0xBF: 56, 0x14: 57,
    **{0x70 + offset: 58 + offset for offset in range(12)},   # F1-F12
    **{0x7C + offset: 104 + offset for offset in range(12)},  # F13-F24, usage 104-115
    0x2C: 70, 0x91: 71, 0x2D: 73, 0x24: 74, 0x21: 75, 0x2E: 76, 0x23: 77, 0x22: 78,
    0x27: 79, 0x25: 80, 0x28: 81, 0x26: 82, 0x90: 83, 0x5B: 101, 0x5C: 102, 0x5D: 103,
}
# Modifier virtual-keys -> USB Keyboard/Keypad usage IDs 224-231 (HID usage tables: in
# the order Ctrl, Shift, Alt, GUI, left hand first; False = left side, True = the extended
# flag marking the right-hand key). 224-231 are LeftCtrl, LeftShift, LeftAlt, LeftGUI,
# RightCtrl, RightShift, RightAlt, RightGUI - exactly the order the tables define.
_MODIFIERS = {(0x10, False): 225, (0x10, True): 229, (0x11, False): 224, (0x11, True): 228, (0x12, False): 226, (0x12, True): 230}


def usage_of(vkey: int, extended: bool) -> int | None:
    """The USB usage a virtual-key code stands for, or None for a key the protocol has no use for."""
    return _MODIFIERS.get((vkey, extended), _USAGE.get(vkey))


def classify(device: str, board_match: str, injected: str) -> str:
    """Whose hand an event belongs to: the board (its interface path contains board_match),
    a software injection (no device path; named by the injected argument) or the operator
    (every real device that is not the board)."""
    if board_match and board_match.casefold() in device.casefold():
        return "board"
    if not device:
        return injected
    return "operator"


def is_foreign_input(event) -> bool:
    """Identify operator or injected input, including unconfirmed board keys.

    Board mouse events and keys from the explicitly bound Adv interface
    are not foreign. Callers must stop on any event this predicate identifies.
    """
    source = getattr(event, "source", None)
    if source in ("operator", "injected"):
        return True
    if source == "board":
        kind = getattr(event, "kind", None)
        return (isinstance(kind, str) and kind.startswith("key_")
                and getattr(event, "confirmed_board_keyboard", False) is not True)
    return False


_AVAILABLE = hasattr(ctypes, "WinDLL") and ctypes.sizeof(ctypes.c_void_p) == 8

if _AVAILABLE:
    class _ButtonPair(ctypes.Structure):
        _fields_ = [("usButtonFlags", wintypes.USHORT), ("usButtonData", wintypes.USHORT)]

    class _Buttons(ctypes.Union):
        _anonymous_ = ["_"]
        _fields_ = [("ulButtons", wintypes.ULONG), ("_", _ButtonPair)]

    class RAWMOUSE(ctypes.Structure):
        _fields_ = [("usFlags", wintypes.USHORT), ("buttons", _Buttons), ("ulRawButtons", wintypes.ULONG),
                    ("lLastX", wintypes.LONG), ("lLastY", wintypes.LONG), ("ulExtraInformation", wintypes.ULONG)]

    class RAWKEYBOARD(ctypes.Structure):
        _fields_ = [("MakeCode", wintypes.USHORT), ("Flags", wintypes.USHORT), ("Reserved", wintypes.USHORT),
                    ("VKey", wintypes.USHORT), ("Message", wintypes.UINT), ("ExtraInformation", wintypes.ULONG)]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [("dwType", wintypes.DWORD), ("dwSize", wintypes.DWORD), ("hDevice", wintypes.HANDLE),
                    ("wParam", wintypes.WPARAM)]

    class _Data(ctypes.Union):
        _fields_ = [("mouse", RAWMOUSE), ("keyboard", RAWKEYBOARD)]

    class RAWINPUT(ctypes.Structure):
        _fields_ = [("header", RAWINPUTHEADER), ("data", _Data)]

    assert (ctypes.sizeof(RAWINPUTHEADER), ctypes.sizeof(RAWKEYBOARD), ctypes.sizeof(RAWMOUSE), ctypes.sizeof(RAWINPUT)) \
        == (24, 16, 24, 48), "RAWINPUT is not laid out as the Windows SDK lays it out on x64"

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [("usUsagePage", wintypes.USHORT), ("usUsage", wintypes.USHORT), ("dwFlags", wintypes.DWORD),
                    ("hwndTarget", wintypes.HWND)]

    class RAWINPUTDEVICELIST(ctypes.Structure):
        _fields_ = [("hDevice", wintypes.HANDLE), ("dwType", wintypes.DWORD)]

    class WNDCLASSEX(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HANDLE)]


@dataclass(frozen=True)
class RawInputEvent:
    """One key or mouse event, the interface path of the device it came from ("" when
    software injected it) and whose hand it was (board / operator / a custom injected name)."""

    at_ms: int  # monotonic ms, the same clock as boardhid.clock
    device: str
    kind: str  # key_down | key_up | mouse_down | mouse_up | mouse_move | mouse_wheel
    target: str = ""  # "key:<usage>" or "mouse:<button>"; empty for a move or a wheel
    dx: int = 0
    dy: int = 0
    steps: int = 0
    source: str = "operator"  # classify()'s verdict; absolute mouse packets are always "operator"

    confirmed_board_keyboard: bool = False

    def as_report(self) -> dict:
        return {"t_ms": self.at_ms, "device": self.device, "kind": self.kind, "target": self.target,
                "dx": self.dx, "dy": self.dy, "steps": self.steps, "source": self.source}


def short_name(path: str) -> str:
    """What is worth showing of a device interface path: the vendor, the product and the collection."""
    parts = path.replace("\\", "#").split("#")
    return " ".join(part for part in parts if part.startswith(("VID_", "PID_", "MI_", "Col"))) or path or "(injected)"


class _Api:
    """The user32 calls, with their signatures fixed once."""

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = self.user32
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEX)]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                           ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                           wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
        user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
        user32.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                           ctypes.POINTER(wintypes.UINT), wintypes.UINT]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.GetRawInputDeviceList.argtypes = [ctypes.POINTER(RAWINPUTDEVICELIST), ctypes.POINTER(wintypes.UINT),
                                                 wintypes.UINT]
        user32.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                                  ctypes.POINTER(wintypes.UINT)]
        self.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

    def device_name(self, handle) -> str:
        """The interface path of a device, or "" for injected input (it carries no device handle).
        pcbSize counts characters for RIDI_DEVICENAME, not bytes."""
        size = wintypes.UINT(0)
        result = self.user32.GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, None, ctypes.byref(size))
        if result < 0 or not size.value:
            return ""
        buffer = ctypes.create_unicode_buffer(size.value + 1)
        result = self.user32.GetRawInputDeviceInfoW(handle, RIDI_DEVICENAME, buffer, ctypes.byref(size))
        return buffer.value if result >= 0 else ""


def _keyboard_mouse_interfaces():
    if not _AVAILABLE:
        return []
    try:
        api = _Api()
    except (OSError, AttributeError):
        return []
    return [(kind, path) for _, kind, path in _device_interfaces(api)
            if kind in (RIM_TYPEMOUSE, RIM_TYPEKEYBOARD)]


def devices() -> list[tuple[str, str]]:
    """Every keyboard and mouse Windows knows, as (interface path, short name). Empty off Windows."""
    return [(path, short_name(path)) for _, path in _keyboard_mouse_interfaces()]


def _device_interfaces(api):
    count = wintypes.UINT(0)
    if api.user32.GetRawInputDeviceList(None, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST)) < 0:
        return []
    listing = (RAWINPUTDEVICELIST * count.value)()
    result = api.user32.GetRawInputDeviceList(listing, ctypes.byref(count), ctypes.sizeof(RAWINPUTDEVICELIST))
    if result < 0 or result > len(listing):
        return []
    return [(entry.hDevice, entry.dwType, api.device_name(entry.hDevice))
            for entry in listing[:result]]


def _bind_keyboard(path, board_match, interfaces):
    matches = [handle for handle, kind, candidate in interfaces
               if handle and kind == RIM_TYPEKEYBOARD
               and candidate.casefold() == path.casefold()]
    if not board_match or board_match.casefold() not in path.casefold() or len(matches) != 1:
        raise OSError("expected exactly one matching Adv keyboard interface; keyboard output unavailable")
    return matches[0]


_WINDOW_CLASS_IDS = itertools.count()  # one class per monitor: a window proc belongs to its class, not the window


class RawInputMonitor:
    """Listens to every keyboard and mouse on its own thread; poll() returns what happened
    since the last call, each event labelled board / injected / operator.

    board_match is a substring of the board's device interface paths (e.g.
    "VID_303A&PID_1001"); injected names the source of software-injected events (device
    path empty) - default "operator", because in real-board mode nothing injected is ours.

    shortcut: one start() per instance; the runner builds a fresh monitor per run,
    upgrade only if monitors ever need to restart in place.
    """

    def __init__(self, board_match: str, injected: str = "operator", *,
                 board_keyboard_path: str | None = None) -> None:
        self._board_match = board_match
        self._injected = injected
        self._board_keyboard_path = board_keyboard_path
        self._board_keyboard_handle = None
        self._events: queue.Queue[RawInputEvent] = queue.Queue()
        self.error: BaseException | None = None  # what killed the monitor thread, if anything
        self._ready = threading.Event()  # set once the window listens; also set when setup failed
        self._beat_ms = 0  # real monotonic ms, written by the monitor thread alone: when it last ran
        self._api: _Api | None = None
        self._window = None
        self._thread: threading.Thread | None = None  # set by start(), joined by stop()
        self._callback = None  # kept as an attribute: the window proc must not be collected
        self._class_name = f"boardhid-raw-input-{next(_WINDOW_CLASS_IDS)}"

    def silent_for_ms(self, now_ms: int) -> int:
        """How long since the monitor thread last ran. now_ms is the same monotonic clock,
        in milliseconds. Huge before start() and after death (or stop()): never mistake
        "dead" for "quiet". start() waits for the first 50 ms timer heartbeat, so right
        after start() this reads a small value (0..50 ms); without that wait the first
        reading after start() would be huge and AliveMonitor would call the monitor dead."""
        return now_ms - self._beat_ms

    def poll(self) -> list[RawInputEvent]:
        events = []
        while True:
            try:
                events.append(self._events.get_nowait())
            except queue.Empty:
                return events

    def start(self) -> None:
        """Start the monitor thread and wait until the window is listening (a few ms
        typically), then wait for the first 50 ms timer heartbeat so that silent_for_ms()
        reads small right away; raises the thread's error when setup failed. A monitor
        that produces no heartbeat within the bound is stopped (best effort) and raised
        as TimeoutError - never returned half-alive. start() is one-shot per instance
        (see the class docstring): build a fresh instance to monitor again.
        Non-Windows raises OSError."""
        if not _AVAILABLE:
            raise OSError("Raw Input needs 64-bit Windows: devices() is empty and nothing listens here")
        if self._thread is not None:
            raise RuntimeError("RawInputMonitor.start() is one-shot per instance: "
                                "build a fresh instance instead of restarting in place")
        self._api = _Api()
        self._thread = threading.Thread(target=self._run, name="raw-input", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)  # the thread sets this on failure too, so startup cannot hang here
        if self.error is not None:
            raise self.error
        # the first beat closes the startup liveness gap: without it, silent_for_ms()
        # would read ~5.6e7 ms (now_ms - 0) until the first timer tick arrived
        deadline = time.monotonic() + 1.0
        while self._beat_ms == 0 and self.error is None and time.monotonic() < deadline:
            time.sleep(0.005)
        if self.error is not None:  # a failure recorded while waiting never returns quietly
            raise self.error
        if self._beat_ms == 0:
            # the window is built and Raw Input is registered by now: reclaim them before
            # raising, or a caller that never stops a "failed" monitor leaks the thread
            # and the hidden window (stop() records its own trouble into self.error)
            self.stop()
            leftover = "" if self._thread is None or not self._thread.is_alive() \
                else f"; cleanup could not reclaim the thread ({self.error})"
            self.error = TimeoutError("raw input monitor produced no heartbeat after start()"
                                      + leftover)
            raise self.error

    def stop(self) -> None:
        """Post WM_CLOSE and join the monitor thread (bounded by _JOIN_TIMEOUT_S, normally
        milliseconds): when stop() returns, the thread has exited, its hidden window is
        destroyed and silent_for_ms() reads huge again ("dead", per the finally in _run()).
        Calling stop() from the monitor thread itself would deadlock the join and is not
        supported: it raises RuntimeError instead of hanging. If the thread misses the join
        bound, that is recorded in self.error (fail closed), never silent."""
        if self._window is None:
            return
        if threading.current_thread() is getattr(self, "_thread", None):
            raise RuntimeError("stop() called from the raw-input monitor thread itself")
        self._api.user32.PostMessageW(self._window, WM_CLOSE, 0, 0)
        self._window = None
        self._thread.join(_JOIN_TIMEOUT_S)
        if self._thread.is_alive() and self.error is None:
            self.error = TimeoutError(
                f"raw input monitor thread did not exit within {_JOIN_TIMEOUT_S:g} s of stop()")

    def _run(self) -> None:
        api = self._api
        hinstance = None
        try:
            user32 = api.user32
            hinstance = api.kernel32.GetModuleHandleW(None)
            self._callback = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                                wintypes.LPARAM)(self._on_message)
            window_class = WNDCLASSEX(
                cbSize=ctypes.sizeof(WNDCLASSEX), lpfnWndProc=ctypes.cast(self._callback, ctypes.c_void_p),
                hInstance=hinstance, lpszClassName=self._class_name)
            if not user32.RegisterClassExW(ctypes.byref(window_class)):
                raise OSError(f"RegisterClassExW failed for {self._class_name}: "
                              f"{ctypes.get_last_error()}")
            # A plain hidden window: message-only windows are not given raw input.
            window = user32.CreateWindowExW(0, self._class_name, "boardhid raw input", 0, 0, 0, 0,
                                            0, None, None, window_class.hInstance, None)
            if not window:
                raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
            self._window = window
            for usage in (0x02, 0x06):  # mouse and keyboard; INPUTSINK keeps them coming while another window is in front
                flags = RIDEV_INPUTSINK
                if usage == 0x06 and self._board_keyboard_path is not None:
                    flags |= RIDEV_DEVNOTIFY
                request = RAWINPUTDEVICE(1, usage, flags, window)
                if not user32.RegisterRawInputDevices(ctypes.byref(request), 1, ctypes.sizeof(RAWINPUTDEVICE)):
                    raise OSError(f"RegisterRawInputDevices failed for usage {usage}: {ctypes.get_last_error()}")
            if self._board_keyboard_path is not None:
                self._board_keyboard_handle = _bind_keyboard(
                    self._board_keyboard_path, self._board_match, _device_interfaces(api))
            # A quiet machine sends no input for minutes. The timer keeps the loop waking up,
            # which is how silent_for_ms() can tell a quiet monitor from a dead one.
            if not user32.SetTimer(window, 1, 50, None):
                raise OSError("SetTimer failed")
            self._ready.set()  # events flow from here; start() stops waiting
            message = wintypes.MSG()
            # the loop ends when WM_DESTROY's PostQuitMessage (see _on_message) lands,
            # so stop() can join this thread instead of leaking it with its window
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                self._beat_ms = time.monotonic_ns() // 1_000_000
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except BaseException as error:  # reported through self.error: the thread has nowhere else to say it
            self.error = error
            self._ready.set()  # never leave start() waiting on a thread that died during setup
        finally:
            self._beat_ms = 0
            # the class is per-instance (boardhid-raw-input-N): unregister it now that
            # the window is destroyed, or stop/start cycles accumulate classes forever.
            # A failure is recorded in self.error, never silent.
            if hinstance is not None and not user32.UnregisterClassW(self._class_name, hinstance) \
                    and self.error is None:
                self.error = OSError(f"could not unregister window class {self._class_name}")

    def _on_message(self, window, message, wparam, lparam):
        try:
            if message == WM_DESTROY:
                # stop() posts WM_CLOSE, DefWindowProc destroys the window, and this is
                # where the thread's lifetime ends: post WM_QUIT so GetMessageW returns
                # and the loop (and thread) exit instead of blocking forever
                self._api.user32.PostQuitMessage(0)
                return self._api.user32.DefWindowProcW(window, message, wparam, lparam)
            if message == WM_INPUT_DEVICE_CHANGE:
                if wparam == GIDC_REMOVAL and lparam == self._board_keyboard_handle:
                    self._board_keyboard_handle = None
                    self.error = self.error or OSError("confirmed Adv keyboard disconnected; restart required")
                return 0
            if message != WM_INPUT:
                return self._api.user32.DefWindowProcW(window, message, wparam, lparam)
            self._handle_input(lparam)
            return 0
        except BaseException as error:
            # ctypes would swallow a callback exception (print it, return 0) and the loop
            # would go on looking alive. Record the first failure so the runner can fail
            # closed on error, then let Windows handle the message as if we were not here.
            if self.error is None:
                self.error = error
            try:
                return self._api.user32.DefWindowProcW(window, message, wparam, lparam)
            except BaseException:  # even the fallback may be gone; 0 is WM_INPUT's normal return
                return 0

    def _keyboard_event(self, at_ms, handle, device, flags, usage):
        confirmed = bool(handle and self._board_keyboard_handle == handle and device
                         and self._board_keyboard_path
                         and device.casefold() == self._board_keyboard_path.casefold())
        return RawInputEvent(
            at_ms, device, "key_up" if flags & RI_KEY_BREAK else "key_down",
            f"key:{usage}" if usage is not None else "",
            source="board" if confirmed else "operator", confirmed_board_keyboard=confirmed)

    def _handle_input(self, lparam):
        user32 = self._api.user32
        size = wintypes.UINT(0)
        user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER))
        raw = RAWINPUT()
        if size.value > ctypes.sizeof(RAWINPUT) or user32.GetRawInputData(
                lparam, RID_INPUT, ctypes.byref(raw), ctypes.byref(size), ctypes.sizeof(RAWINPUTHEADER)) <= 0:
            return
        at_ms = time.monotonic_ns() // 1_000_000
        device = self._api.device_name(raw.header.hDevice)
        if raw.header.dwType == RIM_TYPEKEYBOARD:
            key = raw.data.keyboard
            usage = usage_of(key.VKey, bool(key.Flags & RI_KEY_E0))
            if key.VKey != 0xFF:  # Windows' pseudo-key marker is not an input
                self._events.put(self._keyboard_event(
                    at_ms, raw.header.hDevice, device, key.Flags, usage))
        elif raw.header.dwType == RIM_TYPEMOUSE:
            mouse = raw.data.mouse
            # An absolute packet is never the board's relative stream (touch, remote desktop,
            # this package's own bench back-end): always the operator, even when injected.
            if mouse.usFlags & MOUSE_MOVE_ABSOLUTE:
                source = "operator"
            else:
                source = classify(device, self._board_match, self._injected)
            flags = mouse.buttons.usButtonFlags
            for down, name in BUTTONS.items():
                if flags & down:
                    self._events.put(RawInputEvent(at_ms, device, "mouse_down", f"mouse:{name}", source=source))
                if flags & (down << 1):
                    self._events.put(RawInputEvent(at_ms, device, "mouse_up", f"mouse:{name}", source=source))
            if flags & RI_MOUSE_WHEEL:
                data = mouse.buttons.usButtonData
                self._events.put(RawInputEvent(
                    at_ms, device, "mouse_wheel",
                    steps=(data - 65536 if data > 32767 else data) // 120, source=source))
            if mouse.lLastX or mouse.lLastY:
                self._events.put(RawInputEvent(
                    at_ms, device, "mouse_move", dx=mouse.lLastX, dy=mouse.lLastY, source=source))


class AliveMonitor:
    """Fail-closed takeover-monitor wrapper: poll() raises while the monitor thread
    is dead or unanswerably silent, so the caller stops instead of running unwatched.
    Board mouse and confirmed keyboard events are tallied in .board_events.
    Legacy board-labeled keys without confirmation raise rather than passing
    as board events. Other events pass through unchanged: the caller must
    stop on foreign events returned by poll() (see is_foreign_input).
    """

    def __init__(self, monitor, silent_limit_ms=SILENT_LIMIT_MS):
        self.monitor = monitor
        self.silent_limit_ms = silent_limit_ms
        self.board_events = []

    def poll(self):
        now = time.monotonic_ns() // 1_000_000
        if self.monitor.error is not None:
            raise OSError(f"raw input monitor thread died: {self.monitor.error}")
        silent = self.monitor.silent_for_ms(now)
        if silent > self.silent_limit_ms:
            raise OSError(f"raw input monitor silent for {silent} ms "
                          f"(limit {self.silent_limit_ms})")
        events = self.monitor.poll()
        for event in events:
            source = getattr(event, "source", None)
            if source == "board":
                if is_foreign_input(event):   # legacy board key without confirmation
                    raise OSError(f"keyboard input from the board ({getattr(event, 'kind', '')} "
                                  f"{getattr(event, 'target', '')}) is not ours: "
                                  "treating it as operator takeover")
                self.board_events.append(event)
        return events


def _stdout_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m boardhid.rawinput", description=__doc__.splitlines()[0])
    parser.add_argument("--show-paths", action="store_true", help="display full Windows interface paths")
    parser.add_argument("--board-match", default="VID_303A&PID_1001",
                        help="substring identifying the board's device interface paths")
    args = parser.parse_args(argv)
    _stdout_utf8()
    listing = _keyboard_mouse_interfaces()
    print(f"{len(listing)} keyboards/mice Windows knows; board match {args.board_match!r}")
    for kind, path in listing:
        label = "keyboard" if kind == RIM_TYPEKEYBOARD else "mouse"
        detail = f"{label:<8} {path}" if args.show_paths else short_name(path)
        print(f"  {classify(path, args.board_match, 'operator'):<8} {detail}")


if __name__ == "__main__":  # what is attached and whose it is: python -m boardhid.rawinput
    main()
