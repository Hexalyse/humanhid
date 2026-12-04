#pragma once

#include <ntddk.h>
#include <wdf.h>
#include <kbdmou.h>
#include <ntddkbd.h>
#include <ntddmou.h>
#include <wdmsec.h>

#include "axon_shared.h"

#define AXON_POOL_TAG        'noxA'
#define AXON_STROKE_RING_CAP 512
#define AXON_INJECT_RING_CAP 128

typedef struct _AXON_FILTER_CONTEXT {
    WDFDEVICE Device;
    ULONG DeviceId;       // 0 if not yet connected, 1..10 kbd, 11..20 mouse
    ULONG Kind;           // AXON_DEVICE_KIND_*
    CONNECT_DATA UpperConnectData;

    WDFSPINLOCK InjectLock;
    WDFDPC InjectDpc;
    EX_RUNDOWN_REF Rundown;
    BOOLEAN Stopping;
    BOOLEAN CountedControlRef;

    // Pending packets to inject via DPC at DISPATCH_LEVEL
    union {
        KEYBOARD_INPUT_DATA Kbd[AXON_INJECT_RING_CAP];
        MOUSE_INPUT_DATA Mou[AXON_INJECT_RING_CAP];
    } InjectRing;
    ULONG InjectHead;
    ULONG InjectTail;
    ULONG InjectCount;

    // Cached Hardware ID (null-terminated wide string)
    WCHAR HardwareId[AXON_MAX_HWID_CHARS];
    ULONG HardwareIdBytes;
} AXON_FILTER_CONTEXT, *PAXON_FILTER_CONTEXT;

WDF_DECLARE_CONTEXT_TYPE_WITH_NAME(AXON_FILTER_CONTEXT, AxonGetFilterContext)

typedef struct _AXON_CONTROL_STATE {
    WDFDEVICE ControlDevice;
    WDFQUEUE PendingReadQueue;
    WDFSPINLOCK Lock;

    LONG ActiveClients;
    LONG AttachedFilters;

    // Per-slot filter bitmasks (index 0..19 -> DeviceId 1..20)
    USHORT FilterMasks[AXON_MAX_DEVICES];

    // Ring buffer of intercepted strokes waiting for user mode
    AXON_STROKE_PACKET StrokeRing[AXON_STROKE_RING_CAP];
    ULONG RingHead;
    ULONG RingTail;
    ULONG RingCount;
} AXON_CONTROL_STATE, *PAXON_CONTROL_STATE;

DRIVER_INITIALIZE DriverEntry;
EVT_WDF_DRIVER_DEVICE_ADD AxonEvtDeviceAdd;
EVT_WDF_DRIVER_UNLOAD AxonEvtDriverUnload;
EVT_WDF_OBJECT_CONTEXT_CLEANUP AxonEvtFilterCleanup;
EVT_WDF_DEVICE_SELF_MANAGED_IO_CLEANUP AxonEvtSelfManagedIoCleanup;
EVT_WDF_IO_QUEUE_IO_INTERNAL_DEVICE_CONTROL AxonEvtInternalDeviceControl;
EVT_WDF_DPC AxonEvtInjectDpc;

EVT_WDF_DEVICE_FILE_CREATE AxonEvtControlFileCreate;
EVT_WDF_FILE_CLOSE AxonEvtControlFileClose;
EVT_WDF_IO_QUEUE_IO_DEVICE_CONTROL AxonEvtControlDeviceControl;

VOID AxonKbdServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PKEYBOARD_INPUT_DATA InputDataStart,
    _In_ PKEYBOARD_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
);

VOID AxonMouServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PMOUSE_INPUT_DATA InputDataStart,
    _In_ PMOUSE_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
);
