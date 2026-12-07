"""Pluggable low-level input backends for humanhid."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

from humanhid.types import BaseContext
from humanhid.backends.kinput import KIF_WIN32_PATH, KInputContext
from humanhid.backends.interceptor import InterceptorContext
from humanhid.backends.interception import InterceptionContext

BACKENDS = ("auto", "kinput", "interceptor", "interception")


def open_context(
    backend: str = "auto",
    *,
    device_path: Optional[str] = None,
    dll_path: Optional[Union[str, Path]] = None,
) -> BaseContext:
    """Open an input backend.

    - ``"kinput"``: bundled kinputfilt KMDF upper-filter driver (``\\\\.\\KInputFilt``).
    - ``"interceptor"``: TitanCSA Interceptor or Interceptor-Keyboard-Mouse via direct IOCTLs.
    - ``"interception"``: Interception or Interception-V2 through ``interception.dll``.
    - ``"auto"``: try kinputfilt, then Interceptor, then Interception.
    """
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {BACKENDS}, got {backend!r}")
    if backend == "kinput":
        return KInputContext(device_path or KIF_WIN32_PATH)
    if backend == "interceptor":
        return InterceptorContext(device_path=device_path)
    if backend == "interception":
        return InterceptionContext(dll_path=dll_path)

    errors = []
    try:
        return KInputContext(device_path or KIF_WIN32_PATH)
    except OSError as exc:
        errors.append(f"kinputfilt: {exc}")
    try:
        return InterceptorContext(device_path=device_path)
    except OSError as exc:
        errors.append(f"interceptor: {exc}")
    try:
        return InterceptionContext(dll_path=dll_path)
    except OSError as exc:
        errors.append(f"interception: {exc}")
    raise OSError("No input backend available:\n  " + "\n  ".join(errors))


__all__ = [
    "BACKENDS",
    "BaseContext",
    "KIF_WIN32_PATH",
    "KInputContext",
    "InterceptorContext",
    "InterceptionContext",
    "open_context",
]
