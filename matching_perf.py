import argparse
from time import perf_counter

import cv2
import dxcam

from utils import grab_frame, matchTemplate_with_threshold


def main():
    parser = argparse.ArgumentParser(
        description="Benchmark grayscale frame capture + template matching."
    )
    parser.add_argument(
        "--patch",
        default="images/image2.png",
        help="Path to the template image to match (default: images/image2.png).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=50,
        help="Number of capture + match iterations.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.98,
        help="Similarity threshold between 0 and 1.",
    )
    args = parser.parse_args()

    patch = cv2.imread(args.patch, cv2.IMREAD_GRAYSCALE)
    if patch is None:
        raise FileNotFoundError(f"Could not load template image: {args.patch}")

    camera = dxcam.create(output_color="GRAY")

    t1_start = perf_counter()
    for _ in range(args.iterations):
        frame = grab_frame(camera)
        if matchTemplate_with_threshold(patch, frame, args.threshold):
            print("Match found")
    elapsed = perf_counter() - t1_start

    print(f"Elapsed time: {elapsed:.2f} seconds")
    print(f"Framerate: {args.iterations / elapsed:.2f} fps")


if __name__ == "__main__":
    main()
