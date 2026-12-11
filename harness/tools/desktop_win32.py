"""Physical screen coordinates and native input for the Windows desktop tools."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from pathlib import Path


class MouseInput(ctypes.Structure):
    _fields_ = [('dx', wt.LONG), ('dy', wt.LONG), ('data', wt.DWORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('extra', ctypes.c_size_t)]


class KeyboardInput(ctypes.Structure):
    _fields_ = [('key', wt.WORD), ('scan', wt.WORD), ('flags', wt.DWORD),
                ('time', wt.DWORD), ('extra', ctypes.c_size_t)]


class InputData(ctypes.Union):
    _fields_ = [('mouse', MouseInput), ('keyboard', KeyboardInput)]


class Input(ctypes.Structure):
    _fields_ = [('kind', wt.DWORD), ('data', InputData)]


KEYS = {
    'ctrl': 0x11, 'shift': 0x10, 'alt': 0x12, 'win': 0x5B, 'enter': 0x0D,
    'esc': 0x1B, 'escape': 0x1B, 'tab': 0x09, 'space': 0x20, 'backspace': 0x08,
    'delete': 0x2E, 'home': 0x24, 'end': 0x23, 'pageup': 0x21, 'pagedown': 0x22,
    'left': 0x25, 'up': 0x26, 'right': 0x27, 'down': 0x28,
}
KEYS.update({char.lower(): ord(char) for char in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'})
KEYS.update({f'f{n}': 0x6F + n for n in range(1, 13)})
EXTENDED_KEYS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B}


def keyboard_event(key=0, scan=0, flags=0):
    return Input(1, InputData(keyboard=KeyboardInput(key, scan, flags, 0, 0)))


class WindowsDesktop:
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.dwm = ctypes.WinDLL('dwmapi')
        self.user.GetForegroundWindow.restype = wt.HWND
        self.user.WindowFromPoint.argtypes = [wt.POINT]
        self.user.WindowFromPoint.restype = wt.HWND
        self.user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
        self.user.GetAncestor.restype = wt.HWND
        self.user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        self.user.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        self.enum_callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        self.user.EnumWindows.argtypes = [self.enum_callback, wt.LPARAM]
        self.user.IsWindowVisible.argtypes = [wt.HWND]
        self.user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        self.user.SetForegroundWindow.argtypes = [wt.HWND]
        self.user.IsIconic.argtypes = [wt.HWND]
        self.user.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
        self.user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        self.user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        self.user.SetPhysicalCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        self.user.SendInput.argtypes = [wt.UINT, ctypes.POINTER(Input), ctypes.c_int]
        self.user.SendInput.restype = wt.UINT
        self.dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]

    def foreground(self):
        hwnd = self.user.GetForegroundWindow()
        if not hwnd:
            raise RuntimeError('No interactive foreground window is available.')
        pid = wt.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            raise RuntimeError('The foreground window disappeared.')
        return int(hwnd), pid.value

    def require_foreground(self, window):
        if self.foreground() != window:
            raise RuntimeError('The foreground window changed. Observe it again before acting.')

    def windows(self):
        windows = []

        @self.enum_callback
        def visit(hwnd, _):
            if self.user.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(257)
                if self.user.GetWindowTextW(hwnd, title, len(title)) and title.value.strip():
                    windows.append((int(hwnd), title.value))
            return True

        if not self.user.EnumWindows(visit, 0):
            raise RuntimeError('Windows could not enumerate the current desktop.')
        return windows

    def focus(self, hwnd):
        if self.user.IsIconic(hwnd):
            self.user.ShowWindowAsync(hwnd, 9)
        self.user.SetForegroundWindow(hwnd)

    def _send(self, events):
        buffer = (Input * len(events))(*events)
        sent = self.user.SendInput(len(buffer), buffer, ctypes.sizeof(Input))
        if sent != len(buffer):
            raise RuntimeError(f'Windows accepted {sent}/{len(buffer)} input events. Re-observe before retrying.')

    def key(self, window, chord):
        parts = [part.strip().lower() for part in chord.split('+')]
        if len(parts) > 5 or len(parts) != len(set(parts)) or any(part not in KEYS for part in parts):
            raise ValueError('Unsupported key chord. Use names such as Ctrl+S, Enter, or Escape.')
        keys = [KEYS[part] for part in parts]
        flags = lambda key: 1 if key in EXTENDED_KEYS else 0
        events = [keyboard_event(key, flags=flags(key)) for key in keys]
        events.extend(keyboard_event(key, flags=flags(key) | 2) for key in reversed(keys))
        self.require_foreground(window)
        self._send(events)

    def type_text(self, window, value, *, replace=False):
        value = value.replace('\r\n', '\n').replace('\r', '\n')
        encoded = value.encode('utf-16-le')
        events = ([keyboard_event(0x11), keyboard_event(0x41), keyboard_event(0x41, flags=2),
                   keyboard_event(0x11, flags=2)] if replace else [])
        if replace and not encoded:
            events.extend([keyboard_event(0x08), keyboard_event(0x08, flags=2)])
        for i in range(0, len(encoded), 2):
            unit = int.from_bytes(encoded[i:i + 2], 'little')
            if unit == 10:
                events.extend([keyboard_event(0x0D), keyboard_event(0x0D, flags=2)])
            else:
                events.extend([keyboard_event(scan=unit, flags=4), keyboard_event(scan=unit, flags=6)])
        if events:
            self.require_foreground(window)
            self._send(events)

    def click(self, window, x, y):
        self.require_foreground(window)
        previous = self.user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        try:
            hwnd = self.user.WindowFromPoint(wt.POINT(x, y))
            if not hwnd or self.user.GetAncestor(hwnd, 2) != window[0]:
                raise RuntimeError('That point is outside the current foreground window or is covered.')
            if not self.user.SetPhysicalCursorPos(x, y):
                raise RuntimeError('Windows could not position the pointer.')
            actual = wt.POINT()
            if not self.user.GetPhysicalCursorPos(ctypes.byref(actual)) or (actual.x, actual.y) != (x, y):
                raise RuntimeError('The pointer is no longer at the target.')
            self.require_foreground(window)
            self._send([Input(0, InputData(mouse=MouseInput(flags=flag))) for flag in (2, 4)])
        finally:
            if previous:
                self.user.SetThreadDpiAwarenessContext(previous)

    def bounds(self, window):
        self.require_foreground(window)
        rect = wt.RECT()
        if self.dwm.DwmGetWindowAttribute(window[0], 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
            previous = self.user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            try:
                if not self.user.GetWindowRect(window[0], ctypes.byref(rect)):
                    raise RuntimeError('Windows could not read the active window bounds.')
            finally:
                if previous:
                    self.user.SetThreadDpiAwarenessContext(previous)
        return rect.left, rect.top, rect.right, rect.bottom

    def screenshot(self, window, directory: Path):
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise RuntimeError('Install the desktop extra with python -m pip install -e ".[desktop]".') from exc
        from tempfile import NamedTemporaryFile

        bounds = self.bounds(window)
        x, y, right, bottom = bounds
        if right <= x or bottom <= y or (right - x) * (bottom - y) > 35_000_000:
            raise RuntimeError('The active window has invalid or excessive screen bounds.')
        with ImageGrab.grab(bbox=bounds, all_screens=True) as image:
            if self.bounds(window) != bounds:
                raise RuntimeError('The window moved during capture. Take a new screenshot.')
            image.thumbnail((1600, 1200))
            directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=directory, prefix='desktop-', suffix='.png', delete=False) as stream:
                path = Path(stream.name)
                try:
                    image.save(stream, format='PNG')
                except Exception:
                    stream.close()
                    path.unlink(missing_ok=True)
                    raise
            return path, bounds, image.size
