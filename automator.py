"""High-level input automation library combining kinput, ABCurves, and OpenCV/dxcam.

Provides:
- MouseMover: Humanized relative mouse movement powered by ABCurves
  (https://github.com/optima-manent/ABCurves) with 1 kHz Windows pacing and
  randomized landing points around the requested target.
- Typist (from humantype): human-like typing calibrated on 136M real keystrokes.
- ScreenVision: Stateful dxcam screen capture and OpenCV template/pixel matching.
- Automator: Context-manager facade combining an input backend (kinputfilt or
  Interception / Interception-V2), MouseMover, Typist, and ScreenVision.
"""

from __future__ import annotations

import ctypes
import math
import random
import sys
import time
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

import kinput
from humantype import KeyboardLayout, Typist, TypingProfile

# Default scale from ABCurves ContinuousPlanner (1 common angular count in radians)
_ABCURVES_COMMON_SCALE = 0.0003509487083280618

_high_res_timer = kinput.high_res_timer
_sleep_until = kinput.sleep_until

Rect = Tuple[int, int, int, int]


def sample_landing_point(
    x: float,
    y: float,
    spread: float,
    *,
    origin: Optional[Tuple[float, float]] = None,
    aspect: float = 1.4,
    rng: Optional[random.Random] = None,
) -> Tuple[int, int]:
    """Pick where a human would actually land when aiming at (x, y).

    Aimed-movement endpoints scatter as a 2D Gaussian that is elongated along the
    direction of travel (over/undershoot varies more than sideways error). The sample
    is truncated to a circle of radius `spread` px, with sigma = spread / 2.5, so the
    typical miss is about spread / 2 and never more than `spread`.
    `origin` (usually the current cursor) sets the travel direction; `aspect` is the
    along/across standard-deviation ratio.
    """
    if spread <= 0:
        return int(round(x)), int(round(y))
    r = rng or random
    if origin is not None and math.hypot(x - origin[0], y - origin[1]) > 1.0:
        ang = math.atan2(y - origin[1], x - origin[0])
    else:
        ang = r.uniform(0.0, 2.0 * math.pi)
    ux, uy = math.cos(ang), math.sin(ang)
    sigma = spread / 2.5
    s_along, s_across = sigma * math.sqrt(aspect), sigma / math.sqrt(aspect)
    for _ in range(64):
        a = r.gauss(0.0, s_along)
        c = r.gauss(0.0, s_across)
        dx, dy = a * ux - c * uy, a * uy + c * ux
        if dx * dx + dy * dy <= spread * spread:
            return int(round(x + dx)), int(round(y + dy))
    return int(round(x)), int(round(y))


def sample_point_in_rect(
    rect: Rect,
    *,
    margin_frac: float = 0.12,
    rng: Optional[random.Random] = None,
) -> Tuple[int, int]:
    """Pick a click point inside rect=(left, top, right, bottom), right/bottom exclusive.

    Clicks on a target cluster around its centre (Gaussian, sigma = 1/6 of the size)
    and stay at least `margin_frac` of the size away from the edges.
    """
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        raise ValueError(f"Empty rect: {rect}")
    r = rng or random
    cx, cy = left + (w - 1) / 2.0, top + (h - 1) / 2.0
    mx, my = max(0.0, w * margin_frac), max(0.0, h * margin_frac)
    lo_x, hi_x = left + mx, right - 1 - mx
    lo_y, hi_y = top + my, bottom - 1 - my
    if lo_x > hi_x:
        lo_x = hi_x = cx
    if lo_y > hi_y:
        lo_y = hi_y = cy
    for _ in range(64):
        px, py = r.gauss(cx, w / 6.0), r.gauss(cy, h / 6.0)
        if lo_x <= px <= hi_x and lo_y <= py <= hi_y:
            return int(round(px)), int(round(py))
    return int(round(cx)), int(round(cy))


def _import_abcurves():
    try:
        import abcurves
    except ImportError as exc:
        raise ImportError(
            "ABCurves is required for humanized mouse movement. Install it with:\n"
            '  pip install "abcurves @ git+https://github.com/optima-manent/ABCurves.git"'
        ) from exc
    return abcurves


def _detect_kernel_backend(requested: str = "auto") -> str:
    if requested != "auto":
        return requested
    try:
        import numba  # noqa: F401
        return "numba"
    except Exception:
        return "numpy"


def _resolve_abcurves_model_dir(abcurves_mod, model_dir: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """Locate ABCurves' bundled models/ directory across editable, wheel, and uv installs."""
    if model_dir is not None:
        return Path(model_dir)

    candidates = [Path(sys.prefix) / "models"]
    pkg_file = Path(abcurves_mod.__file__).resolve()
    for anc in pkg_file.parents:
        candidates.append(anc / "models")

    for cand in candidates:
        if (cand / "continuous" / "manifest.json").is_file():
            return cand
    return None


# --- Windows Raw Input (WM_INPUT) & 1 ms profile recording helpers ---

_WM_INPUT = 0x00FF
_RIM_TYPEMOUSE = 0
_RID_INPUT = 0x10000003
_RIDEV_INPUTSINK = 0x00000100
_RIDEV_REMOVE = 0x00000001
_MOUSE_MOVE_ABSOLUTE = 0x0001
_HWND_MESSAGE = ctypes.c_void_p(-3)
_PM_REMOVE = 0x0001


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", ctypes.c_uint16),
        ("usUsage", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("hwndTarget", ctypes.c_void_p),
    ]


class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", ctypes.c_uint32),
        ("dwSize", ctypes.c_uint32),
        ("hDevice", ctypes.c_void_p),
        ("wParam", ctypes.c_size_t),
    ]


class _RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", ctypes.c_uint16),
        ("_pad", ctypes.c_uint16),
        ("ulButtons", ctypes.c_uint32),
        ("ulRawButtons", ctypes.c_uint32),
        ("lLastX", ctypes.c_int32),
        ("lLastY", ctypes.c_int32),
        ("ulExtraInformation", ctypes.c_uint32),
    ]


class _RAWINPUT_MOUSE(ctypes.Structure):
    _fields_ = [
        ("header", _RAWINPUTHEADER),
        ("mouse", _RAWMOUSE),
    ]


def _bin_and_select_window(
    events: Sequence[Tuple[float, int, int]],
    samples: int = 256,
):
    """Bin timestamped (perf_s, dx, dy) deltas into 1 ms ticks and pick the best active window."""
    import numpy as np

    if not events:
        raise RuntimeError("No relative mouse movement events were captured.")

    t0 = events[0][0]
    t_end = events[-1][0]
    total_ms = max(samples, int(math.ceil((t_end - t0) * 1000.0)) + 1)

    grid = np.zeros((total_ms, 2), dtype=np.int64)
    for ts, dx, dy in events:
        idx = int((ts - t0) * 1000.0)
        if 0 <= idx < total_ms:
            grid[idx, 0] += dx
            grid[idx, 1] += dy

    active = ((grid[:, 0] != 0) | (grid[:, 1] != 0)).astype(np.int32)
    if total_ms == samples:
        best_start = 0
    else:
        # Sliding window sum of active ticks; pick the densest 256 ms stretch
        cumsum = np.concatenate(([0], np.cumsum(active)))
        window_counts = cumsum[samples:] - cumsum[:-samples]
        best_start = int(np.argmax(window_counts))

    window = np.clip(grid[best_start : best_start + samples], -32768, 32767).astype(np.int16)
    return np.ascontiguousarray(window)


def _capture_raw_input_events(
    duration_s: float,
    wait_for_motion_s: float,
) -> List[Tuple[float, int, int]]:
    """Capture genuine relative mouse reports in user mode via Windows WM_INPUT."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.RegisterRawInputDevices.argtypes = [
        ctypes.POINTER(_RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT
    ]
    user32.RegisterRawInputDevices.restype = wintypes.BOOL
    user32.GetRawInputData.argtypes = [
        wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p,
        ctypes.POINTER(wintypes.UINT), wintypes.UINT,
    ]
    user32.GetRawInputData.restype = wintypes.UINT
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t

    events: List[Tuple[float, int, int]] = []
    first_motion_t: List[Optional[float]] = [None]
    raw_buf = _RAWINPUT_MOUSE()
    hdr_size = ctypes.sizeof(_RAWINPUTHEADER)

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == _WM_INPUT:
            cb = wintypes.UINT(ctypes.sizeof(raw_buf))
            res = user32.GetRawInputData(
                ctypes.c_void_p(lparam),
                _RID_INPUT,
                ctypes.byref(raw_buf),
                ctypes.byref(cb),
                hdr_size,
            )
            if res != 0xFFFFFFFF and raw_buf.header.dwType == _RIM_TYPEMOUSE:
                if not (raw_buf.mouse.usFlags & _MOUSE_MOVE_ABSOLUTE):
                    dx = int(raw_buf.mouse.lLastX)
                    dy = int(raw_buf.mouse.lLastY)
                    if dx != 0 or dy != 0:
                        now = time.perf_counter()
                        if first_motion_t[0] is None:
                            first_motion_t[0] = now
                        events.append((now, dx, dy))
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(wnd_proc)
    hinst = kernel32.GetModuleHandleW(None)
    cls_name = f"KInputRawMouseCapture_{time.perf_counter_ns()}"
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = cls_name

    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise ctypes.WinError(ctypes.get_last_error())

    hwnd = None
    registered = False
    try:
        hwnd = user32.CreateWindowExW(
            0, cls_name, "", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, hinst, None
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())

        rid = _RAWINPUTDEVICE(
            usUsagePage=0x01,
            usUsage=0x02,
            dwFlags=_RIDEV_INPUTSINK,
            hwndTarget=hwnd,
        )
        if not user32.RegisterRawInputDevices(
            ctypes.byref(rid), 1, ctypes.sizeof(_RAWINPUTDEVICE)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        registered = True

        msg = wintypes.MSG()
        wait_deadline = time.perf_counter() + wait_for_motion_s

        with _high_res_timer(1):
            while True:
                while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, _PM_REMOVE):
                    user32.DispatchMessageW(ctypes.byref(msg))

                now = time.perf_counter()
                if first_motion_t[0] is None:
                    if now >= wait_deadline:
                        raise TimeoutError(
                            f"No mouse movement detected within {wait_for_motion_s:.1f}s."
                        )
                else:
                    if now - first_motion_t[0] >= duration_s:
                        break
                time.sleep(0.001)
    finally:
        if registered:
            unreg = _RAWINPUTDEVICE(usUsagePage=0x01, usUsage=0x02, dwFlags=_RIDEV_REMOVE, hwndTarget=None)
            user32.RegisterRawInputDevices(ctypes.byref(unreg), 1, ctypes.sizeof(_RAWINPUTDEVICE))
        if hwnd:
            user32.DestroyWindow(hwnd)
        user32.UnregisterClassW(cls_name, hinst)

    return events


def _capture_kinput_events(
    ctx: kinput.BaseContext,
    duration_s: float,
    wait_for_motion_s: float,
) -> List[Tuple[float, int, int]]:
    """Capture genuine relative mouse reports via the driver while forwarding all packets."""
    events: List[Tuple[float, int, int]] = []
    first_motion_t: Optional[float] = None
    wait_deadline = time.perf_counter() + wait_for_motion_s

    ctx.set_filter(kinput.is_mouse, kinput.FilterMouseState.MOVE)
    try:
        while True:
            now = time.perf_counter()
            if first_motion_t is None:
                rem = wait_deadline - now
                if rem <= 0:
                    raise TimeoutError(
                        f"No mouse movement detected within {wait_for_motion_s:.1f}s."
                    )
            else:
                rem = (first_motion_t + duration_s) - now
                if rem <= 0:
                    break

            res = ctx.wait_receive(timeout_ms=max(10, min(100, int(rem * 1000))))
            if res is None:
                continue
            dev_id, stroke = res
            ctx.send(dev_id, stroke)
            if isinstance(stroke, kinput.MouseStroke) and not (
                stroke.flags & kinput.MouseFlag.MOVE_ABSOLUTE
            ):
                if stroke.x != 0 or stroke.y != 0:
                    ts = time.perf_counter()
                    if first_motion_t is None:
                        first_motion_t = ts
                    events.append((ts, int(stroke.x), int(stroke.y)))
    finally:
        ctx.set_filter(kinput.is_mouse, kinput.FilterMouseState.NONE)

    return events


def record_mouse_profile(
    duration_s: float = 2.0,
    *,
    ctx: Optional[kinput.BaseContext] = None,
    wait_for_motion_s: float = 15.0,
    samples: int = 256,
):
    """Record a 1 ms-binned 256-sample hardware mouse profile for ABCurves ContinuousPipeline.

    Returns an `np.ndarray` of shape `(256, 2)`, dtype `int16`, in Windows Y-down counts
    (matching what `CountTransform(..., y_down=True)` expects).
    """
    if duration_s < samples / 1000.0:
        raise ValueError(f"duration_s must be at least {samples / 1000.0:.3f}s.")
    if ctx is None:
        events = _capture_raw_input_events(duration_s=duration_s, wait_for_motion_s=wait_for_motion_s)
    else:
        events = _capture_kinput_events(ctx, duration_s=duration_s, wait_for_motion_s=wait_for_motion_s)
    return _bin_and_select_window(events, samples=samples)


def save_profile(
    path: Union[str, Path],
    profile,
    *,
    radians_per_count: Optional[float] = None,
) -> Path:
    """Save a (256, 2) int16 mouse profile to a reusable .npz file."""
    import numpy as np

    out_path = Path(path)
    arr = np.asarray(profile, dtype=np.int16)
    if arr.shape != (256, 2):
        raise ValueError(f"Expected profile shape (256, 2), got {arr.shape}.")
    payload = {"profile_hardware": np.ascontiguousarray(arr)}
    if radians_per_count is not None:
        payload["radians_per_count"] = np.float64(radians_per_count)
    np.savez(out_path, **payload)
    return out_path


def load_profile(path: Union[str, Path]) -> Tuple["object", Optional[float]]:
    """Load a saved mouse profile (.npz or .npy). Returns (profile_int16_256x2, radians_per_count)."""
    import numpy as np

    p = Path(path)
    if p.suffix.lower() == ".npy":
        arr = np.asarray(np.load(p), dtype=np.int16)
        return arr, None

    with np.load(p) as data:
        if "profile_hardware" in data:
            arr = np.asarray(data["profile_hardware"], dtype=np.int16)
        else:
            first_key = list(data.keys())[0]
            arr = np.asarray(data[first_key], dtype=np.int16)
        rpc = float(data["radians_per_count"]) if "radians_per_count" in data else None
    return arr, rpc


class MouseMover:
    """Humanized relative mouse controller backed by ABCurves and kinput.

    Supports two ABCurves modes:
    - ContinuousPlanner (default, no profile required): generates smooth 1 kHz
      trajectories and quantizes them into relative integer deltas with residual
      accumulation so no sub-pixel motion is lost.
    - ContinuousPipeline (optional, when a 256-sample hardware `profile` is given):
      renders 1 kHz integer hardware reports directly with authentic device texture.
    """

    def __init__(
        self,
        ctx: kinput.BaseContext,
        *,
        device: Optional[int] = None,
        spread_px: float = 10.0,
        seed: Optional[int] = None,
        renderer_seed: Optional[int] = None,
        profile=None,
        radians_per_count: float = _ABCURVES_COMMON_SCALE,
        counts_per_pixel: float = 1.0,
        tolerance_px: float = 2.0,
        max_duration_s: float = 2.5,
        prewarm: bool = True,
        kernel_backend: str = "auto",
        model_dir: Optional[Union[str, Path]] = None,
    ):
        self.ctx = ctx
        self.device = device
        self.seed = seed if seed is not None else random.randint(1, 2**31 - 1)
        self.renderer_seed = (
            renderer_seed if renderer_seed is not None else random.randint(1, 2**31 - 1)
        )
        self.counts_per_pixel = float(counts_per_pixel)
        self.spread_px = float(spread_px)
        self.tolerance_px = float(tolerance_px)
        self.max_duration_s = float(max_duration_s)

        abcurves = _import_abcurves()
        resolved_models = _resolve_abcurves_model_dir(abcurves, model_dir=model_dir)
        backend = _detect_kernel_backend(kernel_backend)
        self._uses_pipeline = profile is not None

        if self._uses_pipeline:
            import numpy as np

            if isinstance(profile, (str, Path)):
                loaded_profile, loaded_rpc = load_profile(profile)
                profile_arr = loaded_profile
                if loaded_rpc is not None and radians_per_count == _ABCURVES_COMMON_SCALE:
                    radians_per_count = loaded_rpc
            else:
                profile_arr = np.asarray(profile, dtype=np.int16)

            if profile_arr.shape != (256, 2):
                raise ValueError(
                    f"ABCurves Renderer profile must have shape (256, 2), got {profile_arr.shape}."
                )
            transform = abcurves.CountTransform(float(radians_per_count), y_down=True)
            self._stream = abcurves.ContinuousPipeline(
                profile_arr,
                transform=transform,
                initial_xy=(0.0, 0.0),
                seed=self.seed,
                renderer_seed=self.renderer_seed,
                model_dir=resolved_models,
                kernel_backend=backend,
                prewarm=prewarm,
            )
            self._common_per_native = float(radians_per_count) / _ABCURVES_COMMON_SCALE
        else:
            assets_dir = (resolved_models / "continuous") if resolved_models is not None else None
            self._stream = abcurves.load(
                assets=assets_dir,
                seed=self.seed,
                initial_xy=(0.0, 0.0),
                kernel_backend=backend,
                prewarm=prewarm,
            )
            self._common_per_native = 1.0

        self._stream_time_us = 0
        self._last_xy = (0.0, 0.0)
        self._rem_x = 0.0
        self._rem_y = 0.0

    def _reset_stream(self, seed: Optional[int] = None) -> None:
        new_seed = seed if seed is not None else random.randint(1, 2**31 - 1)
        if self._uses_pipeline:
            new_rseed = random.randint(1, 2**31 - 1)
            self._stream.reset(
                initial_xy=(0.0, 0.0),
                seed=new_seed,
                renderer_seed=new_rseed,
            )
        else:
            self._stream.reset(initial_xy=(0.0, 0.0), seed=new_seed)
        self._stream_time_us = 0
        self._last_xy = (0.0, 0.0)
        self._rem_x = 0.0
        self._rem_y = 0.0

    def _step_1ms(self) -> Tuple[int, int]:
        """Advance ABCurves by 1 ms and return an integer relative (dx, dy) in screen Y-down coords."""
        self._stream_time_us += 1000
        out = self._stream.advance(self._stream_time_us)

        if self._uses_pipeline:
            # ContinuousPipeline with y_down=True already emits integer (dx, dy) in screen Y-down
            report = out["reports"][-1]
            return int(report[0]), int(report[1])

        # ContinuousPlanner emits absolute (x, y) with Y-up; difference and flip Y to Y-down
        xy = out["xy"][-1]
        cur_x = float(xy[0])
        cur_y = float(xy[1])
        raw_dx = (cur_x - self._last_xy[0]) / self._common_per_native
        raw_dy = -(cur_y - self._last_xy[1]) / self._common_per_native
        self._last_xy = (cur_x, cur_y)

        self._rem_x += raw_dx
        self._rem_y += raw_dy
        dx = int(round(self._rem_x))
        dy = int(round(self._rem_y))
        self._rem_x -= dx
        self._rem_y -= dy
        return dx, dy

    def _to_planner_target(self, dx_native: float, dy_native: float) -> Tuple[float, float]:
        # Planner frame is X-right, Y-up in common counts
        return (
            dx_native * self._common_per_native,
            -dy_native * self._common_per_native,
        )

    def move_by(
        self,
        dx: float,
        dy: float,
        *,
        tolerance: Optional[float] = None,
        max_duration_s: Optional[float] = None,
        settle_ms: int = 35,
        finish_exact: bool = True,
    ) -> Tuple[int, int]:
        """Perform an open-loop humanized relative movement of (dx, dy) counts.

        Useful for both desktop movement and relative-only 3D controls.
        Returns the total integer (sent_dx, sent_dy) emitted.
        """
        target_dx = int(round(dx))
        target_dy = int(round(dy))
        if target_dx == 0 and target_dy == 0:
            return 0, 0

        tol = self.tolerance_px if tolerance is None else float(tolerance)
        max_dur = self.max_duration_s if max_duration_s is None else float(max_duration_s)
        max_ticks = max(1, int(max_dur * 1000))

        self._reset_stream()
        self._stream.update_target(
            self._to_planner_target(target_dx, target_dy),
            timestamp_us=0,
        )

        sent_x = 0
        sent_y = 0
        settled_ticks = 0
        mouse_dev = self.device

        with _high_res_timer(1):
            next_tick = time.perf_counter()
            for _ in range(max_ticks):
                step_x, step_y = self._step_1ms()
                if step_x != 0 or step_y != 0:
                    self.ctx.move_relative(step_x, step_y, device=mouse_dev)
                    sent_x += step_x
                    sent_y += step_y

                err = math.hypot(target_dx - sent_x, target_dy - sent_y)
                if err <= tol:
                    settled_ticks += 1
                    if settled_ticks >= settle_ms:
                        break
                else:
                    settled_ticks = 0

                next_tick += 0.001
                _sleep_until(next_tick)

        if finish_exact:
            rem_x = target_dx - sent_x
            rem_y = target_dy - sent_y
            while rem_x != 0 or rem_y != 0:
                step_x = max(-2, min(2, rem_x))
                step_y = max(-2, min(2, rem_y))
                self.ctx.move_relative(step_x, step_y, device=mouse_dev)
                sent_x += step_x
                sent_y += step_y
                rem_x -= step_x
                rem_y -= step_y
                if rem_x != 0 or rem_y != 0:
                    time.sleep(random.uniform(0.004, 0.009))

        return sent_x, sent_y

    def move_to(
        self,
        target_x: int,
        target_y: int,
        *,
        spread: Optional[float] = None,
        tolerance_px: Optional[float] = None,
        max_duration_s: Optional[float] = None,
        settle_ms: int = 35,
        reconcile_every_ms: int = 32,
        finish_exact: bool = True,
    ) -> Tuple[int, int]:
        """Move cursor to screen coordinates (target_x, target_y) using relative reports only.

        The actual landing point is randomized within `spread` px of the target
        (default: `self.spread_px`, 10 px; pass 0 for an exact landing), see
        `sample_landing_point`. Periodically reconciles the ABCurves target against live
        GetCursorPos() so the cursor lands accurately even if OS pointer
        speed/acceleration differs from 1:1. Returns the final cursor (x, y).
        """
        tol = self.tolerance_px if tolerance_px is None else float(tolerance_px)
        max_dur = self.max_duration_s if max_duration_s is None else float(max_duration_s)
        max_ticks = max(1, int(max_dur * 1000))

        cur_x, cur_y = kinput.mouse_position()
        target_x, target_y = sample_landing_point(
            target_x,
            target_y,
            self.spread_px if spread is None else float(spread),
            origin=(cur_x, cur_y),
        )
        if math.hypot(target_x - cur_x, target_y - cur_y) <= tol:
            return cur_x, cur_y

        self._reset_stream()
        # Anchor planner origin to initial cursor position
        origin_x, origin_y = cur_x, cur_y
        self._stream.update_target(
            self._to_planner_target(
                (target_x - origin_x) * self.counts_per_pixel,
                (target_y - origin_y) * self.counts_per_pixel,
            ),
            timestamp_us=0,
        )

        settled_ticks = 0
        mouse_dev = self.device

        with _high_res_timer(1):
            next_tick = time.perf_counter()
            for tick in range(1, max_ticks + 1):
                step_x, step_y = self._step_1ms()
                if step_x != 0 or step_y != 0:
                    self.ctx.move_relative(step_x, step_y, device=mouse_dev)

                cur_x, cur_y = kinput.mouse_position()
                err_x = target_x - cur_x
                err_y = target_y - cur_y
                if math.hypot(err_x, err_y) <= tol:
                    settled_ticks += 1
                    if settled_ticks >= settle_ms:
                        break
                else:
                    settled_ticks = 0
                    if reconcile_every_ms > 0 and (tick % reconcile_every_ms == 0):
                        # Re-aim planner from its current internal position by the live remaining delta
                        if self._uses_pipeline:
                            plan_x = float(self._stream.rendered_xy[0])
                            plan_y = float(self._stream.rendered_xy[1])
                        else:
                            plan_x, plan_y = self._last_xy
                        dx_c, dy_c = self._to_planner_target(
                            err_x * self.counts_per_pixel,
                            err_y * self.counts_per_pixel,
                        )
                        self._stream.update_target(
                            (plan_x + dx_c, plan_y + dy_c),
                            timestamp_us=self._stream_time_us,
                        )

                next_tick += 0.001
                _sleep_until(next_tick)

        if finish_exact:
            for _ in range(15):
                cur_x, cur_y = kinput.mouse_position()
                err_x = target_x - cur_x
                err_y = target_y - cur_y
                if abs(err_x) <= 1 and abs(err_y) <= 1:
                    break
                step_x = max(-2, min(2, int(round(err_x * self.counts_per_pixel))))
                step_y = max(-2, min(2, int(round(err_y * self.counts_per_pixel))))
                if step_x == 0 and err_x != 0:
                    step_x = 1 if err_x > 0 else -1
                if step_y == 0 and err_y != 0:
                    step_y = 1 if err_y > 0 else -1
                self.ctx.move_relative(step_x, step_y, device=mouse_dev)
                time.sleep(random.uniform(0.004, 0.009))

        return kinput.mouse_position()

    def track(
        self,
        target_fn: Callable[[], Optional[Tuple[int, int]]],
        duration_s: float,
        *,
        poll_interval_ms: int = 8,
    ) -> None:
        """Continuously pursue a moving screen target returned by target_fn().

        Keeps one persistent ABCurves stream alive for the entire duration and sends
        relative mouse reports at 1 kHz. Return None from target_fn() to hold position.
        """
        self._reset_stream()
        total_ticks = max(1, int(duration_s * 1000))
        mouse_dev = self.device

        with _high_res_timer(1):
            next_tick = time.perf_counter()
            for tick in range(total_ticks):
                if tick % max(1, poll_interval_ms) == 0:
                    target = target_fn()
                    if target is not None:
                        cur_x, cur_y = kinput.mouse_position()
                        err_x = target[0] - cur_x
                        err_y = target[1] - cur_y
                        if self._uses_pipeline:
                            plan_x = float(self._stream.rendered_xy[0])
                            plan_y = float(self._stream.rendered_xy[1])
                        else:
                            plan_x, plan_y = self._last_xy
                        dx_c, dy_c = self._to_planner_target(
                            err_x * self.counts_per_pixel,
                            err_y * self.counts_per_pixel,
                        )
                        self._stream.update_target(
                            (plan_x + dx_c, plan_y + dy_c),
                            timestamp_us=self._stream_time_us,
                        )

                step_x, step_y = self._step_1ms()
                if step_x != 0 or step_y != 0:
                    self.ctx.move_relative(step_x, step_y, device=mouse_dev)

                next_tick += 0.001
                _sleep_until(next_tick)

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        *,
        button: str = "left",
        spread: Optional[float] = None,
        hold_range: Tuple[float, float] = (0.03, 0.075),
        pre_delay: Tuple[float, float] = (0.01, 0.035),
        post_delay: Tuple[float, float] = (0.0, 0.0),
    ) -> None:
        """Move with ABCurves (if x, y given, landing within `spread` px) and click
        with a randomized hold duration."""
        if x is not None and y is not None:
            self.move_to(x, y, spread=spread)
            if pre_delay[1] > 0:
                time.sleep(random.uniform(*pre_delay))

        hold_s = random.uniform(*hold_range)
        self.ctx.click(button=button, hold_s=hold_s, device=self.device)
        if post_delay[1] > 0:
            time.sleep(random.uniform(*post_delay))

    def click_rect(self, rect: Rect, *, button: str = "left", **kwargs) -> Tuple[int, int]:
        """Click somewhere inside rect=(left, top, right, bottom), biased toward its centre.

        Returns the chosen (x, y). Extra kwargs go to `click()`.
        """
        x, y = sample_point_in_rect(rect)
        self.click(x, y, button=button, spread=0, **kwargs)
        return x, y

    @staticmethod
    def record_profile(
        ctx: Optional[kinput.BaseContext] = None,
        *,
        duration_s: float = 2.0,
        samples: int = 256,
        wait_for_motion_s: float = 15.0,
    ):
        """Record a genuine 1 ms-binned mouse profile (shape: (256, 2), int16, Windows Y-down).

        - If `ctx` is None (default), uses Windows Raw Input (WM_INPUT) in user mode —
          no driver or Administrator rights required.
        - If `ctx` is a backend context (kinputfilt or Interception), passively captures
          through the driver while forwarding all mouse events immediately.

        Move your mouse naturally for ~2 seconds; the cleanest active 256 ms window
        is automatically selected. Save once with `save_profile()` and reuse forever.
        """
        return record_mouse_profile(
            duration_s=duration_s,
            ctx=ctx,
            wait_for_motion_s=wait_for_motion_s,
            samples=samples,
        )


class ScreenVision:
    """Stateful dxcam capture and OpenCV template/pixel matching utilities."""

    def __init__(
        self,
        *,
        output_color: str = "BGR",
        device_idx: int = 0,
        output_idx: int = 0,
        camera=None,
    ):
        self._camera = camera
        self._output_color = output_color
        self._device_idx = device_idx
        self._output_idx = output_idx
        self._last_frame = None

    @property
    def camera(self):
        if self._camera is None:
            import dxcam

            self._camera = dxcam.create(
                device_idx=self._device_idx,
                output_idx=self._output_idx,
                output_color=self._output_color,
            )
        return self._camera

    def grab(self, retries: int = 50, retry_delay: float = 0.005):
        """Grab the latest screen frame, falling back to the cached frame when unchanged."""
        frame = self.camera.grab()
        if frame is not None:
            self._last_frame = frame
            return frame

        if self._last_frame is not None:
            return self._last_frame

        for _ in range(retries):
            time.sleep(retry_delay)
            frame = self.camera.grab()
            if frame is not None:
                self._last_frame = frame
                return frame

        raise RuntimeError("Failed to grab an initial frame from camera.")

    def _resolve_image(self, image):
        return self.grab() if image is None else image

    @staticmethod
    def _validate_template(patch, image, threshold: float) -> Tuple[int, int]:
        if not (0.0 <= threshold <= 1.0):
            raise ValueError("threshold must be between 0 and 1.")
        if patch is None or image is None:
            raise ValueError("Both patch and image must be valid arrays.")
        patch_h, patch_w = patch.shape[:2]
        img_h, img_w = image.shape[:2]
        if patch_h > img_h or patch_w > img_w:
            raise ValueError(
                f"Patch size ({patch_w}x{patch_h}) exceeds image size ({img_w}x{img_h})."
            )
        return patch_h, patch_w

    @staticmethod
    def _show_matches(image, locations: Sequence[Tuple[int, int]], patch_w: int, patch_h: int) -> None:
        import cv2

        display = image.copy()
        color = (0, 255, 0) if display.ndim == 3 else 255
        for top_left in locations:
            bottom_right = (top_left[0] + patch_w, top_left[1] + patch_h)
            cv2.rectangle(display, top_left, bottom_right, color, 2)
        cv2.imshow("Matched Image", display)
        cv2.waitKey(0)
        cv2.destroyWindow("Matched Image")

    def match_template(
        self,
        patch,
        image=None,
        *,
        threshold: float = 0.95,
        method: Optional[int] = None,
        debug: bool = False,
        show: bool = False,
    ) -> Optional[Tuple[int, int]]:
        """Return the top-left (x, y) of the best match >= threshold, or None."""
        import cv2

        img = self._resolve_image(image)
        patch_h, patch_w = self._validate_template(patch, img, threshold)
        match_method = cv2.TM_CCOEFF_NORMED if method is None else method

        result = cv2.matchTemplate(img, patch, match_method)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if debug:
            print(f"Max similarity: {max_val:.4f} at {max_loc}")
        if max_val < threshold:
            return None
        loc = (int(max_loc[0]), int(max_loc[1]))
        if show:
            self._show_matches(img, [loc], patch_w, patch_h)
        return loc

    def find_all_templates(
        self,
        patch,
        image=None,
        *,
        threshold: float = 0.95,
        method: Optional[int] = None,
        min_distance: Optional[int] = None,
        debug: bool = False,
        show: bool = False,
    ) -> List[Tuple[int, int]]:
        """Return deduplicated (NMS) top-left (x, y) locations matching >= threshold."""
        import cv2
        import numpy as np

        img = self._resolve_image(image)
        patch_h, patch_w = self._validate_template(patch, img, threshold)
        match_method = cv2.TM_CCOEFF_NORMED if method is None else method

        result = cv2.matchTemplate(img, patch, match_method)
        ys, xs = np.where(result >= threshold)
        if ys.size == 0:
            return []

        scores = result[ys, xs]
        order = np.argsort(scores)[::-1]
        min_dx = min_distance if min_distance is not None else max(1, patch_w // 2)
        min_dy = min_distance if min_distance is not None else max(1, patch_h // 2)

        locations: List[Tuple[int, int]] = []
        for idx in order:
            x, y = int(xs[idx]), int(ys[idx])
            if all(abs(x - kx) >= min_dx or abs(y - ky) >= min_dy for kx, ky in locations):
                locations.append((x, y))

        if debug:
            print(f"Matches: {locations}")
        if show:
            self._show_matches(img, locations, patch_w, patch_h)
        return locations

    @staticmethod
    def images_similar(
        image1,
        image2,
        *,
        threshold: int = 0,
        percentage_similar: float = 100.0,
        debug: bool = False,
    ) -> bool:
        """Compare two same-sized images safely without uint8 underflow."""
        import cv2
        import numpy as np

        if image1.shape != image2.shape:
            raise ValueError(f"Image shapes must match: {image1.shape} vs {image2.shape}.")
        if image1.size == 0:
            return False

        diff = cv2.absdiff(image1, image2)
        similar = diff <= threshold
        pct = (int(np.sum(similar)) / similar.size) * 100.0
        if debug:
            print(f"Similarity: {pct:.2f}%")
        return pct >= percentage_similar

    def image_at(
        self,
        patch,
        position: Tuple[int, int],
        image=None,
        *,
        threshold: int = 0,
        percentage_similar: float = 100.0,
    ) -> bool:
        img = self._resolve_image(image)
        x, y = position
        patch_h, patch_w = patch.shape[:2]
        img_h, img_w = img.shape[:2]
        if x < 0 or y < 0 or x + patch_w > img_w or y + patch_h > img_h:
            return False
        region = img[y : y + patch_h, x : x + patch_w]
        return self.images_similar(
            region, patch, threshold=threshold, percentage_similar=percentage_similar
        )

    def pixel_matches(
        self,
        position: Tuple[int, int],
        color: Union[int, Sequence[int]],
        image=None,
        *,
        threshold: int = 0,
    ) -> bool:
        img = self._resolve_image(image)
        px = img[position[1], position[0]]
        if img.ndim == 2:
            return abs(int(px) - int(color)) <= threshold
        return all(abs(int(px[i]) - int(color[i])) <= threshold for i in range(len(color)))

    def color_in_region(
        self,
        color: Sequence[int],
        region: Tuple[int, int, int, int],
        image=None,
        *,
        threshold: int = 0,
    ) -> bool:
        import numpy as np

        img = self._resolve_image(image)
        cut = img[region[1] : region[3], region[0] : region[2]]
        if cut.size == 0:
            return False
        target = np.asarray(color, dtype=np.int16)
        diff = np.abs(cut.astype(np.int16) - target)
        return bool(np.any(np.all(diff <= threshold, axis=2)))

    @staticmethod
    def center_of(location: Tuple[int, int], patch) -> Tuple[float, float]:
        patch_h, patch_w = patch.shape[:2]
        return location[0] + patch_w / 2.0, location[1] + patch_h / 2.0


class Automator:
    """All-in-one context manager combining an input backend, MouseMover, Typist and ScreenVision.

    backend: "auto" (kinputfilt, Interceptor, Interception), "kinput", "interceptor"
    (TitanCSA Interceptor / Interceptor-Keyboard-Mouse), or "interception"
    (Interception / Interception-V2 via interception.dll; see `dll_path`).
    """

    def __init__(
        self,
        *,
        backend: str = "auto",
        device_path: Optional[str] = None,
        dll_path: Optional[Union[str, Path]] = None,
        spread_px: float = 10.0,
        wpm: float = 110.0,
        typing_profile: Optional[TypingProfile] = None,
        typing_seed: Optional[int] = None,
        seed: Optional[int] = None,
        profile=None,
        radians_per_count: float = _ABCURVES_COMMON_SCALE,
        counts_per_pixel: float = 1.0,
        output_color: str = "BGR",
        prewarm: bool = True,
        model_dir: Optional[Union[str, Path]] = None,
    ):
        self.ctx = kinput.open_context(backend, device_path=device_path, dll_path=dll_path)
        try:
            self.ctx.auto_capture_devices(keyboard=True, mouse=True)
            self.mouse = MouseMover(
                self.ctx,
                spread_px=spread_px,
                seed=seed,
                profile=profile,
                radians_per_count=radians_per_count,
                counts_per_pixel=counts_per_pixel,
                prewarm=prewarm,
                model_dir=model_dir,
            )
            self.keyboard = Typist(self.ctx, profile=typing_profile, wpm=wpm, seed=typing_seed)
            self.vision = ScreenVision(output_color=output_color)
        except Exception:
            self.ctx.close()
            raise

    def close(self) -> None:
        self.ctx.close()

    def __enter__(self) -> "Automator":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def move_to(self, x: int, y: int, **kwargs) -> Tuple[int, int]:
        return self.mouse.move_to(x, y, **kwargs)

    def move_by(self, dx: float, dy: float, **kwargs) -> Tuple[int, int]:
        return self.mouse.move_by(dx, dy, **kwargs)

    def click(self, x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> None:
        self.mouse.click(x, y, **kwargs)

    def click_rect(self, rect: Rect, **kwargs) -> Tuple[int, int]:
        return self.mouse.click_rect(rect, **kwargs)

    def type_text(
        self,
        text: str,
        *,
        wpm: Optional[float] = None,
        errors: bool = True,
        layout: Optional[KeyboardLayout] = None,
    ) -> None:
        """Type text into the focused window with human timing (and corrected typos)."""
        self.keyboard.type_text(text, wpm=wpm, errors=errors, layout=layout)

    def press(self, key: Union[str, int, Tuple[int, bool]], *, hold_ms: Optional[float] = None) -> None:
        """Press one key: a name ("enter", "f5"), a character, a scancode or (scancode, e0)."""
        self.keyboard.press(key, hold_ms=hold_ms)

    def hotkey(self, *keys: Union[str, int, Tuple[int, bool]]) -> None:
        """Press a chord such as hotkey("ctrl", "shift", "esc")."""
        self.keyboard.hotkey(*keys)

    def find(self, patch, threshold: float = 0.95, **kwargs) -> Optional[Tuple[int, int]]:
        return self.vision.match_template(patch, threshold=threshold, **kwargs)

    def click_template(
        self,
        patch,
        *,
        threshold: float = 0.95,
        button: str = "left",
    ) -> bool:
        """Find `patch` on screen and click a centre-biased random point inside the match."""
        loc = self.vision.match_template(patch, threshold=threshold)
        if loc is None:
            return False
        patch_h, patch_w = patch.shape[:2]
        self.mouse.click_rect((loc[0], loc[1], loc[0] + patch_w, loc[1] + patch_h), button=button)
        return True
