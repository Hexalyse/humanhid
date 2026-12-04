"""Python ctypes client for the kinputfilt KMDF keyboard/mouse filter driver.

Exposes an Interception-compatible low-level API (Context, set_filter, wait,
receive, send, get_hardware_id) plus high-level input helpers.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntFlag
import time
from typing import Callable, Optional, Sequence, Tuple, Union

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

_SM_CXSCREEN = 0
_SM_CYSCREEN = 1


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


def mouse_position() -> Tuple[int, int]:
    pt = _POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(pt.x), int(pt.y)


class Context:
    """Handle to the KInputFilt kernel driver (Interception-style context)."""

    def __init__(self, device_path: str = KIF_WIN32_PATH):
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
        self._pending: Optional[Tuple[int, Stroke]] = None
        self.keyboard_device: Optional[int] = None
        self.mouse_device: Optional[int] = None

    def close(self) -> None:
        if self._handle:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "Context":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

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

    def list_devices(self) -> dict:
        out = _DeviceList()
        self._ioctl(IOCTL_KIF_LIST_DEVICES, out_buf=out)
        keyboards = [i + 1 for i in range(KIF_MAX_KEYBOARDS) if (out.KeyboardMask & (1 << i))]
        mice = [KIF_MAX_KEYBOARDS + i + 1 for i in range(KIF_MAX_MICE) if (out.MouseMask & (1 << i))]
        return {"keyboards": keyboards, "mice": mice}

    def auto_capture_devices(self, keyboard: bool = True, mouse: bool = True) -> dict:
        devices = self.list_devices()
        if keyboard and devices["keyboards"]:
            self.keyboard_device = devices["keyboards"][0]
        if mouse and devices["mice"]:
            self.mouse_device = devices["mice"][0]
        return devices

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

    def send(self, device: int, strokes: Union[Stroke, Sequence[Stroke]]) -> int:
        """Inject one or more KeyStroke / MouseStroke packets into a device slot."""
        items = [strokes] if isinstance(strokes, (KeyStroke, MouseStroke)) else list(strokes)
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

    # --- High-level convenience helpers ---

    def _resolve_keyboard(self, device: Optional[int]) -> int:
        dev = device or self.keyboard_device
        if dev is None:
            self.auto_capture_devices(keyboard=True, mouse=False)
            dev = self.keyboard_device
        if dev is None:
            raise RuntimeError("No keyboard device attached to kinputfilt.")
        return dev

    def _resolve_mouse(self, device: Optional[int]) -> int:
        dev = device or self.mouse_device
        if dev is None:
            self.auto_capture_devices(keyboard=False, mouse=True)
            dev = self.mouse_device
        if dev is None:
            raise RuntimeError("No mouse device attached to kinputfilt.")
        return dev

    def key_down(self, scancode: int, extended: bool = False, device: Optional[int] = None) -> None:
        state = KeyState.DOWN | (KeyState.E0 if extended else 0)
        self.send(self._resolve_keyboard(device), KeyStroke(code=scancode, state=state))

    def key_up(self, scancode: int, extended: bool = False, device: Optional[int] = None) -> None:
        state = KeyState.UP | (KeyState.E0 if extended else 0)
        self.send(self._resolve_keyboard(device), KeyStroke(code=scancode, state=state))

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
        self.send(
            self._resolve_mouse(device),
            MouseStroke(flags=MouseFlag.MOVE_RELATIVE, x=int(dx), y=int(dy)),
        )

    def move_to(self, x: int, y: int, device: Optional[int] = None) -> None:
        width = max(1, _user32.GetSystemMetrics(_SM_CXSCREEN))
        height = max(1, _user32.GetSystemMetrics(_SM_CYSCREEN))
        norm_x = int(round((x * 65535) / max(1, width - 1)))
        norm_y = int(round((y * 65535) / max(1, height - 1)))
        self.send(
            self._resolve_mouse(device),
            MouseStroke(flags=MouseFlag.MOVE_ABSOLUTE, x=norm_x, y=norm_y),
        )

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        hold_s: float = 0.02,
        device: Optional[int] = None,
    ) -> None:
        button_map = {
            "left": (MouseState.LEFT_BUTTON_DOWN, MouseState.LEFT_BUTTON_UP),
            "right": (MouseState.RIGHT_BUTTON_DOWN, MouseState.RIGHT_BUTTON_UP),
            "middle": (MouseState.MIDDLE_BUTTON_DOWN, MouseState.MIDDLE_BUTTON_UP),
        }
        if button not in button_map:
            raise ValueError(f"Unsupported button: {button!r}")
        dev = self._resolve_mouse(device)
        if x is not None and y is not None:
            self.move_to(x, y, device=dev)
        down_flag, up_flag = button_map[button]
        self.send(dev, MouseStroke(state=down_flag))
        if hold_s > 0:
            time.sleep(hold_s)
        self.send(dev, MouseStroke(state=up_flag))
