"""ctypes backend for the Interception and Interception-V2 drivers (interception.dll).

Both drivers expose the same C SDK (`interception_create_context`,
`interception_send`, `interception_wait_with_timeout`, ...), the same device
numbering (keyboards 1-10, mice 11-20) and the same stroke layouts as
kinputfilt, so `InterceptionContext` is a drop-in replacement for
`KInputContext`:

    import humanhid
    with humanhid.open_context("interception") as ctx:
        ctx.move_relative(10, 0)

`interception.dll` is looked up in this order: the `dll_path` argument, the
`INTERCEPTION_DLL` environment variable, this file's directory (and its `lib/`
and `library/x64|x86` subfolders), the current directory, then every PATH entry.
The DLL's bitness must match the Python interpreter.

Note: the public Interception-V2 build is a demo that stops capturing and
injecting one hour after the first context is created in each Windows boot.
After that, `send()` returns 0 and the high-level helpers raise RuntimeError.
"""

from __future__ import annotations

import ctypes
import os
import struct
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

from humanhid.types import (
    KIF_MAX_DEVICES,
    KIF_MAX_KEYBOARDS,
    BaseContext,
    KeyState,
    KeyStroke,
    MouseFlag,
    MouseState,
    MouseStroke,
    Stroke,
    is_keyboard,
    is_mouse,
)

DLL_NAME = "interception.dll"


# Natural (unpacked) alignment, exactly as declared in interception.h
class _IKeyStroke(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort),
        ("state", ctypes.c_ushort),
        ("information", ctypes.c_uint),
    ]


class _IMouseStroke(ctypes.Structure):
    _fields_ = [
        ("state", ctypes.c_ushort),
        ("flags", ctypes.c_ushort),
        ("rolling", ctypes.c_short),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("information", ctypes.c_uint),
    ]


class _IStroke(ctypes.Union):
    """InterceptionStroke == char[sizeof(InterceptionMouseStroke)]."""

    _fields_ = [
        ("key", _IKeyStroke),
        ("mouse", _IMouseStroke),
        ("raw", ctypes.c_char * ctypes.sizeof(_IMouseStroke)),
    ]


assert ctypes.sizeof(_IKeyStroke) == 8
assert ctypes.sizeof(_IMouseStroke) == 20
assert ctypes.sizeof(_IStroke) == 20

_PREDICATE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)


def _candidate_paths(dll_path: Optional[Union[str, Path]]) -> List[Path]:
    if dll_path is not None:
        return [Path(dll_path)]
    cands: List[Path] = []
    env = os.environ.get("INTERCEPTION_DLL")
    if env:
        cands.append(Path(env))
    here = Path(__file__).resolve().parent
    arch = "x64" if struct.calcsize("P") == 8 else "x86"
    cands += [
        here / DLL_NAME,
        here / "lib" / DLL_NAME,
        here / "library" / arch / DLL_NAME,
        Path.cwd() / DLL_NAME,
    ]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry:
            cands.append(Path(entry) / DLL_NAME)
    return list(dict.fromkeys(cands))


def _load_dll(dll_path: Optional[Union[str, Path]] = None) -> ctypes.CDLL:
    tried = []
    for cand in _candidate_paths(dll_path):
        if not cand.is_file():
            tried.append(str(cand))
            continue
        try:
            dll = ctypes.CDLL(str(cand))
        except OSError as exc:
            raise OSError(
                f"Failed to load {cand}: {exc} (does the DLL bitness match this "
                f"{struct.calcsize('P') * 8}-bit Python?)"
            ) from exc
        _declare_api(dll)
        return dll
    shown = "\n    ".join(tried[:6] + (["..."] if len(tried) > 6 else []))
    raise OSError(
        f"{DLL_NAME} not found. Pass dll_path=..., set INTERCEPTION_DLL, or copy it next to "
        f"humanhid/backends/interception.py. Searched:\n    {shown}"
    )


def _declare_api(dll: ctypes.CDLL) -> None:
    ctx_t = ctypes.c_void_p
    dev_t = ctypes.c_int
    dll.interception_create_context.argtypes = []
    dll.interception_create_context.restype = ctx_t
    dll.interception_destroy_context.argtypes = [ctx_t]
    dll.interception_destroy_context.restype = None
    dll.interception_get_precedence.argtypes = [ctx_t, dev_t]
    dll.interception_get_precedence.restype = ctypes.c_int
    dll.interception_set_precedence.argtypes = [ctx_t, dev_t, ctypes.c_int]
    dll.interception_set_precedence.restype = None
    dll.interception_get_filter.argtypes = [ctx_t, dev_t]
    dll.interception_get_filter.restype = ctypes.c_ushort
    dll.interception_set_filter.argtypes = [ctx_t, _PREDICATE, ctypes.c_ushort]
    dll.interception_set_filter.restype = None
    dll.interception_wait.argtypes = [ctx_t]
    dll.interception_wait.restype = dev_t
    dll.interception_wait_with_timeout.argtypes = [ctx_t, ctypes.c_ulong]
    dll.interception_wait_with_timeout.restype = dev_t
    dll.interception_send.argtypes = [ctx_t, dev_t, ctypes.POINTER(_IStroke), ctypes.c_uint]
    dll.interception_send.restype = ctypes.c_int
    dll.interception_receive.argtypes = [ctx_t, dev_t, ctypes.POINTER(_IStroke), ctypes.c_uint]
    dll.interception_receive.restype = ctypes.c_int
    dll.interception_get_hardware_id.argtypes = [ctx_t, dev_t, ctypes.c_void_p, ctypes.c_uint]
    dll.interception_get_hardware_id.restype = ctypes.c_uint


def _to_c(stroke: Stroke) -> _IStroke:
    c = _IStroke()
    if isinstance(stroke, KeyStroke):
        c.key.code = int(stroke.code)
        c.key.state = int(stroke.state)
        c.key.information = int(stroke.information)
    elif isinstance(stroke, MouseStroke):
        c.mouse.state = int(stroke.state)
        c.mouse.flags = int(stroke.flags)
        c.mouse.rolling = int(stroke.rolling)
        c.mouse.x = int(stroke.x)
        c.mouse.y = int(stroke.y)
        c.mouse.information = int(stroke.information)
    else:
        raise TypeError(f"Unsupported stroke type: {type(stroke)!r}")
    return c


def _from_c(device: int, c: _IStroke) -> Stroke:
    if is_keyboard(device):
        return KeyStroke(
            code=int(c.key.code),
            state=KeyState(c.key.state),
            information=int(c.key.information),
        )
    return MouseStroke(
        state=MouseState(c.mouse.state),
        flags=MouseFlag(c.mouse.flags),
        rolling=int(c.mouse.rolling),
        x=int(c.mouse.x),
        y=int(c.mouse.y),
        information=int(c.mouse.information),
    )


class InterceptionContext(BaseContext):
    """Interception / Interception-V2 context with the same API as `KInputContext`."""

    backend_name = "interception"

    def __init__(self, dll_path: Optional[Union[str, Path]] = None):
        super().__init__()
        self._ctx = None
        self._dll = _load_dll(dll_path)
        ctx = self._dll.interception_create_context()
        if not ctx:
            raise OSError(
                "interception_create_context() failed: is the Interception (or Interception-V2) "
                "driver installed, and has Windows been restarted since installing it?"
            )
        self._ctx = ctx

    def close(self) -> None:
        if self._ctx:
            self._dll.interception_destroy_context(self._ctx)
            self._ctx = None

    def __enter__(self) -> "InterceptionContext":
        return self

    def _require_open(self):
        if not self._ctx:
            raise RuntimeError("Context is closed.")
        return self._ctx

    def list_devices(self) -> Dict[str, List[int]]:
        """Devices are present when the driver reports a hardware ID for their slot."""
        keyboards = [d for d in range(1, KIF_MAX_KEYBOARDS + 1) if self.get_hardware_id(d)]
        mice = [d for d in range(KIF_MAX_KEYBOARDS + 1, KIF_MAX_DEVICES + 1) if self.get_hardware_id(d)]
        return {"keyboards": keyboards, "mice": mice}

    def get_hardware_id(self, device: int) -> str:
        ctx = self._require_open()
        buf = ctypes.create_unicode_buffer(512)
        nbytes = self._dll.interception_get_hardware_id(ctx, device, buf, ctypes.sizeof(buf))
        if nbytes == 0 or nbytes > ctypes.sizeof(buf):
            return ""
        raw = ctypes.string_at(buf, nbytes).decode("utf-16-le", errors="ignore")
        return raw.split("\x00")[0]

    def get_precedence(self, device: int) -> int:
        return int(self._dll.interception_get_precedence(self._require_open(), device))

    def set_precedence(self, device: int, precedence: int) -> None:
        self._dll.interception_set_precedence(self._require_open(), device, int(precedence))

    def set_filter(
        self,
        predicate_or_device: Union[Callable[[int], bool], int],
        filter_mask: int,
    ) -> None:
        ctx = self._require_open()
        if isinstance(predicate_or_device, int):
            target = predicate_or_device
            pred: Callable[[int], bool] = lambda d: d == target
        else:
            pred = predicate_or_device
        callback = _PREDICATE(lambda d: 1 if pred(d) else 0)
        # The DLL calls the predicate synchronously for each device inside set_filter.
        self._dll.interception_set_filter(ctx, callback, ctypes.c_ushort(int(filter_mask) & 0xFFFF))

    def get_filter(self, device: int) -> int:
        return int(self._dll.interception_get_filter(self._require_open(), device))

    def reset_filters(self) -> None:
        self.set_filter(lambda d: True, 0)
        self._pending = None

    def wait_receive(self, timeout_ms: Optional[int] = None) -> Optional[Tuple[int, Stroke]]:
        """Wait for a filtered stroke. The wait runs in 100 ms slices so Ctrl+C stays responsive."""
        ctx = self._require_open()
        deadline = None if timeout_ms is None else time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            if deadline is None:
                slice_ms = 100
            else:
                slice_ms = max(0, min(100, int((deadline - time.monotonic()) * 1000)))
            device = self._dll.interception_wait_with_timeout(ctx, slice_ms)
            if device > 0:
                buf = _IStroke()
                if self._dll.interception_receive(ctx, device, ctypes.byref(buf), 1) > 0:
                    return device, _from_c(device, buf)
            if deadline is not None and time.monotonic() >= deadline:
                return None

    def send(self, device: int, strokes: Union[Stroke, Sequence[Stroke]]) -> int:
        """Inject strokes into a device slot. Returns how many the driver accepted."""
        ctx = self._require_open()
        items = self._as_stroke_list(strokes)
        if not items:
            return 0
        for s in items:
            if isinstance(s, KeyStroke) and not is_keyboard(device):
                raise ValueError(f"KeyStroke sent to non-keyboard device {device}")
            if isinstance(s, MouseStroke) and not is_mouse(device):
                raise ValueError(f"MouseStroke sent to non-mouse device {device}")
        arr = (_IStroke * len(items))(*[_to_c(s) for s in items])
        return int(self._dll.interception_send(ctx, device, arr, len(items)))
