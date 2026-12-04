"""High-level input automation library combining kinput, ABCurves, and OpenCV/dxcam.

Provides:
- MouseMover: Humanized relative mouse movement powered by ABCurves
  (https://github.com/optima-manent/ABCurves) with 1 kHz Windows pacing.
- ScreenVision: Stateful dxcam screen capture and OpenCV template/pixel matching.
- Automator: Context-manager facade combining kinput.Context, MouseMover, and ScreenVision.
"""

from __future__ import annotations

import ctypes
import math
import random
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

import kinput

_winmm = ctypes.WinDLL("winmm")
_winmm.timeBeginPeriod.argtypes = [ctypes.c_uint]
_winmm.timeBeginPeriod.restype = ctypes.c_uint
_winmm.timeEndPeriod.argtypes = [ctypes.c_uint]
_winmm.timeEndPeriod.restype = ctypes.c_uint

# Default scale from ABCurves ContinuousPlanner (1 common angular count in radians)
_ABCURVES_COMMON_SCALE = 0.0003509487083280618


@contextmanager
def _high_res_timer(period_ms: int = 1):
    """Raise Windows multimedia timer resolution for accurate 1 kHz pacing."""
    _winmm.timeBeginPeriod(period_ms)
    try:
        yield
    finally:
        _winmm.timeEndPeriod(period_ms)


def _sleep_until(deadline: float) -> None:
    """Sleep until perf_counter() reaches deadline with sub-millisecond accuracy."""
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return
        if remaining > 0.002:
            time.sleep(remaining - 0.0015)
        # Short spin-wait for the final ~1.5 ms for crisp 1 kHz pacing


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
        ctx: kinput.Context,
        *,
        device: Optional[int] = None,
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
        self.tolerance_px = float(tolerance_px)
        self.max_duration_s = float(max_duration_s)

        abcurves = _import_abcurves()
        resolved_models = _resolve_abcurves_model_dir(abcurves, model_dir=model_dir)
        backend = _detect_kernel_backend(kernel_backend)
        self._uses_pipeline = profile is not None

        if self._uses_pipeline:
            import numpy as np

            profile_arr = np.asarray(profile, dtype=np.int32)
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
        tolerance_px: Optional[float] = None,
        max_duration_s: Optional[float] = None,
        settle_ms: int = 35,
        reconcile_every_ms: int = 32,
        finish_exact: bool = True,
    ) -> Tuple[int, int]:
        """Move cursor to screen coordinates (target_x, target_y) using relative reports only.

        Periodically reconciles the ABCurves target against live GetCursorPos() so the
        cursor lands accurately even if OS pointer speed/acceleration differs from 1:1.
        Returns the final cursor (x, y).
        """
        tol = self.tolerance_px if tolerance_px is None else float(tolerance_px)
        max_dur = self.max_duration_s if max_duration_s is None else float(max_duration_s)
        max_ticks = max(1, int(max_dur * 1000))

        cur_x, cur_y = kinput.mouse_position()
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
        hold_range: Tuple[float, float] = (0.03, 0.075),
        pre_delay: Tuple[float, float] = (0.01, 0.035),
        post_delay: Tuple[float, float] = (0.0, 0.0),
    ) -> None:
        """Move with ABCurves (if x, y given) and click with randomized hold duration."""
        if x is not None and y is not None:
            self.move_to(x, y)
            if pre_delay[1] > 0:
                time.sleep(random.uniform(*pre_delay))

        hold_s = random.uniform(*hold_range)
        self.ctx.click(button=button, hold_s=hold_s, device=self.device)
        if post_delay[1] > 0:
            time.sleep(random.uniform(*post_delay))

    @staticmethod
    def record_profile(
        ctx: kinput.Context,
        samples: int = 256,
        timeout_s: float = 30.0,
    ):
        """Record `samples` (default 256) real relative mouse reports for ABCurves ContinuousPipeline.

        All intercepted mouse events are immediately forwarded so normal mouse control continues.
        Returns a numpy int32 array of shape (samples, 2) in Y-up canonical counts.
        """
        import numpy as np

        reports = np.zeros((samples, 2), dtype=np.int32)
        count = 0
        deadline = time.monotonic() + timeout_s

        ctx.set_filter(kinput.is_mouse, kinput.FilterMouseState.MOVE)
        try:
            while count < samples and time.monotonic() < deadline:
                rem_ms = max(10, int((deadline - time.monotonic()) * 1000))
                res = ctx.wait_receive(timeout_ms=rem_ms)
                if res is None:
                    continue
                dev_id, stroke = res
                ctx.send(dev_id, stroke)
                if isinstance(stroke, kinput.MouseStroke) and not (
                    stroke.flags & kinput.MouseFlag.MOVE_ABSOLUTE
                ):
                    reports[count, 0] = int(stroke.x)
                    reports[count, 1] = -int(stroke.y)  # Convert Windows Y-down to Y-up
                    count += 1
        finally:
            ctx.set_filter(kinput.is_mouse, kinput.FilterMouseState.NONE)

        if count < samples:
            raise TimeoutError(f"Only captured {count}/{samples} mouse reports within {timeout_s}s.")
        return reports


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
    """All-in-one context manager combining kinput.Context, MouseMover, and ScreenVision."""

    def __init__(
        self,
        *,
        seed: Optional[int] = None,
        profile=None,
        radians_per_count: float = _ABCURVES_COMMON_SCALE,
        counts_per_pixel: float = 1.0,
        output_color: str = "BGR",
        prewarm: bool = True,
        model_dir: Optional[Union[str, Path]] = None,
    ):
        self.ctx = kinput.Context()
        self.ctx.auto_capture_devices(keyboard=True, mouse=True)
        self.mouse = MouseMover(
            self.ctx,
            seed=seed,
            profile=profile,
            radians_per_count=radians_per_count,
            counts_per_pixel=counts_per_pixel,
            prewarm=prewarm,
            model_dir=model_dir,
        )
        self.vision = ScreenVision(output_color=output_color)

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

    def press(self, scancode: int, extended: bool = False, hold_s: float = 0.03) -> None:
        self.ctx.press(scancode, extended=extended, hold_s=hold_s)

    def find(self, patch, threshold: float = 0.95, **kwargs) -> Optional[Tuple[int, int]]:
        return self.vision.match_template(patch, threshold=threshold, **kwargs)

    def click_template(
        self,
        patch,
        *,
        threshold: float = 0.95,
        button: str = "left",
        jitter_px: int = 0,
    ) -> bool:
        loc = self.vision.match_template(patch, threshold=threshold)
        if loc is None:
            return False
        cx, cy = self.vision.center_of(loc, patch)
        if jitter_px > 0:
            cx += random.randint(-jitter_px, jitter_px)
            cy += random.randint(-jitter_px, jitter_px)
        self.mouse.click(int(round(cx)), int(round(cy)), button=button)
        return True
