"""Isolated native Windows shell integration probe; no visible popup or action."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import shell_menu


def _drain_gui_messages(user32):
    """Mirror a GUI apartment's normal message loop before final teardown.

    Require an idle interval after queued callbacks drain; do not sleep in the
    application or suppress native diagnostics. Bound the test to two seconds.
    """
    msg = wintypes.MSG()
    deadline = time.monotonic() + 2
    idle_until = time.monotonic() + 0.1
    while time.monotonic() < deadline:
        if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
            idle_until = time.monotonic() + 0.1
        elif time.monotonic() >= idle_until:
            return
        else:
            time.sleep(0.005)
    raise RuntimeError("GUI STA did not become idle before deadline")


@contextmanager
def _cancel_popup():
    """Cancel the final menu only, record its actual HMENU, and restore ctypes."""
    real = ctypes.WinDLL
    cancelled = []

    def cancel_popup(menu, *args):
        assert menu
        cancelled.append(menu)
        return 0

    class FakeUser32:
        def __init__(self, dll):
            self.dll = dll

        def __getattr__(self, name):
            if name == "TrackPopupMenuEx":
                return cancel_popup
            return getattr(self.dll, name)

    def patched(name, *args, **kwargs):
        dll = real(name, *args, **kwargs)
        return FakeUser32(dll) if name == "user32" else dll

    ctypes.WinDLL = patched
    try:
        yield cancelled
    finally:
        ctypes.WinDLL = real


def main(folder: Path):
    real = ctypes.WinDLL
    ole32 = real("ole32")
    ole32.OleInitialize.argtypes = [ctypes.c_void_p]
    ole32.OleInitialize.restype = ctypes.c_long
    ole32.OleUninitialize.argtypes = []
    ole32.OleUninitialize.restype = None

    user32 = real("user32")
    user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
        wintypes.UINT, wintypes.UINT,
    ]
    user32.PeekMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        wintypes.INT, wintypes.INT, wintypes.INT, wintypes.INT,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    # Fibro normally runs inside a GUI-thread OLE apartment. Keep its
    # independent reference alive while the menu acquires/releases its own
    # reference, then service deferred callbacks before closing the apartment.
    # Both reference counts are released; no native exception is filtered.
    assert ole32.OleInitialize(None) in (0, 1)
    hwnd = None
    try:
        hwnd = user32.CreateWindowExW(
            0, "STATIC", "Fibro test owner", 0, 0, 0, 1, 1,
            None, None, None, None,
        )
        assert hwnd
        f = folder / "a.txt"
        f.write_text("x", encoding="utf-8")
        fwd = f.as_posix()
        with _cancel_popup() as cancelled:
            assert shell_menu.show_shell_context_menu(hwnd, [fwd], 100, 100)
            assert len(cancelled) == 1
        _drain_gui_messages(user32)
    finally:
        try:
            if hwnd:
                assert user32.DestroyWindow(hwnd)
        finally:
            ole32.OleUninitialize()
    print("native-menu-cancelled-and-sta-closed")


def qt_main(folder: Path):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QWidget

    # Explicitly override the offscreen backend inherited from the pytest
    # environment, since that backend does not supply a true native owner.
    app = QApplication(["Fibro native menu probe", "-platform", "windows"])
    owner = None
    try:
        assert app.platformName() == "windows"
        app.setQuitOnLastWindowClosed(False)
        owner = QWidget()
        hwnd = int(owner.winId())
        assert hwnd and not owner.isVisible()
        user32 = ctypes.WinDLL("user32")
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        assert user32.IsWindow(hwnd)

        f = folder / "qt-a.txt"
        f.write_text("synthetic", encoding="utf-8")
        result = []
        reached_teardown = []

        def finish():
            owner.close()
            reached_teardown.append(True)
            app.quit()

        def attempt():
            with _cancel_popup() as cancelled:
                ok = shell_menu.show_shell_context_menu(hwnd, [f.as_posix()], 100, 100)
                result.append((ok, len(cancelled)))
            # Keep the real Qt dispatcher running to service deferred native
            # callbacks (not a sleep, and no change to application behavior).
            QTimer.singleShot(300, finish)

        QTimer.singleShot(0, attempt)
        QTimer.singleShot(8000, app.quit)  # failure watchdog, not a pass path
        assert app.exec() == 0
        assert result == [(True, 1)]
        assert reached_teardown == [True]
    finally:
        if owner is not None:
            owner.close()
            del owner
        # Explicitly tear down Qt's platform and GUI-owned COM/OLE reference.
        app.shutdown()
    print("qt-menu-cancelled-and-app-closed")


if __name__ == "__main__":
    mode = sys.argv[2]
    assert mode in ("native", "qt")
    (main if mode == "native" else qt_main)(Path(sys.argv[1]))
