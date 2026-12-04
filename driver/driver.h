#pragma once

#include <ntddk.h>
#include <wdf.h>
#include <kbdmou.h>
#include <ntddkbd.h>
#include <ntddmou.h>
#include <wdmsec.h>

#include "kif_shared.h"

#define KIF_POOL_TAG        'fiKK'
#define KIF_STROKE_RING_CAP 512
#define KIF_INJECT_RING_CAP 128

typedef struct _KIF_FILTER_CONTEXT {
    WDFDEVICE Device;
    ULONG DeviceId;       // 0 if not yet connected, 1..10 kbd, 11..20 mouse
    ULONG Kind;           // KIF_DEVICE_KIND_*
    CONNECT_DATA UpperConnectData;

    WDFSPINLOCK InjectLock;
    WDFDPC InjectDpc;
    EX_RUNDOWN_REF Rundown;
    BOOLEAN Stopping;
    BOOLEAN CountedControlRef;

    // Pending packets to inject via DPC at DISPATCH_LEVEL
    union {
        KEYBOARD_INPUT_DATA Kbd[KIF_INJECT_RING_CAP];
        MOUSE_INPUT_DATA Mou[KIF_INJECT_RING_CAP];
    } InjectRing;
    ULONG InjectHead;
    ULONG InjectTail;
    ULONG InjectCount;

    // Cached Hardware ID (null-terminated wide string)
    WCHAR HardwareId[KIF_MAX_HWID_CHARS];
    ULONG HardwareIdBytes;
} KIF_FILTER_CONTEXT, *PKIF_FILTER_CONTEXT;

WDF_DECLARE_CONTEXT_TYPE_WITH_NAME(KIF_FILTER_CONTEXT, KifGetFilterContext)

typedef struct _KIF_CONTROL_STATE {
    WDFDEVICE ControlDevice;
    WDFQUEUE PendingReadQueue;
    WDFSPINLOCK Lock;

    LONG ActiveClients;
    LONG AttachedFilters;

    // Per-slot filter bitmasks (index 0..19 -> DeviceId 1..20)
    USHORT FilterMasks[KIF_MAX_DEVICES];

    // Ring buffer of intercepted strokes waiting for user mode
    KIF_STROKE_PACKET StrokeRing[KIF_STROKE_RING_CAP];
    ULONG RingHead;
    ULONG RingTail;
    ULONG RingCount;
} KIF_CONTROL_STATE, *PKIF_CONTROL_STATE;

DRIVER_INITIALIZE DriverEntry;
EVT_WDF_DRIVER_DEVICE_ADD KifEvtDeviceAdd;
EVT_WDF_DRIVER_UNLOAD KifEvtDriverUnload;
EVT_WDF_OBJECT_CONTEXT_CLEANUP KifEvtFilterCleanup;
EVT_WDF_DEVICE_SELF_MANAGED_IO_CLEANUP KifEvtSelfManagedIoCleanup;
EVT_WDF_IO_QUEUE_IO_INTERNAL_DEVICE_CONTROL KifEvtInternalDeviceControl;
EVT_WDF_DPC KifEvtInjectDpc;

EVT_WDF_DEVICE_FILE_CREATE KifEvtControlFileCreate;
EVT_WDF_FILE_CLOSE KifEvtControlFileClose;
EVT_WDF_IO_QUEUE_IO_DEVICE_CONTROL KifEvtControlDeviceControl;

VOID KifKbdServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PKEYBOARD_INPUT_DATA InputDataStart,
    _In_ PKEYBOARD_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
);

VOID KifMouServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PMOUSE_INPUT_DATA InputDataStart,
    _In_ PMOUSE_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
);
