import argparse
import time

import cv2
import dxcam

from utils import check_images_similar, grab_frame, matchTemplate_with_threshold


def main():
    parser = argparse.ArgumentParser(
        description="Benchmark template matching vs direct pixel comparison."
    )
    parser.add_argument(
        "--patch",
        default="images/image.png",
        help="Path to the template image to match (default: images/image.png).",
    )
    parser.add_argument(
        "--template-runs",
        type=int,
        default=1000,
        help="Number of matchTemplate benchmark iterations.",
    )
    parser.add_argument(
        "--compare-runs",
        type=int,
        default=10000,
        help="Number of check_images_similar benchmark iterations.",
    )
    args = parser.parse_args()

    patch = cv2.imread(args.patch)
    if patch is None:
        raise FileNotFoundError(f"Could not load template image: {args.patch}")

    camera = dxcam.create(output_color="BGR")
    frame = grab_frame(camera)
    patch_h, patch_w = patch.shape[:2]
    cut_frame = frame[0:patch_h, 0:patch_w]

    match_found = matchTemplate_with_threshold(patch, cut_frame, 0.98, debug=True)
    print(f"matchTemplate_with_threshold: {match_found}")

    similar = check_images_similar(patch, cut_frame, 0, 90, debug=True)
    print(f"check_images_similar: {similar}")

    start_time = time.perf_counter()
    for _ in range(args.template_runs):
        matchTemplate_with_threshold(patch, frame, 0.98)
    elapsed = time.perf_counter() - start_time
    print(f"matchTemplate elapsed: {elapsed:.2f}s ({args.template_runs / elapsed:.2f} fps)")

    start_time = time.perf_counter()
    for _ in range(args.compare_runs):
        check_images_similar(patch, cut_frame, 0, 90)
    elapsed = time.perf_counter() - start_time
    print(f"check_images_similar elapsed: {elapsed:.2f}s ({args.compare_runs / elapsed:.2f} fps)")


if __name__ == "__main__":
    main()
