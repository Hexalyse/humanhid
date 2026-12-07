"""High-level Automator facade combining a pluggable input backend, MouseMover, Typist, and ScreenVision."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple, Union

from humanhid.backends import open_context
from humanhid.keyboard import KeyboardLayout, Typist, TypingProfile
from humanhid.mouse import MouseMover, Rect, _ABCURVES_COMMON_SCALE
from humanhid.vision import ScreenVision


class Automator:
    """All-in-one context manager combining an input backend, MouseMover, Typist and ScreenVision.

    backend:
    - ``"auto"``: try kinputfilt, then TitanCSA Interceptor, then Interception / Interception-V2.
    - ``"kinput"``: bundled kinputfilt KMDF upper-filter driver (``\\\\.\\KInputFilt``).
    - ``"interceptor"``: TitanCSA Interceptor / Interceptor-Keyboard-Mouse via direct IOCTLs.
    - ``"interception"``: Interception / Interception-V2 via ``interception.dll`` (see ``dll_path``).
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
        self.ctx = open_context(backend, device_path=device_path, dll_path=dll_path)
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
