"""Python ctypes backend for the bundled kinputfilt KMDF keyboard/mouse filter driver."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

from humanhid.types import (
    MAX_DEVICES,
    MAX_KEYBOARDS,
    MAX_MICE,
    BaseContext,
    KeyState,
    KeyStroke,
    MouseFlag,
    MouseState,
    MouseStroke,
    Stroke,
)

KIF_WIN32_PATH = r"\\.\KInputFilt"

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


class KInputContext(BaseContext):
    """Handle to the bundled KInputFilt kernel driver (Interception-style context)."""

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

    def __enter__(self) -> "KInputContext":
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
        keyboards = [i + 1 for i in range(MAX_KEYBOARDS) if (out.KeyboardMask & (1 << i))]
        mice = [MAX_KEYBOARDS + i + 1 for i in range(MAX_MICE) if (out.MouseMask & (1 << i))]
        return {"keyboards": keyboards, "mice": mice}

    def set_filter(
        self,
        predicate_or_device: Union[Callable[[int], bool], int],
        filter_mask: int,
    ) -> None:
        if isinstance(predicate_or_device, int):
            targets = [predicate_or_device]
        else:
            targets = [d for d in range(1, MAX_DEVICES + 1) if predicate_or_device(d)]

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


Context = KInputContext
