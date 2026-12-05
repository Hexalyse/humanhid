# kinputfilt — KMDF Keyboard & Mouse Input Filter Driver

A minimal, modern **KMDF 1.15** keyboard and mouse class upper-filter driver for Windows 10/11 (x64) built from Microsoft's `kbfiltr`/`moufiltr` architecture, paired with a zero-dependency Python `ctypes` client (`kinput.py`).

## Architecture

`kinputfilt.sys` attaches as an upper filter directly below `kbdclass.sys` and `mouclass.sys` on both the Keyboard (`{4d36e96b-e325-11ce-bfc1-08002be10318}`) and Mouse (`{4d36e96f-e325-11ce-bfc1-08002be10318}`) device classes:

```text
user-mode clients (win32k / apps)
        ▲
  kbdclass.sys / mouclass.sys          (Windows class drivers)
        ▲  ClassService callback
  kinputfilt.sys                       (KMDF upper filter + \\.\KInputFilt)
        ▲  ClassService callback
  i8042prt.sys / kbdhid.sys / mouhid.sys
```

Key design choices:
- **Single binary for keyboards & mice:** Assigns slots `1..10` for keyboards and `11..20` for mice on `IOCTL_INTERNAL_KEYBOARD_CONNECT` / `IOCTL_INTERNAL_MOUSE_CONNECT`.
- **Restricted control interface:** Exposes `\\.\KInputFilt` with `SDDL_DEVOBJ_SYS_ALL_ADM_ALL` (SYSTEM + Administrators only).
- **KMDF inverted-call reads:** Uses a manual `WDFQUEUE` (`PendingReadQueue`) + ring buffer for low-latency `wait`/`receive` with automatic cancellation on timeout or process exit.
- **Safe `DISPATCH_LEVEL` injection:** Queues synthetic `KEYBOARD_INPUT_DATA` / `MOUSE_INPUT_DATA` packets into a spinlock-protected ring buffer and invokes the upper `ClassService` from a `WDFDPC`, guarded by `EX_RUNDOWN_REF` during PnP teardown.
- **Lockout fail-safes:** Automatically clears all active filters and restores normal passthrough when the last client closes its handle, and falls back to passthrough if the stroke ring buffer fills up.

## Repository Layout

| Path | Description |
| --- | --- |
| `driver/kif_shared.h` | Shared IOCTL codes, filter bitmasks, and packed stroke structs |
| `driver/driver.h`, `driver/driver.c` | KMDF 1.15 keyboard/mouse upper filter driver |
| `driver/kinputfilt.inf` | Driver INF package definition |
| `driver/build.ps1` | Compiles (`cl.exe`/`link.exe`), stamps INF, runs `inf2cat`, and test-signs `.sys` & `.cat` |
| `driver/install_vm.ps1` | Imports dev test cert, installs service, and registers `UpperFilters` in a test VM |
| `driver/uninstall_vm.ps1` | Removes `UpperFilters` entries and deletes the service |
| `kinput.py` | Zero-dependency Python `ctypes` client with Interception-compatible low-level & high-level API |
| `automator.py` | High-level library (`MouseMover` powered by [ABCurves](https://github.com/optima-manent/ABCurves) using relative reports, `ScreenVision` for `dxcam`/OpenCV matching, and `Automator` facade) |
| `scripts/record_profile.py` | CLI tool to prerecord a reusable 256 ms hardware mouse profile (`.npz`) for ABCurves's Renderer |
| `scripts/dump_events.py` | `pyWinhook` listener to inspect `LLKHF_INJECTED` / `LLMHF_INJECTED` on low-level hooks |
| `requirements.txt` | Optional Python dependencies for `automator.py` and `scripts/` (`kinput.py` itself uses only the standard library) |

## Building the Driver

### Prerequisites
- Visual Studio 2022 Build Tools (MSVC x64 toolset)
- Windows 10/11 SDK + matching **Windows Driver Kit (WDK)**

### Compile & Test-Sign
```powershell
powershell -ExecutionPolicy Bypass -File driver\build.ps1
```

Outputs are written to `driver\build\Release\x64\`:
- `kinputfilt.sys` (test-signed)
- `kinputfilt.cat` (test-signed)
- `kinputfilt.inf`
- `kinputfilt-test.cer`

## Installing in a Test VM

> **Note:** Always test kernel drivers inside a VM with a clean snapshot. Loading a self-signed dev driver requires Secure Boot disabled and Test Signing enabled.

1. Inside the Windows 10/11 VM (Administrator PowerShell):
   ```powershell
   bcdedit /set testsigning on
   ```
2. Copy `driver\build\Release\x64\*` and `driver\install_vm.ps1` into the VM and run (as Administrator):
   ```powershell
   powershell -ExecutionPolicy Bypass -File install_vm.ps1 -Reboot
   ```
3. To uninstall cleanly:
   ```powershell
   powershell -ExecutionPolicy Bypass -File uninstall_vm.ps1 -Reboot
   ```

## Python Usage (`kinput.py`)

Run from an **Administrator** prompt (required by the control device SDDL):

### Low-level Interception-style API (intercept, inspect, remap, forward)
```python
import kinput

with kinput.Context() as ctx:
    print("Driver version:", ctx.version())
    print("Devices:", ctx.list_devices())

    # Intercept all keyboard events
    ctx.set_filter(kinput.is_keyboard, kinput.FilterKeyState.ALL)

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

### Prerecording a mouse profile for ABCurves's full Renderer (`ContinuousPipeline`)

ABCurves's native Renderer only needs **256 ms** of genuine 1 kHz-binned mouse reports (including idle `[0, 0]` ticks so it learns your mouse's polling rate and micro-rhythm). Record it once (~2 seconds of normal mouse movement, no Admin or driver needed) and save it to `.npz`:

```powershell
python scripts/record_profile.py --out mouse_profile.npz
```

Then pass the saved file directly to `Automator` or `MouseMover`:

```python
from automator import Automator

with Automator(profile="mouse_profile.npz") as bot:
    bot.move_to(640, 400)
```

### High-level `Automator` & humanized relative mouse movement (`automator.py`)

Install optional dependencies (requires Python 3.11+):
```powershell
pip install -r requirements.txt
```

```python
import cv2
from automator import Automator

# Works out of the box with ContinuousPlanner, or pass profile="mouse_profile.npz"
# to enable ABCurves's full hardware-textured ContinuousPipeline Renderer.
with Automator(profile="mouse_profile.npz") as bot:
    bot.move_to(640, 400)                # Closed-loop relative movement to screen (x, y)
    bot.move_by(120, -45)                # Open-loop relative displacement (e.g., 3D camera)
    bot.click(640, 400)                  # Humanized move + randomized click hold

    patch = cv2.imread("button.png")
    bot.click_template(patch, threshold=0.95, jitter_px=3)
```
