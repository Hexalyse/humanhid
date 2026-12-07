"""Python ctypes client for the kinputfilt KMDF keyboard/mouse filter driver.

Exposes an Interception-compatible low-level API (Context, set_filter, wait,
receive, send, get_hardware_id) plus high-level input helpers.

`BaseContext` holds the backend-independent helpers. `Context` talks to
kinputfilt; `interception_backend.InterceptionContext` talks to the
Interception / Interception-V2 driver through interception.dll. Use
`open_context(backend=...)` to pick one.

Importing this module makes the process per-monitor DPI aware so that
GetCursorPos(), absolute moves and screen captures all use physical pixels.
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntFlag
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

KIF_WIN32_PATH = r"\\.\KInputFilt"

KIF_MAX_KEYBOARDS = 10
KIF_MAX_MICE = 10
KIF_MAX_DEVICES = KIF_MAX_KEYBOARDS + KIF_MAX_MICE

KIF_DEVICE_KIND_NONE = 0
KIF_DEVICE_KIND_KEYBOARD = 1
KIF_DEVICE_KIND_MOUSE = 2

# Windows Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ERROR_IO_PENDING = 997
_ERROR_OPERATION_ABORTED = 995
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


def _ctl_code(device_type: int, function: int, method: int = 0, access: int = 0) -> int:
    return (device_type << 16) | (access << 14) | (function << 2) | method


_FILE_DEVICE_KIF = 0x8000
IOCTL_KIF_GET_VERSION = _ctl_code(_FILE_DEVICE_KIF, 0x800)
IOCTL_KIF_LIST_DEVICES = _ctl_code(_FILE_DEVICE_KIF, 0x801)
IOCTL_KIF_SET_FILTER = _ctl_code(_FILE_DEVICE_KIF, 0x802)
IOCTL_KIF_GET_FILTER = _ctl_code(_FILE_DEVICE_KIF, 0x803)
IOCTL_KIF_GET_HARDWARE_ID = _ctl_code(_FILE_DEVICE_KIF, 0x804)
IOCTL_KIF_WAIT_RECEIVE = _ctl_code(_FILE_DEVICE_KIF, 0x805)
IOCTL_KIF_SEND = _ctl_code(_FILE_DEVICE_KIF, 0x806)
IOCTL_KIF_RESET_FILTERS = _ctl_code(_FILE_DEVICE_KIF, 0x807)


class KeyState(IntFlag):
    DOWN = 0x0000
    UP = 0x0001
    E0 = 0x0002
    E1 = 0x0004
    TERMSRV_SET_LED = 0x0008
    TERMSRV_SHADOW = 0x0010
    TERMSRV_VKPACKET = 0x0020


class FilterKeyState(IntFlag):
    NONE = 0x0000
    ALL = 0xFFFF
    DOWN = 0x0001
    UP = 0x0002
    E0 = 0x0004
    E1 = 0x0008
    TERMSRV_SET_LED = 0x0010
    TERMSRV_SHADOW = 0x0020
    TERMSRV_VKPACKET = 0x0040


class MouseState(IntFlag):
    NONE = 0x0000
    LEFT_BUTTON_DOWN = 0x0001
    LEFT_BUTTON_UP = 0x0002
    RIGHT_BUTTON_DOWN = 0x0004
    RIGHT_BUTTON_UP = 0x0008
    MIDDLE_BUTTON_DOWN = 0x0010
    MIDDLE_BUTTON_UP = 0x0020
    BUTTON_4_DOWN = 0x0040
    BUTTON_4_UP = 0x0080
    BUTTON_5_DOWN = 0x0100
    BUTTON_5_UP = 0x0200
    WHEEL = 0x0400
    HWHEEL = 0x0800


class FilterMouseState(IntFlag):
    NONE = 0x0000
    ALL = 0xFFFF
    LEFT_BUTTON_DOWN = 0x0001
    LEFT_BUTTON_UP = 0x0002
    RIGHT_BUTTON_DOWN = 0x0004
    RIGHT_BUTTON_UP = 0x0008
    MIDDLE_BUTTON_DOWN = 0x0010
    MIDDLE_BUTTON_UP = 0x0020
    BUTTON_4_DOWN = 0x0040
    BUTTON_4_UP = 0x0080
    BUTTON_5_DOWN = 0x0100
    BUTTON_5_UP = 0x0200
    WHEEL = 0x0400
    HWHEEL = 0x0800
    MOVE = 0x1000


class MouseFlag(IntFlag):
    MOVE_RELATIVE = 0x0000
    MOVE_ABSOLUTE = 0x0001
    VIRTUAL_DESKTOP = 0x0002
    ATTRIBUTES_CHANGED = 0x0004
    MOVE_NOCOALESCE = 0x0008
    TERMSRV_SRC_SHADOW = 0x0100


def is_keyboard(device: int) -> bool:
    return 1 <= device <= KIF_MAX_KEYBOARDS


def is_mouse(device: int) -> bool:
    return KIF_MAX_KEYBOARDS < device <= KIF_MAX_DEVICES


def is_invalid(device: int) -> bool:
    return not (1 <= device <= KIF_MAX_DEVICES)


@dataclass
class KeyStroke:
    code: int
    state: int = KeyState.DOWN
    information: int = 0


@dataclass
class MouseStroke:
    state: int = MouseState.NONE
    flags: int = MouseFlag.MOVE_RELATIVE
    rolling: int = 0
    x: int = 0
    y: int = 0
    information: int = 0


Stroke = Union[KeyStroke, MouseStroke]


# Packed C structs matching driver/kif_shared.h
class _VersionInfo(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Version", ctypes.c_uint32),
        ("MaxKeyboards", ctypes.c_uint32),
        ("MaxMice", ctypes.c_uint32),
    ]


class _DeviceList(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("KeyboardMask", ctypes.c_uint32),
        ("MouseMask", ctypes.c_uint32),
    ]


class _FilterRequest(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("DeviceId", ctypes.c_uint32),
        ("FilterMask", ctypes.c_uint16),
        ("Reserved", ctypes.c_uint16),
    ]


class _HwidRequest(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("DeviceId", ctypes.c_uint32),
    ]


class _KeyStrokeC(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Code", ctypes.c_uint16),
        ("State", ctypes.c_uint16),
        ("Information", ctypes.c_uint32),
    ]


class _MouseStrokeC(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("State", ctypes.c_uint16),
        ("Flags", ctypes.c_uint16),
        ("Rolling", ctypes.c_int16),
        ("Reserved", ctypes.c_uint16),
        ("X", ctypes.c_int32),
        ("Y", ctypes.c_int32),
        ("Information", ctypes.c_uint32),
    ]


class _StrokeUnionC(ctypes.Union):
    _pack_ = 1
    _fields_ = [
        ("Key", _KeyStrokeC),
        ("Mouse", _MouseStrokeC),
    ]


class _StrokePacketC(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("DeviceId", ctypes.c_uint32),
        ("Kind", ctypes.c_uint32),
        ("Data", _StrokeUnionC),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)

_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE

_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

_kernel32.CreateEventW.argtypes = [
    ctypes.c_void_p,
    wintypes.BOOL,
    wintypes.BOOL,
    wintypes.LPCWSTR,
]
_kernel32.CreateEventW.restype = wintypes.HANDLE

_kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    ctypes.POINTER(_OVERLAPPED),
]
_kernel32.DeviceIoControl.restype = wintypes.BOOL

_kernel32.GetOverlappedResult.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(_OVERLAPPED),
    ctypes.POINTER(wintypes.DWORD),
    wintypes.BOOL,
]
_kernel32.GetOverlappedResult.restype = wintypes.BOOL

_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD

_kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
_kernel32.CancelIoEx.restype = wintypes.BOOL

_user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int


def _enable_dpi_awareness() -> None:
    """Opt into per-monitor DPI awareness (physical pixel coordinates everywhere).

    Without this, on a scaled display GetCursorPos() returns DPI-virtualized
    coordinates while dxcam captures physical pixels, so template matches and
    cursor positions disagree. Must run before any window is created.
    """
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4 (Windows 10 1703+)
        fn = _user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(-4)):
            return
    except AttributeError:
        pass
    try:
        if ctypes.WinDLL("shcore").SetProcessDpiAwareness(2) == 0:  # PROCESS_PER_MONITOR_DPI_AWARE
            return
    except (OSError, AttributeError):
        pass
    try:
        _user32.SetProcessDPIAware()
    except AttributeError:
        pass


_enable_dpi_awareness()

_winmm = ctypes.WinDLL("winmm")
_winmm.timeBeginPeriod.argtypes = [ctypes.c_uint]
_winmm.timeBeginPeriod.restype = ctypes.c_uint
_winmm.timeEndPeriod.argtypes = [ctypes.c_uint]
_winmm.timeEndPeriod.restype = ctypes.c_uint


@contextmanager
def high_res_timer(period_ms: int = 1):
    """Raise Windows multimedia timer resolution for accurate 1 kHz pacing."""
    _winmm.timeBeginPeriod(period_ms)
    try:
        yield
    finally:
        _winmm.timeEndPeriod(period_ms)


def sleep_until(deadline: float) -> None:
    """Sleep until perf_counter() reaches deadline with sub-millisecond accuracy."""
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return
        if remaining > 0.002:
            time.sleep(remaining - 0.0015)
        # Short spin-wait for the final ~1.5 ms


def virtual_screen_rect() -> Tuple[int, int, int, int]:
    """Return (left, top, width, height) of the virtual desktop spanning all monitors."""
    return (
        _user32.GetSystemMetrics(_SM_XVIRTUALSCREEN),
        _user32.GetSystemMetrics(_SM_YVIRTUALSCREEN),
        max(1, _user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)),
        max(1, _user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)),
    )


def mouse_position() -> Tuple[int, int]:
    pt = _POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(pt.x), int(pt.y)


class BaseContext:
    """Backend-independent Interception-style context with high-level input helpers.

    Subclasses implement the low-level primitives: `close`, `list_devices`,
    `set_filter`, `get_filter`, `reset_filters`, `get_hardware_id`,
    `wait_receive` and `send`.
    """

    backend_name = "base"

    def __init__(self) -> None:
        self._pending: Optional[Tuple[int, Stroke]] = None
        self.keyboard_device: Optional[int] = None
        self.mouse_device: Optional[int] = None

    # --- low-level primitives (overridden by backends) ---

    def close(self) -> None:
        raise NotImplementedError

    def list_devices(self) -> Dict[str, List[int]]:
        raise NotImplementedError

    def set_filter(
        self,
        predicate_or_device: Union[Callable[[int], bool], int],
        filter_mask: int,
    ) -> None:
        raise NotImplementedError

    def get_filter(self, device: int) -> int:
        raise NotImplementedError

    def reset_filters(self) -> None:
        raise NotImplementedError

    def get_hardware_id(self, device: int) -> str:
        raise NotImplementedError

    def wait_receive(self, timeout_ms: Optional[int] = None) -> Optional[Tuple[int, Stroke]]:
        raise NotImplementedError

    def send(self, device: int, strokes: Union[Stroke, Sequence[Stroke]]) -> int:
        raise NotImplementedError

    # --- shared plumbing ---

    def __enter__(self) -> "BaseContext":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _as_stroke_list(strokes: Union[Stroke, Sequence[Stroke]]) -> List[Stroke]:
        return [strokes] if isinstance(strokes, (KeyStroke, MouseStroke)) else list(strokes)

    def wait(self, timeout_ms: Optional[int] = None) -> int:
        """Interception-compatible wait(): returns device ID (or 0 on timeout)."""
        if self._pending is not None:
            return self._pending[0]
        res = self.wait_receive(timeout_ms=timeout_ms)
        if res is None:
            return 0
        self._pending = res
        return res[0]

    def receive(self, device: int) -> Optional[Stroke]:
        """Interception-compatible receive(device): returns the pending stroke."""
        if self._pending is not None and self._pending[0] == device:
            _, stroke = self._pending
            self._pending = None
            return stroke
        res = self.wait_receive(timeout_ms=0)
        if res is not None and res[0] == device:
            return res[1]
        return None

    def auto_capture_devices(self, keyboard: bool = True, mouse: bool = True) -> dict:
        devices = self.list_devices()
        if keyboard and devices["keyboards"]:
            self.keyboard_device = devices["keyboards"][0]
        if mouse and devices["mice"]:
            self.mouse_device = devices["mice"][0]
        return devices

    def _send_checked(self, device: int, stroke: Stroke) -> None:
        if self.send(device, stroke) < 1:
            raise RuntimeError(
                f"{self.backend_name}: driver rejected the stroke for device {device} "
                "(device gone, or demo period expired?)"
            )

    # --- high-level convenience helpers ---

    def _resolve_keyboard(self, device: Optional[int]) -> int:
        dev = device or self.keyboard_device
        if dev is None:
            self.auto_capture_devices(keyboard=True, mouse=False)
            dev = self.keyboard_device
        if dev is None:
            raise RuntimeError(f"No keyboard device attached to {self.backend_name}.")
        return dev

    def _resolve_mouse(self, device: Optional[int]) -> int:
        dev = device or self.mouse_device
        if dev is None:
            self.auto_capture_devices(keyboard=False, mouse=True)
            dev = self.mouse_device
        if dev is None:
            raise RuntimeError(f"No mouse device attached to {self.backend_name}.")
        return dev

    def key_down(self, scancode: int, extended: bool = False, device: Optional[int] = None) -> None:
        state = KeyState.DOWN | (KeyState.E0 if extended else 0)
        self._send_checked(self._resolve_keyboard(device), KeyStroke(code=scancode, state=state))

    def key_up(self, scancode: int, extended: bool = False, device: Optional[int] = None) -> None:
        state = KeyState.UP | (KeyState.E0 if extended else 0)
        self._send_checked(self._resolve_keyboard(device), KeyStroke(code=scancode, state=state))

    def press(
        self,
        scancode: int,
        extended: bool = False,
        hold_s: float = 0.02,
        device: Optional[int] = None,
    ) -> None:
        dev = self._resolve_keyboard(device)
        self.key_down(scancode, extended=extended, device=dev)
        if hold_s > 0:
            time.sleep(hold_s)
        self.key_up(scancode, extended=extended, device=dev)

    def move_relative(self, dx: int, dy: int, device: Optional[int] = None) -> None:
        self._send_checked(
            self._resolve_mouse(device),
            MouseStroke(flags=MouseFlag.MOVE_RELATIVE, x=int(dx), y=int(dy)),
        )

    def move_to(self, x: int, y: int, device: Optional[int] = None) -> None:
        """Instant absolute move to virtual-desktop pixel (x, y) (works across monitors)."""
        left, top, width, height = virtual_screen_rect()
        norm_x = int(round(((x - left) * 65535) / max(1, width - 1)))
        norm_y = int(round(((y - top) * 65535) / max(1, height - 1)))
        self._send_checked(
            self._resolve_mouse(device),
            MouseStroke(
                flags=MouseFlag.MOVE_ABSOLUTE | MouseFlag.VIRTUAL_DESKTOP,
                x=max(0, min(65535, norm_x)),
                y=max(0, min(65535, norm_y)),
            ),
        )

    _BUTTONS = {
        "left": (MouseState.LEFT_BUTTON_DOWN, MouseState.LEFT_BUTTON_UP),
        "right": (MouseState.RIGHT_BUTTON_DOWN, MouseState.RIGHT_BUTTON_UP),
        "middle": (MouseState.MIDDLE_BUTTON_DOWN, MouseState.MIDDLE_BUTTON_UP),
        "x1": (MouseState.BUTTON_4_DOWN, MouseState.BUTTON_4_UP),
        "x2": (MouseState.BUTTON_5_DOWN, MouseState.BUTTON_5_UP),
    }

    def button_down(self, button: str = "left", device: Optional[int] = None) -> None:
        if button not in self._BUTTONS:
            raise ValueError(f"Unsupported button: {button!r}")
        self._send_checked(self._resolve_mouse(device), MouseStroke(state=self._BUTTONS[button][0]))

    def button_up(self, button: str = "left", device: Optional[int] = None) -> None:
        if button not in self._BUTTONS:
            raise ValueError(f"Unsupported button: {button!r}")
        self._send_checked(self._resolve_mouse(device), MouseStroke(state=self._BUTTONS[button][1]))

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        hold_s: float = 0.02,
        device: Optional[int] = None,
    ) -> None:
        if button not in self._BUTTONS:
            raise ValueError(f"Unsupported button: {button!r}")
        dev = self._resolve_mouse(device)
        if x is not None and y is not None:
            self.move_to(x, y, device=dev)
        self.button_down(button, device=dev)
        if hold_s > 0:
            time.sleep(hold_s)
        self.button_up(button, device=dev)

    def scroll(self, notches: int = 1, horizontal: bool = False, device: Optional[int] = None) -> None:
        """Send a single wheel report of `notches` * 120 (positive = up / right)."""
        state = MouseState.HWHEEL if horizontal else MouseState.WHEEL
        self._send_checked(
            self._resolve_mouse(device),
            MouseStroke(state=state, rolling=int(notches) * 120),
        )


class Context(BaseContext):
    """Handle to the KInputFilt kernel driver (Interception-style context)."""

    backend_name = "kinputfilt"

    def __init__(self, device_path: str = KIF_WIN32_PATH):
        super().__init__()
        self._handle = None
        handle = _kernel32.CreateFileW(
            device_path,
            _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OVERLAPPED,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE or not handle:
            err = ctypes.get_last_error()
            raise OSError(
                err,
                f"Failed to open {device_path} (is kinputfilt installed and running as Administrator?)",
            )
        self._handle = handle

    def close(self) -> None:
        if self._handle:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "Context":
        return self

    def _ioctl(
        self,
        code: int,
        in_buf=None,
        out_buf=None,
        timeout_ms: Optional[int] = None,
    ) -> Tuple[int, bool]:
        """Issue an overlapped DeviceIoControl. Returns (bytes_returned, timed_out)."""
        if not self._handle:
            raise RuntimeError("Context is closed.")

        event = _kernel32.CreateEventW(None, True, False, None)
        if not event:
            raise ctypes.WinError(ctypes.get_last_error())

        ov = _OVERLAPPED()
        ov.hEvent = event
        bytes_returned = wintypes.DWORD(0)

        in_ptr = ctypes.byref(in_buf) if in_buf is not None else None
        in_len = ctypes.sizeof(in_buf) if in_buf is not None else 0
        out_ptr = ctypes.byref(out_buf) if out_buf is not None else None
        out_len = ctypes.sizeof(out_buf) if out_buf is not None else 0

        try:
            ok = _kernel32.DeviceIoControl(
                self._handle,
                code,
                in_ptr,
                in_len,
                out_ptr,
                out_len,
                ctypes.byref(bytes_returned),
                ctypes.byref(ov),
            )
            if ok:
                return int(bytes_returned.value), False

            err = ctypes.get_last_error()
            if err != _ERROR_IO_PENDING:
                raise ctypes.WinError(err)

            # Wait in small slices so Python KeyboardInterrupt stays responsive
            deadline = None if timeout_ms is None else (time.monotonic() + timeout_ms / 1000.0)
            while True:
                if deadline is None:
                    slice_ms = 100
                else:
                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        _kernel32.CancelIoEx(self._handle, ctypes.byref(ov))
                        _kernel32.GetOverlappedResult(
                            self._handle, ctypes.byref(ov), ctypes.byref(bytes_returned), True
                        )
                        return 0, True
                    slice_ms = min(100, remaining_ms)

                res = _kernel32.WaitForSingleObject(event, slice_ms)
                if res == _WAIT_OBJECT_0:
                    if not _kernel32.GetOverlappedResult(
                        self._handle, ctypes.byref(ov), ctypes.byref(bytes_returned), False
                    ):
                        err2 = ctypes.get_last_error()
                        if err2 == _ERROR_OPERATION_ABORTED:
                            return 0, True
                        raise ctypes.WinError(err2)
                    return int(bytes_returned.value), False
                if res != _WAIT_TIMEOUT:
                    _kernel32.CancelIoEx(self._handle, ctypes.byref(ov))
                    raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _kernel32.CloseHandle(event)

    def version(self) -> Tuple[int, int, int, int]:
        out = _VersionInfo()
        self._ioctl(IOCTL_KIF_GET_VERSION, out_buf=out)
        major = (out.Version >> 16) & 0xFFFF
        minor = out.Version & 0xFFFF
        return major, minor, int(out.MaxKeyboards), int(out.MaxMice)

    def list_devices(self) -> Dict[str, List[int]]:
        out = _DeviceList()
        self._ioctl(IOCTL_KIF_LIST_DEVICES, out_buf=out)
        keyboards = [i + 1 for i in range(KIF_MAX_KEYBOARDS) if (out.KeyboardMask & (1 << i))]
        mice = [KIF_MAX_KEYBOARDS + i + 1 for i in range(KIF_MAX_MICE) if (out.MouseMask & (1 << i))]
        return {"keyboards": keyboards, "mice": mice}

    def set_filter(
        self,
        predicate_or_device: Union[Callable[[int], bool], int],
        filter_mask: int,
    ) -> None:
        if isinstance(predicate_or_device, int):
            targets = [predicate_or_device]
        else:
            targets = [d for d in range(1, KIF_MAX_DEVICES + 1) if predicate_or_device(d)]

        for dev in targets:
            req = _FilterRequest(DeviceId=dev, FilterMask=int(filter_mask), Reserved=0)
            self._ioctl(IOCTL_KIF_SET_FILTER, in_buf=req)

    def get_filter(self, device: int) -> int:
        req = _FilterRequest(DeviceId=device, FilterMask=0, Reserved=0)
        out = _FilterRequest()
        self._ioctl(IOCTL_KIF_GET_FILTER, in_buf=req, out_buf=out)
        return int(out.FilterMask)

    def reset_filters(self) -> None:
        self._ioctl(IOCTL_KIF_RESET_FILTERS)
        self._pending = None

    def get_hardware_id(self, device: int) -> str:
        req = _HwidRequest(DeviceId=device)
        out = ctypes.create_unicode_buffer(256)
        nbytes, _ = self._ioctl(IOCTL_KIF_GET_HARDWARE_ID, in_buf=req, out_buf=out)
        if nbytes == 0:
            return ""
        raw = bytes(out)[:nbytes].decode("utf-16-le", errors="ignore")
        return raw.split("\x00")[0]

    def wait_receive(self, timeout_ms: Optional[int] = None) -> Optional[Tuple[int, Stroke]]:
        out = _StrokePacketC()
        nbytes, timed_out = self._ioctl(
            IOCTL_KIF_WAIT_RECEIVE, out_buf=out, timeout_ms=timeout_ms
        )
        if timed_out or nbytes < ctypes.sizeof(_StrokePacketC):
            return None

        dev_id = int(out.DeviceId)
        if out.Kind == KIF_DEVICE_KIND_KEYBOARD:
            stroke: Stroke = KeyStroke(
                code=int(out.Data.Key.Code),
                state=KeyState(out.Data.Key.State),
                information=int(out.Data.Key.Information),
            )
        else:
            stroke = MouseStroke(
                state=MouseState(out.Data.Mouse.State),
                flags=MouseFlag(out.Data.Mouse.Flags),
                rolling=int(out.Data.Mouse.Rolling),
                x=int(out.Data.Mouse.X),
                y=int(out.Data.Mouse.Y),
                information=int(out.Data.Mouse.Information),
            )
        return dev_id, stroke

    def send(self, device: int, strokes: Union[Stroke, Sequence[Stroke]]) -> int:
        """Inject one or more KeyStroke / MouseStroke packets into a device slot."""
        items = self._as_stroke_list(strokes)
        sent = 0
        for s in items:
            pkt = _StrokePacketC()
            pkt.DeviceId = device
            if isinstance(s, KeyStroke):
                pkt.Kind = KIF_DEVICE_KIND_KEYBOARD
                pkt.Data.Key.Code = int(s.code)
                pkt.Data.Key.State = int(s.state)
                pkt.Data.Key.Information = int(s.information)
            elif isinstance(s, MouseStroke):
                pkt.Kind = KIF_DEVICE_KIND_MOUSE
                pkt.Data.Mouse.State = int(s.state)
                pkt.Data.Mouse.Flags = int(s.flags)
                pkt.Data.Mouse.Rolling = int(s.rolling)
                pkt.Data.Mouse.Reserved = 0
                pkt.Data.Mouse.X = int(s.x)
                pkt.Data.Mouse.Y = int(s.y)
                pkt.Data.Mouse.Information = int(s.information)
            else:
                raise TypeError(f"Unsupported stroke type: {type(s)!r}")
            self._ioctl(IOCTL_KIF_SEND, in_buf=pkt)
            sent += 1
        return sent


BACKENDS = ("auto", "kinput", "interceptor", "interception")


def open_context(
    backend: str = "auto",
    *,
    device_path: Optional[str] = None,
    dll_path: Optional[str] = None,
) -> BaseContext:
    """Open an input backend.

    - "kinput": the kinputfilt driver from this repository (\\\\.\\KInputFilt).
    - "interceptor": TitanCSA Interceptor or Interceptor-Keyboard-Mouse via direct IOCTLs.
    - "interception": Interception or Interception-V2 through interception.dll.
    - "auto": try kinputfilt, then Interceptor, then Interception.
    """
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {BACKENDS}, got {backend!r}")
    if backend == "kinput":
        return Context(device_path or KIF_WIN32_PATH)
    if backend == "interceptor":
        from interceptor_backend import InterceptorContext

        return InterceptorContext(device_path=device_path)
    if backend == "interception":
        from interception_backend import InterceptionContext

        return InterceptionContext(dll_path=dll_path)

    errors = []
    try:
        return Context(device_path or KIF_WIN32_PATH)
    except OSError as exc:
        errors.append(f"kinputfilt: {exc}")
    try:
        from interceptor_backend import InterceptorContext

        return InterceptorContext(device_path=device_path)
    except OSError as exc:
        errors.append(f"interceptor: {exc}")
    try:
        from interception_backend import InterceptionContext

        return InterceptionContext(dll_path=dll_path)
    except OSError as exc:
        errors.append(f"interception: {exc}")
    raise OSError("No input backend available:\n  " + "\n  ".join(errors))
