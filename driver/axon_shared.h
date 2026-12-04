#pragma once

#ifdef _KERNEL_MODE
#include <ntddk.h>
#else
#include <windows.h>
#include <winioctl.h>
#endif

// Control device names
#define AXON_NT_DEVICE_NAME   L"\\Device\\Axon"
#define AXON_DOS_DEVICE_NAME  L"\\DosDevices\\Axon"
#define AXON_WIN32_PATH       "\\\\.\\Axon"

// Device slot numbering (1..10 keyboards, 11..20 mice)
#define AXON_MAX_KEYBOARDS    10
#define AXON_MAX_MICE         10
#define AXON_MAX_DEVICES      (AXON_MAX_KEYBOARDS + AXON_MAX_MICE)

#define AXON_FIRST_KEYBOARD   1
#define AXON_LAST_KEYBOARD    10
#define AXON_FIRST_MOUSE      11
#define AXON_LAST_MOUSE       20

#define AXON_DEVICE_KIND_NONE     0
#define AXON_DEVICE_KIND_KEYBOARD 1
#define AXON_DEVICE_KIND_MOUSE    2

// Keyboard key state flags (mirror KEYBOARD_INPUT_DATA.Flags)
#define AXON_KEY_DOWN             0x0000
#define AXON_KEY_UP               0x0001
#define AXON_KEY_E0               0x0002
#define AXON_KEY_E1               0x0004
#define AXON_KEY_TERMSRV_SET_LED  0x0008
#define AXON_KEY_TERMSRV_SHADOW   0x0010
#define AXON_KEY_TERMSRV_VKPACKET 0x0020

// Keyboard filter bitmasks
#define AXON_FILTER_KEY_NONE             0x0000
#define AXON_FILTER_KEY_ALL              0xFFFF
#define AXON_FILTER_KEY_DOWN             0x0001
#define AXON_FILTER_KEY_UP               0x0002
#define AXON_FILTER_KEY_E0               0x0004
#define AXON_FILTER_KEY_E1               0x0008
#define AXON_FILTER_KEY_TERMSRV_SET_LED  0x0010
#define AXON_FILTER_KEY_TERMSRV_SHADOW   0x0020
#define AXON_FILTER_KEY_TERMSRV_VKPACKET 0x0040

// Mouse button state flags (mirror MOUSE_INPUT_DATA.ButtonFlags)
#define AXON_MOUSE_LEFT_BUTTON_DOWN   0x0001
#define AXON_MOUSE_LEFT_BUTTON_UP     0x0002
#define AXON_MOUSE_RIGHT_BUTTON_DOWN  0x0004
#define AXON_MOUSE_RIGHT_BUTTON_UP    0x0008
#define AXON_MOUSE_MIDDLE_BUTTON_DOWN 0x0010
#define AXON_MOUSE_MIDDLE_BUTTON_UP   0x0020
#define AXON_MOUSE_BUTTON_4_DOWN      0x0040
#define AXON_MOUSE_BUTTON_4_UP        0x0080
#define AXON_MOUSE_BUTTON_5_DOWN      0x0100
#define AXON_MOUSE_BUTTON_5_UP        0x0200
#define AXON_MOUSE_WHEEL              0x0400
#define AXON_MOUSE_HWHEEL             0x0800

// Mouse filter bitmasks
#define AXON_FILTER_MOUSE_NONE               0x0000
#define AXON_FILTER_MOUSE_ALL                0xFFFF
#define AXON_FILTER_MOUSE_LEFT_BUTTON_DOWN   0x0001
#define AXON_FILTER_MOUSE_LEFT_BUTTON_UP     0x0002
#define AXON_FILTER_MOUSE_RIGHT_BUTTON_DOWN  0x0004
#define AXON_FILTER_MOUSE_RIGHT_BUTTON_UP    0x0008
#define AXON_FILTER_MOUSE_MIDDLE_BUTTON_DOWN 0x0010
#define AXON_FILTER_MOUSE_MIDDLE_BUTTON_UP   0x0020
#define AXON_FILTER_MOUSE_BUTTON_4_DOWN      0x0040
#define AXON_FILTER_MOUSE_BUTTON_4_UP        0x0080
#define AXON_FILTER_MOUSE_BUTTON_5_DOWN      0x0100
#define AXON_FILTER_MOUSE_BUTTON_5_UP        0x0200
#define AXON_FILTER_MOUSE_WHEEL              0x0400
#define AXON_FILTER_MOUSE_HWHEEL             0x0800
#define AXON_FILTER_MOUSE_MOVE               0x1000

// Mouse movement flags (mirror MOUSE_INPUT_DATA.Flags)
#define AXON_MOUSE_MOVE_RELATIVE      0x0000
#define AXON_MOUSE_MOVE_ABSOLUTE      0x0001
#define AXON_MOUSE_VIRTUAL_DESKTOP    0x0002
#define AXON_MOUSE_ATTRIBUTES_CHANGED 0x0004
#define AXON_MOUSE_MOVE_NOCOALESCE    0x0008
#define AXON_MOUSE_TERMSRV_SRC_SHADOW 0x0100

// Custom IOCTL definitions
#define FILE_DEVICE_AXON 0x8000

#define IOCTL_AXON_GET_VERSION \
    CTL_CODE(FILE_DEVICE_AXON, 0x800, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_LIST_DEVICES \
    CTL_CODE(FILE_DEVICE_AXON, 0x801, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_SET_FILTER \
    CTL_CODE(FILE_DEVICE_AXON, 0x802, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_GET_FILTER \
    CTL_CODE(FILE_DEVICE_AXON, 0x803, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_GET_HARDWARE_ID \
    CTL_CODE(FILE_DEVICE_AXON, 0x804, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_WAIT_RECEIVE \
    CTL_CODE(FILE_DEVICE_AXON, 0x805, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_SEND \
    CTL_CODE(FILE_DEVICE_AXON, 0x806, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define IOCTL_AXON_RESET_FILTERS \
    CTL_CODE(FILE_DEVICE_AXON, 0x807, METHOD_BUFFERED, FILE_ANY_ACCESS)

#define AXON_DRIVER_VERSION 0x00010000
#define AXON_MAX_HWID_CHARS 256

#pragma pack(push, 1)

typedef struct _AXON_VERSION_INFO {
    ULONG Version;
    ULONG MaxKeyboards;
    ULONG MaxMice;
} AXON_VERSION_INFO, *PAXON_VERSION_INFO;

typedef struct _AXON_DEVICE_LIST {
    ULONG KeyboardMask; // Bit i (0..9) set if keyboard slot (i+1) is attached
    ULONG MouseMask;    // Bit i (0..9) set if mouse slot (11+i) is attached
} AXON_DEVICE_LIST, *PAXON_DEVICE_LIST;

typedef struct _AXON_FILTER_REQUEST {
    ULONG DeviceId;     // 1..20
    USHORT FilterMask;
    USHORT Reserved;
} AXON_FILTER_REQUEST, *PAXON_FILTER_REQUEST;

typedef struct _AXON_HWID_REQUEST {
    ULONG DeviceId;     // 1..20
} AXON_HWID_REQUEST, *PAXON_HWID_REQUEST;

typedef struct _AXON_KEY_STROKE {
    USHORT Code;        // Scan code (MakeCode)
    USHORT State;       // KEYBOARD_INPUT_DATA.Flags
    ULONG Information;  // ExtraInformation
} AXON_KEY_STROKE, *PAXON_KEY_STROKE;

typedef struct _AXON_MOUSE_STROKE {
    USHORT State;       // ButtonFlags
    USHORT Flags;       // MOUSE_MOVE_RELATIVE / ABSOLUTE / etc.
    SHORT Rolling;      // ButtonData (wheel delta)
    USHORT Reserved;
    LONG X;             // LastX
    LONG Y;             // LastY
    ULONG Information;  // ExtraInformation
} AXON_MOUSE_STROKE, *PAXON_MOUSE_STROKE;

typedef struct _AXON_STROKE_PACKET {
    ULONG DeviceId;     // 1..10 keyboard, 11..20 mouse
    ULONG Kind;         // AXON_DEVICE_KIND_KEYBOARD or AXON_DEVICE_KIND_MOUSE
    union {
        AXON_KEY_STROKE Key;
        AXON_MOUSE_STROKE Mouse;
    } Data;
} AXON_STROKE_PACKET, *PAXON_STROKE_PACKET;

#pragma pack(pop)
