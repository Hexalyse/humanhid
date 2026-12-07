"""humanhid — Human-like Windows input automation framework with pluggable low-level backends.

Supports:
- Pluggable kernel/HID backends: bundled kinputfilt KMDF driver, TitanCSA
  Interceptor / Interceptor-Keyboard-Mouse (zero-DLL direct IOCTLs), and
  Interception / Interception-V2 (interception.dll).
- Humanized 1 kHz relative mouse trajectories via ABCurves with randomized
  landing points and 256 ms hardware profile recording.
- Layout-aware human typing calibrated on the 136M-keystrokes fast-typist study.
- Optional screen capture & OpenCV template/pixel matching (ScreenVision).
"""

from __future__ import annotations

from humanhid.automator import Automator
from humanhid.backends import (
    BACKENDS,
    InterceptionContext,
    InterceptorContext,
    KIF_WIN32_PATH,
    KInputContext,
    open_context,
)
from humanhid.keyboard import (
    KeyboardLayout,
    TypingPlanner,
    TypingProfile,
    Typist,
)
from humanhid.mouse import (
    MouseMover,
    Rect,
    load_profile,
    record_mouse_profile,
    sample_landing_point,
    sample_point_in_rect,
    save_profile,
)
from humanhid.types import (
    BaseContext,
    FilterKeyState,
    FilterMouseState,
    KeyState,
    KeyStroke,
    MAX_DEVICES,
    MAX_KEYBOARDS,
    MAX_MICE,
    MouseFlag,
    MouseState,
    MouseStroke,
    Stroke,
    high_res_timer,
    is_invalid,
    is_keyboard,
    is_mouse,
    mouse_position,
    sleep_until,
    virtual_screen_rect,
)
from humanhid.vision import ScreenVision

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "Automator",
    "BACKENDS",
    "BaseContext",
    "FilterKeyState",
    "FilterMouseState",
    "InterceptionContext",
    "InterceptorContext",
    "KIF_WIN32_PATH",
    "KInputContext",
    "KeyState",
    "KeyStroke",
    "KeyboardLayout",
    "MAX_DEVICES",
    "MAX_KEYBOARDS",
    "MAX_MICE",
    "MouseFlag",
    "MouseMover",
    "MouseState",
    "MouseStroke",
    "Rect",
    "ScreenVision",
    "Stroke",
    "TypingPlanner",
    "TypingProfile",
    "Typist",
    "high_res_timer",
    "is_invalid",
    "is_keyboard",
    "is_mouse",
    "load_profile",
    "mouse_position",
    "open_context",
    "record_mouse_profile",
    "sample_landing_point",
    "sample_point_in_rect",
    "save_profile",
    "sleep_until",
    "virtual_screen_rect",
]
