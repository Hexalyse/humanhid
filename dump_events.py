import pythoncom
import pyWinhook as pyHook


def on_input_event(event):
    # Checks LLKHF_INJECTED / LLMHF_INJECTED on low-level Windows hooks
    kind = "Injected" if event.Injected else "Real"
    print(f"{kind} input detected ({event.MessageName})")
    return True


def main():
    hm = pyHook.HookManager()
    hm.KeyDown = on_input_event
    hm.MouseLeftDown = on_input_event
    hm.HookKeyboard()
    hm.HookMouse()
    try:
        pythoncom.PumpMessages()
    except KeyboardInterrupt:
        pass
    finally:
        hm.UnhookKeyboard()
        hm.UnhookMouse()


if __name__ == "__main__":
    main()
