#pragma once

#ifdef _KERNEL_MODE
#include <ntddk.h>
#else
#include <windows.h>
#include <winioctl.h>
#endif

// Control device names
#define KIF_NT_DEVICE_NAME   L"\\Device\\KInputFilt"
#define KIF_DOS_DEVICE_NAME  L"\\DosDevices\\KInputFilt"
#define KIF_WIN32_PATH       "\\\\.\\KInputFilt"

// Device slot numbering (matches Interception conventions: 1..10 keyboards, 11..20 mice)
#define KIF_MAX_KEYBOARDS    10
#define KIF_MAX_MICE         10
#define KIF_MAX_DEVICES      (KIF_MAX_KEYBOARDS + KIF_MAX_MICE)

#define KIF_FIRST_KEYBOARD   1
#define KIF_LAST_KEYBOARD    10
#define KIF_FIRST_MOUSE      11
#define KIF_LAST_MOUSE       20

#define KIF_DEVICE_KIND_NONE     0
#define KIF_DEVICE_KIND_KEYBOARD 1
#define KIF_DEVICE_KIND_MOUSE    2

// Keyboard key state flags (mirror KEYBOARD_INPUT_DATA.Flags)
#define KIF_KEY_DOWN             0x0000
#define KIF_KEY_UP               0x0001
#define KIF_KEY_E0               0x0002
#define KIF_KEY_E1               0x0004
#define KIF_KEY_TERMSRV_SET_LED  0x0008
#define KIF_KEY_TERMSRV_SHADOW   0x0010
#define KIF_KEY_TERMSRV_VKPACKET 0x0020

// Keyboard filter bitmasks (mirror Interception FilterKeyState)
#define KIF_FILTER_KEY_NONE             0x0000
#define KIF_FILTER_KEY_ALL              0xFFFF
#define KIF_FILTER_KEY_DOWN             0x0001
#define KIF_FILTER_KEY_UP               0x0002
#define KIF_FILTER_KEY_E0               0x0004
#define KIF_FILTER_KEY_E1               0x0008
#define KIF_FILTER_KEY_TERMSRV_SET_LED  0x0010
#define KIF_FILTER_KEY_TERMSRV_SHADOW   0x0020
#define KIF_FILTER_KEY_TERMSRV_VKPACKET 0x0040

// Mouse button state flags (mirror MOUSE_INPUT_DATA.ButtonFlags)
#define KIF_MOUSE_LEFT_BUTTON_DOWN   0x0001
#define KIF_MOUSE_LEFT_BUTTON_UP     0x0002
#define KIF_MOUSE_RIGHT_BUTTON_DOWN  0x0004
#define KIF_MOUSE_RIGHT_BUTTON_UP    0x0008
#define KIF_MOUSE_MIDDLE_BUTTON_DOWN 0x0010
#define KIF_MOUSE_MIDDLE_BUTTON_UP   0x0020
#define KIF_MOUSE_BUTTON_4_DOWN      0x0040
#define KIF_MOUSE_BUTTON_4_UP        0x0080
#define KIF_MOUSE_BUTTON_5_DOWN      0x0100
#define KIF_MOUSE_BUTTON_5_UP        0x0200
#define KIF_MOUSE_WHEEL              0x0400
#define KIF_MOUSE_HWHEEL             0x0800

// Mouse filter bitmasks (mirror Interception FilterMouseState)
#define KIF_FILTER_MOUSE_NONE               0x0000
#define KIF_FILTER_MOUSE_ALL                0xFFFF
#define KIF_FILTER_MOUSE_LEFT_BUTTON_DOWN   0x0001
#define KIF_FILTER_MOUSE_LEFT_BUTTON_UP     0x0002
#define KIF_FILTER_MOUSE_RIGHT_BUTTON_DOWN  0x0004
#define KIF_FILTER_MOUSE_RIGHT_BUTTON_UP    0x0008
#define KIF_FILTER_MOUSE_MIDDLE_BUTTON_DOWN 0x0010
#define KIF_FILTER_MOUSE_MIDDLE_BUTTON_UP   0x0020
#define KIF_FILTER_MOUSE_BUTTON_4_DOWN      0x0040
#define KIF_FILTER_MOUSE_BUTTON_4_UP        0x0080
#define KIF_FILTER_MOUSE_BUTTON_5_DOWN      0x0100
#define KIF_FILTER_MOUSE_BUTTON_5_UP        0x0200
#define KIF_FILTER_MOUSE_WHEEL              0x0400
#define KIF_FILTER_MOUSE_HWHEEL             0x0800
#define KIF_FILTER_MOUSE_MOVE               0x1000

// Mouse movement flags (mirror MOUSE_INPUT_DATA.Flags)
#define KIF_MOUSE_MOVE_RELATIVE      0x0000
#define KIF_MOUSE_MOVE_ABSOLUTE      0x0001
#define KIF_MOUSE_VIRTUAL_DESKTOP    0x0002
#define KIF_MOUSE_ATTRIBUTES_CHANGED 0x0004
#define KIF_MOUSE_MOVE_NOCOALESCE    0x0008
#define KIF_MOUSE_TERMSRV_SRC_SHADOW 0x0100

// Custom IOCTL definitions
#define FILE_DEVICE_KIF 0x8000

#define IOCTL_KIF_GET_VERSION \
    CTL_CODE(FILE_DEVICE_KIF, 0x800, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_LIST_DEVICES \
    CTL_CODE(FILE_DEVICE_KIF, 0x801, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_SET_FILTER \
    CTL_CODE(FILE_DEVICE_KIF, 0x802, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_GET_FILTER \
    CTL_CODE(FILE_DEVICE_KIF, 0x803, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_GET_HARDWARE_ID \
    CTL_CODE(FILE_DEVICE_KIF, 0x804, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_WAIT_RECEIVE \
    CTL_CODE(FILE_DEVICE_KIF, 0x805, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_SEND \
    CTL_CODE(FILE_DEVICE_KIF, 0x806, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_KIF_RESET_FILTERS \
    CTL_CODE(FILE_DEVICE_KIF, 0x807, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define KIF_DRIVER_VERSION 0x00010000
#define KIF_MAX_HWID_CHARS 256

#pragma pack(push, 1)

typedef struct _KIF_VERSION_INFO {
    ULONG Version;
    ULONG MaxKeyboards;
    ULONG MaxMice;
} KIF_VERSION_INFO, *PKIF_VERSION_INFO;

typedef struct _KIF_DEVICE_LIST {
    ULONG KeyboardMask; // Bit i (0..9) set if keyboard slot (i+1) is attached
    ULONG MouseMask;    // Bit i (0..9) set if mouse slot (11+i) is attached
} KIF_DEVICE_LIST, *PKIF_DEVICE_LIST;

typedef struct _KIF_FILTER_REQUEST {
    ULONG DeviceId;     // 1..20
    USHORT FilterMask;
    USHORT Reserved;
} KIF_FILTER_REQUEST, *PKIF_FILTER_REQUEST;

typedef struct _KIF_HWID_REQUEST {
    ULONG DeviceId;     // 1..20
} KIF_HWID_REQUEST, *PKIF_HWID_REQUEST;

typedef struct _KIF_KEY_STROKE {
    USHORT Code;        // Scan code (MakeCode)
    USHORT State;       // KEYBOARD_INPUT_DATA.Flags
    ULONG Information;  // ExtraInformation
} KIF_KEY_STROKE, *PKIF_KEY_STROKE;

typedef struct _KIF_MOUSE_STROKE {
    USHORT State;       // ButtonFlags
    USHORT Flags;       // MOUSE_MOVE_RELATIVE / ABSOLUTE / etc.
    SHORT Rolling;      // ButtonData (wheel delta)
    USHORT Reserved;
    LONG X;             // LastX
    LONG Y;             // LastY
    ULONG Information;  // ExtraInformation
} KIF_MOUSE_STROKE, *PKIF_MOUSE_STROKE;

typedef struct _KIF_STROKE_PACKET {
    ULONG DeviceId;     // 1..10 keyboard, 11..20 mouse
    ULONG Kind;         // KIF_DEVICE_KIND_KEYBOARD or KIF_DEVICE_KIND_MOUSE
    union {
        KIF_KEY_STROKE Key;
        KIF_MOUSE_STROKE Mouse;
    } Data;
} KIF_STROKE_PACKET, *PKIF_STROKE_PACKET;

#pragma pack(pop)
