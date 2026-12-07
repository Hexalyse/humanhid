"""Stateful dxcam screen capture and OpenCV template/pixel matching utilities."""

from __future__ import annotations

import time
from typing import List, Optional, Sequence, Tuple, Union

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


