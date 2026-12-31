"""Tells commands when Windows locks or unlocks this session. Does nothing elsewhere."""

import ctypes
import sys
from ctypes import wintypes

WM_NCDESTROY = 0x0082
WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_LOCK, WTS_SESSION_UNLOCK = 0x7, 0x8
NOTIFY_FOR_THIS_SESSION = 0
GWLP_WNDPROC = -4

_hooks = {}  # hwnd -> the callback, which Windows calls and Python must therefore keep alive


def watch(hwnd, commands, user32=None, wtsapi32=None) -> bool:
    """Call on the window's own thread. False: the lock state cannot be known, so treat it as locked."""
    if user32 is None:
        if sys.platform != "win32":
            return True
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
    LRESULT = wintypes.LPARAM
    wndproc = factory(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    for dll, name, args, result in (
        (wtsapi32, "WTSRegisterSessionNotification", [wintypes.HWND, wintypes.DWORD], wintypes.BOOL),
        (wtsapi32, "WTSUnRegisterSessionNotification", [wintypes.HWND], wintypes.BOOL),
        (user32, "SetWindowLongPtrW", [wintypes.HWND, ctypes.c_int, ctypes.c_void_p], ctypes.c_void_p),
        (user32, "CallWindowProcW",
         [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], LRESULT),
    ):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
    old = None

    def proc(window, message, wparam, lparam):
        if message == WM_WTSSESSION_CHANGE and wparam in (WTS_SESSION_LOCK, WTS_SESSION_UNLOCK):
            try:
                commands.lock() if wparam == WTS_SESSION_LOCK else commands.unlock()
            except Exception:  # nothing may escape into Windows
                pass
        elif message == WM_NCDESTROY:
            wtsapi32.WTSUnRegisterSessionNotification(window)
            user32.SetWindowLongPtrW(window, GWLP_WNDPROC, old)
        return user32.CallWindowProcW(old, window, message, wparam, lparam)

    callback = wndproc(proc)
    old = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(callback, ctypes.c_void_p))
    if not old:
        return False
    _hooks[hwnd] = callback
    return bool(wtsapi32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION))
