from types import SimpleNamespace

import numpy as np
import pytest

import utils


def test_check_images_similar_handles_uint8_underflow():
    img1 = np.full((10, 10, 3), 10, dtype=np.uint8)
    img2 = np.full((10, 10, 3), 15, dtype=np.uint8)
    # 10 - 15 would underflow to 251 without safe absdiff
    assert utils.check_images_similar(img1, img2, threshold=5, percentage_similar=100)
    assert not utils.check_images_similar(
        img1, img2, threshold=4, percentage_similar=100
    )


def test_check_images_similar_shape_mismatch_raises():
    img1 = np.zeros((10, 10, 3), dtype=np.uint8)
    img2 = np.zeros((10, 12, 3), dtype=np.uint8)
    with pytest.raises(ValueError):
        utils.check_images_similar(img1, img2)


def test_check_pixel_color_handles_uint8_underflow():
    image = np.zeros((10, 10, 3), dtype=np.uint8)
    image[3, 4] = [10, 20, 30]  # (y=3, x=4)
    assert utils.check_pixel_color(image, (4, 3), (12, 22, 32), threshold=2)
    assert not utils.check_pixel_color(image, (4, 3), (13, 20, 30), threshold=2)


def test_check_pixel_grayscale_handles_uint8_underflow():
    image = np.zeros((10, 10), dtype=np.uint8)
    image[2, 5] = 10
    assert utils.check_pixel_grayscale(image, (5, 2), 14, threshold=4)
    assert not utils.check_pixel_grayscale(image, (5, 2), 15, threshold=4)


def test_color_present_in_region_handles_uint8_underflow_and_empty_region():
    image = np.zeros((20, 20, 3), dtype=np.uint8)
    image[10, 12] = [5, 10, 15]
    assert utils.color_present_in_region(image, (8, 12, 18), (10, 8, 15, 15), threshold=3)
    assert not utils.color_present_in_region(
        image, (8, 12, 18), (0, 0, 5, 5), threshold=2
    )
    assert not utils.color_present_in_region(
        image, (5, 10, 15), (5, 5, 5, 5), threshold=0
    )


def test_get_center_of_match_non_square_patch():
    # shape = (height=20, width=60)
    patch = np.zeros((20, 60, 3), dtype=np.uint8)
    cx, cy = utils.get_center_of_match((100, 200), patch)
    assert (cx, cy) == (130.0, 210.0)


def test_image_at_position_bounds_and_match():
    image = np.zeros((50, 80, 3), dtype=np.uint8)
    patch = np.full((10, 20, 3), 120, dtype=np.uint8)
    image[15:25, 30:50] = patch

    assert utils.image_at_position(image, patch, (30, 15), threshold=0)
    assert not utils.image_at_position(image, patch, (0, 0), threshold=0)
    assert not utils.image_at_position(image, patch, (70, 15), threshold=0)
    assert not utils.image_at_position(image, patch, (-1, 15), threshold=0)


def test_match_template_and_find_all_with_nms():
    rng = np.random.default_rng(42)
    image = rng.integers(0, 80, size=(120, 160, 3), dtype=np.uint8)
    # Non-square distinctive patch: height=16, width=28
    patch = rng.integers(120, 255, size=(16, 28, 3), dtype=np.uint8)

    image[10:26, 20:48] = patch
    image[70:86, 100:128] = patch

    assert utils.matchTemplate_with_threshold(patch, image, 0.99)
    matches = utils.findAllTemplate_with_threshold(patch, image, 0.95)
    assert sorted(matches) == [(20, 10), (100, 70)]


def test_match_template_validation():
    image = np.zeros((10, 10), dtype=np.uint8)
    patch = np.zeros((12, 10), dtype=np.uint8)

    with pytest.raises(ValueError):
        utils.matchTemplate_with_threshold(image, image, 1.5)
    with pytest.raises(ValueError):
        utils.matchTemplate_with_threshold(patch, image, 0.9)


def test_grab_frame_caches_and_retries():
    frame1 = np.ones((4, 4, 3), dtype=np.uint8)
    responses = iter([None, None, frame1, None])

    class FakeCamera:
        def grab(self):
            return next(responses)

    cam = FakeCamera()
    first = utils.grab_frame(cam, retries=5, retry_delay=0.0)
    assert np.array_equal(first, frame1)

    # Subsequent None returns cached frame immediately
    second = utils.grab_frame(cam, retries=0, retry_delay=0.0)
    assert np.array_equal(second, frame1)


def test_grab_frame_raises_when_never_ready():
    class EmptyCamera:
        def grab(self):
            return None

    with pytest.raises(RuntimeError):
        utils.grab_frame(EmptyCamera(), retries=2, retry_delay=0.0)


def test_mouse_moves_with_mock_interception(monkeypatch):
    moves = []
    fake_interception = SimpleNamespace(
        mouse_position=lambda: (0, 0),
        move_to=lambda x, y: moves.append((x, y)),
    )
    monkeypatch.setattr(utils, "interception", fake_interception)

    # Zero duration edge case should jump directly to target
    utils.smooth_move_to(100, 200, 0)
    assert moves == [(100, 200)]

    moves.clear()
    utils.smooth_move_to(50, 80, 20)
    assert moves[-1] == (50, 80)
    assert len(moves) >= 2

    moves.clear()
    utils.organic_move_to(60, 120, 20, delay_after=0.0)
    assert moves[-1] == (60, 120)
    assert len(moves) >= 2
