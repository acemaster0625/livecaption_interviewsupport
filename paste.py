"""Send a normal paste shortcut while preserving the user's clipboard."""

from collections import deque
from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import re
import time
from typing import Literal

from win32 import (
    _INPUT_KEYBOARD,
    _KEYEVENTF_KEYUP,
    _Input,
    _InputData,
    _KeyboardInput,
    _async_key_state,
    _bind,
    _kernel32,
    _send_input,
    _user32,
    typing_modifiers_pressed,
)


PasteResult = Literal["sent", "focus_changed", "retry", "blocked", "uncertain", "unsupported"]

_open_clipboard = _bind(_user32, "OpenClipboard", wintypes.BOOL, wintypes.HWND)
_close_clipboard = _bind(_user32, "CloseClipboard", wintypes.BOOL)
_empty_clipboard = _bind(_user32, "EmptyClipboard", wintypes.BOOL)
_clipboard_owner = _bind(_user32, "GetClipboardOwner", wintypes.HWND)
_clipboard_sequence = _bind(_user32, "GetClipboardSequenceNumber", wintypes.DWORD)
_enum_formats = _bind(_user32, "EnumClipboardFormats", wintypes.UINT, wintypes.UINT)
_get_data = _bind(_user32, "GetClipboardData", wintypes.HANDLE, wintypes.UINT)
_set_data = _bind(_user32, "SetClipboardData", wintypes.HANDLE, wintypes.UINT, wintypes.HANDLE)
_register_format = _bind(_user32, "RegisterClipboardFormatW", wintypes.UINT, wintypes.LPCWSTR)
_global_alloc = _bind(_kernel32, "GlobalAlloc", wintypes.HGLOBAL, wintypes.UINT, ctypes.c_size_t)
_global_free = _bind(_kernel32, "GlobalFree", wintypes.HGLOBAL, wintypes.HGLOBAL)
_global_size = _bind(_kernel32, "GlobalSize", ctypes.c_size_t, wintypes.HGLOBAL)
_global_lock = _bind(_kernel32, "GlobalLock", ctypes.c_void_p, wintypes.HGLOBAL)
_global_unlock = _bind(_kernel32, "GlobalUnlock", wintypes.BOOL, wintypes.HGLOBAL)

_UNICODE_TEXT = 13
_MOVEABLE = 0x0002
_GLOBAL_FORMATS = {1, 7, 8, _UNICODE_TEXT, 15, 16, 17}  # TEXT, OEMTEXT, DIB, HDROP, LOCALE, DIBV5
_EXCLUDE_FORMAT = "ExcludeClipboardContentFromMonitorProcessing"
_REGISTERED_GLOBAL_FORMATS = (
    "HTML Format", "Rich Text Format", "PNG", _EXCLUDE_FORMAT,
    "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard",
)
_MAX_BACKUP_BYTES = 32 * 1024 * 1024
_RESTORE_DELAY = 0.4
_SHUTDOWN_TIMEOUT = 0.8
_VK_CONTROL, _VK_V = 0x11, 0x56


def _allocate(data: bytes | int, size: int) -> int:
    handle = _global_alloc(_MOVEABLE, size)
    if not handle:
        raise OSError("Could not allocate clipboard memory.")
    pointer = _global_lock(handle)
    if not pointer:
        _global_free(handle)
        raise OSError("Could not lock clipboard memory.")
    try:
        ctypes.memmove(pointer, data, size)
    finally:
        _global_unlock(handle)
    return handle


def _formats():
    format_id = 0
    while True:
        ctypes.set_last_error(0)
        format_id = _enum_formats(format_id)
        if not format_id:
            if ctypes.get_last_error():
                raise OSError("Could not enumerate clipboard formats.")
            return
        yield format_id


@dataclass
class _Backup:
    data: deque[tuple[int, int]]
    sequence: int = 0
    restore_at: float = 0.0
    restoring: bool = False

    def free(self) -> None:
        while self.data:
            _, handle = self.data.popleft()
            _global_free(handle)


def _key(key: int, flags: int = 0) -> _Input:
    keyboard = _KeyboardInput(key, 0, flags, 0, 0)
    return _Input(_INPUT_KEYBOARD, _InputData(keyboard=keyboard))


def _send(*keys: _Input) -> int:
    inputs = (_Input * len(keys))(*keys)
    return _send_input(len(inputs), inputs, ctypes.sizeof(_Input))


def _input_busy() -> bool:
    return typing_modifiers_pressed() or bool(_async_key_state(_VK_V) & 0x8000)


class PasteClipboard:
    """Use one worker thread to paste, service, and close this clipboard session."""

    def __init__(self, owner_hwnd: int):
        self._owner = owner_hwnd
        self._backup: _Backup | None = None
        registered = {name: _register_format(name) for name in _REGISTERED_GLOBAL_FORMATS}
        self._exclude = registered[_EXCLUDE_FORMAT]
        self._supported = _GLOBAL_FORMATS | (set(registered.values()) - {0})

    def _make_backup(self) -> _Backup:
        format_ids = list(_formats())
        if any(format_id not in self._supported for format_id in format_ids):
            # Unknown formats can be live OLE data or handles other than HGLOBAL.
            raise OSError("Clipboard contains a format that cannot be copied safely.")

        backup = _Backup(deque())
        remaining_bytes = _MAX_BACKUP_BYTES
        try:
            for format_id in format_ids:
                handle = _get_data(format_id)
                size = _global_size(handle) if handle else 0
                if not 0 < size <= remaining_bytes:
                    raise OSError("Clipboard data is unavailable or too large to preserve.")
                pointer = _global_lock(handle)
                if not pointer:
                    raise OSError("Could not read existing clipboard data.")
                try:
                    backup.data.append((format_id, _allocate(pointer, size)))
                finally:
                    _global_unlock(handle)
                remaining_bytes -= size
        except BaseException:
            backup.free()
            raise
        return backup

    def _record_sequence(self) -> None:
        if self._backup is not None:
            sequence = _clipboard_sequence()
            if sequence and _clipboard_owner() == self._owner:
                self._backup.sequence = sequence
            else:
                self._discard_backup()

    def _discard_backup(self) -> None:
        if self._backup is not None:
            self._backup.free()
            self._backup = None

    def _still_owns_clipboard(self) -> bool:
        return (
            self._backup is not None
            and _clipboard_owner() == self._owner
            and _clipboard_sequence() == self._backup.sequence
        )

    def _stage(self, text: str) -> Literal["ready", "retry", "unsupported"]:
        caption = re.sub(r"\r\n|\r|\n", "\r\n", text).encode("utf-16-le", "surrogatepass") + b"\0\0"
        marker = content = None
        try:
            marker = _allocate(b"\x01", 1)
            content = _allocate(caption, len(caption))
            if not _open_clipboard(self._owner):
                return "retry"
            try:
                try:
                    backup = self._make_backup()
                except OSError:
                    return "unsupported"
                if not _empty_clipboard():
                    backup.free()
                    return "retry"
                self._backup = backup
                if not _set_data(self._exclude, marker):
                    return "retry"
                marker = None
                if not _set_data(_UNICODE_TEXT, content):
                    return "retry"
                content = None
                return "ready"
            finally:
                _close_clipboard()
                self._record_sequence()
        except OSError:
            return "retry"
        finally:
            if marker:
                _global_free(marker)
            if content:
                _global_free(content)

    def paste(self, text: str, still_focused: Callable[[], bool]) -> PasteResult:
        """Paste one batch after confirming focus and clipboard ownership."""
        if not self.service():
            return "retry"
        if not self._owner or not self._exclude or not text or "\0" in text:
            return "unsupported"
        if not still_focused():
            return "focus_changed"
        if _input_busy():
            return "retry"

        stage = self._stage(text)
        try:
            if stage != "ready":
                return stage
            if not still_focused():
                return "focus_changed"
            if _input_busy() or not self._still_owns_clipboard():
                return "retry"
            release_v = _key(_VK_V, _KEYEVENTF_KEYUP)
            release_ctrl = _key(_VK_CONTROL, _KEYEVENTF_KEYUP)
            sent = _send(_key(_VK_CONTROL), _key(_VK_V), release_v, release_ctrl)
            if sent >= 2:
                self._backup.restore_at = time.monotonic() + _RESTORE_DELAY
            if sent == 4:
                return "sent"
            if sent == 0:
                return "blocked"
            if sent == 2:
                _send(release_v, release_ctrl)
            elif sent in (1, 3):
                _send(release_ctrl)
            return "retry" if sent == 1 else "uncertain"
        finally:
            self.service()

    def service(self) -> bool:
        """Restore the prior clipboard when due. True means the session is idle."""
        backup = self._backup
        if backup is None:
            return True
        if time.monotonic() < backup.restore_at or not _open_clipboard(self._owner):
            return False
        try:
            # Recheck inside the clipboard lock so a newer Copy always wins.
            if not self._still_owns_clipboard():
                self._discard_backup()
                return True
            if not backup.restoring:
                if not _empty_clipboard():
                    return False
                backup.restoring = True
            while backup.data:
                format_id, handle = backup.data[0]
                if not _set_data(format_id, handle):
                    return False
                backup.data.popleft()  # Windows owns a successfully installed handle.
            self._backup = None
            return True
        finally:
            _close_clipboard()
            if backup.restoring:
                self._record_sequence()

    def close(self) -> bool:
        """Give a pending paste time to land and retry a busy clipboard briefly."""
        deadline = time.monotonic() + _SHUTDOWN_TIMEOUT
        while not self.service():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.02, remaining))
        return True
