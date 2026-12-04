#include "driver.h"

#ifdef ALLOC_PRAGMA
#pragma alloc_text(INIT, DriverEntry)
#pragma alloc_text(PAGE, AxonEvtDeviceAdd)
#pragma alloc_text(PAGE, AxonEvtDriverUnload)
#pragma alloc_text(PAGE, AxonEvtSelfManagedIoCleanup)
#endif

// Global driver state
static WDFDRIVER g_Driver = NULL;
static WDFWAITLOCK g_ControlInitLock = NULL;
static WDFSPINLOCK g_TableLock = NULL;
static PAXON_FILTER_CONTEXT g_Slots[AXON_MAX_DEVICES] = { 0 };
static AXON_CONTROL_STATE g_Control = { 0 };

// Forward declarations for helpers
static NTSTATUS AxonEnsureControlDevice(_In_ WDFDRIVER Driver);
static VOID AxonDestroyControlDeviceIfUnused(VOID);
static VOID AxonTeardownFilterSlot(_In_ PAXON_FILTER_CONTEXT Ctx);
static BOOLEAN AxonPacketMatchesKeyboardFilter(_In_ USHORT FilterMask, _In_ const KEYBOARD_INPUT_DATA* Data);
static BOOLEAN AxonPacketMatchesMouseFilter(_In_ USHORT FilterMask, _In_ const MOUSE_INPUT_DATA* Data);
static BOOLEAN AxonDispatchInterceptedStroke(_In_ const AXON_STROKE_PACKET* Packet);
static ULONG AxonAssignDeviceSlot(_In_ PAXON_FILTER_CONTEXT Ctx, _In_ ULONG Kind);

NTSTATUS
DriverEntry(
    _In_ PDRIVER_OBJECT DriverObject,
    _In_ PUNICODE_STRING RegistryPath
)
{
    NTSTATUS status;
    WDF_DRIVER_CONFIG config;
    WDF_OBJECT_ATTRIBUTES attributes;

    WDF_DRIVER_CONFIG_INIT(&config, AxonEvtDeviceAdd);
    config.EvtDriverUnload = AxonEvtDriverUnload;

    status = WdfDriverCreate(
        DriverObject,
        RegistryPath,
        WDF_NO_OBJECT_ATTRIBUTES,
        &config,
        &g_Driver
    );
    if (!NT_SUCCESS(status)) {
        KdPrint(("Axon: WdfDriverCreate failed 0x%08X\n", status));
        return status;
    }

    WDF_OBJECT_ATTRIBUTES_INIT(&attributes);
    attributes.ParentObject = g_Driver;

    status = WdfWaitLockCreate(&attributes, &g_ControlInitLock);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    status = WdfSpinLockCreate(&attributes, &g_TableLock);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    status = WdfSpinLockCreate(&attributes, &g_Control.Lock);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    KdPrint(("Axon: DriverEntry succeeded (v%u.%u)\n",
        (AXON_DRIVER_VERSION >> 16) & 0xFFFF,
        AXON_DRIVER_VERSION & 0xFFFF));

    return STATUS_SUCCESS;
}

VOID
AxonEvtDriverUnload(
    _In_ WDFDRIVER Driver
)
{
    UNREFERENCED_PARAMETER(Driver);
    PAGED_CODE();
    KdPrint(("Axon: Driver unloaded\n"));
}

static NTSTATUS
AxonEnsureControlDevice(
    _In_ WDFDRIVER Driver
)
{
    NTSTATUS status = STATUS_SUCCESS;
    PWDFDEVICE_INIT deviceInit = NULL;
    WDFDEVICE controlDevice = NULL;
    WDF_FILEOBJECT_CONFIG fileConfig;
    WDF_IO_QUEUE_CONFIG queueConfig;
    WDF_IO_QUEUE_CONFIG pendingQueueConfig;
    DECLARE_CONST_UNICODE_STRING(ntName, AXON_NT_DEVICE_NAME);
    DECLARE_CONST_UNICODE_STRING(dosName, AXON_DOS_DEVICE_NAME);

    WdfWaitLockAcquire(g_ControlInitLock, NULL);

    g_Control.AttachedFilters++;
    if (g_Control.ControlDevice != NULL) {
        WdfWaitLockRelease(g_ControlInitLock);
        return STATUS_SUCCESS;
    }

    // Restrict control device strictly to SYSTEM and Administrators
    deviceInit = WdfControlDeviceInitAllocate(Driver, &SDDL_DEVOBJ_SYS_ALL_ADM_ALL);
    if (deviceInit == NULL) {
        status = STATUS_INSUFFICIENT_RESOURCES;
        goto Fail;
    }

    WdfDeviceInitSetDeviceType(deviceInit, FILE_DEVICE_AXON);
    WdfDeviceInitSetIoType(deviceInit, WdfDeviceIoBuffered);

    status = WdfDeviceInitAssignName(deviceInit, &ntName);
    if (!NT_SUCCESS(status)) {
        goto Fail;
    }

    WDF_FILEOBJECT_CONFIG_INIT(
        &fileConfig,
        AxonEvtControlFileCreate,
        AxonEvtControlFileClose,
        WDF_NO_EVENT_CALLBACK
    );
    WdfDeviceInitSetFileObjectConfig(deviceInit, &fileConfig, WDF_NO_OBJECT_ATTRIBUTES);

    status = WdfDeviceCreate(&deviceInit, WDF_NO_OBJECT_ATTRIBUTES, &controlDevice);
    if (!NT_SUCCESS(status)) {
        goto Fail;
    }

    status = WdfDeviceCreateSymbolicLink(controlDevice, &dosName);
    if (!NT_SUCCESS(status)) {
        WdfObjectDelete(controlDevice);
        controlDevice = NULL;
        goto Fail;
    }

    // Parallel default queue for control IOCTLs
    WDF_IO_QUEUE_CONFIG_INIT_DEFAULT_QUEUE(&queueConfig, WdfIoQueueDispatchParallel);
    queueConfig.EvtIoDeviceControl = AxonEvtControlDeviceControl;

    status = WdfIoQueueCreate(
        controlDevice,
        &queueConfig,
        WDF_NO_OBJECT_ATTRIBUTES,
        WDF_NO_HANDLE
    );
    if (!NT_SUCCESS(status)) {
        WdfObjectDelete(controlDevice);
        controlDevice = NULL;
        goto Fail;
    }

    // Manual queue for inverted-call pending READ requests
    WDF_IO_QUEUE_CONFIG_INIT(&pendingQueueConfig, WdfIoQueueDispatchManual);
    pendingQueueConfig.PowerManaged = WdfFalse;

    status = WdfIoQueueCreate(
        controlDevice,
        &pendingQueueConfig,
        WDF_NO_OBJECT_ATTRIBUTES,
        &g_Control.PendingReadQueue
    );
    if (!NT_SUCCESS(status)) {
        WdfObjectDelete(controlDevice);
        controlDevice = NULL;
        goto Fail;
    }

    WdfControlFinishInitializing(controlDevice);
    g_Control.ControlDevice = controlDevice;

    WdfWaitLockRelease(g_ControlInitLock);
    KdPrint(("Axon: Control device created\n"));
    return STATUS_SUCCESS;

Fail:
    if (deviceInit != NULL) {
        WdfDeviceInitFree(deviceInit);
    }
    g_Control.AttachedFilters--;
    WdfWaitLockRelease(g_ControlInitLock);
    KdPrint(("Axon: Control device creation failed 0x%08X\n", status));
    return status;
}

static VOID
AxonDestroyControlDeviceIfUnused(
    VOID
)
{
    WDFDEVICE toDelete = NULL;

    WdfWaitLockAcquire(g_ControlInitLock, NULL);
    if (g_Control.AttachedFilters > 0) {
        g_Control.AttachedFilters--;
    }
    if (g_Control.AttachedFilters == 0 && g_Control.ControlDevice != NULL) {
        toDelete = g_Control.ControlDevice;
        g_Control.ControlDevice = NULL;
        g_Control.PendingReadQueue = NULL;
    }
    WdfWaitLockRelease(g_ControlInitLock);

    if (toDelete != NULL) {
        WdfObjectDelete(toDelete);
        KdPrint(("Axon: Control device deleted\n"));
    }
}

static VOID
AxonCacheHardwareId(
    _In_ WDFDEVICE Device,
    _Inout_ PAXON_FILTER_CONTEXT Ctx
)
{
    NTSTATUS status;
    ULONG requiredBytes = 0;

    RtlZeroMemory(Ctx->HardwareId, sizeof(Ctx->HardwareId));
    Ctx->HardwareIdBytes = 0;

    status = WdfDeviceQueryProperty(
        Device,
        DevicePropertyHardwareID,
        sizeof(Ctx->HardwareId) - sizeof(WCHAR),
        Ctx->HardwareId,
        &requiredBytes
    );
    if (NT_SUCCESS(status) && requiredBytes > 0) {
        Ctx->HardwareIdBytes = requiredBytes;
    } else if (status == STATUS_BUFFER_TOO_SMALL) {
        Ctx->HardwareIdBytes = sizeof(Ctx->HardwareId) - sizeof(WCHAR);
    }
}

NTSTATUS
AxonEvtDeviceAdd(
    _In_ WDFDRIVER Driver,
    _Inout_ PWDFDEVICE_INIT DeviceInit
)
{
    NTSTATUS status;
    WDFDEVICE device;
    WDF_OBJECT_ATTRIBUTES deviceAttributes;
    WDF_PNPPOWER_EVENT_CALLBACKS pnpCallbacks;
    WDF_IO_QUEUE_CONFIG ioQueueConfig;
    WDF_OBJECT_ATTRIBUTES lockAttributes;
    WDF_DPC_CONFIG dpcConfig;
    WDF_OBJECT_ATTRIBUTES dpcAttributes;
    PAXON_FILTER_CONTEXT ctx;

    PAGED_CODE();

    // Mark as a PnP filter FDO so all unhandled requests pass straight down
    WdfFdoInitSetFilter(DeviceInit);

    WDF_PNPPOWER_EVENT_CALLBACKS_INIT(&pnpCallbacks);
    pnpCallbacks.EvtDeviceSelfManagedIoCleanup = AxonEvtSelfManagedIoCleanup;
    WdfDeviceInitSetPnpPowerEventCallbacks(DeviceInit, &pnpCallbacks);

    WDF_OBJECT_ATTRIBUTES_INIT_CONTEXT_TYPE(&deviceAttributes, AXON_FILTER_CONTEXT);
    deviceAttributes.EvtCleanupCallback = AxonEvtFilterCleanup;

    status = WdfDeviceCreate(&DeviceInit, &deviceAttributes, &device);
    if (!NT_SUCCESS(status)) {
        KdPrint(("Axon: WdfDeviceCreate failed 0x%08X\n", status));
        return status;
    }

    ctx = AxonGetFilterContext(device);
    RtlZeroMemory(ctx, sizeof(*ctx));
    ctx->Device = device;
    ExInitializeRundownProtection(&ctx->Rundown);

    WDF_OBJECT_ATTRIBUTES_INIT(&lockAttributes);
    lockAttributes.ParentObject = device;
    status = WdfSpinLockCreate(&lockAttributes, &ctx->InjectLock);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    WDF_DPC_CONFIG_INIT(&dpcConfig, AxonEvtInjectDpc);
    dpcConfig.AutomaticSerialization = FALSE;
    WDF_OBJECT_ATTRIBUTES_INIT(&dpcAttributes);
    dpcAttributes.ParentObject = device;
    status = WdfDpcCreate(&dpcConfig, &dpcAttributes, &ctx->InjectDpc);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    AxonCacheHardwareId(device, ctx);

    // Default queue intercepts InternalDeviceControl (CONNECT_DATA)
    WDF_IO_QUEUE_CONFIG_INIT_DEFAULT_QUEUE(&ioQueueConfig, WdfIoQueueDispatchParallel);
    ioQueueConfig.EvtIoInternalDeviceControl = AxonEvtInternalDeviceControl;

    status = WdfIoQueueCreate(
        device,
        &ioQueueConfig,
        WDF_NO_OBJECT_ATTRIBUTES,
        WDF_NO_HANDLE
    );
    if (!NT_SUCCESS(status)) {
        KdPrint(("Axon: WdfIoQueueCreate failed 0x%08X\n", status));
        return status;
    }

    status = AxonEnsureControlDevice(Driver);
    if (!NT_SUCCESS(status)) {
        return status;
    }
    ctx->CountedControlRef = TRUE;

    return STATUS_SUCCESS;
}

static VOID
AxonTeardownFilterSlot(
    _In_ PAXON_FILTER_CONTEXT Ctx
)
{
    ULONG deviceId = 0;

    if (Ctx->InjectLock != NULL) {
        WdfSpinLockAcquire(Ctx->InjectLock);
        if (Ctx->Stopping) {
            WdfSpinLockRelease(Ctx->InjectLock);
            return;
        }
        Ctx->Stopping = TRUE;
        WdfSpinLockRelease(Ctx->InjectLock);
    }

    WdfSpinLockAcquire(g_TableLock);
    deviceId = Ctx->DeviceId;
    if (deviceId >= 1 && deviceId <= AXON_MAX_DEVICES) {
        if (g_Slots[deviceId - 1] == Ctx) {
            g_Slots[deviceId - 1] = NULL;
        }
        Ctx->DeviceId = 0;
    }
    WdfSpinLockRelease(g_TableLock);

    // Wait for any in-flight IOCTL_AXON_SEND referencing this slot
    if (deviceId != 0) {
        ExWaitForRundownProtectionRelease(&Ctx->Rundown);
    }

    // Ensure no injection DPC is queued or running
    if (Ctx->InjectDpc != NULL) {
        WdfDpcCancel(Ctx->InjectDpc, TRUE);
    }
}

VOID
AxonEvtSelfManagedIoCleanup(
    _In_ WDFDEVICE Device
)
{
    PAGED_CODE();
    AxonTeardownFilterSlot(AxonGetFilterContext(Device));
}

VOID
AxonEvtFilterCleanup(
    _In_ WDFOBJECT Object
)
{
    WDFDEVICE device = (WDFDEVICE)Object;
    PAXON_FILTER_CONTEXT ctx = AxonGetFilterContext(device);
    AxonTeardownFilterSlot(ctx);
    if (ctx->CountedControlRef) {
        ctx->CountedControlRef = FALSE;
        AxonDestroyControlDeviceIfUnused();
    }
}

static ULONG
AxonAssignDeviceSlot(
    _In_ PAXON_FILTER_CONTEXT Ctx,
    _In_ ULONG Kind
)
{
    ULONG startIdx;
    ULONG endIdx;
    ULONG assigned = 0;

    if (Kind == AXON_DEVICE_KIND_KEYBOARD) {
        startIdx = 0;
        endIdx = AXON_MAX_KEYBOARDS;
    } else if (Kind == AXON_DEVICE_KIND_MOUSE) {
        startIdx = AXON_MAX_KEYBOARDS;
        endIdx = AXON_MAX_DEVICES;
    } else {
        return 0;
    }

    WdfSpinLockAcquire(g_TableLock);

    if (Ctx->DeviceId != 0) {
        assigned = Ctx->DeviceId;
        WdfSpinLockRelease(g_TableLock);
        return assigned;
    }

    for (ULONG i = startIdx; i < endIdx; i++) {
        if (g_Slots[i] == NULL) {
            g_Slots[i] = Ctx;
            Ctx->Kind = Kind;
            Ctx->DeviceId = i + 1;
            assigned = Ctx->DeviceId;
            break;
        }
    }

    WdfSpinLockRelease(g_TableLock);
    return assigned;
}

VOID
AxonEvtInternalDeviceControl(
    _In_ WDFQUEUE Queue,
    _In_ WDFREQUEST Request,
    _In_ size_t OutputBufferLength,
    _In_ size_t InputBufferLength,
    _In_ ULONG IoControlCode
)
{
    NTSTATUS status = STATUS_SUCCESS;
    WDFDEVICE device = WdfIoQueueGetDevice(Queue);
    PAXON_FILTER_CONTEXT ctx = AxonGetFilterContext(device);
    PCONNECT_DATA connectData = NULL;
    size_t length = 0;
    WDF_REQUEST_SEND_OPTIONS options;

    UNREFERENCED_PARAMETER(OutputBufferLength);
    UNREFERENCED_PARAMETER(InputBufferLength);

    switch (IoControlCode) {
    case IOCTL_INTERNAL_KEYBOARD_CONNECT:
        if (ctx->UpperConnectData.ClassService != NULL) {
            status = STATUS_SHARING_VIOLATION;
            WdfRequestComplete(Request, status);
            return;
        }
        status = WdfRequestRetrieveInputBuffer(
            Request,
            sizeof(CONNECT_DATA),
            (PVOID*)&connectData,
            &length
        );
        if (!NT_SUCCESS(status)) {
            WdfRequestComplete(Request, status);
            return;
        }

        ctx->UpperConnectData = *connectData;
        connectData->ClassDeviceObject = WdfDeviceWdmGetDeviceObject(device);
        connectData->ClassService = (PVOID)(ULONG_PTR)AxonKbdServiceCallback;

        {
            ULONG slot = AxonAssignDeviceSlot(ctx, AXON_DEVICE_KIND_KEYBOARD);
            UNREFERENCED_PARAMETER(slot);
            KdPrint(("Axon: Hooked keyboard slot %lu\n", slot));
        }
        break;

    case IOCTL_INTERNAL_MOUSE_CONNECT:
        if (ctx->UpperConnectData.ClassService != NULL) {
            status = STATUS_SHARING_VIOLATION;
            WdfRequestComplete(Request, status);
            return;
        }
        status = WdfRequestRetrieveInputBuffer(
            Request,
            sizeof(CONNECT_DATA),
            (PVOID*)&connectData,
            &length
        );
        if (!NT_SUCCESS(status)) {
            WdfRequestComplete(Request, status);
            return;
        }

        ctx->UpperConnectData = *connectData;
        connectData->ClassDeviceObject = WdfDeviceWdmGetDeviceObject(device);
        connectData->ClassService = (PVOID)(ULONG_PTR)AxonMouServiceCallback;

        {
            ULONG slot = AxonAssignDeviceSlot(ctx, AXON_DEVICE_KIND_MOUSE);
            UNREFERENCED_PARAMETER(slot);
            KdPrint(("Axon: Hooked mouse slot %lu\n", slot));
        }
        break;

    case IOCTL_INTERNAL_KEYBOARD_DISCONNECT:
    case IOCTL_INTERNAL_MOUSE_DISCONNECT:
        AxonTeardownFilterSlot(ctx);
        break;

    default:
        break;
    }

    WdfRequestFormatRequestUsingCurrentType(Request);
    WDF_REQUEST_SEND_OPTIONS_INIT(&options, WDF_REQUEST_SEND_OPTION_SEND_AND_FORGET);

    if (!WdfRequestSend(Request, WdfDeviceGetIoTarget(device), &options)) {
        status = WdfRequestGetStatus(Request);
        WdfRequestComplete(Request, status);
    }
}

static BOOLEAN
AxonPacketMatchesKeyboardFilter(
    _In_ USHORT FilterMask,
    _In_ const KEYBOARD_INPUT_DATA* Data
)
{
    USHORT bits = 0;

    if (FilterMask == AXON_FILTER_KEY_NONE) {
        return FALSE;
    }
    if (FilterMask == AXON_FILTER_KEY_ALL) {
        return TRUE;
    }

    if (Data->Flags & KEY_BREAK) {
        bits |= AXON_FILTER_KEY_UP;
    } else {
        bits |= AXON_FILTER_KEY_DOWN;
    }
    if (Data->Flags & KEY_E0) {
        bits |= AXON_FILTER_KEY_E0;
    }
    if (Data->Flags & KEY_E1) {
        bits |= AXON_FILTER_KEY_E1;
    }
    if (Data->Flags & KEY_TERMSRV_SET_LED) {
        bits |= AXON_FILTER_KEY_TERMSRV_SET_LED;
    }
    if (Data->Flags & KEY_TERMSRV_SHADOW) {
        bits |= AXON_FILTER_KEY_TERMSRV_SHADOW;
    }
    if (Data->Flags & KEY_TERMSRV_VKPACKET) {
        bits |= AXON_FILTER_KEY_TERMSRV_VKPACKET;
    }

    return (FilterMask & bits) != 0;
}

static BOOLEAN
AxonPacketMatchesMouseFilter(
    _In_ USHORT FilterMask,
    _In_ const MOUSE_INPUT_DATA* Data
)
{
    USHORT bits = 0;

    if (FilterMask == AXON_FILTER_MOUSE_NONE) {
        return FALSE;
    }
    if (FilterMask == AXON_FILTER_MOUSE_ALL) {
        return TRUE;
    }

    bits |= (Data->ButtonFlags & 0x0FFF);
    if (Data->LastX != 0 || Data->LastY != 0 || (Data->Flags & MOUSE_MOVE_ABSOLUTE)) {
        bits |= AXON_FILTER_MOUSE_MOVE;
    }

    return (FilterMask & bits) != 0;
}

// Delivers an intercepted stroke to a waiting IOCTL_AXON_WAIT_RECEIVE request
// or buffers it in the ring buffer. Returns FALSE if overflowed (caller passes
// the packet through to the OS so input cannot permanently stall).
static BOOLEAN
AxonDispatchInterceptedStroke(
    _In_ const AXON_STROKE_PACKET* Packet
)
{
    WDFREQUEST pendingReq = NULL;
    BOOLEAN accepted = FALSE;

    WdfSpinLockAcquire(g_Control.Lock);

    if (g_Control.ActiveClients <= 0) {
        WdfSpinLockRelease(g_Control.Lock);
        return FALSE;
    }

    if (g_Control.PendingReadQueue != NULL) {
        NTSTATUS qStatus = WdfIoQueueRetrieveNextRequest(
            g_Control.PendingReadQueue,
            &pendingReq
        );
        if (!NT_SUCCESS(qStatus)) {
            pendingReq = NULL;
        }
    }

    if (pendingReq != NULL) {
        accepted = TRUE;
    } else if (g_Control.RingCount < AXON_STROKE_RING_CAP) {
        g_Control.StrokeRing[g_Control.RingTail] = *Packet;
        g_Control.RingTail = (g_Control.RingTail + 1) % AXON_STROKE_RING_CAP;
        g_Control.RingCount++;
        accepted = TRUE;
    }

    WdfSpinLockRelease(g_Control.Lock);

    if (pendingReq != NULL) {
        PVOID outBuf = NULL;
        size_t outLen = 0;
        NTSTATUS status = WdfRequestRetrieveOutputBuffer(
            pendingReq,
            sizeof(AXON_STROKE_PACKET),
            &outBuf,
            &outLen
        );
        if (NT_SUCCESS(status)) {
            RtlCopyMemory(outBuf, Packet, sizeof(AXON_STROKE_PACKET));
            WdfRequestCompleteWithInformation(
                pendingReq,
                STATUS_SUCCESS,
                sizeof(AXON_STROKE_PACKET)
            );
        } else {
            WdfRequestComplete(pendingReq, status);
        }
    }

    return accepted;
}

VOID
AxonKbdServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PKEYBOARD_INPUT_DATA InputDataStart,
    _In_ PKEYBOARD_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
)
{
    WDFDEVICE device = WdfWdmDeviceGetWdfDeviceHandle(DeviceObject);
    PAXON_FILTER_CONTEXT ctx = AxonGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService =
        (PSERVICE_CALLBACK_ROUTINE)(ULONG_PTR)ctx->UpperConnectData.ClassService;
    PDEVICE_OBJECT upperDevice = ctx->UpperConnectData.ClassDeviceObject;

    ULONG deviceId = ctx->DeviceId;
    USHORT filterMask = AXON_FILTER_KEY_NONE;

    if (deviceId >= 1 && deviceId <= AXON_MAX_DEVICES) {
        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.ActiveClients > 0) {
            filterMask = g_Control.FilterMasks[deviceId - 1];
        }
        WdfSpinLockRelease(g_Control.Lock);
    }

    // Fast path: no filter active -> zero-copy passthrough
    if (filterMask == AXON_FILTER_KEY_NONE) {
        upperService(upperDevice, InputDataStart, InputDataEnd, InputDataConsumed);
        return;
    }

    KEYBOARD_INPUT_DATA passBuf[32];
    ULONG passCount = 0;
    ULONG interceptedCount = 0;
    ULONG upperTotalConsumed = 0;

    for (PKEYBOARD_INPUT_DATA cur = InputDataStart; cur < InputDataEnd; cur++) {
        BOOLEAN intercepted = FALSE;
        if (AxonPacketMatchesKeyboardFilter(filterMask, cur)) {
            AXON_STROKE_PACKET pkt;
            RtlZeroMemory(&pkt, sizeof(pkt));
            pkt.DeviceId = deviceId;
            pkt.Kind = AXON_DEVICE_KIND_KEYBOARD;
            pkt.Data.Key.Code = cur->MakeCode;
            pkt.Data.Key.State = cur->Flags;
            pkt.Data.Key.Information = cur->ExtraInformation;

            if (AxonDispatchInterceptedStroke(&pkt)) {
                intercepted = TRUE;
                interceptedCount++;
            }
        }

        if (!intercepted) {
            passBuf[passCount++] = *cur;
            if (passCount == RTL_NUMBER_OF(passBuf)) {
                ULONG consumed = 0;
                upperService(upperDevice, passBuf, passBuf + passCount, &consumed);
                upperTotalConsumed += consumed;
                passCount = 0;
            }
        }
    }

    if (passCount > 0) {
        ULONG consumed = 0;
        upperService(upperDevice, passBuf, passBuf + passCount, &consumed);
        upperTotalConsumed += consumed;
    }

    *InputDataConsumed = interceptedCount + upperTotalConsumed;
}

VOID
AxonMouServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PMOUSE_INPUT_DATA InputDataStart,
    _In_ PMOUSE_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
)
{
    WDFDEVICE device = WdfWdmDeviceGetWdfDeviceHandle(DeviceObject);
    PAXON_FILTER_CONTEXT ctx = AxonGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService =
        (PSERVICE_CALLBACK_ROUTINE)(ULONG_PTR)ctx->UpperConnectData.ClassService;
    PDEVICE_OBJECT upperDevice = ctx->UpperConnectData.ClassDeviceObject;

    ULONG deviceId = ctx->DeviceId;
    USHORT filterMask = AXON_FILTER_MOUSE_NONE;

    if (deviceId >= 1 && deviceId <= AXON_MAX_DEVICES) {
        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.ActiveClients > 0) {
            filterMask = g_Control.FilterMasks[deviceId - 1];
        }
        WdfSpinLockRelease(g_Control.Lock);
    }

    // Fast path: no filter active -> zero-copy passthrough
    if (filterMask == AXON_FILTER_MOUSE_NONE) {
        upperService(upperDevice, InputDataStart, InputDataEnd, InputDataConsumed);
        return;
    }

    MOUSE_INPUT_DATA passBuf[32];
    ULONG passCount = 0;
    ULONG interceptedCount = 0;
    ULONG upperTotalConsumed = 0;

    for (PMOUSE_INPUT_DATA cur = InputDataStart; cur < InputDataEnd; cur++) {
        BOOLEAN intercepted = FALSE;
        if (AxonPacketMatchesMouseFilter(filterMask, cur)) {
            AXON_STROKE_PACKET pkt;
            RtlZeroMemory(&pkt, sizeof(pkt));
            pkt.DeviceId = deviceId;
            pkt.Kind = AXON_DEVICE_KIND_MOUSE;
            pkt.Data.Mouse.State = cur->ButtonFlags;
            pkt.Data.Mouse.Flags = cur->Flags;
            pkt.Data.Mouse.Rolling = (SHORT)cur->ButtonData;
            pkt.Data.Mouse.X = cur->LastX;
            pkt.Data.Mouse.Y = cur->LastY;
            pkt.Data.Mouse.Information = cur->ExtraInformation;

            if (AxonDispatchInterceptedStroke(&pkt)) {
                intercepted = TRUE;
                interceptedCount++;
            }
        }

        if (!intercepted) {
            passBuf[passCount++] = *cur;
            if (passCount == RTL_NUMBER_OF(passBuf)) {
                ULONG consumed = 0;
                upperService(upperDevice, passBuf, passBuf + passCount, &consumed);
                upperTotalConsumed += consumed;
                passCount = 0;
            }
        }
    }

    if (passCount > 0) {
        ULONG consumed = 0;
        upperService(upperDevice, passBuf, passBuf + passCount, &consumed);
        upperTotalConsumed += consumed;
    }

    *InputDataConsumed = interceptedCount + upperTotalConsumed;
}

VOID
AxonEvtInjectDpc(
    _In_ WDFDPC Dpc
)
{
    WDFDEVICE device = (WDFDEVICE)WdfDpcGetParentObject(Dpc);
    PAXON_FILTER_CONTEXT ctx = AxonGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService;
    PDEVICE_OBJECT upperDevice;

    for (;;) {
        ULONG batchCount = 0;
        ULONG kind = AXON_DEVICE_KIND_NONE;
        KEYBOARD_INPUT_DATA kbdBatch[32];
        MOUSE_INPUT_DATA mouBatch[32];

        WdfSpinLockAcquire(ctx->InjectLock);
        if (ctx->Stopping || ctx->UpperConnectData.ClassService == NULL || ctx->InjectCount == 0) {
            WdfSpinLockRelease(ctx->InjectLock);
            return;
        }

        kind = ctx->Kind;
        upperService = (PSERVICE_CALLBACK_ROUTINE)(ULONG_PTR)ctx->UpperConnectData.ClassService;
        upperDevice = ctx->UpperConnectData.ClassDeviceObject;

        while (ctx->InjectCount > 0 && batchCount < 32) {
            if (kind == AXON_DEVICE_KIND_KEYBOARD) {
                kbdBatch[batchCount++] = ctx->InjectRing.Kbd[ctx->InjectHead];
            } else if (kind == AXON_DEVICE_KIND_MOUSE) {
                mouBatch[batchCount++] = ctx->InjectRing.Mou[ctx->InjectHead];
            } else {
                break;
            }
            ctx->InjectHead = (ctx->InjectHead + 1) % AXON_INJECT_RING_CAP;
            ctx->InjectCount--;
        }
        WdfSpinLockRelease(ctx->InjectLock);

        if (batchCount == 0) {
            return;
        }

        ULONG consumed = 0;
        if (kind == AXON_DEVICE_KIND_KEYBOARD) {
            upperService(upperDevice, kbdBatch, kbdBatch + batchCount, &consumed);
        } else if (kind == AXON_DEVICE_KIND_MOUSE) {
            upperService(upperDevice, mouBatch, mouBatch + batchCount, &consumed);
        }
    }
}

VOID
AxonEvtControlFileCreate(
    _In_ WDFDEVICE Device,
    _In_ WDFREQUEST Request,
    _In_ WDFFILEOBJECT FileObject
)
{
    UNREFERENCED_PARAMETER(Device);
    UNREFERENCED_PARAMETER(FileObject);

    WdfSpinLockAcquire(g_Control.Lock);
    g_Control.ActiveClients++;
    WdfSpinLockRelease(g_Control.Lock);

    WdfRequestComplete(Request, STATUS_SUCCESS);
}

VOID
AxonEvtControlFileClose(
    _In_ WDFFILEOBJECT FileObject
)
{
    UNREFERENCED_PARAMETER(FileObject);

    WdfSpinLockAcquire(g_Control.Lock);
    if (g_Control.ActiveClients > 0) {
        g_Control.ActiveClients--;
    }
    // Fail-safe: automatically restore normal passthrough when last client disconnects
    if (g_Control.ActiveClients == 0) {
        RtlZeroMemory(g_Control.FilterMasks, sizeof(g_Control.FilterMasks));
        g_Control.RingHead = 0;
        g_Control.RingTail = 0;
        g_Control.RingCount = 0;
    }
    WdfSpinLockRelease(g_Control.Lock);
}

static NTSTATUS
AxonHandleSendStroke(
    _In_ const AXON_STROKE_PACKET* Pkt
)
{
    PAXON_FILTER_CONTEXT ctx = NULL;
    BOOLEAN rundownAcquired = FALSE;
    NTSTATUS status = STATUS_SUCCESS;

    if (Pkt->DeviceId < 1 || Pkt->DeviceId > AXON_MAX_DEVICES) {
        return STATUS_INVALID_PARAMETER;
    }

    WdfSpinLockAcquire(g_TableLock);
    ctx = g_Slots[Pkt->DeviceId - 1];
    if (ctx != NULL) {
        rundownAcquired = ExAcquireRundownProtection(&ctx->Rundown);
    }
    WdfSpinLockRelease(g_TableLock);

    if (ctx == NULL || !rundownAcquired) {
        return STATUS_DEVICE_NOT_CONNECTED;
    }

    if ((ctx->Kind == AXON_DEVICE_KIND_KEYBOARD && Pkt->Kind != AXON_DEVICE_KIND_KEYBOARD) ||
        (ctx->Kind == AXON_DEVICE_KIND_MOUSE && Pkt->Kind != AXON_DEVICE_KIND_MOUSE)) {
        ExReleaseRundownProtection(&ctx->Rundown);
        return STATUS_INVALID_PARAMETER;
    }

    WdfSpinLockAcquire(ctx->InjectLock);
    if (ctx->Stopping || ctx->UpperConnectData.ClassService == NULL) {
        status = STATUS_DEVICE_NOT_CONNECTED;
    } else if (ctx->InjectCount >= AXON_INJECT_RING_CAP) {
        status = STATUS_INSUFFICIENT_RESOURCES;
    } else {
        if (ctx->Kind == AXON_DEVICE_KIND_KEYBOARD) {
            KEYBOARD_INPUT_DATA kd;
            RtlZeroMemory(&kd, sizeof(kd));
            kd.UnitId = 0;
            kd.MakeCode = Pkt->Data.Key.Code;
            kd.Flags = Pkt->Data.Key.State;
            kd.ExtraInformation = Pkt->Data.Key.Information;
            ctx->InjectRing.Kbd[ctx->InjectTail] = kd;
        } else {
            MOUSE_INPUT_DATA md;
            RtlZeroMemory(&md, sizeof(md));
            md.UnitId = 0;
            md.Flags = Pkt->Data.Mouse.Flags;
            md.ButtonFlags = Pkt->Data.Mouse.State;
            md.ButtonData = (USHORT)Pkt->Data.Mouse.Rolling;
            md.LastX = Pkt->Data.Mouse.X;
            md.LastY = Pkt->Data.Mouse.Y;
            md.ExtraInformation = Pkt->Data.Mouse.Information;
            ctx->InjectRing.Mou[ctx->InjectTail] = md;
        }
        ctx->InjectTail = (ctx->InjectTail + 1) % AXON_INJECT_RING_CAP;
        ctx->InjectCount++;
        WdfDpcEnqueue(ctx->InjectDpc);
    }
    WdfSpinLockRelease(ctx->InjectLock);

    ExReleaseRundownProtection(&ctx->Rundown);
    return status;
}

VOID
AxonEvtControlDeviceControl(
    _In_ WDFQUEUE Queue,
    _In_ WDFREQUEST Request,
    _In_ size_t OutputBufferLength,
    _In_ size_t InputBufferLength,
    _In_ ULONG IoControlCode
)
{
    NTSTATUS status = STATUS_SUCCESS;
    size_t bytesReturned = 0;

    UNREFERENCED_PARAMETER(Queue);
    UNREFERENCED_PARAMETER(OutputBufferLength);
    UNREFERENCED_PARAMETER(InputBufferLength);

    switch (IoControlCode) {
    case IOCTL_AXON_GET_VERSION: {
        PAXON_VERSION_INFO info = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*info), (PVOID*)&info, NULL);
        if (NT_SUCCESS(status)) {
            info->Version = AXON_DRIVER_VERSION;
            info->MaxKeyboards = AXON_MAX_KEYBOARDS;
            info->MaxMice = AXON_MAX_MICE;
            bytesReturned = sizeof(*info);
        }
        break;
    }

    case IOCTL_AXON_LIST_DEVICES: {
        PAXON_DEVICE_LIST list = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*list), (PVOID*)&list, NULL);
        if (NT_SUCCESS(status)) {
            ULONG kbdMask = 0;
            ULONG mouMask = 0;

            WdfSpinLockAcquire(g_TableLock);
            for (ULONG i = 0; i < AXON_MAX_KEYBOARDS; i++) {
                if (g_Slots[i] != NULL) {
                    kbdMask |= (1UL << i);
                }
            }
            for (ULONG i = 0; i < AXON_MAX_MICE; i++) {
                if (g_Slots[AXON_MAX_KEYBOARDS + i] != NULL) {
                    mouMask |= (1UL << i);
                }
            }
            WdfSpinLockRelease(g_TableLock);

            list->KeyboardMask = kbdMask;
            list->MouseMask = mouMask;
            bytesReturned = sizeof(*list);
        }
        break;
    }

    case IOCTL_AXON_SET_FILTER: {
        PAXON_FILTER_REQUEST req = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*req), (PVOID*)&req, NULL);
        if (NT_SUCCESS(status)) {
            if (req->DeviceId < 1 || req->DeviceId > AXON_MAX_DEVICES) {
                status = STATUS_INVALID_PARAMETER;
            } else {
                WdfSpinLockAcquire(g_Control.Lock);
                g_Control.FilterMasks[req->DeviceId - 1] = req->FilterMask;
                WdfSpinLockRelease(g_Control.Lock);
            }
        }
        break;
    }

    case IOCTL_AXON_GET_FILTER: {
        PAXON_FILTER_REQUEST inReq = NULL;
        PAXON_FILTER_REQUEST outReq = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inReq), (PVOID*)&inReq, NULL);
        if (NT_SUCCESS(status)) {
            status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*outReq), (PVOID*)&outReq, NULL);
        }
        if (NT_SUCCESS(status)) {
            if (inReq->DeviceId < 1 || inReq->DeviceId > AXON_MAX_DEVICES) {
                status = STATUS_INVALID_PARAMETER;
            } else {
                ULONG id = inReq->DeviceId;
                USHORT mask = 0;
                WdfSpinLockAcquire(g_Control.Lock);
                mask = g_Control.FilterMasks[id - 1];
                WdfSpinLockRelease(g_Control.Lock);

                outReq->DeviceId = id;
                outReq->FilterMask = mask;
                outReq->Reserved = 0;
                bytesReturned = sizeof(*outReq);
            }
        }
        break;
    }

    case IOCTL_AXON_RESET_FILTERS: {
        WdfSpinLockAcquire(g_Control.Lock);
        RtlZeroMemory(g_Control.FilterMasks, sizeof(g_Control.FilterMasks));
        g_Control.RingHead = 0;
        g_Control.RingTail = 0;
        g_Control.RingCount = 0;
        WdfSpinLockRelease(g_Control.Lock);
        break;
    }

    case IOCTL_AXON_GET_HARDWARE_ID: {
        PAXON_HWID_REQUEST inReq = NULL;
        PVOID outBuf = NULL;
        size_t outLen = 0;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inReq), (PVOID*)&inReq, NULL);
        if (NT_SUCCESS(status)) {
            status = WdfRequestRetrieveOutputBuffer(Request, sizeof(WCHAR), &outBuf, &outLen);
        }
        if (NT_SUCCESS(status)) {
            if (inReq->DeviceId < 1 || inReq->DeviceId > AXON_MAX_DEVICES) {
                status = STATUS_INVALID_PARAMETER;
            } else {
                PAXON_FILTER_CONTEXT ctx = NULL;
                BOOLEAN rundownAcquired = FALSE;
                WdfSpinLockAcquire(g_TableLock);
                ctx = g_Slots[inReq->DeviceId - 1];
                if (ctx != NULL) {
                    rundownAcquired = ExAcquireRundownProtection(&ctx->Rundown);
                }
                WdfSpinLockRelease(g_TableLock);

                if (ctx == NULL || !rundownAcquired) {
                    status = STATUS_DEVICE_NOT_CONNECTED;
                } else {
                    size_t copyBytes = ctx->HardwareIdBytes;
                    if (copyBytes > outLen) {
                        copyBytes = outLen;
                    }
                    if (copyBytes > 0) {
                        RtlCopyMemory(outBuf, ctx->HardwareId, copyBytes);
                    }
                    bytesReturned = copyBytes;
                    ExReleaseRundownProtection(&ctx->Rundown);
                }
            }
        }
        break;
    }

    case IOCTL_AXON_WAIT_RECEIVE: {
        PAXON_STROKE_PACKET outPkt = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*outPkt), (PVOID*)&outPkt, NULL);
        if (!NT_SUCCESS(status)) {
            break;
        }

        AXON_STROKE_PACKET popped;
        BOOLEAN hasBuffered = FALSE;
        RtlZeroMemory(&popped, sizeof(popped));

        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.RingCount > 0) {
            popped = g_Control.StrokeRing[g_Control.RingHead];
            g_Control.RingHead = (g_Control.RingHead + 1) % AXON_STROKE_RING_CAP;
            g_Control.RingCount--;
            hasBuffered = TRUE;
        } else if (g_Control.PendingReadQueue != NULL) {
            // Park in manual queue; completed directly when a stroke arrives
            status = WdfRequestForwardToIoQueue(Request, g_Control.PendingReadQueue);
            WdfSpinLockRelease(g_Control.Lock);
            if (!NT_SUCCESS(status)) {
                WdfRequestComplete(Request, status);
            }
            return;
        } else {
            status = STATUS_DEVICE_NOT_READY;
        }
        WdfSpinLockRelease(g_Control.Lock);

        if (hasBuffered) {
            *outPkt = popped;
            bytesReturned = sizeof(*outPkt);
        }
        break;
    }

    case IOCTL_AXON_SEND: {
        PAXON_STROKE_PACKET inPkt = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inPkt), (PVOID*)&inPkt, NULL);
        if (NT_SUCCESS(status)) {
            status = AxonHandleSendStroke(inPkt);
        }
        break;
    }

    default:
        status = STATUS_INVALID_DEVICE_REQUEST;
        break;
    }

    WdfRequestCompleteWithInformation(Request, status, bytesReturned);
}
