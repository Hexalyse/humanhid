import math
import random
import time
import weakref

import cv2
import numpy as np

import kinput

_last_frames = weakref.WeakKeyDictionary()
_default_ctx = None


def _get_context(ctx=None):
    global _default_ctx
    if ctx is not None:
        return ctx
    if _default_ctx is None:
        _default_ctx = kinput.Context()
        _default_ctx.auto_capture_devices(keyboard=True, mouse=True)
    return _default_ctx


def grab_frame(camera, retries=50, retry_delay=0.005):
    """Grab the latest frame from a dxcam camera, falling back to the last frame.

    Retries briefly if no initial frame has been captured yet.
    """
    frame = camera.grab()
    if frame is not None:
        _last_frames[camera] = frame
        return frame

    cached = _last_frames.get(camera)
    if cached is not None:
        return cached

    for _ in range(retries):
        time.sleep(retry_delay)
        frame = camera.grab()
        if frame is not None:
            _last_frames[camera] = frame
            return frame

    raise RuntimeError("Failed to grab an initial frame from camera.")


def smooth_move_to(target_x, target_y, duration_ms, ctx=None):
    input_ctx = _get_context(ctx)
    target_x_int = int(round(target_x))
    target_y_int = int(round(target_y))
    duration_s = duration_ms / 1000.0
    if duration_s <= 0:
        input_ctx.move_to(target_x_int, target_y_int)
        return

    start_x, start_y = kinput.mouse_position()
    distance_x = target_x - start_x
    distance_y = target_y - start_y

    start_time = time.perf_counter()
    while True:
        elapsed = time.perf_counter() - start_time
        if elapsed >= duration_s:
            break

        progress = elapsed / duration_s
        # Ease-in / ease-out curve
        eased = progress - math.sin(2 * math.pi * progress) / (2 * math.pi)

        current_x = start_x + distance_x * eased
        current_y = start_y + distance_y * eased
        input_ctx.move_to(int(round(current_x)), int(round(current_y)))

        remaining = duration_s - (time.perf_counter() - start_time)
        if remaining > 0:
            time.sleep(min(0.005, remaining))

    input_ctx.move_to(target_x_int, target_y_int)


def organic_move_to(target_x, target_y, duration_ms, delay_after=0.0, ctx=None):
    input_ctx = _get_context(ctx)
    target_x_int = int(round(target_x))
    target_y_int = int(round(target_y))
    duration_s = duration_ms / 1000.0
    if duration_s <= 0:
        input_ctx.move_to(target_x_int, target_y_int)
        if delay_after > 0:
            time.sleep(delay_after)
        return

    start_x, start_y = kinput.mouse_position()
    distance_x = abs(target_x - start_x)
    distance_y = abs(target_y - start_y)

    # Control point for quadratic Bezier curve with random deviation
    dev_x = int(round(distance_x / 7))
    dev_y = int(round(distance_y / 7))
    mid_x = (start_x + target_x) / 2 + random.randint(-dev_x, dev_x)
    mid_y = (start_y + target_y) / 2 + random.randint(-dev_y, dev_y)

    # Add horizontal deviation if the movement is mostly vertical
    if distance_x <= distance_y / 4:
        extra_x = int(round(distance_y / 7))
        mid_x += random.randint(-extra_x, extra_x)

    start_time = time.perf_counter()
    while True:
        elapsed = time.perf_counter() - start_time
        if elapsed >= duration_s:
            break

        progress = elapsed / duration_s
        eased = progress - math.sin(2 * math.pi * progress) / (2 * math.pi)
        one_minus_t = 1 - eased

        current_x = (
            one_minus_t * one_minus_t * start_x
            + 2 * one_minus_t * eased * mid_x
            + eased * eased * target_x
        )
        current_y = (
            one_minus_t * one_minus_t * start_y
            + 2 * one_minus_t * eased * mid_y
            + eased * eased * target_y
        )

        input_ctx.move_to(int(round(current_x)), int(round(current_y)))

        remaining = duration_s - (time.perf_counter() - start_time)
        if remaining > 0:
            time.sleep(min(0.005, remaining))

    input_ctx.move_to(target_x_int, target_y_int)
    if delay_after > 0:
        time.sleep(delay_after)


def _validate_template_inputs(patch, image, similarity_threshold):
    if not (0 <= similarity_threshold <= 1):
        raise ValueError("The similarity threshold must be between 0 and 1.")
    if patch is None or image is None:
        raise ValueError("Both patch and image must be valid arrays.")
    patch_h, patch_w = patch.shape[:2]
    img_h, img_w = image.shape[:2]
    if patch_h > img_h or patch_w > img_w:
        raise ValueError(
            f"Patch size ({patch_w}x{patch_h}) exceeds image size ({img_w}x{img_h})."
        )
    return patch_h, patch_w


def _draw_matches(image, locations, patch_w, patch_h, window_name="Matched Image"):
    display = image.copy()
    color = (0, 255, 0) if display.ndim == 3 else 255
    for top_left in locations:
        bottom_right = (top_left[0] + patch_w, top_left[1] + patch_h)
        cv2.rectangle(display, top_left, bottom_right, color, 2)
    cv2.imshow(window_name, display)
    cv2.waitKey(0)
    cv2.destroyWindow(window_name)


def matchTemplate_with_threshold(
    patch,
    image,
    similarity_threshold,
    debug=False,
    showMatched=False,
    method=cv2.TM_CCOEFF_NORMED,
):
    patch_h, patch_w = _validate_template_inputs(patch, image, similarity_threshold)

    result = cv2.matchTemplate(image, patch, method)
    _, max_val, _, max_loc = cv2.minMaxLoc(result)
    if debug:
        print(f"Max similarity: {max_val}")
    if showMatched:
        _draw_matches(image, [max_loc], patch_w, patch_h)

    return bool(max_val >= similarity_threshold)


def findAllTemplate_with_threshold(
    patch,
    image,
    similarity_threshold,
    debug=False,
    showMatched=False,
    method=cv2.TM_CCOEFF_NORMED,
    min_distance=None,
):
    patch_h, patch_w = _validate_template_inputs(patch, image, similarity_threshold)

    result = cv2.matchTemplate(image, patch, method)
    ys, xs = np.where(result >= similarity_threshold)
    if ys.size == 0:
        if debug:
            print("Matches: []")
        return []

    # Greedy non-maximum suppression so each visual match returns a single point
    scores = result[ys, xs]
    order = np.argsort(scores)[::-1]
    min_dx = min_distance if min_distance is not None else max(1, patch_w // 2)
    min_dy = min_distance if min_distance is not None else max(1, patch_h // 2)

    locations = []
    for idx in order:
        x = int(xs[idx])
        y = int(ys[idx])
        if all(
            abs(x - kx) >= min_dx or abs(y - ky) >= min_dy for kx, ky in locations
        ):
            locations.append((x, y))

    if debug:
        print(f"Matches: {locations}")
    if showMatched:
        _draw_matches(image, locations, patch_w, patch_h)

    return locations


def image_at_position(image, patch, position, threshold=0, percentage_similar=100):
    x, y = position
    patch_h, patch_w = patch.shape[:2]
    img_h, img_w = image.shape[:2]
    if x < 0 or y < 0 or x + patch_w > img_w or y + patch_h > img_h:
        return False

    cut_frame = image[y : y + patch_h, x : x + patch_w]
    return check_images_similar(cut_frame, patch, threshold, percentage_similar)


# Faster than calling matchTemplate_with_threshold on two images of the same size
def check_images_similar(
    image1, image2, threshold=0, percentage_similar=100, debug=False
):
    if image1.shape != image2.shape:
        raise ValueError(
            f"Image shapes must match: got {image1.shape} and {image2.shape}."
        )
    if image1.size == 0:
        return False

    differences = cv2.absdiff(image1, image2)
    similar_pixels = differences <= threshold

    total_pixels = similar_pixels.size
    similar_count = int(np.sum(similar_pixels))
    similar_percentage = (similar_count / total_pixels) * 100

    if debug:
        print(f"Similarity: {similar_percentage:.2f}%")

    return bool(similar_percentage >= percentage_similar)


def check_pixel_color(image, position, color, threshold=0):
    pixel_color = image[position[1], position[0]]
    return all(abs(int(pixel_color[i]) - int(color[i])) <= threshold for i in range(3))


def check_pixel_grayscale(image, position, color, threshold=0):
    pixel_color = image[position[1], position[0]]
    return abs(int(pixel_color) - int(color)) <= threshold


def color_present_in_region(image, color, region, threshold=0):
    cut_frame = image[region[1] : region[3], region[0] : region[2]]
    if cut_frame.size == 0:
        return False
    target = np.asarray(color, dtype=np.int16)
    diff = np.abs(cut_frame.astype(np.int16) - target)
    return bool(np.any(np.all(diff <= threshold, axis=2)))


def get_center_of_match(location, patch):
    patch_h, patch_w = patch.shape[:2]
    return location[0] + patch_w / 2, location[1] + patch_h / 2
