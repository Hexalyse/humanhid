"""Core input primitives, Win32 DPI/timing helpers, and the backend-independent BaseContext.

Zero third-party dependencies (Python standard library only). Importing this
module makes the process per-monitor DPI aware so GetCursorPos(), absolute
moves and dxcam screen captures all use physical pixels on scaled displays.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntFlag
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

MAX_KEYBOARDS = 10
MAX_MICE = 10
MAX_DEVICES = MAX_KEYBOARDS + MAX_MICE

# Compatibility aliases for the Interception 1-10 / 11-20 slot convention
KIF_MAX_KEYBOARDS = MAX_KEYBOARDS
KIF_MAX_MICE = MAX_MICE
KIF_MAX_DEVICES = MAX_DEVICES

_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79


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
    return 1 <= device <= MAX_KEYBOARDS


def is_mouse(device: int) -> bool:
    return MAX_KEYBOARDS < device <= MAX_DEVICES


def is_invalid(device: int) -> bool:
    return not (1 <= device <= MAX_DEVICES)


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


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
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
