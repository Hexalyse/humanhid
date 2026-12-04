#include "driver.h"

#ifdef ALLOC_PRAGMA
#pragma alloc_text(INIT, DriverEntry)
#pragma alloc_text(PAGE, KifEvtDeviceAdd)
#pragma alloc_text(PAGE, KifEvtDriverUnload)
#pragma alloc_text(PAGE, KifEvtSelfManagedIoCleanup)
#endif

// Global driver state
static WDFDRIVER g_Driver = NULL;
static WDFWAITLOCK g_ControlInitLock = NULL;
static WDFSPINLOCK g_TableLock = NULL;
static PKIF_FILTER_CONTEXT g_Slots[KIF_MAX_DEVICES] = { 0 };
static KIF_CONTROL_STATE g_Control = { 0 };

// Forward declarations for helpers
static NTSTATUS KifEnsureControlDevice(_In_ WDFDRIVER Driver);
static VOID KifDestroyControlDeviceIfUnused(VOID);
static VOID KifTeardownFilterSlot(_In_ PKIF_FILTER_CONTEXT Ctx);
static BOOLEAN KifPacketMatchesKeyboardFilter(_In_ USHORT FilterMask, _In_ const KEYBOARD_INPUT_DATA* Data);
static BOOLEAN KifPacketMatchesMouseFilter(_In_ USHORT FilterMask, _In_ const MOUSE_INPUT_DATA* Data);
static BOOLEAN KifDispatchInterceptedStroke(_In_ const KIF_STROKE_PACKET* Packet);
static ULONG KifAssignDeviceSlot(_In_ PKIF_FILTER_CONTEXT Ctx, _In_ ULONG Kind);

NTSTATUS
DriverEntry(
    _In_ PDRIVER_OBJECT DriverObject,
    _In_ PUNICODE_STRING RegistryPath
)
{
    NTSTATUS status;
    WDF_DRIVER_CONFIG config;
    WDF_OBJECT_ATTRIBUTES attributes;

    WDF_DRIVER_CONFIG_INIT(&config, KifEvtDeviceAdd);
    config.EvtDriverUnload = KifEvtDriverUnload;

    status = WdfDriverCreate(
        DriverObject,
        RegistryPath,
        WDF_NO_OBJECT_ATTRIBUTES,
        &config,
        &g_Driver
    );
    if (!NT_SUCCESS(status)) {
        KdPrint(("KInputFilt: WdfDriverCreate failed 0x%08X\n", status));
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

    KdPrint(("KInputFilt: DriverEntry succeeded (v%u.%u)\n",
        (KIF_DRIVER_VERSION >> 16) & 0xFFFF,
        KIF_DRIVER_VERSION & 0xFFFF));

    return STATUS_SUCCESS;
}

VOID
KifEvtDriverUnload(
    _In_ WDFDRIVER Driver
)
{
    UNREFERENCED_PARAMETER(Driver);
    PAGED_CODE();
    KdPrint(("KInputFilt: Driver unloaded\n"));
}

static NTSTATUS
KifEnsureControlDevice(
    _In_ WDFDRIVER Driver
)
{
    NTSTATUS status = STATUS_SUCCESS;
    PWDFDEVICE_INIT deviceInit = NULL;
    WDFDEVICE controlDevice = NULL;
    WDF_FILEOBJECT_CONFIG fileConfig;
    WDF_IO_QUEUE_CONFIG queueConfig;
    WDF_IO_QUEUE_CONFIG pendingQueueConfig;
    DECLARE_CONST_UNICODE_STRING(ntName, KIF_NT_DEVICE_NAME);
    DECLARE_CONST_UNICODE_STRING(dosName, KIF_DOS_DEVICE_NAME);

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

    WdfDeviceInitSetDeviceType(deviceInit, FILE_DEVICE_KIF);
    WdfDeviceInitSetIoType(deviceInit, WdfDeviceIoBuffered);

    status = WdfDeviceInitAssignName(deviceInit, &ntName);
    if (!NT_SUCCESS(status)) {
        goto Fail;
    }

    WDF_FILEOBJECT_CONFIG_INIT(
        &fileConfig,
        KifEvtControlFileCreate,
        KifEvtControlFileClose,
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
    queueConfig.EvtIoDeviceControl = KifEvtControlDeviceControl;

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
    KdPrint(("KInputFilt: Control device created\n"));
    return STATUS_SUCCESS;

Fail:
    if (deviceInit != NULL) {
        WdfDeviceInitFree(deviceInit);
    }
    g_Control.AttachedFilters--;
    WdfWaitLockRelease(g_ControlInitLock);
    KdPrint(("KInputFilt: Control device creation failed 0x%08X\n", status));
    return status;
}

static VOID
KifDestroyControlDeviceIfUnused(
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
        KdPrint(("KInputFilt: Control device deleted\n"));
    }
}

static VOID
KifCacheHardwareId(
    _In_ WDFDEVICE Device,
    _Inout_ PKIF_FILTER_CONTEXT Ctx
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
        // Store truncated prefix safely
        Ctx->HardwareIdBytes = sizeof(Ctx->HardwareId) - sizeof(WCHAR);
    }
}

NTSTATUS
KifEvtDeviceAdd(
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
    PKIF_FILTER_CONTEXT ctx;

    PAGED_CODE();

    // Mark as a PnP filter FDO so all unhandled requests pass straight down
    WdfFdoInitSetFilter(DeviceInit);

    WDF_PNPPOWER_EVENT_CALLBACKS_INIT(&pnpCallbacks);
    pnpCallbacks.EvtDeviceSelfManagedIoCleanup = KifEvtSelfManagedIoCleanup;
    WdfDeviceInitSetPnpPowerEventCallbacks(DeviceInit, &pnpCallbacks);

    WDF_OBJECT_ATTRIBUTES_INIT_CONTEXT_TYPE(&deviceAttributes, KIF_FILTER_CONTEXT);
    deviceAttributes.EvtCleanupCallback = KifEvtFilterCleanup;

    status = WdfDeviceCreate(&DeviceInit, &deviceAttributes, &device);
    if (!NT_SUCCESS(status)) {
        KdPrint(("KInputFilt: WdfDeviceCreate failed 0x%08X\n", status));
        return status;
    }

    ctx = KifGetFilterContext(device);
    RtlZeroMemory(ctx, sizeof(*ctx));
    ctx->Device = device;
    ExInitializeRundownProtection(&ctx->Rundown);

    WDF_OBJECT_ATTRIBUTES_INIT(&lockAttributes);
    lockAttributes.ParentObject = device;
    status = WdfSpinLockCreate(&lockAttributes, &ctx->InjectLock);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    WDF_DPC_CONFIG_INIT(&dpcConfig, KifEvtInjectDpc);
    dpcConfig.AutomaticSerialization = FALSE;
    WDF_OBJECT_ATTRIBUTES_INIT(&dpcAttributes);
    dpcAttributes.ParentObject = device;
    status = WdfDpcCreate(&dpcConfig, &dpcAttributes, &ctx->InjectDpc);
    if (!NT_SUCCESS(status)) {
        return status;
    }

    KifCacheHardwareId(device, ctx);

    // Default queue intercepts InternalDeviceControl (CONNECT_DATA)
    WDF_IO_QUEUE_CONFIG_INIT_DEFAULT_QUEUE(&ioQueueConfig, WdfIoQueueDispatchParallel);
    ioQueueConfig.EvtIoInternalDeviceControl = KifEvtInternalDeviceControl;

    status = WdfIoQueueCreate(
        device,
        &ioQueueConfig,
        WDF_NO_OBJECT_ATTRIBUTES,
        WDF_NO_HANDLE
    );
    if (!NT_SUCCESS(status)) {
        KdPrint(("KInputFilt: WdfIoQueueCreate failed 0x%08X\n", status));
        return status;
    }

    status = KifEnsureControlDevice(Driver);
    if (!NT_SUCCESS(status)) {
        return status;
    }
    ctx->CountedControlRef = TRUE;

    return STATUS_SUCCESS;
}

static VOID
KifTeardownFilterSlot(
    _In_ PKIF_FILTER_CONTEXT Ctx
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
    if (deviceId >= 1 && deviceId <= KIF_MAX_DEVICES) {
        if (g_Slots[deviceId - 1] == Ctx) {
            g_Slots[deviceId - 1] = NULL;
        }
        Ctx->DeviceId = 0;
    }
    WdfSpinLockRelease(g_TableLock);

    // Wait for any in-flight IOCTL_KIF_SEND referencing this slot
    if (deviceId != 0) {
        ExWaitForRundownProtectionRelease(&Ctx->Rundown);
    }

    // Ensure no injection DPC is queued or running
    if (Ctx->InjectDpc != NULL) {
        WdfDpcCancel(Ctx->InjectDpc, TRUE);
    }
}

VOID
KifEvtSelfManagedIoCleanup(
    _In_ WDFDEVICE Device
)
{
    PAGED_CODE();
    KifTeardownFilterSlot(KifGetFilterContext(Device));
}

VOID
KifEvtFilterCleanup(
    _In_ WDFOBJECT Object
)
{
    WDFDEVICE device = (WDFDEVICE)Object;
    PKIF_FILTER_CONTEXT ctx = KifGetFilterContext(device);
    KifTeardownFilterSlot(ctx);
    if (ctx->CountedControlRef) {
        ctx->CountedControlRef = FALSE;
        KifDestroyControlDeviceIfUnused();
    }
}

static ULONG
KifAssignDeviceSlot(
    _In_ PKIF_FILTER_CONTEXT Ctx,
    _In_ ULONG Kind
)
{
    ULONG startIdx;
    ULONG endIdx;
    ULONG assigned = 0;

    if (Kind == KIF_DEVICE_KIND_KEYBOARD) {
        startIdx = 0;
        endIdx = KIF_MAX_KEYBOARDS;
    } else if (Kind == KIF_DEVICE_KIND_MOUSE) {
        startIdx = KIF_MAX_KEYBOARDS;
        endIdx = KIF_MAX_DEVICES;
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
KifEvtInternalDeviceControl(
    _In_ WDFQUEUE Queue,
    _In_ WDFREQUEST Request,
    _In_ size_t OutputBufferLength,
    _In_ size_t InputBufferLength,
    _In_ ULONG IoControlCode
)
{
    NTSTATUS status = STATUS_SUCCESS;
    WDFDEVICE device = WdfIoQueueGetDevice(Queue);
    PKIF_FILTER_CONTEXT ctx = KifGetFilterContext(device);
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
        connectData->ClassService = (PVOID)(ULONG_PTR)KifKbdServiceCallback;

        {
            ULONG slot = KifAssignDeviceSlot(ctx, KIF_DEVICE_KIND_KEYBOARD);
            UNREFERENCED_PARAMETER(slot);
            KdPrint(("KInputFilt: Hooked keyboard slot %lu\n", slot));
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
        connectData->ClassService = (PVOID)(ULONG_PTR)KifMouServiceCallback;

        {
            ULONG slot = KifAssignDeviceSlot(ctx, KIF_DEVICE_KIND_MOUSE);
            UNREFERENCED_PARAMETER(slot);
            KdPrint(("KInputFilt: Hooked mouse slot %lu\n", slot));
        }
        break;

    case IOCTL_INTERNAL_KEYBOARD_DISCONNECT:
    case IOCTL_INTERNAL_MOUSE_DISCONNECT:
        KifTeardownFilterSlot(ctx);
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
KifPacketMatchesKeyboardFilter(
    _In_ USHORT FilterMask,
    _In_ const KEYBOARD_INPUT_DATA* Data
)
{
    USHORT bits = 0;

    if (FilterMask == KIF_FILTER_KEY_NONE) {
        return FALSE;
    }
    if (FilterMask == KIF_FILTER_KEY_ALL) {
        return TRUE;
    }

    if (Data->Flags & KEY_BREAK) {
        bits |= KIF_FILTER_KEY_UP;
    } else {
        bits |= KIF_FILTER_KEY_DOWN;
    }
    if (Data->Flags & KEY_E0) {
        bits |= KIF_FILTER_KEY_E0;
    }
    if (Data->Flags & KEY_E1) {
        bits |= KIF_FILTER_KEY_E1;
    }
    if (Data->Flags & KEY_TERMSRV_SET_LED) {
        bits |= KIF_FILTER_KEY_TERMSRV_SET_LED;
    }
    if (Data->Flags & KEY_TERMSRV_SHADOW) {
        bits |= KIF_FILTER_KEY_TERMSRV_SHADOW;
    }
    if (Data->Flags & KEY_TERMSRV_VKPACKET) {
        bits |= KIF_FILTER_KEY_TERMSRV_VKPACKET;
    }

    return (FilterMask & bits) != 0;
}

static BOOLEAN
KifPacketMatchesMouseFilter(
    _In_ USHORT FilterMask,
    _In_ const MOUSE_INPUT_DATA* Data
)
{
    USHORT bits = 0;

    if (FilterMask == KIF_FILTER_MOUSE_NONE) {
        return FALSE;
    }
    if (FilterMask == KIF_FILTER_MOUSE_ALL) {
        return TRUE;
    }

    bits |= (Data->ButtonFlags & 0x0FFF);
    if (Data->LastX != 0 || Data->LastY != 0 || (Data->Flags & MOUSE_MOVE_ABSOLUTE)) {
        bits |= KIF_FILTER_MOUSE_MOVE;
    }

    return (FilterMask & bits) != 0;
}

// Delivers an intercepted stroke to a waiting IOCTL_KIF_WAIT_RECEIVE request
// or buffers it in the ring buffer. Returns FALSE if overflowed (caller passes
// the packet through to the OS so input cannot permanently stall).
static BOOLEAN
KifDispatchInterceptedStroke(
    _In_ const KIF_STROKE_PACKET* Packet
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
    } else if (g_Control.RingCount < KIF_STROKE_RING_CAP) {
        g_Control.StrokeRing[g_Control.RingTail] = *Packet;
        g_Control.RingTail = (g_Control.RingTail + 1) % KIF_STROKE_RING_CAP;
        g_Control.RingCount++;
        accepted = TRUE;
    }

    WdfSpinLockRelease(g_Control.Lock);

    if (pendingReq != NULL) {
        PVOID outBuf = NULL;
        size_t outLen = 0;
        NTSTATUS status = WdfRequestRetrieveOutputBuffer(
            pendingReq,
            sizeof(KIF_STROKE_PACKET),
            &outBuf,
            &outLen
        );
        if (NT_SUCCESS(status)) {
            RtlCopyMemory(outBuf, Packet, sizeof(KIF_STROKE_PACKET));
            WdfRequestCompleteWithInformation(
                pendingReq,
                STATUS_SUCCESS,
                sizeof(KIF_STROKE_PACKET)
            );
        } else {
            WdfRequestComplete(pendingReq, status);
        }
    }

    return accepted;
}

VOID
KifKbdServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PKEYBOARD_INPUT_DATA InputDataStart,
    _In_ PKEYBOARD_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
)
{
    WDFDEVICE device = WdfWdmDeviceGetWdfDeviceHandle(DeviceObject);
    PKIF_FILTER_CONTEXT ctx = KifGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService =
        (PSERVICE_CALLBACK_ROUTINE)(ULONG_PTR)ctx->UpperConnectData.ClassService;
    PDEVICE_OBJECT upperDevice = ctx->UpperConnectData.ClassDeviceObject;

    ULONG deviceId = ctx->DeviceId;
    USHORT filterMask = KIF_FILTER_KEY_NONE;

    if (deviceId >= 1 && deviceId <= KIF_MAX_DEVICES) {
        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.ActiveClients > 0) {
            filterMask = g_Control.FilterMasks[deviceId - 1];
        }
        WdfSpinLockRelease(g_Control.Lock);
    }

    // Fast path: no filter active -> zero-copy passthrough
    if (filterMask == KIF_FILTER_KEY_NONE) {
        upperService(upperDevice, InputDataStart, InputDataEnd, InputDataConsumed);
        return;
    }

    KEYBOARD_INPUT_DATA passBuf[32];
    ULONG passCount = 0;
    ULONG interceptedCount = 0;
    ULONG upperTotalConsumed = 0;

    for (PKEYBOARD_INPUT_DATA cur = InputDataStart; cur < InputDataEnd; cur++) {
        BOOLEAN intercepted = FALSE;
        if (KifPacketMatchesKeyboardFilter(filterMask, cur)) {
            KIF_STROKE_PACKET pkt;
            RtlZeroMemory(&pkt, sizeof(pkt));
            pkt.DeviceId = deviceId;
            pkt.Kind = KIF_DEVICE_KIND_KEYBOARD;
            pkt.Data.Key.Code = cur->MakeCode;
            pkt.Data.Key.State = cur->Flags;
            pkt.Data.Key.Information = cur->ExtraInformation;

            if (KifDispatchInterceptedStroke(&pkt)) {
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
KifMouServiceCallback(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PMOUSE_INPUT_DATA InputDataStart,
    _In_ PMOUSE_INPUT_DATA InputDataEnd,
    _Inout_ PULONG InputDataConsumed
)
{
    WDFDEVICE device = WdfWdmDeviceGetWdfDeviceHandle(DeviceObject);
    PKIF_FILTER_CONTEXT ctx = KifGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService =
        (PSERVICE_CALLBACK_ROUTINE)(ULONG_PTR)ctx->UpperConnectData.ClassService;
    PDEVICE_OBJECT upperDevice = ctx->UpperConnectData.ClassDeviceObject;

    ULONG deviceId = ctx->DeviceId;
    USHORT filterMask = KIF_FILTER_MOUSE_NONE;

    if (deviceId >= 1 && deviceId <= KIF_MAX_DEVICES) {
        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.ActiveClients > 0) {
            filterMask = g_Control.FilterMasks[deviceId - 1];
        }
        WdfSpinLockRelease(g_Control.Lock);
    }

    // Fast path: no filter active -> zero-copy passthrough
    if (filterMask == KIF_FILTER_MOUSE_NONE) {
        upperService(upperDevice, InputDataStart, InputDataEnd, InputDataConsumed);
        return;
    }

    MOUSE_INPUT_DATA passBuf[32];
    ULONG passCount = 0;
    ULONG interceptedCount = 0;
    ULONG upperTotalConsumed = 0;

    for (PMOUSE_INPUT_DATA cur = InputDataStart; cur < InputDataEnd; cur++) {
        BOOLEAN intercepted = FALSE;
        if (KifPacketMatchesMouseFilter(filterMask, cur)) {
            KIF_STROKE_PACKET pkt;
            RtlZeroMemory(&pkt, sizeof(pkt));
            pkt.DeviceId = deviceId;
            pkt.Kind = KIF_DEVICE_KIND_MOUSE;
            pkt.Data.Mouse.State = cur->ButtonFlags;
            pkt.Data.Mouse.Flags = cur->Flags;
            pkt.Data.Mouse.Rolling = (SHORT)cur->ButtonData;
            pkt.Data.Mouse.X = cur->LastX;
            pkt.Data.Mouse.Y = cur->LastY;
            pkt.Data.Mouse.Information = cur->ExtraInformation;

            if (KifDispatchInterceptedStroke(&pkt)) {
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
KifEvtInjectDpc(
    _In_ WDFDPC Dpc
)
{
    WDFDEVICE device = (WDFDEVICE)WdfDpcGetParentObject(Dpc);
    PKIF_FILTER_CONTEXT ctx = KifGetFilterContext(device);
    PSERVICE_CALLBACK_ROUTINE upperService;
    PDEVICE_OBJECT upperDevice;

    for (;;) {
        ULONG batchCount = 0;
        ULONG kind = KIF_DEVICE_KIND_NONE;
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
            if (kind == KIF_DEVICE_KIND_KEYBOARD) {
                kbdBatch[batchCount++] = ctx->InjectRing.Kbd[ctx->InjectHead];
            } else if (kind == KIF_DEVICE_KIND_MOUSE) {
                mouBatch[batchCount++] = ctx->InjectRing.Mou[ctx->InjectHead];
            } else {
                break;
            }
            ctx->InjectHead = (ctx->InjectHead + 1) % KIF_INJECT_RING_CAP;
            ctx->InjectCount--;
        }
        WdfSpinLockRelease(ctx->InjectLock);

        if (batchCount == 0) {
            return;
        }

        ULONG consumed = 0;
        if (kind == KIF_DEVICE_KIND_KEYBOARD) {
            upperService(upperDevice, kbdBatch, kbdBatch + batchCount, &consumed);
        } else if (kind == KIF_DEVICE_KIND_MOUSE) {
            upperService(upperDevice, mouBatch, mouBatch + batchCount, &consumed);
        }
    }
}

VOID
KifEvtControlFileCreate(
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
KifEvtControlFileClose(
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
KifHandleSendStroke(
    _In_ const KIF_STROKE_PACKET* Pkt
)
{
    PKIF_FILTER_CONTEXT ctx = NULL;
    BOOLEAN rundownAcquired = FALSE;
    NTSTATUS status = STATUS_SUCCESS;

    if (Pkt->DeviceId < 1 || Pkt->DeviceId > KIF_MAX_DEVICES) {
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

    if ((ctx->Kind == KIF_DEVICE_KIND_KEYBOARD && Pkt->Kind != KIF_DEVICE_KIND_KEYBOARD) ||
        (ctx->Kind == KIF_DEVICE_KIND_MOUSE && Pkt->Kind != KIF_DEVICE_KIND_MOUSE)) {
        ExReleaseRundownProtection(&ctx->Rundown);
        return STATUS_INVALID_PARAMETER;
    }

    WdfSpinLockAcquire(ctx->InjectLock);
    if (ctx->Stopping || ctx->UpperConnectData.ClassService == NULL) {
        status = STATUS_DEVICE_NOT_CONNECTED;
    } else if (ctx->InjectCount >= KIF_INJECT_RING_CAP) {
        status = STATUS_INSUFFICIENT_RESOURCES;
    } else {
        if (ctx->Kind == KIF_DEVICE_KIND_KEYBOARD) {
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
        ctx->InjectTail = (ctx->InjectTail + 1) % KIF_INJECT_RING_CAP;
        ctx->InjectCount++;
        WdfDpcEnqueue(ctx->InjectDpc);
    }
    WdfSpinLockRelease(ctx->InjectLock);

    ExReleaseRundownProtection(&ctx->Rundown);
    return status;
}

VOID
KifEvtControlDeviceControl(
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
    case IOCTL_KIF_GET_VERSION: {
        PKIF_VERSION_INFO info = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*info), (PVOID*)&info, NULL);
        if (NT_SUCCESS(status)) {
            info->Version = KIF_DRIVER_VERSION;
            info->MaxKeyboards = KIF_MAX_KEYBOARDS;
            info->MaxMice = KIF_MAX_MICE;
            bytesReturned = sizeof(*info);
        }
        break;
    }

    case IOCTL_KIF_LIST_DEVICES: {
        PKIF_DEVICE_LIST list = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*list), (PVOID*)&list, NULL);
        if (NT_SUCCESS(status)) {
            ULONG kbdMask = 0;
            ULONG mouMask = 0;

            WdfSpinLockAcquire(g_TableLock);
            for (ULONG i = 0; i < KIF_MAX_KEYBOARDS; i++) {
                if (g_Slots[i] != NULL) {
                    kbdMask |= (1UL << i);
                }
            }
            for (ULONG i = 0; i < KIF_MAX_MICE; i++) {
                if (g_Slots[KIF_MAX_KEYBOARDS + i] != NULL) {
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

    case IOCTL_KIF_SET_FILTER: {
        PKIF_FILTER_REQUEST req = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*req), (PVOID*)&req, NULL);
        if (NT_SUCCESS(status)) {
            if (req->DeviceId < 1 || req->DeviceId > KIF_MAX_DEVICES) {
                status = STATUS_INVALID_PARAMETER;
            } else {
                WdfSpinLockAcquire(g_Control.Lock);
                g_Control.FilterMasks[req->DeviceId - 1] = req->FilterMask;
                WdfSpinLockRelease(g_Control.Lock);
            }
        }
        break;
    }

    case IOCTL_KIF_GET_FILTER: {
        PKIF_FILTER_REQUEST inReq = NULL;
        PKIF_FILTER_REQUEST outReq = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inReq), (PVOID*)&inReq, NULL);
        if (NT_SUCCESS(status)) {
            status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*outReq), (PVOID*)&outReq, NULL);
        }
        if (NT_SUCCESS(status)) {
            if (inReq->DeviceId < 1 || inReq->DeviceId > KIF_MAX_DEVICES) {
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

    case IOCTL_KIF_RESET_FILTERS: {
        WdfSpinLockAcquire(g_Control.Lock);
        RtlZeroMemory(g_Control.FilterMasks, sizeof(g_Control.FilterMasks));
        g_Control.RingHead = 0;
        g_Control.RingTail = 0;
        g_Control.RingCount = 0;
        WdfSpinLockRelease(g_Control.Lock);
        break;
    }

    case IOCTL_KIF_GET_HARDWARE_ID: {
        PKIF_HWID_REQUEST inReq = NULL;
        PVOID outBuf = NULL;
        size_t outLen = 0;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inReq), (PVOID*)&inReq, NULL);
        if (NT_SUCCESS(status)) {
            status = WdfRequestRetrieveOutputBuffer(Request, sizeof(WCHAR), &outBuf, &outLen);
        }
        if (NT_SUCCESS(status)) {
            if (inReq->DeviceId < 1 || inReq->DeviceId > KIF_MAX_DEVICES) {
                status = STATUS_INVALID_PARAMETER;
            } else {
                PKIF_FILTER_CONTEXT ctx = NULL;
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

    case IOCTL_KIF_WAIT_RECEIVE: {
        PKIF_STROKE_PACKET outPkt = NULL;
        status = WdfRequestRetrieveOutputBuffer(Request, sizeof(*outPkt), (PVOID*)&outPkt, NULL);
        if (!NT_SUCCESS(status)) {
            break;
        }

        KIF_STROKE_PACKET popped;
        BOOLEAN hasBuffered = FALSE;
        RtlZeroMemory(&popped, sizeof(popped));

        WdfSpinLockAcquire(g_Control.Lock);
        if (g_Control.RingCount > 0) {
            popped = g_Control.StrokeRing[g_Control.RingHead];
            g_Control.RingHead = (g_Control.RingHead + 1) % KIF_STROKE_RING_CAP;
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

    case IOCTL_KIF_SEND: {
        PKIF_STROKE_PACKET inPkt = NULL;
        status = WdfRequestRetrieveInputBuffer(Request, sizeof(*inPkt), (PVOID*)&inPkt, NULL);
        if (NT_SUCCESS(status)) {
            status = KifHandleSendStroke(inPkt);
        }
        break;
    }

    default:
        status = STATUS_INVALID_DEVICE_REQUEST;
        break;
    }

    WdfRequestCompleteWithInformation(Request, status, bytesReturned);
}
