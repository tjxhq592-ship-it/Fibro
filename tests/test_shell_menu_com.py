"""Deterministic checks for native ctypes ABI and COM apartment ownership."""
import ctypes
import sys
from unittest.mock import MagicMock

import pytest

from app import shell_menu

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows ABI")


def test_native_function_signatures(monkeypatch):
    from ctypes.wintypes import HMENU
    ole, user = MagicMock(), MagicMock()
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: {"ole32": ole, "user32": user}[name])
    assert shell_menu._load_ole32() is ole
    assert shell_menu._load_user32() is user
    assert ole.CoInitialize.argtypes == [ctypes.c_void_p]
    assert ole.CoInitialize.restype is ctypes.c_long
    assert ole.CoUninitialize.argtypes == []
    assert ole.CoUninitialize.restype is None
    assert ole.CoTaskMemFree.argtypes == [ctypes.c_void_p]
    assert ole.CoTaskMemFree.restype is None
    assert user.CreatePopupMenu.restype is HMENU
    assert user.DestroyMenu.argtypes == [HMENU]


@pytest.mark.parametrize("method,args,expected", [
    ("show_shell_context_menu", (0, ["C:/synthetic/a.txt"], 0, 0), False),
    ("show_drag_drop_menu", (0, ["C:/synthetic/a.txt"], "C:/synthetic/dest", 0, 0), False),
    ("show_combined_menu", (0, ["C:/synthetic/a.txt"], 0, 0, []), (False, None)),
    ("show_new_menu", (0, "C:/synthetic", 0, 0, []), (False, None)),
])
@pytest.mark.parametrize("init_result", [0, 1, -2147417850])  # S_OK, S_FALSE, RPC_E_CHANGED_MODE
def test_apartment_reference_balanced(monkeypatch, method, args, expected, init_result):
    ole, shell, user = MagicMock(), MagicMock(), MagicMock()
    ole.IIDFromString.return_value = 0
    ole.CoInitialize.return_value = init_result
    # Bail out at parse; no native files, shell extension or registry touched.
    shell.SHParseDisplayName.return_value = -1
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: {
        "ole32": ole, "shell32": shell, "user32": user,
    }[name])
    assert getattr(shell_menu, method)(*args) == expected
    ole.CoInitialize.assert_called_once_with(None)
    if init_result in (0, 1):
        ole.CoUninitialize.assert_called_once_with()
        shell.SHParseDisplayName.assert_called_once()
        assert "/" not in shell.SHParseDisplayName.call_args.args[0].value
    else:
        ole.CoUninitialize.assert_not_called()
        shell.SHParseDisplayName.assert_not_called()


def test_apartment_unwinds_when_parse_raises(monkeypatch):
    ole, shell, user = MagicMock(), MagicMock(), MagicMock()
    ole.IIDFromString.return_value = 0
    ole.CoInitialize.return_value = 0
    shell.SHParseDisplayName.side_effect = OSError("synthetic parse error")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: {
        "ole32": ole, "shell32": shell, "user32": user,
    }[name])
    assert shell_menu.show_shell_context_menu(0, ["C:/synthetic/a.txt"], 0, 0) is False
    ole.CoUninitialize.assert_called_once_with()
