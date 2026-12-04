# kinputfilt — KMDF Keyboard & Mouse Input Filter Driver

A minimal, modern **KMDF 1.15** keyboard and mouse class upper-filter driver for Windows 10/11 (x64) built from Microsoft's `kbfiltr`/`moufiltr` architecture, paired with a pure-stdlib Python `ctypes` client (`kinput.py`) exposing an Interception-compatible API and OpenCV/`dxcam` utilities (`utils.py`).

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
| `kinput.py` | Python `ctypes` client with Interception-compatible low-level & high-level API |
| `utils.py` | `dxcam` frame capture, OpenCV template/pixel matching, and smooth/Bezier cursor movement |
| `test.py`, `matching_perf.py` | Template-matching vs. direct pixel-comparison benchmarks |
| `dump_events.py` | `pyWinhook` listener to inspect `LLKHF_INJECTED` / `LLMHF_INJECTED` on low-level hooks |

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

### High-level helpers
```python
import kinput
from utils import smooth_move_to, organic_move_to

with kinput.Context() as ctx:
    ctx.auto_capture_devices()
    ctx.press(0x30)                      # Press & release 'B'
    ctx.move_relative(50, 25)            # Relative mouse delta
    smooth_move_to(500, 400, 250, ctx=ctx)
    organic_move_to(700, 300, 300, ctx=ctx)
```
