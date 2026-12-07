"""Validate the humanhid.keyboard typing model against the 136M-keystrokes fast-typist statistics.

Plans many sentences (nothing is sent to any driver), checks that replaying each event
stream produces exactly the requested text, and prints timing statistics next to the
reference values from Dhakal et al., CHI 2018 (fast typists, Table 3).

Usage:
    python scripts/typing_stats.py [--wpm 110] [--runs 300] [--seed 1]
"""

from __future__ import annotations

import argparse
import math
import random
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from humanhid import keyboard as ht  # noqa: E402

CORPUS = [
    "The quick brown fox jumps over the lazy dog.",
    "Please send me the report by Friday, if you can.",
    "I think we should meet at the office tomorrow morning.",
    "All of the tests passed, so the build is ready to ship.",
    "She said that the weather would be better next week.",
    "Let me know when you have time to look at this issue.",
    "We moved the meeting to Tuesday at three in the afternoon.",
    "Thanks for the quick reply! I will update the document.",
    "My flight lands at 7:45, so I should be home by nine.",
    "Could you check whether the server is still running?",
    "The committee will announce the results on Monday.",
    "Good luck with the presentation, you will do great.",
]

REFERENCE = {  # 136M keystrokes, fast typists (>78 WPM): mean (SD across typists)
    "IKI mean (ms)": "121.7 (11.96)",
    "hold mean (ms)": "104.5 (17.4)",
    "rollover ratio (%)": "49.9 (14.0); majority 40-70",
    "rollover overlap mean (ms)": "~30, up to 100",
    "alternation IKI (ms)": "108.6",
    "right-hand IKI (ms)": "117.2",
    "left-hand IKI (ms)": "124.4",
    "repetition IKI (ms)": "144.8",
    "backspace share (%)": "3.4 (2.05)",
    "KSPC": "1.10 (0.05)",
}


def classify(a: int, b: int) -> str:
    ga, gb = ht.GEOMETRY.get(a), ht.GEOMETRY.get(b)
    if ga is None or gb is None or 4 in (ga.row, gb.row) or 0 in (ga.row, gb.row):
        return ""
    if a == b:
        return "repeat"
    if ga.hand != gb.hand:
        return "alt"
    return "left" if ga.hand == "L" else "right"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--wpm", type=float, default=110.0)
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    layout = ht.KeyboardLayout()
    rng = random.Random(args.seed)
    mods = {k[0] for k in ht._MODIFIER_KEYS}

    wpms, ikis, holds, overlaps = [], [], [], []
    by_class = {"alt": [], "left": [], "right": [], "repeat": []}
    roll_hits = roll_total = n_bs = n_strokes = n_chars = 0
    mismatches = 0

    for run in range(args.runs):
        text = rng.choice(CORPUS)
        toks = layout.tokens_for(text)
        lookup = {(t.scancode, t.e0, t.shift): t.char for t in toks}
        planner = ht.TypingPlanner(ht.TypingProfile(wpm=args.wpm), seed=args.seed * 100003 + run)
        events = planner.plan_tokens(toks, layout=layout)

        if ht.replay_text(events, lookup) != text:
            mismatches += 1
            print(f"MISMATCH seed={planner.seed}: {ht.replay_text(events, lookup)!r}")

        downs = [e for e in events if not e.up and e.scancode not in mods]
        n_strokes += len(downs)
        n_chars += len(text)
        n_bs += sum(1 for e in downs if e.scancode == ht.SC_BACKSPACE)
        span = downs[-1].t_ms - downs[0].t_ms
        wpms.append((len(text) - 1) / 5.0 / (span / 60000.0))

        # Pair each key-down with its key-up (non-modifier keys only)
        open_at = {}
        intervals = []
        for e in events:
            if e.scancode in mods:
                continue
            k = (e.scancode, e.e0)
            if not e.up:
                open_at[k] = (e.t_ms, e.scancode)
            elif k in open_at:
                d, sc = open_at.pop(k)
                intervals.append((d, e.t_ms, sc))
        intervals.sort()
        holds.extend(u - d for d, u, _ in intervals)
        for (d0, u0, sc0), (d1, _u1, sc1) in zip(intervals, intervals[1:]):
            iki = d1 - d0
            ikis.append(iki)
            roll_total += 1
            if u0 > d1:  # previous key still held when the next one goes down
                roll_hits += 1
                overlaps.append(u0 - d1)
            cls = classify(sc0, sc1)
            if cls and iki < 1000:
                by_class[cls].append(iki)

    def fmt(xs):
        return f"{st.mean(xs):7.1f} (sd {st.pstdev(xs):5.1f}, median {st.median(xs):6.1f})" if xs else "n/a"

    print(f"\nRuns: {args.runs}  target WPM: {args.wpm}  layout HKL: 0x{(layout.hkl or 0) & 0xFFFFFFFF:08x}")
    print(f"Text reproduced exactly: {args.runs - mismatches}/{args.runs}\n")
    rows = [
        ("WPM (first to last keypress)", fmt(wpms), f"target {args.wpm}"),
        ("IKI mean (ms)", fmt(ikis), REFERENCE["IKI mean (ms)"]),
        ("hold mean (ms)", fmt(holds), REFERENCE["hold mean (ms)"]),
        ("rollover ratio (%)", f"{100.0 * roll_hits / max(1, roll_total):7.1f}", REFERENCE["rollover ratio (%)"]),
        ("rollover overlap mean (ms)", fmt(overlaps) + f" max {max(overlaps, default=0):.0f}",
         REFERENCE["rollover overlap mean (ms)"]),
        ("alternation IKI (ms)", fmt(by_class["alt"]), REFERENCE["alternation IKI (ms)"]),
        ("right-hand IKI (ms)", fmt(by_class["right"]), REFERENCE["right-hand IKI (ms)"]),
        ("left-hand IKI (ms)", fmt(by_class["left"]), REFERENCE["left-hand IKI (ms)"]),
        ("repetition IKI (ms)", fmt(by_class["repeat"]), REFERENCE["repetition IKI (ms)"]),
        ("backspace share (%)", f"{100.0 * n_bs / max(1, n_strokes):7.2f}", REFERENCE["backspace share (%)"]),
        ("KSPC (non-modifier keys)", f"{n_strokes / max(1, n_chars):7.3f}", REFERENCE["KSPC"]),
    ]
    w = max(len(r[0]) for r in rows)
    print(f"{'measure':<{w}}  {'model':<45}  136M fast typists")
    for name, model, ref in rows:
        print(f"{name:<{w}}  {model:<45}  {ref}")
    if mismatches:
        sys.exit(1)


if __name__ == "__main__":
    main()
