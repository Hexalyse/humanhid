"""Human-like keyboard typing for humanhid backends.

The timing model is calibrated on the fast-typist group (>78 WPM, mean 89.6 WPM)
of Dhakal et al., "Observations on Typing from 136 Million Keystrokes", CHI 2018
(https://userinterfaces.aalto.fi/136Mkeystrokes/), Table 3 and the Results section:

- Inter-key interval (IKI): right-skewed, ~120 ms mean for fast typists. Modelled per
  keystroke as a shifted log-normal whose median depends on the bigram:
  hand alternation 108.6 ms, right hand 117.2 ms, left hand 124.4 ms, letter
  repetition 144.8 ms (repetitions are *slower* than other bigrams for fast typists),
  plus a word-initiation slowdown after Space.
- Keypress (hold) duration: 104.5 ms mean (SD 17.4) for fast typists, nearly speed
  independent. Sampled independently of the IKI, so rollover (next key pressed
  before the previous one is released) emerges on its own: fast typists roll over
  on 40-70 % of keystrokes with ~30 ms mean overlap (up to ~100 ms).
- Errors for fast typists: substitutions 0.84 %, omissions 0.49 %, insertions 0.50 %;
  backspace makes up 3.4 % of keystrokes. All errors are corrected with Backspace
  so the final text is always exactly what was requested.

Detection research (QUACK, arXiv 2604.15845; BeCAPTCHA-Type, arXiv 2207.13394) finds
that timings drawn independently per key are easy to classify, while timing that
depends on the key pair is much harder. Hence the per-bigram structure, a persistent
per-persona "fingerprint" on every bigram, and a slow pace drift instead of i.i.d.
noise.

Characters are mapped to physical scancodes through the *active Windows keyboard
layout* (VkKeyScanEx / MapVirtualKeyEx), so QWERTY, AZERTY, QWERTZ, AltGr characters
etc. all work. Hand/finger/neighbour geometry is defined on scancodes (physical key
positions), so typos hit physically adjacent keys on any layout.
"""

from __future__ import annotations

import ctypes
import math
import random
import time
from ctypes import wintypes
from dataclasses import dataclass, replace
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, Union

from humanhid.types import BaseContext, high_res_timer, sleep_until

# ---------------------------------------------------------------------------
# Physical keyboard geometry (PC/AT scancode set 1, ANSI/ISO main block)
# ---------------------------------------------------------------------------

SC_BACKSPACE = 0x0E
SC_TAB = 0x0F
SC_ENTER = 0x1C
SC_LCTRL = 0x1D
SC_LSHIFT = 0x2A
SC_RSHIFT = 0x36
SC_LALT = 0x38  # with E0 = right Alt / AltGr
SC_SPACE = 0x39


@dataclass(frozen=True)
class KeyGeom:
    row: int  # 0 = number row, 1 = top letters, 2 = home row, 3 = bottom row, 4 = space
    x: float  # horizontal key centre in key widths
    hand: str  # "L", "R" or "T" (thumb)
    finger: int  # 0 thumb, 1 index, 2 middle, 3 ring, 4 pinky


_ROWS = (
    (0, 0.0, (0x29, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D)),
    (1, 1.5, (0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x2B)),
    (2, 1.75, (0x1E, 0x1F, 0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28)),
    (3, 1.25, (0x56, 0x2C, 0x2D, 0x2E, 0x2F, 0x30, 0x31, 0x32, 0x33, 0x34, 0x35)),
)

# Standard touch-typing finger assignment.
_FINGERS = {
    ("L", 4): (0x29, 0x02, 0x10, 0x1E, 0x56, 0x2C, SC_TAB, 0x3A, SC_LSHIFT, SC_LCTRL),
    ("L", 3): (0x03, 0x11, 0x1F, 0x2D),
    ("L", 2): (0x04, 0x12, 0x20, 0x2E),
    ("L", 1): (0x05, 0x06, 0x13, 0x14, 0x21, 0x22, 0x2F, 0x30),
    ("R", 1): (0x07, 0x08, 0x15, 0x16, 0x23, 0x24, 0x31, 0x32),
    ("R", 2): (0x09, 0x17, 0x25, 0x33),
    ("R", 3): (0x0A, 0x18, 0x26, 0x34),
    ("R", 4): (0x0B, 0x0C, 0x0D, 0x19, 0x1A, 0x1B, 0x2B, 0x27, 0x28, 0x35,
               SC_ENTER, SC_BACKSPACE, SC_RSHIFT),
    ("T", 0): (SC_SPACE,),
}

GEOMETRY: Dict[int, KeyGeom] = {}
_hand_finger = {sc: hf for hf, codes in _FINGERS.items() for sc in codes}
for _row, _x0, _codes in _ROWS:
    for _i, _sc in enumerate(_codes):
        _h, _f = _hand_finger[_sc]
        GEOMETRY[_sc] = KeyGeom(_row, _x0 + _i, _h, _f)
GEOMETRY[SC_SPACE] = KeyGeom(4, 6.5, "T", 0)
GEOMETRY[SC_TAB] = KeyGeom(1, 0.25, "L", 4)
GEOMETRY[SC_ENTER] = KeyGeom(2, 13.0, "R", 4)
GEOMETRY[SC_BACKSPACE] = KeyGeom(0, 13.5, "R", 4)
GEOMETRY[SC_LSHIFT] = KeyGeom(3, 0.0, "L", 4)
GEOMETRY[SC_RSHIFT] = KeyGeom(3, 12.5, "R", 4)


def physical_neighbors(scancode: int) -> List[Tuple[int, float]]:
    """Return [(neighbour_scancode, weight)] for typo simulation (same row weighs more)."""
    g = GEOMETRY.get(scancode)
    if g is None or g.row > 3:
        return []
    out = []
    for sc, o in GEOMETRY.items():
        if sc == scancode or o.row > 3 or sc in (SC_TAB, SC_ENTER, SC_BACKSPACE, SC_LSHIFT, SC_RSHIFT):
            continue
        if o.row == g.row and abs(o.x - g.x) <= 1.01:
            out.append((sc, 2.0))
        elif abs(o.row - g.row) == 1 and abs(o.x - g.x) <= 0.76:
            out.append((sc, 1.0))
    return out


# ---------------------------------------------------------------------------
# Key tokens and keyboard layout resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeyToken:
    """One physical keypress plus the modifiers that must be held for it."""

    scancode: int
    e0: bool = False
    shift: bool = False
    ctrl: bool = False
    alt: bool = False
    char: Optional[str] = None

    @property
    def key(self) -> Tuple[int, bool]:
        return self.scancode, self.e0

    @property
    def ident(self) -> Tuple[int, bool, bool, bool, bool]:
        return self.scancode, self.e0, self.shift, self.ctrl, self.alt


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_HKL = ctypes.c_void_p
_user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, _HKL]
_user32.VkKeyScanExW.restype = ctypes.c_short
_user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, _HKL]
_user32.MapVirtualKeyExW.restype = wintypes.UINT
_user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
_user32.GetKeyboardLayout.restype = _HKL
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetKeyState.argtypes = [ctypes.c_int]
_user32.GetKeyState.restype = ctypes.c_short
_user32.ToUnicodeEx.argtypes = [
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte),
    wintypes.LPWSTR, ctypes.c_int, wintypes.UINT, _HKL,
]
_user32.ToUnicodeEx.restype = ctypes.c_int

_MAPVK_VSC_TO_VK = 1
_MAPVK_VK_TO_CHAR = 2
_MAPVK_VK_TO_VSC_EX = 4
_VK_SHIFT, _VK_CONTROL, _VK_MENU, _VK_CAPITAL = 0x10, 0x11, 0x12, 0x14
_VK_RETURN, _VK_TAB = 0x0D, 0x09


class KeyboardLayout:
    """Maps characters to physical keys using a Windows keyboard layout (HKL)."""

    def __init__(self, hkl: Optional[int] = None):
        self.hkl = hkl if hkl is not None else _user32.GetKeyboardLayout(0)
        self._cache: Dict[str, KeyToken] = {}
        self._plain: Dict[int, bool] = {}

    @classmethod
    def foreground(cls) -> "KeyboardLayout":
        """Layout of the window that currently has keyboard focus (falls back to this thread's)."""
        hwnd = _user32.GetForegroundWindow()
        tid = _user32.GetWindowThreadProcessId(hwnd, None) if hwnd else 0
        return cls(_user32.GetKeyboardLayout(tid))

    def _to_unicode(self, vk: int, sc: int, shift: bool, ctrl: bool, alt: bool, caps: bool) -> str:
        state = (ctypes.c_ubyte * 256)()
        if shift:
            state[_VK_SHIFT] = 0x80
        if ctrl:
            state[_VK_CONTROL] = 0x80
        if alt:
            state[_VK_MENU] = 0x80
        if caps:
            state[_VK_CAPITAL] = 0x01
        buf = ctypes.create_unicode_buffer(8)
        # flags bit 2: do not change keyboard state (no dead-key side effects), Win10 1607+
        n = _user32.ToUnicodeEx(vk, sc, state, buf, 8, 0x4, self.hkl)
        return buf.value[:n] if n > 0 else ""

    def token_for(self, ch: str) -> KeyToken:
        if ch in self._cache:
            return self._cache[ch]
        if ch == "\n":
            vk, mods = _VK_RETURN, 0
        elif ch == "\t":
            vk, mods = _VK_TAB, 0
        else:
            if len(ch) != 1 or ord(ch) > 0xFFFF:
                raise ValueError(f"Character {ch!r} cannot be typed on the active keyboard layout.")
            res = _user32.VkKeyScanExW(ch, self.hkl)
            if res == -1:
                raise ValueError(f"Character {ch!r} cannot be typed on the active keyboard layout.")
            vk, mods = res & 0xFF, (res >> 8) & 0xFF
            if mods & ~0x07:
                raise ValueError(f"Character {ch!r} needs unsupported modifiers (0x{mods:02x}).")
        sc_ex = _user32.MapVirtualKeyExW(vk, _MAPVK_VK_TO_VSC_EX, self.hkl)
        if sc_ex == 0:
            raise ValueError(f"No scancode for character {ch!r} (vk 0x{vk:02x}).")
        scancode, e0 = sc_ex & 0xFF, (sc_ex >> 8) == 0xE0
        shift, ctrl, alt = bool(mods & 1), bool(mods & 2), bool(mods & 4)

        # Caps Lock inverts Shift for some keys; verify with ToUnicodeEx and flip if needed.
        caps = bool(_user32.GetKeyState(_VK_CAPITAL) & 1)
        if caps and ch not in "\n\t":
            if self._to_unicode(vk, scancode, shift, ctrl, alt, True) != ch and \
                    self._to_unicode(vk, scancode, not shift, ctrl, alt, True) == ch:
                shift = not shift

        tok = KeyToken(scancode, e0, shift, ctrl, alt, ch)
        self._cache[ch] = tok
        return tok

    def tokens_for(self, text: str) -> List[KeyToken]:
        return [self.token_for(ch) for ch in text.replace("\r\n", "\n").replace("\r", "\n")]

    def is_plain_char_key(self, scancode: int) -> bool:
        """True if the key types a normal (non-dead) character unshifted: safe as a typo."""
        if scancode not in self._plain:
            vk = _user32.MapVirtualKeyExW(scancode, _MAPVK_VSC_TO_VK, self.hkl)
            ch = _user32.MapVirtualKeyExW(vk, _MAPVK_VK_TO_CHAR, self.hkl) if vk else 0
            self._plain[scancode] = bool(ch) and not (ch & 0x80000000) and ch >= 0x20
        return self._plain[scancode]


# Named keys for press()/hotkey(): name -> (scancode, e0)
KEY_NAMES: Dict[str, Tuple[int, bool]] = {
    "esc": (0x01, False), "escape": (0x01, False),
    "backspace": (SC_BACKSPACE, False), "tab": (SC_TAB, False),
    "enter": (SC_ENTER, False), "return": (SC_ENTER, False), "space": (SC_SPACE, False),
    "ctrl": (SC_LCTRL, False), "lctrl": (SC_LCTRL, False), "rctrl": (SC_LCTRL, True),
    "shift": (SC_LSHIFT, False), "lshift": (SC_LSHIFT, False), "rshift": (SC_RSHIFT, False),
    "alt": (SC_LALT, False), "lalt": (SC_LALT, False), "ralt": (SC_LALT, True), "altgr": (SC_LALT, True),
    "win": (0x5B, True), "lwin": (0x5B, True), "rwin": (0x5C, True), "menu": (0x5D, True),
    "capslock": (0x3A, False), "numlock": (0x45, False), "scrolllock": (0x46, False),
    "insert": (0x52, True), "delete": (0x53, True), "del": (0x53, True),
    "home": (0x47, True), "end": (0x4F, True), "pageup": (0x49, True), "pagedown": (0x51, True),
    "up": (0x48, True), "down": (0x50, True), "left": (0x4B, True), "right": (0x4D, True),
    "printscreen": (0x37, True),
    **{f"f{i}": (0x3A + i, False) for i in range(1, 11)},
    "f11": (0x57, False), "f12": (0x58, False),
}

_MODIFIER_KEYS = {(SC_LCTRL, False), (SC_LCTRL, True), (SC_LSHIFT, False), (SC_RSHIFT, False),
                  (SC_LALT, False), (SC_LALT, True), (0x5B, True), (0x5C, True)}


def resolve_key(key: Union[str, int, Tuple[int, bool]], layout: Optional[KeyboardLayout] = None) -> Tuple[int, bool]:
    """Resolve a key name ("enter", "ctrl", "f5"), a single character, a scancode or (scancode, e0)."""
    if isinstance(key, tuple):
        return int(key[0]), bool(key[1])
    if isinstance(key, int):
        return key, False
    name = key.lower()
    if name in KEY_NAMES:
        return KEY_NAMES[name]
    if len(key) == 1:
        tok = (layout or KeyboardLayout.foreground()).token_for(key.lower() if key.isalpha() else key)
        return tok.key
    raise ValueError(f"Unknown key {key!r}")


# ---------------------------------------------------------------------------
# Timing profile
# ---------------------------------------------------------------------------


@dataclass
class TypingProfile:
    """Parameters of the typing model. Defaults: a fast (~110 WPM) touch typist."""

    wpm: float = 110.0
    wpm_jitter: float = 0.04  # per-call relative SD of the realised speed

    # Inter-key interval: floor + (median - floor) * LogNormal(0, iki_sigma)
    iki_floor_ms: float = 30.0
    iki_sigma: float = 0.30

    # Bigram multipliers relative to hand alternation (136M keystrokes, fast typists)
    mult_alternate: float = 1.00  # 108.6 ms
    mult_same_hand_left: float = 1.145  # 124.4 ms
    mult_same_hand_right: float = 1.08  # 117.2 ms
    mult_repeat: float = 1.33  # 144.8 ms
    mult_same_finger: float = 1.40  # same finger, different key (row jump)
    mult_to_space: float = 0.95
    mult_from_space: float = 1.30  # word-initiation effect
    mult_shifted: float = 1.25  # extra coordination before a key that needs Shift/AltGr
    mult_after_shifted: float = 1.10
    mult_digit: float = 1.20
    mult_symbol: float = 1.25
    row_reach: Tuple[float, float, float, float, float] = (1.28, 1.04, 1.0, 1.06, 1.0)
    bigram_idiosyncrasy: float = 0.08  # SD (log) of the persistent per-persona bigram offsets

    # Hold duration: LogNormal(median, sigma); 136M fast typists: mean 104.5 ms, SD 17.4
    hold_median_ms: float = 100.0
    hold_sigma: float = 0.19
    hold_min_ms: float = 40.0
    hold_max_ms: float = 175.0

    # Slow drift of the pace (log-space Ornstein-Uhlenbeck, per keystroke)
    pace_reversion: float = 0.05
    pace_volatility: float = 0.03

    # Pauses before the first key of a word: (probability, median ms, log sigma)
    sentence_pause: Tuple[float, float, float] = (0.65, 260.0, 0.5)
    clause_pause: Tuple[float, float, float] = (0.25, 120.0, 0.45)
    word_pause: Tuple[float, float, float] = (0.04, 220.0, 0.5)
    newline_pause: Tuple[float, float, float] = (1.0, 320.0, 0.45)

    # Errors per eligible letter (136M fast typists: subst 0.84 %, omit 0.49 %, insert 0.50 %)
    p_substitution: float = 0.0084
    p_omission: float = 0.0049
    p_insertion: float = 0.0050
    p_transposition: float = 0.0030
    detect_delay_probs: Tuple[float, ...] = (0.35, 0.40, 0.25)  # notice after 0, 1, 2 more keys
    notice_pause: Tuple[float, float] = (230.0, 0.35)  # median ms, log sigma
    resume_pause: Tuple[float, float] = (90.0, 0.4)
    backspace_speed: float = 0.80  # backspace IKI relative to the base IKI
    retype_error_factor: float = 0.25

    # Modifiers
    shift_lead: Tuple[float, float] = (55.0, 0.35)  # Shift down this long before the key
    shift_lag_ms: Tuple[float, float] = (20.0, 25.0)  # release after key-up: N(mean, sd)
    opposite_shift_prob: float = 0.85  # use the Shift key of the other hand

    def with_errors(self, enabled: bool) -> "TypingProfile":
        if enabled:
            return self
        return replace(self, p_substitution=0.0, p_omission=0.0, p_insertion=0.0, p_transposition=0.0)


@dataclass(frozen=True)
class KeyEvent:
    t_ms: float
    scancode: int
    e0: bool
    up: bool


@dataclass
class _Press:
    token: KeyToken
    pause_ms: float = 0.0  # extra time added before this press
    speed: float = 1.0  # IKI multiplier (e.g. backspace bursts)
    iki_ms: Optional[float] = None  # forced IKI (e.g. fat-finger double hits)
    kind: str = "type"  # "type", "error", "bs"


def _lognormal(rng: random.Random, median: float, sigma: float) -> float:
    return median * math.exp(sigma * rng.gauss(0.0, 1.0))


def _is_letter_token(tok: KeyToken) -> bool:
    g = GEOMETRY.get(tok.scancode)
    return (
        tok.char is not None and tok.char.isalpha() and not tok.e0 and not tok.ctrl and not tok.alt
        and g is not None and 1 <= g.row <= 3
    )


class TypingPlanner:
    """Turns text into a timed list of key-down/up events. Pure computation, no I/O."""

    def __init__(self, profile: Optional[TypingProfile] = None, seed: Optional[int] = None):
        self.profile = profile or TypingProfile()
        self.seed = seed if seed is not None else random.randrange(1, 2**31)
        self.rng = random.Random(self.seed)
        persona = random.Random(f"persona:{self.seed}")
        # Persistent individual traits
        self._hold_scale = math.exp(persona.gauss(0.0, 0.08))
        self._finger_hold = {f: math.exp(persona.gauss(0.0, 0.05)) for f in range(5)}
        self._hand_scale = {"L": math.exp(persona.gauss(0.0, 0.03)), "R": math.exp(persona.gauss(0.0, 0.03)), "T": 1.0}
        self._use_right_shift_only = persona.random() < 0.05
        self._bigram_cache: Dict[Tuple[int, int], float] = {}

    # --- multipliers ---

    def _bigram_offset(self, a: int, b: int) -> float:
        k = (a, b)
        v = self._bigram_cache.get(k)
        if v is None:
            r = random.Random(f"bigram:{self.seed}:{a}:{b}")
            v = math.exp(r.gauss(0.0, self.profile.bigram_idiosyncrasy))
            self._bigram_cache[k] = v
        return v

    def _multiplier(self, prev: Optional[KeyToken], cur: KeyToken) -> float:
        p = self.profile
        g = GEOMETRY.get(cur.scancode)
        m = 1.0
        if prev is not None:
            pg = GEOMETRY.get(prev.scancode)
            if prev.key == cur.key:
                m = p.mult_repeat
            elif cur.scancode == SC_SPACE:
                m = p.mult_to_space
            elif prev.scancode == SC_SPACE:
                m = p.mult_from_space
            elif pg is None or g is None:
                m = 1.15
            elif pg.hand != g.hand:
                m = p.mult_alternate
            elif pg.finger == g.finger:
                m = p.mult_same_finger
            else:
                m = p.mult_same_hand_left if g.hand == "L" else p.mult_same_hand_right
            if prev.shift or prev.alt or prev.ctrl:
                m *= p.mult_after_shifted
            m *= self._bigram_offset(prev.scancode, cur.scancode)
        if g is not None:
            m *= p.row_reach[min(g.row, 4)] * self._hand_scale[g.hand]
        if cur.shift or cur.alt or cur.ctrl:
            m *= p.mult_shifted
        if cur.char is not None:
            if cur.char.isdigit():
                m *= p.mult_digit
            elif not cur.char.isalnum() and not cur.char.isspace():
                m *= p.mult_symbol
        return m

    def _word_pause(self, text_before: str) -> Optional[Tuple[float, float, float]]:
        """Pause spec applying before the next key, given the intended text typed so far."""
        p = self.profile
        if not text_before:
            return None
        if text_before[-1] == "\n":
            return p.newline_pause
        if text_before[-1] != " ":
            return None
        stripped = text_before.rstrip(" ")
        if not stripped:
            return None
        last = stripped[-1]
        if last in ".!?":
            return p.sentence_pause
        if last in ",;:)":
            return p.clause_pause
        return p.word_pause

    # --- press sequence (with errors and corrections) ---

    def _neighbor_typo(self, tok: KeyToken, layout: Optional[KeyboardLayout]) -> Optional[KeyToken]:
        cands = [
            (sc, w) for sc, w in physical_neighbors(tok.scancode)
            if (layout.is_plain_char_key(sc) if layout is not None else 1 <= GEOMETRY[sc].row <= 3)
        ]
        if not cands:
            return None
        total = sum(w for _, w in cands)
        r = self.rng.random() * total
        for sc, w in cands:
            r -= w
            if r <= 0:
                return KeyToken(sc, False, tok.shift, False, False, None)
        return KeyToken(cands[-1][0], False, tok.shift, False, False, None)

    def _pause_spec(self, spec: Tuple[float, float, float]) -> float:
        prob, median, sigma = spec
        return _lognormal(self.rng, median, sigma) if self.rng.random() < prob else 0.0

    def _build_presses(self, intended: Sequence[KeyToken], layout: Optional[KeyboardLayout]) -> List[_Press]:
        p = self.profile
        rng = self.rng
        n = len(intended)
        text = "".join(t.char or "" for t in intended)
        presses: List[_Press] = []
        typed: List[KeyToken] = []  # tokens currently in the text field
        i = 0
        pending_delay: Optional[int] = None  # keys still to type before noticing an error
        max_reached = 0
        corrections = 0
        pause_next = 0.0

        def emit(tok: KeyToken, kind: str = "type", pause: float = 0.0, speed: float = 1.0,
                 iki: Optional[float] = None) -> None:
            nonlocal pause_next
            presses.append(_Press(tok, pause + pause_next, speed, iki, kind))
            pause_next = 0.0

        def correct() -> None:
            nonlocal i, pending_delay, pause_next, corrections
            div = 0
            while div < len(typed) and div < n and typed[div].ident == intended[div].ident:
                div += 1
            n_bs = len(typed) - div
            bs_tok = KeyToken(SC_BACKSPACE)
            for k in range(n_bs):
                pause = _lognormal(rng, *p.notice_pause) if k == 0 else 0.0
                emit(bs_tok, "bs", pause=pause, speed=p.backspace_speed)
            del typed[div:]
            i = div
            pending_delay = None
            corrections += 1
            pause_next = _lognormal(rng, *p.resume_pause)

        while i < n or pending_delay is not None:
            if pending_delay is not None and (
                pending_delay <= 0 or i >= n or not _is_letter_token(intended[i]) and intended[i].char in ("\n", "\t")
            ):
                correct()
                continue

            tok = intended[i]
            if pause_next == 0.0 and i > 0 and len(typed) == i:
                spec = self._word_pause(text[:i])
                if spec is not None:
                    pause_next = self._pause_spec(spec)

            err_scale = p.retype_error_factor if i < max_reached else 1.0
            can_err = pending_delay is None and corrections < 1 + n // 10 and _is_letter_token(tok)
            r = rng.random() if can_err else 1.0
            cut = 0.0

            def hit(prob: float) -> bool:
                nonlocal cut
                cut += prob * err_scale
                return r < cut

            if hit(p.p_substitution):
                typo = self._neighbor_typo(tok, layout)
                if typo is not None:
                    emit(typo, "error")
                    typed.append(typo)
                    i += 1
                    pending_delay = self._detect_delay()
                    max_reached = max(max_reached, i)
                    continue
            if hit(p.p_omission) and i + 1 < n:
                i += 1  # skip the key entirely
                pending_delay = self._detect_delay() + 1
                continue
            if hit(p.p_insertion):
                typo = self._neighbor_typo(tok, layout)
                if typo is not None:
                    emit(tok)
                    typed.append(tok)
                    # fat-finger: the neighbouring key lands almost simultaneously
                    emit(typo, "error", iki=_lognormal(rng, 32.0, 0.35))
                    typed.append(typo)
                    i += 1
                    pending_delay = self._detect_delay()
                    max_reached = max(max_reached, i)
                    continue
            if hit(p.p_transposition) and i + 1 < n and _is_letter_token(intended[i + 1]) \
                    and intended[i + 1].key != tok.key:
                nxt = intended[i + 1]
                emit(nxt, "error")
                emit(tok, "error")
                typed.extend([nxt, tok])
                i += 2
                pending_delay = self._detect_delay()
                max_reached = max(max_reached, i)
                continue

            emit(tok)
            typed.append(tok)
            i += 1
            max_reached = max(max_reached, i)
            if pending_delay is not None:
                pending_delay -= 1

        return presses

    def _detect_delay(self) -> int:
        r = self.rng.random()
        acc = 0.0
        for k, prob in enumerate(self.profile.detect_delay_probs):
            acc += prob
            if r < acc:
                return k
        return len(self.profile.detect_delay_probs) - 1

    # --- speed calibration ---

    def _base_iki(self, intended: Sequence[KeyToken], wpm: float) -> float:
        """Median IKI for hand alternation so that typing *including* typo corrections
        averages `wpm` (expected correction cost is budgeted, not the sampled one)."""
        p = self.profile
        n = len(intended)
        if n < 2:
            return 60000.0 / (wpm * 5.0)
        e = math.exp(p.iki_sigma ** 2 / 2.0)
        sum_m = sum(self._multiplier(intended[k - 1], intended[k]) for k in range(1, n))
        text = "".join(t.char or "" for t in intended)
        exp_pause = 0.0
        for k in range(1, n):
            spec = self._word_pause(text[:k])
            if spec is not None:
                prob, median, sigma = spec
                exp_pause += prob * median * math.exp(sigma ** 2 / 2.0)
        target_ms = (n - 1) * 12000.0 / wpm  # WPM = (chars - 1) / 5 per minute

        # Expected typo-correction cost: n_err * (C0 + C1 * base)
        p_err = p.p_substitution + p.p_omission + p.p_insertion + p.p_transposition
        n_err = p_err * sum(1 for t in intended if _is_letter_token(t))
        mean_delay = sum(k * q for k, q in enumerate(p.detect_delay_probs))
        keys_redone = 1.0 + mean_delay  # keys erased (and retyped) per error
        c0 = p.notice_pause[0] * math.exp(p.notice_pause[1] ** 2 / 2.0) +             p.resume_pause[0] * math.exp(p.resume_pause[1] ** 2 / 2.0)
        mean_m = sum_m / (n - 1)
        c1 = keys_redone * (p.backspace_speed + 1.0) * mean_m * e

        budget = target_ms - exp_pause - n_err * c0 - (n - 1) * p.iki_floor_ms * (1.0 - e)
        base = budget / (e * sum_m + n_err * c1)
        return max(base, p.iki_floor_ms + 10.0)

    # --- event timing ---

    def _shift_key_for(self, tok: KeyToken) -> Tuple[int, bool]:
        g = GEOMETRY.get(tok.scancode)
        if self._use_right_shift_only:
            return SC_RSHIFT, False
        if g is not None and g.hand in ("L", "R") and self.rng.random() < self.profile.opposite_shift_prob:
            return (SC_RSHIFT, False) if g.hand == "L" else (SC_LSHIFT, False)
        return SC_LSHIFT, False

    def _modifier_keys(self, tok: KeyToken) -> Tuple[Tuple[int, bool], ...]:
        mods: List[Tuple[int, bool]] = []
        if tok.ctrl and tok.alt:
            mods.append((SC_LALT, True))  # AltGr
        else:
            if tok.ctrl:
                mods.append((SC_LCTRL, False))
            if tok.alt:
                mods.append((SC_LALT, False))
        if tok.shift:
            mods.append(self._shift_key_for(tok))
        return tuple(mods)

    def plan_tokens(
        self,
        intended: Sequence[KeyToken],
        *,
        layout: Optional[KeyboardLayout] = None,
        wpm: Optional[float] = None,
    ) -> List[KeyEvent]:
        p = self.profile
        rng = self.rng
        if not intended:
            return []
        target = (wpm or p.wpm) * math.exp(rng.gauss(0.0, p.wpm_jitter))
        base = self._base_iki(intended, target)
        presses = self._build_presses(intended, layout)

        events: List[KeyEvent] = []
        pace = 0.0
        prev_down: Optional[float] = None
        prev_tok: Optional[KeyToken] = None
        pending_up: Dict[Tuple[int, bool], float] = {}  # key -> scheduled up time
        down_at: Dict[Tuple[int, bool], float] = {}  # key -> time of its latest down
        active_mods: Tuple[Tuple[int, bool], ...] = ()
        active_need: Tuple[bool, bool, bool] = (False, False, False)
        mods_down_at = 0.0
        last_run_down = 0.0
        last_run_up = 0.0
        last_mod_release = -1e9

        def add(t: float, key: Tuple[int, bool], up: bool) -> None:
            events.append(KeyEvent(t, key[0], key[1], up))

        for pr in presses:
            tok = pr.token
            pace = pace * (1.0 - p.pace_reversion) + p.pace_volatility * rng.gauss(0.0, 1.0)
            pace_mult = math.exp(pace)

            if prev_down is None:
                t = 0.0
            else:
                if pr.iki_ms is not None:
                    iki = pr.iki_ms
                else:
                    med = base * self._multiplier(prev_tok, tok) * pr.speed
                    iki = p.iki_floor_ms + max(5.0, med - p.iki_floor_ms) * math.exp(
                        p.iki_sigma * rng.gauss(0.0, 1.0)
                    ) * pace_mult
                t = prev_down + iki + pr.pause_ms

            need = (tok.shift, tok.ctrl, tok.alt)
            # Release the current modifier run if this key needs a different modifier set
            if active_mods and need != active_need:
                lag = rng.gauss(*p.shift_lag_ms)
                rel = max(last_run_up + lag, last_run_down + 15.0)
                if rel > t - 8.0:
                    rel = max(last_run_down + 15.0, t - 8.0)
                    t = max(t, rel + 8.0)
                for k, mk in enumerate(reversed(active_mods)):
                    add(rel + 4.0 * k, mk, True)
                last_mod_release = rel + 4.0 * (len(active_mods) - 1)
                active_mods = ()
                active_need = (False, False, False)

            # Press modifiers before this key if needed
            if any(need) and not active_mods:
                mods = self._modifier_keys(tok)
                lead = min(140.0, max(20.0, _lognormal(rng, *p.shift_lead)))
                md = t - lead
                lower = last_mod_release + 6.0
                if prev_down is not None:
                    lower = max(lower, prev_down + 10.0)
                if md < lower:
                    md = lower
                for k, mk in enumerate(mods):
                    up_at = pending_up.get(mk)
                    if up_at is not None and up_at > md - 5.0:
                        pending_up[mk] = md - 5.0  # never double-press a held modifier
                    add(md + 6.0 * k, mk, False)
                t = max(t, md + 6.0 * (len(mods) - 1) + 15.0)
                active_mods = mods
                active_need = need
                mods_down_at = md

            # Same key still held from an earlier press: release it first
            up_prev = pending_up.pop(tok.key, None)
            if up_prev is not None:
                gap = rng.uniform(12.0, 28.0)
                if up_prev > t - gap:
                    up_prev = max(t - gap, down_at[tok.key] + 20.0)
                    t = max(t, up_prev + gap)
                add(up_prev, tok.key, True)

            g = GEOMETRY.get(tok.scancode)
            finger = g.finger if g is not None else 1
            hold = _lognormal(rng, p.hold_median_ms * self._hold_scale * self._finger_hold[finger], p.hold_sigma)
            hold *= pace_mult ** 0.3
            if tok.scancode == SC_SPACE:
                hold *= 1.05
            if pr.kind == "bs":
                hold *= 0.9
            hold = min(p.hold_max_ms, max(p.hold_min_ms, hold))

            add(t, tok.key, False)
            pending_up[tok.key] = t + hold
            down_at[tok.key] = t
            if active_mods:
                last_run_down = t
                last_run_up = t + hold
            prev_down = t
            prev_tok = tok

        for key, up_at in pending_up.items():
            add(up_at, key, True)
        if active_mods:
            lag = rng.gauss(*p.shift_lag_ms)
            rel = max(last_run_up + lag, last_run_down + 15.0)
            for k, mk in enumerate(reversed(active_mods)):
                add(rel + 4.0 * k, mk, True)

        events.sort(key=lambda e: (e.t_ms, not e.up))  # ups first on exact ties
        return _sanitize(events)

    def plan(
        self,
        text: str,
        *,
        layout: Optional[KeyboardLayout] = None,
        wpm: Optional[float] = None,
    ) -> List[KeyEvent]:
        layout = layout or KeyboardLayout.foreground()
        return self.plan_tokens(layout.tokens_for(text), layout=layout, wpm=wpm)


def _sanitize(events: List[KeyEvent]) -> List[KeyEvent]:
    """Guarantee strict down/up alternation per key (drop impossible duplicates) and t >= 0."""
    held = set()
    out: List[KeyEvent] = []
    t0 = min((e.t_ms for e in events), default=0.0)
    for e in events:
        k = (e.scancode, e.e0)
        if e.up:
            if k not in held:
                continue
            held.discard(k)
        else:
            if k in held:
                continue
            held.add(k)
        out.append(KeyEvent(e.t_ms - t0, e.scancode, e.e0, e.up))
    return out


def replay_text(events: Iterable[KeyEvent], tokens_by_key: Dict[Tuple[int, bool, bool], str]) -> str:
    """Reconstruct the text an event stream produces (for tests): Shift-aware, Backspace-aware.

    `tokens_by_key` maps (scancode, e0, shift) -> character.
    """
    held = set()
    out: List[str] = []
    for e in events:
        k = (e.scancode, e.e0)
        if e.up:
            held.discard(k)
            continue
        held.add(k)
        if k == (SC_BACKSPACE, False):
            if out:
                out.pop()
            continue
        if k in _MODIFIER_KEYS:
            continue
        shift = (SC_LSHIFT, False) in held or (SC_RSHIFT, False) in held
        out.append(tokens_by_key.get((e.scancode, e.e0, shift), "�"))
    return "".join(out)


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class Typist:
    """Types text through any humanhid backend context with human-like timing."""

    def __init__(
        self,
        ctx: BaseContext,
        *,
        profile: Optional[TypingProfile] = None,
        wpm: Optional[float] = None,
        seed: Optional[int] = None,
        device: Optional[int] = None,
    ):
        self.ctx = ctx
        self.profile = profile or TypingProfile()
        if wpm is not None:
            self.profile = replace(self.profile, wpm=float(wpm))
        self.planner = TypingPlanner(self.profile, seed=seed)
        self.device = device

    def plan(self, text: str, *, wpm: Optional[float] = None, errors: bool = True,
             layout: Optional[KeyboardLayout] = None) -> List[KeyEvent]:
        planner = self.planner
        if not errors:
            planner = TypingPlanner(self.profile.with_errors(False), seed=self.planner.seed)
            planner.rng = self.planner.rng
        return planner.plan(text, layout=layout, wpm=wpm)

    def execute(self, events: Sequence[KeyEvent]) -> None:
        """Send a planned event stream with 1 ms pacing. Releases held keys on any exception."""
        dev = self.ctx._resolve_keyboard(self.device)
        held = set()
        with high_res_timer(1):
            t0 = time.perf_counter()
            try:
                for ev in events:
                    sleep_until(t0 + ev.t_ms / 1000.0)
                    key = (ev.scancode, ev.e0)
                    if ev.up:
                        self.ctx.key_up(ev.scancode, extended=ev.e0, device=dev)
                        held.discard(key)
                    else:
                        self.ctx.key_down(ev.scancode, extended=ev.e0, device=dev)
                        held.add(key)
            finally:
                for sc, e0 in held:
                    try:
                        self.ctx.key_up(sc, extended=e0, device=dev)
                    except Exception:
                        pass

    def type_text(self, text: str, *, wpm: Optional[float] = None, errors: bool = True,
                  layout: Optional[KeyboardLayout] = None) -> List[KeyEvent]:
        """Type `text` into the focused window. Returns the executed event list."""
        events = self.plan(text, wpm=wpm, errors=errors, layout=layout)
        self.execute(events)
        return events

    def _hold_ms(self) -> float:
        p = self.profile
        h = _lognormal(self.planner.rng, p.hold_median_ms * self.planner._hold_scale, p.hold_sigma)
        return min(p.hold_max_ms, max(p.hold_min_ms, h))

    def press(self, key: Union[str, int, Tuple[int, bool]], *, hold_ms: Optional[float] = None) -> None:
        """Press and release one key ("enter", "f5", "a", scancode, or (scancode, e0))."""
        sc, e0 = resolve_key(key)
        hold = self._hold_ms() if hold_ms is None else hold_ms
        self.execute([KeyEvent(0.0, sc, e0, False), KeyEvent(hold, sc, e0, True)])

    def hotkey(self, *keys: Union[str, int, Tuple[int, bool]]) -> None:
        """Chord like hotkey("ctrl", "shift", "esc"): press in order, release in reverse."""
        if not keys:
            return
        rng = self.planner.rng
        resolved = [resolve_key(k) for k in keys]
        events: List[KeyEvent] = []
        t = 0.0
        for k, key in enumerate(resolved):
            if k:
                t += min(160.0, max(25.0, _lognormal(rng, 70.0, 0.35)))
            events.append(KeyEvent(t, key[0], key[1], False))
        t += self._hold_ms()
        for k, key in enumerate(reversed(resolved)):
            if k:
                t += min(90.0, max(4.0, _lognormal(rng, 28.0, 0.5)))
            events.append(KeyEvent(t, key[0], key[1], True))
        self.execute(events)
