"""Prerecord a 256 ms hardware mouse profile for ABCurves ContinuousPipeline.

Usage:
    python scripts/record_profile.py --out mouse_profile.npz

Uses Windows Raw Input (WM_INPUT) by default — no Administrator privileges or
driver installation required. Pass --backend to record through a kernel driver instead.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Allow running directly as `python scripts/record_profile.py` from repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from humanhid import BACKENDS, open_context, record_mouse_profile, save_profile


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Record a 256 ms (1 kHz) hardware mouse profile for ABCurves."
    )
    parser.add_argument(
        "--out",
        default="mouse_profile.npz",
        help="Output .npz path (default: mouse_profile.npz).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=2.0,
        help="Seconds of continuous mouse movement to record after motion starts (default: 2.0).",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=15.0,
        help="Max seconds to wait for initial mouse movement (default: 15.0).",
    )
    parser.add_argument(
        "--backend",
        choices=BACKENDS,
        default=None,
        help="Capture via an input backend instead of Windows Raw Input (requires Admin).",
    )
    args = parser.parse_args()
    import numpy as np

    print(
        f"Move your mouse naturally (e.g. smooth sweeps / circles) for ~{args.duration:.1f}s.\n"
        f"Recording starts automatically on your first movement..."
    )

    if args.backend:
        with open_context(args.backend) as ctx:
            profile = record_mouse_profile(
                duration_s=args.duration,
                ctx=ctx,
                wait_for_motion_s=args.wait,
            )
    else:
        profile = record_mouse_profile(
            duration_s=args.duration,
            wait_for_motion_s=args.wait,
        )

    out_path = save_profile(args.out, profile)
    active = int(np.sum((profile[:, 0] != 0) | (profile[:, 1] != 0)))
    est_hz = round((active / 256.0) * 1000.0)
    total_dx = int(np.sum(profile[:, 0]))
    total_dy = int(np.sum(profile[:, 1]))

    print(f"\nSaved profile to {out_path.resolve()}")
    print(f"  Shape          : {profile.shape} ({profile.dtype})")
    print(f"  Active 1ms bins: {active}/256 (~{est_hz} Hz effective rate)")
    print(f"  Net delta      : dx={total_dx}, dy={total_dy}")
    print(f"\nUse with Automator:\n  from humanhid import Automator\n  with Automator(profile={str(out_path)!r}) as bot:")


if __name__ == "__main__":
    main()
