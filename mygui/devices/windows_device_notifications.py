"""Small optional WM_DEVICECHANGE bridge for USB device interfaces.

The bridge reports only device paths. Device identity matching and all hardware
validation remain owned by DeviceMonitor. Non-Windows systems rely on the
existing device health listeners.
"""

import ctypes
import re
import sys
import threading
import time
from ctypes import wintypes

from PyQt5.QtCore import QAbstractNativeEventFilter, QObject, pyqtSignal


_USB_DEVICE_INTERFACE = "A5DCBF10-6530-11D2-901F-00C04FB951ED"


def _configure_device_notification_apis(user32):
    """Declare pointer-sized Win32 signatures (HDEVNOTIFY/HWND are handles)."""
    register = user32.RegisterDeviceNotificationW
    register.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD)
    register.restype = ctypes.c_void_p
    unregister = user32.UnregisterDeviceNotification
    unregister.argtypes = (ctypes.c_void_p,)
    unregister.restype = wintypes.BOOL
    return register, unregister


def classify_usb_device_path(path):
    upper = str(path or "").upper().replace("#", "\\")
    match = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", upper)
    if not match:
        return "UNKNOWN"  # APx identity is confirmed by its own API if a session exists.
    vid, pid = match.groups()
    if (vid, pid) == ("1AB1", "0E11"):
        return "PSU"
    if (vid, pid) == ("1AB1", "0C94"):
        return "DMM"
    if (vid, pid) == ("0699", "03C4"):
        return "OSC"
    if vid == "0483":
        return "MCU"
    return "UNKNOWN"


class _Guid(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _DeviceBroadcastInterface(ctypes.Structure):
    _fields_ = [("dbcc_size", wintypes.DWORD), ("dbcc_devicetype", wintypes.DWORD),
                ("dbcc_reserved", wintypes.DWORD), ("dbcc_classguid", _Guid),
                ("dbcc_name", wintypes.WCHAR * 1)]


class _DeviceInterfaceFilter(ctypes.Structure):
    _fields_ = [("dbcc_size", wintypes.DWORD), ("dbcc_devicetype", wintypes.DWORD),
                ("dbcc_reserved", wintypes.DWORD), ("dbcc_classguid", _Guid),
                ("dbcc_name", wintypes.WCHAR * 1)]


def _parse_guid(value):
    import uuid
    raw = uuid.UUID(value).bytes_le
    return _Guid.from_buffer_copy(raw)


class WindowsUsbDeviceNotifications(QObject, QAbstractNativeEventFilter):
    """Register one native device-interface notification on an existing HWND."""
    device_changed = pyqtSignal(str, str, str, float)

    def __init__(self, app, hwnd, parent=None):
        QObject.__init__(self, parent)
        QAbstractNativeEventFilter.__init__(self)
        self._app = app
        self._notification = None
        self._installed = False
        self._lock = threading.RLock()
        if sys.platform != "win32" or not hwnd:
            return
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        filter_data = _DeviceInterfaceFilter()
        filter_data.dbcc_size = ctypes.sizeof(filter_data)
        filter_data.dbcc_devicetype = 5  # DBT_DEVTYP_DEVICEINTERFACE
        filter_data.dbcc_classguid = _parse_guid(_USB_DEVICE_INTERFACE)
        register, _unregister = _configure_device_notification_apis(user32)
        self._notification = register(
            ctypes.c_void_p(int(hwnd)), ctypes.byref(filter_data), 0
        )  # DEVICE_NOTIFY_WINDOW_HANDLE
        if not self._notification:
            error = ctypes.get_last_error()
            print(f"[DEVICE PNP] RegisterDeviceNotificationW failed: {error}", flush=True)
            raise ctypes.WinError(error)
        app.installNativeEventFilter(self)
        self._installed = True

    def nativeEventFilter(self, event_type, message):
        if not self._installed:
            return False, 0
        try:
            msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
            if msg.message != 0x0219:  # WM_DEVICECHANGE
                return False, 0
            if msg.wParam not in (0x8000, 0x8004):  # ARRIVAL / REMOVECOMPLETE
                return False, 0
            pointer = int(msg.lParam or 0)
            if not pointer:
                return False, 0
            header = ctypes.cast(pointer, ctypes.POINTER(_DeviceBroadcastInterface)).contents
            if header.dbcc_devicetype != 5 or header.dbcc_size < 30:
                return False, 0
            path = ctypes.wstring_at(pointer + 28)
            key = classify_usb_device_path(path)
            action = "arrived" if msg.wParam == 0x8000 else "removed"
            self.device_changed.emit(action, key, path, time.perf_counter())
        except Exception as exc:
            print(f"[DEVICE PNP] notification decode failed: {type(exc).__name__}: {exc}", flush=True)
        return False, 0

    def close(self):
        with self._lock:
            if self._installed:
                self._app.removeNativeEventFilter(self)
                self._installed = False
            if not self._notification:
                return True
            try:
                _register, unregister = _configure_device_notification_apis(
                    ctypes.WinDLL("user32", use_last_error=True)
                )
                handle_value = getattr(self._notification, "value", self._notification)
                succeeded = unregister(ctypes.c_void_p(int(handle_value)))
                if not succeeded:
                    error = ctypes.get_last_error()
                    print(
                        f"[DEVICE PNP] UnregisterDeviceNotification failed: {error}",
                        flush=True,
                    )
                    raise ctypes.WinError(error)
                self._notification = None
                print("[DEVICE PNP] device-interface notification unregistered", flush=True)
                return True
            except Exception as exc:
                print(
                    f"[DEVICE PNP] notification shutdown failed: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                raise
