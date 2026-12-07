# humanhid

A **human-like Windows mouse and keyboard automation framework** with pluggable low-level input backends.

`humanhid` decouples human-like input synthesis (1 kHz relative mouse trajectories, randomized aiming, realistic 100+ WPM typing, and screen vision) from the underlying transport, so the same automation code runs unchanged across different kernel drivers and input backends.

## Highlights

- **Pluggable backends (`humanhid.backends`):** One `BaseContext` interface (keyboards `1..10`, mice `11..20`) supporting:
  - **TitanCSA `Interceptor` / `Interceptor-Keyboard-Mouse`** (`backend="interceptor"`) — zero-DLL direct Win32 `DeviceIoControl` client, inject-only without holding capture open, on-demand filtering.
  - **Bundled `kinputfilt`** (`backend="kinput"`) — open-source KMDF 1.15 keyboard/mouse class upper-filter driver included in [`driver/`](driver/).
  - **`Interception` / `Interception-V2`** (`backend="interception"`) — ctypes client for `interception.dll`.
- **Humanized 1 kHz mouse movement (`humanhid.mouse`):** Powered by [ABCurves](https://github.com/optima-manent/ABCurves) using relative hardware deltas only, with closed-loop `GetCursorPos()` reconciliation, optional 256 ms prerecorded hardware texture (`ContinuousPipeline`), and 2D Gaussian randomized landing points (`spread_px=10` by default).
- **Human-like fast typing (`humanhid.keyboard`):** Calibrated on the fast-typist group of [Observations on Typing from 136 Million Keystrokes](https://userinterfaces.aalto.fi/136Mkeystrokes/) (CHI 2018) — layout-aware scancodes (QWERTY/AZERTY/QWERTZ/AltGr), bigram-dependent IKIs, emergent key rollover, opposite-hand Shift, per-seed bigram fingerprint, and realistic corrected typos.
- **Screen vision (`humanhid.vision`):** Stateful `dxcam` capture + OpenCV template and pixel matching with per-monitor DPI awareness enabled automatically.
- **Zero-dependency core:** Backends, primitives, and `Typist` use only the Python standard library; mouse trajectories and screen vision are optional extras.

## Installation

Core package only (backends, low-level API, and human typing — stdlib only, Python 3.10+):

```powershell
pip install -e .
```

With humanized mouse movement (`ABCurves` + `numpy`) and screen vision (`dxcam` + OpenCV):

```powershell
pip install -e ".[all]"
```

Optional extras can also be installed individually: `.[mouse]`, `.[vision]`, `.[debug]`.

## Quick Start

Run from an **Administrator** prompt (required by Windows kernel input drivers):

```python
import cv2
from humanhid import Automator

with Automator(backend="auto", spread_px=10, wpm=110) as bot:
    # Humanized 1 kHz relative mouse motion with randomized landing
    bot.move_to(640, 400)                       # lands within 10 px of (640, 400)
    bot.click(640, 400, spread=3)               # tighter scatter for a small button
    bot.click(640, 400, spread=0)               # exact pixel
    bot.click_rect((600, 380, 680, 420))        # centre-biased point inside a box
    bot.move_by(120, -45)                       # open-loop relative move (e.g., 3D camera)

    # Human-like typing (100+ WPM, layout-aware, corrected typos)
    bot.type_text("Hello there, see you at 7:45!\n")
    bot.type_text("fast and exact", wpm=130, errors=False)
    bot.press("enter")
    bot.hotkey("ctrl", "shift", "esc")

    # Screen template matching + centre-biased click
    patch = cv2.imread("button.png")
    bot.click_template(patch, threshold=0.95)
```

## Backends

All backends share the same `BaseContext` interface and can be picked via `Automator(backend=...)` or `humanhid.open_context(...)`:

| `backend` | Driver | Transport | Notes |
| --- | --- | --- | --- |
| `"auto"` *(default)* | First available | `kinput` → `interceptor` → `interception` | Picks whichever driver is installed and reachable |
| `"interceptor"` | [TitanCSA Interceptor](https://github.com/TitanCSA/Interceptor) / [Interceptor-Keyboard-Mouse](https://github.com/TitanCSA/Interceptor-Keyboard-Mouse) | Direct `DeviceIoControl` (zero DLLs) | Probes `\\.\Interceptor`, `\\.\InterceptorKeyboardMouse`, `\\.\InterceptorKeyboardMouseRelease`. Inject-only without holding capture; on-demand `set_filter()`. Microsoft-signed (demo: 1 h/boot). |
| `"kinput"` | Bundled `kinputfilt` (`driver/`) | Direct `DeviceIoControl` (`\\.\KInputFilt`) | Open-source KMDF 1.15 upper filter on `kbdclass`/`mouclass`. Requires test-signing unless self/EV-signed. |
| `"interception"` | [oblitum/Interception](https://github.com/oblitum/Interception) / [Interception-V2](https://github.com/TitanCSA/Interception-V2) | `interception.dll` via `ctypes` | Found via `dll_path`, `INTERCEPTION_DLL`, package dir, CWD, or `PATH`. Interception-V2 demo: 1 h/boot. |

```python
import humanhid
from humanhid import Automator

# TitanCSA Interceptor / Interceptor-Keyboard-Mouse
with Automator(backend="interceptor") as bot:
    print(bot.ctx.trial_status())
    bot.click(640, 400)

# Interception / Interception-V2 with explicit DLL path
with Automator(backend="interception", dll_path=r"C:\tools\interception\x64\interception.dll") as bot:
    bot.click(640, 400)

# Low-level backend picker
with humanhid.open_context("auto") as ctx:
    print(ctx.backend_name, ctx.list_devices())
```

## Humanized Mouse Movement (`humanhid.mouse`)

### Randomized landing points
Real aimed movements scatter around the target with greater variance along the travel axis than sideways. `move_to()` and `click()` sample the landing point from an elongated 2D Gaussian (`sigma = spread / 2.5`, truncated to radius `spread`, default `spread_px=10`). Pass `spread=0` for an exact landing, or use `click_rect((l, t, r, b))` for a centre-biased point staying clear of the edges.

### Prerecording a 256 ms mouse profile (ABCurves `ContinuousPipeline`)
`MouseMover` works out of the box with ABCurves's `ContinuousPlanner`. To add your actual mouse's polling rate and micro-texture via `ContinuousPipeline`, record a 256 ms profile once (~2 seconds of natural motion; uses Windows Raw Input by default — no Admin or driver needed):

```powershell
python scripts/record_profile.py --out mouse_profile.npz
```

Then pass it to `Automator`:

```python
from humanhid import Automator

with Automator(profile="mouse_profile.npz") as bot:
    bot.move_to(640, 400)
```

## Human-Like Typing (`humanhid.keyboard`)

- **Layout-aware:** Maps characters to physical scancodes via the focused window's active Windows keyboard layout (`VkKeyScanEx` / `MapVirtualKeyEx`), supporting QWERTY, AZERTY, QWERTZ, AltGr, and Caps Lock. Untypable characters (e.g. emoji) raise `ValueError`.
- **136M-keystrokes fast-typist model:** Shifted log-normal inter-key intervals conditioned on key-pair geometry (hand alternation < right hand < left hand < same finger; repeated letters are *slower* for fast typists), word-initiation slowdown, independent ~100 ms holds producing natural rollover (≈45–60 % overlap, ~30 ms mean), opposite-hand Shift lead/lag, clause/sentence pauses, slow pace drift, and a persistent per-`typing_seed` bigram fingerprint.
- **Corrected typos:** Adjacent-key substitutions, omissions, fat-finger insertions, and transpositions at fast-typist rates, noticed 0–2 keys later and fixed with Backspace so the output text always matches exactly (`errors=False` disables typos). `wpm` is the realised speed including corrections.

Validate exact text reproduction and timing statistics offline (sends nothing to any driver):

```powershell
python scripts/typing_stats.py --wpm 110 --runs 400
```

## Low-Level Intercept / Remap API

Every backend supports Interception-style filtering (`set_filter`, `wait`, `receive`, `send`, `reset_filters`):

```python
import humanhid

with humanhid.open_context("auto") as ctx:
    print("Backend:", ctx.backend_name, "Devices:", ctx.list_devices())

    # Intercept all keyboard events
    ctx.set_filter(humanhid.is_keyboard, humanhid.FilterKeyState.ALL)

    while True:
        device = ctx.wait(timeout_ms=5000)
        if device == 0:
            break
        stroke = ctx.receive(device)
        if stroke is None:
            continue

        # Example: remap scancode 0x1E ('A') -> 0x30 ('B')
        if stroke.code == 0x1E:
            stroke.code = 0x30
        ctx.send(device, stroke)
```

Importing `humanhid` enables per-monitor DPI awareness (`PER_MONITOR_AWARE_V2`), so `mouse_position()`, absolute moves (mapped across the full virtual desktop), and `dxcam` captures all agree on physical pixels.

## Repository Layout

```text
humanhid/
├── __init__.py              Public framework API exports
├── types.py                 Core stroke/filter types, DPI & 1 ms timing helpers, BaseContext
├── backends/
│   ├── __init__.py          BACKENDS registry & open_context() picker
│   ├── kinput.py            KInputContext for the bundled kinputfilt KMDF driver
│   ├── interceptor.py       InterceptorContext for TitanCSA Interceptor / Interceptor-Keyboard-Mouse
│   └── interception.py      InterceptionContext for Interception / Interception-V2 (interception.dll)
├── mouse.py                 MouseMover (ABCurves), landing scatter, Raw Input / driver profile recording
├── keyboard.py              Typist, TypingPlanner, TypingProfile, KeyboardLayout (136M model)
├── vision.py                ScreenVision (dxcam + OpenCV template/pixel matching)
└── automator.py             Automator all-in-one facade
driver/                      Bundled kinputfilt KMDF 1.15 keyboard/mouse upper-filter driver (C/WDK)
scripts/
├── record_profile.py        CLI to record a 256 ms hardware mouse profile (.npz)
├── typing_stats.py          Offline validator comparing humanhid.keyboard to the 136M study
└── dump_events.py           pyWinhook listener to inspect LLKHF_INJECTED / LLMHF_INJECTED
pyproject.toml               Package metadata and optional dependency groups
```

## Bundled Reference Driver (`driver/` — `kinputfilt`)

If you want a self-contained open-source kernel driver without third-party binaries, `driver/` contains `kinputfilt`, a minimal **KMDF 1.15** upper-filter driver attached below `kbdclass.sys` and `mouclass.sys`:

- Single binary for keyboards (`1..10`) and mice (`11..20`), restricted to SYSTEM + Administrators (`\\.\KInputFilt`).
- Inverted-call `PendingReadQueue` + safe `DISPATCH_LEVEL` DPC injection with `EX_RUNDOWN_REF` teardown guards and automatic passthrough fail-safes on client disconnect or queue overflow.

### Build & Install in a Test VM

Requires Visual Studio 2022 Build Tools (MSVC x64) and matching Windows 10/11 SDK + WDK. Test-signed drivers require Secure Boot disabled and test signing enabled (`bcdedit /set testsigning on`).

```powershell
# Compile & test-sign into driver\build\Release\x64\
powershell -ExecutionPolicy Bypass -File driver\build.ps1

# Inside the VM (Administrator PowerShell):
powershell -ExecutionPolicy Bypass -File driver\install_vm.ps1 -Reboot

# Uninstall cleanly:
powershell -ExecutionPolicy Bypass -File driver\uninstall_vm.ps1 -Reboot
```
