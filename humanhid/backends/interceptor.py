"""Zero-dependency ctypes backend for TitanCSA Interceptor / Interceptor-Keyboard-Mouse.

Talks directly to the Microsoft-signed kernel driver over Win32 DeviceIoControl
(no bridge DLL or Python wheel required). Both editions share the same ABI4 wire
protocol (`driver/Shared/InterceptorProtocol.h`), differing only in their Win32
device path:

- ``\\\\.\\Interceptor`` (combined Interceptor: keyboard, mouse, controllers)
- ``\\\\.\\InterceptorKeyboardMouse`` (Interceptor-Keyboard-Mouse demo)
- ``\\\\.\\InterceptorKeyboardMouseRelease`` (Interceptor-Keyboard-Mouse release)

`InterceptorContext` subclasses `humanhid.BaseContext`, exposing the same
Interception-compatible device numbering (keyboards 1-10, mice 11-20) and
high-level helpers:

    import humanhid
    with humanhid.open_context("interceptor") as ctx:
        ctx.move_relative(10, 0)

Key behavior:
- **Inject-only by default:** When no input filters are set, no capture session
  is held. Physical keyboard and mouse input remain in pure kernel passthrough
  with no forwarding thread, while `send()` uses the unowned
  `IOCTL_IC_SEND_KEYBOARD` / `IOCTL_IC_SEND_MOUSE` IOCTLs.
- **On-demand capture:** Calling `set_filter()` with a non-zero mask opens a
  kernel capture session for only the filtered family (keyboard and/or mouse).
  `wait_receive()` automatically forwards non-matching packets and returns
  matching ones. Calling `reset_filters()` (or clearing all filters to 0)
  immediately releases capture back to kernel passthrough.
- **Demo builds:** Public demo drivers allow 1 hour per Windows kernel boot
  starting on the first `IOCTL_IC_CREATE`. On a fresh boot, `send()` performs a
  brief `CREATE` + `DESTROY` once to activate the allowance if needed.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import time
from typing import Callable, Deque, Dict, List, Optional, Sequence, Tuple, Union

from humanhid.types import (
    KIF_MAX_DEVICES,
    KIF_MAX_KEYBOARDS,
    KIF_MAX_MICE,
    BaseContext,
    FilterKeyState,
    FilterMouseState,
    KeyState,
    KeyStroke,
    MouseFlag,
    MouseState,
    MouseStroke,
    Stroke,
    is_keyboard,
    is_mouse,
)

# Default Win32 device endpoints probed when device_path is None
DEFAULT_DEVICE_PATHS: Tuple[str, ...] = (
    r"\\.\Interceptor",
    r"\\.\InterceptorKeyboardMouse",
    r"\\.\InterceptorKeyboardMouseRelease",
)

# Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF

_ERROR_NOT_READY = 21
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_EVALUATION_EXPIRATION = 622

# Protocol constants (driver/Shared/InterceptorProtocol.h, DeviceQuery.h, Trial.h)
IC_VERSION = 4
IC_KEYBOARD = 1
IC_MOUSE = 2
IC_BOTH = 3
IC_MAX_SEND = 256
IC_MAX_DEVICES = 256

IC_TYPE_KEYBOARD = 1
IC_TYPE_MOUSE = 2

IC_DEVICE_QUERY_VERSION = 1
IC_DEVICE_STATE_VERSION = 2
IC_DEVICE_READY = 2

IC_TRIAL_NOT_STARTED = 0
IC_TRIAL_ACTIVE = 1
IC_TRIAL_EXPIRED = 2
IC_TRIAL_UNAVAILABLE = 3

_TRIAL_STATE_NAMES = {
    IC_TRIAL_NOT_STARTED: "not_started",
    IC_TRIAL_ACTIVE: "active",
    IC_TRIAL_EXPIRED: "expired",
    IC_TRIAL_UNAVAILABLE: "unavailable",
}

_RESET_REASON_NAMES = {
    0: "none",
    1: "hotkey",
    2: "overflow",
    3: "close",
    4: "device",
    5: "trial_expired",
}

_IC_DEVICE_TYPE = 0x8349
_METHOD_BUFFERED = 0
_FILE_READ_WRITE_ACCESS = 0x0003  # FILE_READ_DATA | FILE_WRITE_DATA


def _ic_ioctl(function: int) -> int:
    return (
        (_IC_DEVICE_TYPE << 16)
        | (_FILE_READ_WRITE_ACCESS << 14)
        | (function << 2)
        | _METHOD_BUFFERED
    )


IOCTL_IC_CREATE = _ic_ioctl(0xA00)
IOCTL_IC_GET_KEYBOARD = _ic_ioctl(0xA01)
IOCTL_IC_GET_MOUSE = _ic_ioctl(0xA02)
IOCTL_IC_SEND_KEYBOARD = _ic_ioctl(0xA03)
IOCTL_IC_SEND_MOUSE = _ic_ioctl(0xA04)
IOCTL_IC_STATUS = _ic_ioctl(0xA05)
IOCTL_IC_DESTROY = _ic_ioctl(0xA06)
IOCTL_IC_SEND_OWNED_KEYBOARD = _ic_ioctl(0xA07)
IOCTL_IC_SEND_OWNED_MOUSE = _ic_ioctl(0xA08)
IOCTL_IC_CAPABILITIES = _ic_ioctl(0xA26)
IOCTL_IC_DEVICE_QUERY = _ic_ioctl(0xA2C)
IOCTL_IC_TRIAL_STATUS = _ic_ioctl(0xA2D)


# --- Wire ABI4 structures (natural x64 alignment) ---


class _ICKeyboardStroke(ctypes.Structure):
    _fields_ = [
        ("unit_id", ctypes.c_uint16),
        ("make_code", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("extra_information", ctypes.c_uint32),
    ]


class _ICMouseStroke(ctypes.Structure):
    _fields_ = [
        ("unit_id", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("button_flags", ctypes.c_uint16),
        ("button_data", ctypes.c_uint16),
        ("raw_buttons", ctypes.c_uint32),
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("extra_information", ctypes.c_uint32),
    ]


class _ICKeyboardInput(ctypes.Structure):
    _fields_ = [
        ("sequence", ctypes.c_uint64),
        ("timestamp", ctypes.c_uint64),
        ("device", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("stroke", _ICKeyboardStroke),
        ("padding", ctypes.c_uint32),
    ]


class _ICMouseInput(ctypes.Structure):
    _fields_ = [
        ("sequence", ctypes.c_uint64),
        ("timestamp", ctypes.c_uint64),
        ("device", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32),
        ("stroke", _ICMouseStroke),
    ]


class _ICCreate(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("mask", ctypes.c_uint8),
        ("controller_mask", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 2),
        ("keyboard_event", ctypes.c_uint64),
        ("mouse_event", ctypes.c_uint64),
        ("revoked_event", ctypes.c_uint64),
        ("controller_hid_event", ctypes.c_uint64),
    ]


class _ICCreateResult(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
        ("generation", ctypes.c_uint64),
    ]


class _ICDeviceInfo(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("instance_token", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("vid", ctypes.c_uint16),
        ("pid", ctypes.c_uint16),
        ("revision", ctypes.c_uint16),
        ("usage_page", ctypes.c_uint16),
        ("usage", ctypes.c_uint16),
        ("input_bytes", ctypes.c_uint16),
        ("output_bytes", ctypes.c_uint16),
        ("feature_bytes", ctypes.c_uint16),
        ("name", ctypes.c_uint16 * 128),
        ("hardware_id", ctypes.c_uint16 * 256),
    ]


class _ICGet(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("count", ctypes.c_uint32),
    ]


class _ICSendResult(ctypes.Structure):
    _fields_ = [
        ("accepted", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
    ]


class _ICStatus(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("active_mask", ctypes.c_uint32),
        ("keyboard_count", ctypes.c_uint32),
        ("mouse_count", ctypes.c_uint32),
        ("keyboard_devices", ctypes.c_uint32),
        ("mouse_devices", ctypes.c_uint32),
        ("last_reset_reason", ctypes.c_uint32),
        ("capacity", ctypes.c_uint32),
        ("generation", ctypes.c_uint64),
        ("overflows", ctypes.c_uint64),
        ("timestamp_frequency", ctypes.c_uint64),
        ("controller_hid_count", ctypes.c_uint32),
        ("controller_hid_devices", ctypes.c_uint32),
    ]


class _ICCapabilities(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("abi_version", ctypes.c_uint32),
        ("input_mask", ctypes.c_uint32),
        ("controller_mask", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("max_devices", ctypes.c_uint32),
        ("queue_capacity", ctypes.c_uint32),
        ("max_send", ctypes.c_uint32),
        ("hid_report_max", ctypes.c_uint32),
        ("xusb_profiles", ctypes.c_uint32),
        ("xinputhid_profiles", ctypes.c_uint32),
        ("gip_profiles", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


class _ICDeviceQuery(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("instance_token", ctypes.c_uint32),
        ("by_ordinal", ctypes.c_uint32),
    ]


class _ICDeviceQueryResult(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("instance_token", ctypes.c_uint32),
        ("hid_profiles", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("last_read_status", ctypes.c_uint32),
        ("last_usb_status", ctypes.c_uint32),
        ("physical_reports", ctypes.c_uint64),
        ("report_bytes", ctypes.c_uint32),
        ("metadata_bytes", ctypes.c_uint32),
        ("metadata_input_bytes", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
        ("instance", ctypes.c_uint16 * 256),
    ]


class _ICTrialStatus(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("version", ctypes.c_uint32),
        ("state", ctypes.c_uint32),
        ("error", ctypes.c_uint32),
        ("duration_100ns", ctypes.c_uint64),
        ("first_context_100ns", ctypes.c_uint64),
        ("elapsed_100ns", ctypes.c_uint64),
        ("remaining_100ns", ctypes.c_uint64),
        ("active_mask", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


# Match every static_assert in driver/Shared/*.h
assert ctypes.sizeof(_ICKeyboardStroke) == 12
assert ctypes.sizeof(_ICMouseStroke) == 24
assert ctypes.sizeof(_ICKeyboardInput) == 40
assert ctypes.sizeof(_ICMouseInput) == 48
assert ctypes.sizeof(_ICCreate) == 40
assert ctypes.sizeof(_ICCreateResult) == 16
assert ctypes.sizeof(_ICDeviceInfo) == 800
assert ctypes.sizeof(_ICGet) == 8
assert ctypes.sizeof(_ICSendResult) == 8
assert ctypes.sizeof(_ICStatus) == 64
assert ctypes.sizeof(_ICCapabilities) == 64
assert ctypes.sizeof(_ICDeviceQuery) == 16
assert ctypes.sizeof(_ICDeviceQueryResult) == 576
assert ctypes.sizeof(_ICTrialStatus) == 64


# Win32 bindings
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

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
    ctypes.c_void_p,
]
_kernel32.DeviceIoControl.restype = wintypes.BOOL

_kernel32.WaitForMultipleObjects.argtypes = [
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
    wintypes.BOOL,
    wintypes.DWORD,
]
_kernel32.WaitForMultipleObjects.restype = wintypes.DWORD


def _utf16_array_to_str(arr) -> str:
    raw = bytes(arr).decode("utf-16-le", errors="ignore")
    return raw.split("\x00", 1)[0]


def _to_wire_keyboard(ordinal: int, stroke: KeyStroke) -> _ICKeyboardInput:
    code = int(stroke.code)
    flags = int(stroke.state) & 0x7
    if code < 0 or code > 127:
        raise ValueError(f"Keyboard scancode must be 0..127 for Interceptor, got {code}")
    if (flags & 0x6) == 0x6:
        raise ValueError(f"Keyboard flags cannot set both E0 and E1: {stroke.state!r}")
    pkt = _ICKeyboardInput()
    pkt.device = ordinal
    pkt.stroke.make_code = code
    pkt.stroke.flags = flags
    pkt.stroke.extra_information = int(stroke.information) & 0xFFFFFFFF
    return pkt


def _to_wire_mouse(ordinal: int, stroke: MouseStroke) -> _ICMouseInput:
    flags = int(stroke.flags) & 0x0B
    btn_flags = int(stroke.state) & 0x0FFF
    if (btn_flags & 0x0C00) == 0x0C00:
        raise ValueError("MouseStroke cannot set both WHEEL and HWHEEL in one packet")
    pkt = _ICMouseInput()
    pkt.device = ordinal
    pkt.stroke.flags = flags
    pkt.stroke.button_flags = btn_flags
    pkt.stroke.button_data = int(stroke.rolling) & 0xFFFF
    pkt.stroke.x = int(stroke.x)
    pkt.stroke.y = int(stroke.y)
    pkt.stroke.extra_information = int(stroke.information) & 0xFFFFFFFF
    return pkt


def _from_wire_keyboard(pkt: _ICKeyboardInput) -> Tuple[int, KeyStroke]:
    dev_id = int(pkt.device)
    stroke = KeyStroke(
        code=int(pkt.stroke.make_code),
        state=KeyState(int(pkt.stroke.flags)),
        information=int(pkt.stroke.extra_information),
    )
    return dev_id, stroke


def _from_wire_mouse(pkt: _ICMouseInput) -> Tuple[int, MouseStroke]:
    dev_id = KIF_MAX_KEYBOARDS + int(pkt.device)
    raw_roll = int(pkt.stroke.button_data)
    rolling = raw_roll - 0x10000 if raw_roll >= 0x8000 else raw_roll
    stroke = MouseStroke(
        state=MouseState(int(pkt.stroke.button_flags)),
        flags=MouseFlag(int(pkt.stroke.flags)),
        rolling=rolling,
        x=int(pkt.stroke.x),
        y=int(pkt.stroke.y),
        information=int(pkt.stroke.extra_information),
    )
    return dev_id, stroke


def _matches_filter(filter_mask: int, stroke: Stroke) -> bool:
    mask = int(filter_mask) & 0xFFFF
    if mask == 0:
        return False
    if mask == 0xFFFF:
        return True
    if isinstance(stroke, KeyStroke):
        st = int(stroke.state)
        bits = int(FilterKeyState.UP if (st & KeyState.UP) else FilterKeyState.DOWN)
        bits |= (st & ~1) << 1
        return bool(mask & bits)
    if isinstance(stroke, MouseStroke):
        if mask & int(stroke.state):
            return True
        if (mask & int(FilterMouseState.MOVE)) and (stroke.x != 0 or stroke.y != 0):
            return True
        return False
    return False


class InterceptorContext(BaseContext):
    """Direct Win32 IOCTL context for TitanCSA Interceptor / Interceptor-Keyboard-Mouse."""

    backend_name = "interceptor"

    def __init__(
        self,
        device_path: Optional[str] = None,
        *,
        auto_activate: bool = True,
    ) -> None:
        super().__init__()
        self._handle: Optional[int] = None
        self._cap_handle: Optional[int] = None
        self.device_path: str = ""
        self._auto_activate = bool(auto_activate)
        self._capture_mask: int = 0
        self._kb_event: Optional[int] = None
        self._mouse_event: Optional[int] = None
        self._revoked_event: Optional[int] = None
        self._filters: Dict[int, int] = {}
        self._rx_queue: Deque[Tuple[int, Stroke]] = deque()

        candidates = [device_path] if device_path is not None else list(DEFAULT_DEVICE_PATHS)
        errors: List[str] = []
        for path in candidates:
            handle = self._open_handle(path)
            if handle is not None:
                self._handle = handle
                self.device_path = path
                return
            err = ctypes.get_last_error()
            errors.append(f"{path}: WinError {err}")

        raise OSError(
            "Failed to open TitanCSA Interceptor driver (is Interceptor or "
            "Interceptor-Keyboard-Mouse installed and running as Administrator?). Tried:\n  "
            + "\n  ".join(errors)
        )

    @staticmethod
    def _open_handle(path: str) -> Optional[int]:
        handle = _kernel32.CreateFileW(
            path,
            _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE or not handle:
            return None
        return int(handle)

    @staticmethod
    def _close_handle(handle: int) -> None:
        _kernel32.CloseHandle(handle)

    def close(self) -> None:
        if self._handle or self._cap_handle:
            try:
                if self._cap_handle or self._capture_mask:
                    self._release_capture()
            except OSError:
                pass
            finally:
                self._close_events()
                if self._cap_handle:
                    self._close_handle(self._cap_handle)
                    self._cap_handle = None
                if self._handle:
                    self._close_handle(self._handle)
                    self._handle = None
                self._capture_mask = 0
                self._filters.clear()
                self._rx_queue.clear()

    def __enter__(self) -> "InterceptorContext":
        return self

    def _require_open(self) -> int:
        if not self._handle:
            raise RuntimeError("Context is closed.")
        return self._handle

    def _ioctl(self, code: int, in_buf=None, out_buf=None, *, handle: Optional[int] = None) -> int:
        target_handle = self._require_open() if handle is None else handle
        in_ptr = ctypes.byref(in_buf) if in_buf is not None else None
        in_len = ctypes.sizeof(in_buf) if in_buf is not None else 0
        out_ptr = ctypes.byref(out_buf) if out_buf is not None else None
        out_len = ctypes.sizeof(out_buf) if out_buf is not None else 0
        bytes_returned = wintypes.DWORD(0)

        ok = _kernel32.DeviceIoControl(
            target_handle,
            code,
            in_ptr,
            in_len,
            out_ptr,
            out_len,
            ctypes.byref(bytes_returned),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_EVALUATION_EXPIRATION:
                raise RuntimeError(
                    f"{self.backend_name}: 1-hour demo period expired for this Windows boot "
                    "(restart Windows to renew, or use a licensed build)."
                )
            raise ctypes.WinError(err)
        return int(bytes_returned.value)

    # --- Interceptor diagnostics ---

    def status(self) -> Dict[str, int]:
        out = _ICStatus()
        # Query the capture handle when active so active_mask reflects our ownership.
        self._ioctl(IOCTL_IC_STATUS, out_buf=out, handle=self._cap_handle or self._require_open())
        return {
            "version": int(out.version),
            "active_mask": int(out.active_mask),
            "keyboard_count": int(out.keyboard_count),
            "mouse_count": int(out.mouse_count),
            "keyboard_devices": int(out.keyboard_devices),
            "mouse_devices": int(out.mouse_devices),
            "last_reset_reason": _RESET_REASON_NAMES.get(
                int(out.last_reset_reason), str(int(out.last_reset_reason))
            ),
            "capacity": int(out.capacity),
            "generation": int(out.generation),
            "overflows": int(out.overflows),
            "timestamp_frequency": int(out.timestamp_frequency),
        }

    def capabilities(self) -> Dict[str, int]:
        out = _ICCapabilities()
        self._ioctl(IOCTL_IC_CAPABILITIES, out_buf=out)
        return {
            "abi_version": int(out.abi_version),
            "input_mask": int(out.input_mask),
            "controller_mask": int(out.controller_mask),
            "max_devices": int(out.max_devices),
            "queue_capacity": int(out.queue_capacity),
            "max_send": int(out.max_send),
        }

    def trial_status(self) -> Dict[str, Union[int, float, str]]:
        out = _ICTrialStatus()
        self._ioctl(IOCTL_IC_TRIAL_STATUS, out_buf=out)
        state = int(out.state)
        return {
            "state": _TRIAL_STATE_NAMES.get(state, str(state)),
            "state_code": state,
            "error": int(out.error),
            "duration_s": out.duration_100ns / 1e7,
            "elapsed_s": out.elapsed_100ns / 1e7,
            "remaining_s": out.remaining_100ns / 1e7,
            "active_mask": int(out.active_mask),
        }

    def _query_device_by_ordinal(self, dev_type: int, ordinal: int) -> Optional[_ICDeviceQueryResult]:
        req = _ICDeviceQuery(
            version=IC_DEVICE_STATE_VERSION,
            type=dev_type,
            instance_token=ordinal,
            by_ordinal=1,
        )
        out = _ICDeviceQueryResult()
        try:
            self._ioctl(IOCTL_IC_DEVICE_QUERY, in_buf=req, out_buf=out)
        except OSError:
            return None
        return out

    def _list_ready_entries(self, dev_type: int, total: int) -> List[Tuple[int, str]]:
        """Return [(query_ordinal, instance_id), ...] for ready devices of `dev_type`."""
        ready: List[Tuple[int, str]] = []
        for ordinal in range(1, total + 1):
            info = self._query_device_by_ordinal(dev_type, ordinal)
            if info is None:
                ready.append((ordinal, ""))
            elif int(info.reserved[0]) == IC_DEVICE_READY:
                ready.append((ordinal, _utf16_array_to_str(info.instance)))
        return ready

    # --- BaseContext low-level API ---

    def list_devices(self) -> Dict[str, List[int]]:
        """Return ready keyboards (1-10) and mice (11-20) without starting capture."""
        st = self.status()
        kb_ready = self._list_ready_entries(IC_TYPE_KEYBOARD, int(st["keyboard_devices"]))
        ms_ready = self._list_ready_entries(IC_TYPE_MOUSE, int(st["mouse_devices"]))
        keyboards = list(range(1, min(KIF_MAX_KEYBOARDS, len(kb_ready)) + 1))
        mice = [
            KIF_MAX_KEYBOARDS + i
            for i in range(1, min(KIF_MAX_MICE, len(ms_ready)) + 1)
        ]
        return {"keyboards": keyboards, "mice": mice}

    def get_hardware_id(self, device: int) -> str:
        st = self.status()
        if is_keyboard(device):
            ready = self._list_ready_entries(IC_TYPE_KEYBOARD, int(st["keyboard_devices"]))
            idx = device - 1
        elif is_mouse(device):
            ready = self._list_ready_entries(IC_TYPE_MOUSE, int(st["mouse_devices"]))
            idx = device - KIF_MAX_KEYBOARDS - 1
        else:
            return ""
        if 0 <= idx < len(ready):
            return ready[idx][1]
        return ""

    # --- Capture lifecycle ---

    def _ensure_events(self) -> None:
        if not self._kb_event:
            ev = _kernel32.CreateEventW(None, True, False, None)
            if not ev:
                raise ctypes.WinError(ctypes.get_last_error())
            self._kb_event = int(ev)
        if not self._mouse_event:
            ev = _kernel32.CreateEventW(None, True, False, None)
            if not ev:
                raise ctypes.WinError(ctypes.get_last_error())
            self._mouse_event = int(ev)
        if not self._revoked_event:
            ev = _kernel32.CreateEventW(None, True, False, None)
            if not ev:
                raise ctypes.WinError(ctypes.get_last_error())
            self._revoked_event = int(ev)

    def _close_events(self) -> None:
        for attr in ("_kb_event", "_mouse_event", "_revoked_event"):
            ev = getattr(self, attr)
            if ev:
                _kernel32.CloseHandle(ev)
                setattr(self, attr, None)

    def _acquire_capture(self, mask: int) -> None:
        if mask == self._capture_mask:
            return
        if self._cap_handle or self._capture_mask:
            self._release_capture()
        if not mask:
            return

        # Each Interceptor file handle only permits IOCTL_IC_CREATE once (f->revoked
        # stays non-NULL after DESTROY until the handle is closed), so every capture
        # session uses a fresh handle while self._handle stays clean for unowned I/O.
        cap_handle = self._open_handle(self.device_path)
        if cap_handle is None:
            raise ctypes.WinError(ctypes.get_last_error())

        self._ensure_events()
        req = _ICCreate()
        req.version = IC_VERSION
        req.mask = mask
        req.controller_mask = 0
        req.keyboard_event = self._kb_event if (mask & IC_KEYBOARD) else 0
        req.mouse_event = self._mouse_event if (mask & IC_MOUSE) else 0
        req.revoked_event = self._revoked_event
        req.controller_hid_event = 0

        # Allocate output buffer for IC_CREATE_RESULT + device snapshots; grow if needed.
        slots = 32
        try:
            while True:
                out_size = ctypes.sizeof(_ICCreateResult) + slots * ctypes.sizeof(_ICDeviceInfo)
                out_buf = (ctypes.c_ubyte * out_size)()
                try:
                    self._ioctl(IOCTL_IC_CREATE, in_buf=req, out_buf=out_buf, handle=cap_handle)
                    self._cap_handle = cap_handle
                    self._capture_mask = mask
                    return
                except OSError as exc:
                    if getattr(exc, "winerror", None) == _ERROR_INSUFFICIENT_BUFFER and slots < IC_MAX_DEVICES:
                        slots = min(IC_MAX_DEVICES, slots * 2)
                        continue
                    raise
        except Exception:
            self._close_handle(cap_handle)
            raise

    def _release_capture(self) -> None:
        if self._cap_handle:
            try:
                if self._capture_mask:
                    self._ioctl(IOCTL_IC_DESTROY, handle=self._cap_handle)
            finally:
                self._close_handle(self._cap_handle)
                self._cap_handle = None
                self._capture_mask = 0
        else:
            self._capture_mask = 0
        self._rx_queue.clear()
        self._pending = None

    def activate_trial(self) -> None:
        """Start the demo driver's per-boot allowance without holding capture open.

        On licensed/release builds or after the demo timer has already started,
        this is a no-op.
        """
        if self._capture_mask:
            return
        devs = self.list_devices()
        mask = 0
        if devs["keyboards"]:
            mask |= IC_KEYBOARD
        elif devs["mice"]:
            mask |= IC_MOUSE
        else:
            raise RuntimeError(
                f"{self.backend_name}: no ready keyboard or mouse associated with the driver."
            )
        self._acquire_capture(mask)
        try:
            pass
        finally:
            self._release_capture()

    def _needed_capture_mask(self) -> int:
        mask = 0
        for dev, fmask in self._filters.items():
            if not fmask:
                continue
            if is_keyboard(dev):
                mask |= IC_KEYBOARD
            elif is_mouse(dev):
                mask |= IC_MOUSE
        return mask

    def set_filter(
        self,
        predicate_or_device: Union[Callable[[int], bool], int],
        filter_mask: int,
    ) -> None:
        self._require_open()
        if isinstance(predicate_or_device, int):
            targets = [predicate_or_device]
        else:
            targets = [d for d in range(1, KIF_MAX_DEVICES + 1) if predicate_or_device(d)]

        fmask = int(filter_mask) & 0xFFFF
        for dev in targets:
            if fmask:
                self._filters[dev] = fmask
            else:
                self._filters.pop(dev, None)

        needed = self._needed_capture_mask()
        if needed != self._capture_mask:
            self._acquire_capture(needed)

    def get_filter(self, device: int) -> int:
        return int(self._filters.get(device, 0))

    def reset_filters(self) -> None:
        self._filters.clear()
        if self._capture_mask:
            self._release_capture()
        self._pending = None

    # --- Receive & Send ---

    def _drain_stream(self, is_kb: bool) -> None:
        if not self._cap_handle:
            return
        batch = 64
        req = _ICGet(version=IC_VERSION, count=batch)
        if is_kb:
            out_arr = (_ICKeyboardInput * batch)()
            nbytes = self._ioctl(IOCTL_IC_GET_KEYBOARD, in_buf=req, out_buf=out_arr, handle=self._cap_handle)
            n = nbytes // ctypes.sizeof(_ICKeyboardInput)
            for i in range(n):
                dev_id, stroke = _from_wire_keyboard(out_arr[i])
                if _matches_filter(self._filters.get(dev_id, 0), stroke):
                    self._rx_queue.append((dev_id, stroke))
                else:
                    # Unfiltered event on a captured stream: forward immediately
                    self._send_wire_keyboard([out_arr[i]], owned=True)
        else:
            out_arr = (_ICMouseInput * batch)()
            nbytes = self._ioctl(IOCTL_IC_GET_MOUSE, in_buf=req, out_buf=out_arr, handle=self._cap_handle)
            n = nbytes // ctypes.sizeof(_ICMouseInput)
            for i in range(n):
                dev_id, stroke = _from_wire_mouse(out_arr[i])
                if _matches_filter(self._filters.get(dev_id, 0), stroke):
                    self._rx_queue.append((dev_id, stroke))
                else:
                    self._send_wire_mouse([out_arr[i]], owned=True)

    def wait_receive(self, timeout_ms: Optional[int] = None) -> Optional[Tuple[int, Stroke]]:
        self._require_open()
        if self._rx_queue:
            return self._rx_queue.popleft()
        if not self._capture_mask:
            if timeout_ms is not None and timeout_ms > 0:
                time.sleep(timeout_ms / 1000.0)
            return None

        handles_list: List[int] = [self._revoked_event]
        stream_kinds: List[bool] = []
        if self._capture_mask & IC_KEYBOARD:
            handles_list.append(self._kb_event)
            stream_kinds.append(True)
        if self._capture_mask & IC_MOUSE:
            handles_list.append(self._mouse_event)
            stream_kinds.append(False)

        handle_arr = (wintypes.HANDLE * len(handles_list))(*handles_list)
        deadline = None if timeout_ms is None else (time.monotonic() + max(0, timeout_ms) / 1000.0)

        while True:
            if self._rx_queue:
                return self._rx_queue.popleft()

            if deadline is None:
                slice_ms = 100
            else:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    slice_ms = 0
                else:
                    slice_ms = min(100, remaining_ms)

            res = _kernel32.WaitForMultipleObjects(len(handles_list), handle_arr, False, slice_ms)
            if res == _WAIT_OBJECT_0:
                # Revoked (Ctrl+Alt+Delete, overflow, device removal, or demo expired)
                self._release_capture()
                self._filters.clear()
                st = self.status()
                raise RuntimeError(
                    f"{self.backend_name}: capture was revoked (reason: {st['last_reset_reason']})."
                )
            if _WAIT_OBJECT_0 < res < _WAIT_OBJECT_0 + len(handles_list):
                idx = res - _WAIT_OBJECT_0 - 1
                self._drain_stream(stream_kinds[idx])
                if self._rx_queue:
                    return self._rx_queue.popleft()
            elif res == _WAIT_FAILED:
                raise ctypes.WinError(ctypes.get_last_error())

            if deadline is not None and time.monotonic() >= deadline:
                return None

    def _send_wire_keyboard(self, pkts: Sequence[_ICKeyboardInput], *, owned: bool) -> int:
        code = IOCTL_IC_SEND_OWNED_KEYBOARD if owned else IOCTL_IC_SEND_KEYBOARD
        target = self._cap_handle if owned else self._require_open()
        total = 0
        for start in range(0, len(pkts), IC_MAX_SEND):
            chunk = pkts[start : start + IC_MAX_SEND]
            arr = (_ICKeyboardInput * len(chunk))(*chunk)
            res = _ICSendResult()
            self._ioctl(code, in_buf=arr, out_buf=res, handle=target)
            total += int(res.accepted)
            if res.accepted < len(chunk):
                break
        return total

    def _send_wire_mouse(self, pkts: Sequence[_ICMouseInput], *, owned: bool) -> int:
        code = IOCTL_IC_SEND_OWNED_MOUSE if owned else IOCTL_IC_SEND_MOUSE
        target = self._cap_handle if owned else self._require_open()
        total = 0
        for start in range(0, len(pkts), IC_MAX_SEND):
            chunk = pkts[start : start + IC_MAX_SEND]
            arr = (_ICMouseInput * len(chunk))(*chunk)
            res = _ICSendResult()
            self._ioctl(code, in_buf=arr, out_buf=res, handle=target)
            total += int(res.accepted)
            if res.accepted < len(chunk):
                break
        return total

    def send(self, device: int, strokes: Union[Stroke, Sequence[Stroke]]) -> int:
        """Inject strokes into a device slot. Works without holding capture open."""
        self._require_open()
        items = self._as_stroke_list(strokes)
        if not items:
            return 0

        if is_keyboard(device):
            ordinal = device
            for s in items:
                if not isinstance(s, KeyStroke):
                    raise ValueError(f"Non-KeyStroke sent to keyboard device {device}")
            pkts = [_to_wire_keyboard(ordinal, s) for s in items]
            owned = bool(self._capture_mask & IC_KEYBOARD)
            send_fn = lambda: self._send_wire_keyboard(pkts, owned=owned)
        elif is_mouse(device):
            ordinal = device - KIF_MAX_KEYBOARDS
            for s in items:
                if not isinstance(s, MouseStroke):
                    raise ValueError(f"Non-MouseStroke sent to mouse device {device}")
            pkts = [_to_wire_mouse(ordinal, s) for s in items]
            owned = bool(self._capture_mask & IC_MOUSE)
            send_fn = lambda: self._send_wire_mouse(pkts, owned=owned)
        else:
            raise ValueError(f"Invalid device id: {device}")

        try:
            return send_fn()
        except OSError as exc:
            if (
                self._auto_activate
                and not owned
                and getattr(exc, "winerror", None) == _ERROR_NOT_READY
            ):
                try:
                    tstate = self.trial_status()["state_code"]
                except OSError:
                    tstate = None
                if tstate == IC_TRIAL_NOT_STARTED:
                    # Demo build requires one CREATE per boot before unowned sends succeed.
                    self.activate_trial()
                    return send_fn()
            raise
