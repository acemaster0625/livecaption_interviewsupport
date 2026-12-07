"""Windows window discovery, keyboard input, and global shortcuts."""

from bisect import bisect_right
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from queue import Empty, SimpleQueue
import re
import struct
import subprocess
import threading
import time


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_window_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("active", wintypes.HWND),
        ("focus", wintypes.HWND),
        ("capture", wintypes.HWND),
        ("menu_owner", wintypes.HWND),
        ("move_size", wintypes.HWND),
        ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


def _bind(dll, name, result_type, *argument_types):
    function = getattr(dll, name)
    function.restype = result_type
    function.argtypes = argument_types
    return function


_enum_windows = _bind(_user32, "EnumWindows", wintypes.BOOL, _window_callback, wintypes.LPARAM)
_is_visible = _bind(_user32, "IsWindowVisible", wintypes.BOOL, wintypes.HWND)
_is_enabled = _bind(_user32, "IsWindowEnabled", wintypes.BOOL, wintypes.HWND)
_is_child = _bind(_user32, "IsChild", wintypes.BOOL, wintypes.HWND, wintypes.HWND)
_get_window = _bind(_user32, "GetWindow", wintypes.HWND, wintypes.HWND, wintypes.UINT)
_get_window_long = _bind(_user32, "GetWindowLongW", wintypes.LONG, wintypes.HWND, ctypes.c_int)
_window_class = _bind(_user32, "GetClassNameW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_foreground_window = _bind(_user32, "GetForegroundWindow", wintypes.HWND)
_gui_thread_info = _bind(
    _user32, "GetGUIThreadInfo", wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo),
)
_send_message_timeout = _bind(
    _user32, "SendMessageTimeoutW", ctypes.c_ssize_t,
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
)
_async_key_state = _bind(_user32, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
_window_pid = _bind(
    _user32, "GetWindowThreadProcessId", wintypes.DWORD,
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
)
_open_process = _bind(
    _kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
)
_process_image = _bind(
    _kernel32, "QueryFullProcessImageNameW", wintypes.BOOL,
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
)
_close_handle = _bind(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_system_directory = _bind(
    _kernel32, "GetSystemDirectoryW", wintypes.UINT, wintypes.LPWSTR, wintypes.UINT,
)

_QUERY_LIMITED_INFORMATION = 0x1000
_GW_OWNER = 4
_CAPTION_WINDOW_CLASS = "LiveCaptionsDesktopWindow"
_CAPTION_GLASS_CLASS = "LiveCaptionsDesktopGlassWindow"
_CAPTION_RESCAN_SECONDS = 0.5
_HELD_INPUT_KEYS = (0x01, 0x02, 0x04, 0x10, 0x11, 0x12, 0x5B, 0x5C)  # Mouse buttons, Shift, Ctrl, Alt, Win
_GUI_MENU_OR_MOVE_SIZE = 0x1E
_GWL_STYLE = -16
_ES_PASSWORD, _ES_READONLY, _ES_NUMBER = 0x0020, 0x0800, 0x2000
_EM_GETSEL = 0x00B0
_SCI_GETREADONLY = 2140
_SCI_GETSELECTIONS = 2570
_SCI_GETSELECTIONEMPTY = 2650
_SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT = 0x23
_EDITOR_QUERY_TIMEOUT_MS = 40
_cached_captions: tuple[tuple[int, int], ...] = ()
_next_caption_scan = 0.0


def _caption_executable() -> str:
    directory = ctypes.create_unicode_buffer(32768)
    length = _system_directory(directory, len(directory))
    if not 0 < length < len(directory):
        raise ctypes.WinError(ctypes.get_last_error())
    return os.path.join(directory.value, "LiveCaptions.exe")


_caption_path = _caption_executable()
_normalized_caption_path = os.path.normcase(_caption_path)


def _pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _window_pid(hwnd, ctypes.byref(pid))
    return pid.value


def _image_path(pid: int) -> str:
    process = _open_process(_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return ""

    try:
        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        return path.value if _process_image(process, 0, path, ctypes.byref(length)) else ""
    finally:
        _close_handle(process)


def _is_caption_process(pid: int) -> bool:
    image = os.path.normcase(_image_path(pid))
    if image == _normalized_caption_path:
        return True
    if os.path.basename(image) == "livecaptions.exe":
        try:
            # Windows also installs the System32 image as a WinSxS hardlink.
            return os.path.samefile(image, _caption_path)
        except OSError:
            pass
    return False


def _class_name(hwnd: int) -> str:
    name = ctypes.create_unicode_buffer(256)
    return name.value if _window_class(hwnd, name, len(name)) else ""


def caption_windows() -> tuple[int, ...]:
    """Return visible Windows Live Captions windows with the main window first."""
    global _cached_captions, _next_caption_scan

    now = time.monotonic()
    if now < _next_caption_scan:
        visible = tuple(hwnd for hwnd, pid in _cached_captions if _is_visible(hwnd) and _pid(hwnd) == pid)
        if visible or not _cached_captions:
            return visible
    _next_caption_scan = now + _CAPTION_RESCAN_SECONDS

    checked: dict[int, bool] = {}
    candidates = []

    @_window_callback
    def inspect_window(hwnd, _):
        if not _is_visible(hwnd):
            return True
        pid = _pid(hwnd)
        if not pid:
            return True
        if pid not in checked:
            checked[pid] = _is_caption_process(pid)
        if not checked[pid]:
            return True

        name = _class_name(hwnd)
        priority = (
            name != _CAPTION_WINDOW_CLASS,
            name == _CAPTION_GLASS_CLASS,
            bool(_get_window(hwnd, _GW_OWNER)),
        )
        candidates.append((priority, hwnd, pid))
        return True

    _enum_windows(inspect_window, 0)
    candidates.sort(key=lambda candidate: candidate[0])
    _cached_captions = tuple((hwnd, pid) for _, hwnd, pid in candidates)
    return tuple(hwnd for hwnd, _ in _cached_captions)


def caption_window() -> int | None:
    """Return the preferred visible Windows Live Captions window."""
    return next(iter(caption_windows()), None)


def foreground() -> tuple[int, int] | None:
    """Return the current foreground HWND and process ID."""
    hwnd = _foreground_window()
    pid = _pid(hwnd) if hwnd else 0
    return (hwnd, pid) if pid else None


def focused_window(expected_foreground: tuple[int, int]) -> int | None:
    """Return the focused HWND while the expected foreground window is active."""
    if foreground() != expected_foreground:
        return None
    root, pid = expected_foreground
    owner = wintypes.DWORD()
    thread = _window_pid(root, ctypes.byref(owner))
    if not thread or owner.value != pid:
        return None

    info = _GuiThreadInfo(size=ctypes.sizeof(_GuiThreadInfo))
    if not _gui_thread_info(thread, ctypes.byref(info)):
        return None
    if info.active != root or info.flags & _GUI_MENU_OR_MOVE_SIZE:
        return None
    editor = info.focus
    if (
        editor
        and (editor == root or _is_child(root, editor))
        and _pid(editor) == pid
        and _is_visible(editor)
        and _is_enabled(editor)
        and foreground() == expected_foreground
    ):
        return editor
    return None


def _editor_message(editor: int, message: int, wparam: int = 0, lparam: int = 0) -> int | None:
    result = ctypes.c_size_t()
    if _send_message_timeout(
        editor, message, wparam, lparam, _SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT,
        _EDITOR_QUERY_TIMEOUT_MS, ctypes.byref(result),
    ):
        return result.value
    return None


def focused_notepad_plus_plus_editor(expected_foreground: tuple[int, int]) -> int | None:
    """Identify a writable, focused Notepad++ Scintilla editor without UI Automation."""
    root, pid = expected_foreground
    editor = focused_window(expected_foreground)
    if not editor or _class_name(editor) != "Scintilla" or _class_name(root) != "Notepad++":
        return None
    if os.path.basename(_image_path(pid)).casefold() != "notepad++.exe":
        return None
    if (
        _editor_message(editor, _SCI_GETREADONLY) != 0
        or _editor_message(editor, _SCI_GETSELECTIONS) != 1
        or _editor_message(editor, _SCI_GETSELECTIONEMPTY) != 1
    ):
        return None
    return editor if focused_window(expected_foreground) == editor else None


def focused_native_editor(expected_foreground: tuple[int, int]) -> tuple[bool, int | None]:
    """Return whether the editor is recognized and its HWND if ready to paste."""
    editor = focused_window(expected_foreground)
    if not editor:
        return False, None
    name = _class_name(editor).casefold()
    if name == "scintilla" and _class_name(expected_foreground[0]) == "Notepad++":
        return True, focused_notepad_plus_plus_editor(expected_foreground)
    if name != "edit" and not name.startswith("richedit"):
        return False, None
    style = _get_window_long(editor, _GWL_STYLE)
    if not style or style & (_ES_PASSWORD | _ES_READONLY | _ES_NUMBER):
        return True, None

    start, end = wintypes.DWORD(0xFFFFFFFF), wintypes.DWORD(0xFFFFFFFE)
    if _editor_message(editor, _EM_GETSEL, ctypes.addressof(start), ctypes.addressof(end)) is None:
        return True, None
    if start.value != end.value:
        return True, None
    return True, editor if focused_window(expected_foreground) == editor else None


def typing_modifiers_pressed() -> bool:
    """Report whether a mouse button or shortcut modifier is physically down."""
    return any(_async_key_state(key) & 0x8000 for key in _HELD_INPUT_KEYS)


def open_captions() -> None:
    """Launch the built-in Windows Live Captions executable."""
    subprocess.Popen([_caption_path])


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HardwareInput(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _InputData(ctypes.Union):
    _fields_ = [("mouse", _MouseInput), ("keyboard", _KeyboardInput), ("hardware", _HardwareInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", _InputData)]


_send_input = _bind(
    _user32, "SendInput", wintypes.UINT, wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int,
)
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
MAX_BATCH_CHARACTERS = 128
# Match CRLF and explicit UTF-16 surrogate pairs before individual characters.
_CAPTION_CHARACTER = re.compile(r"\r\n|[\ud800-\udbff][\udc00-\udfff]|.", re.DOTALL)


@dataclass(frozen=True, slots=True)
class BatchResult:
    """Confirmed source prefix, plus any incomplete character or skipped focus check."""

    accepted: int
    uncertain: bool = False
    focus_changed: bool = False


def _unicode_key(code: int, flags: int) -> _Input:
    keyboard = _KeyboardInput(0, code, _KEYEVENTF_UNICODE | flags, 0, 0)
    return _Input(_INPUT_KEYBOARD, _InputData(keyboard=keyboard))


def _batch_end(text: str) -> int:
    end = min(len(text), MAX_BATCH_CHARACTERS)
    if end < len(text):
        tail = _CAPTION_CHARACTER.match(text, end - 1)
        if tail is not None and tail.end() > end:
            return end - 1
    return end


def send_caption_batch(text: str, *, expected_foreground: tuple[int, int]) -> BatchResult:
    """Submit up to 128 source characters and report the accepted prefix."""
    if not text:
        return BatchResult(0)

    end = _batch_end(text)
    inputs = []
    boundaries = [(0, 0)]
    for match in _CAPTION_CHARACTER.finditer(text, 0, end):
        character = match[0]
        # Windows captions may include visual line wraps. A space avoids triggering Enter.
        if character[0] in "\r\n":
            character = " "
        encoded = character.encode("utf-16-le", "surrogatepass")
        for (code,) in struct.iter_unpack("<H", encoded):
            inputs.append(_unicode_key(code, 0))
            inputs.append(_unicode_key(code, _KEYEVENTF_KEYUP))
        boundaries.append((len(inputs), match.end()))

    batch = (_Input * len(inputs))(*inputs)
    if expected_foreground is None or foreground() != expected_foreground:
        return BatchResult(0, focus_changed=True)

    inserted = _send_input(len(batch), batch, ctypes.sizeof(_Input))
    if not 0 <= inserted <= len(batch):
        return BatchResult(0, uncertain=True)

    boundary = bisect_right(boundaries, (inserted, end)) - 1
    confirmed_events, accepted = boundaries[boundary]
    return BatchResult(accepted, uncertain=confirmed_events != inserted)


def type_text(text: str, *, expected_foreground: tuple[int, int] | None = None) -> bool:
    """Type caption text and report whether Windows accepted every input event."""
    if not text:
        return True

    target = expected_foreground if expected_foreground is not None else foreground()
    if target is None:
        return False

    offset = 0
    while offset < len(text):
        chunk = text[offset:offset + MAX_BATCH_CHARACTERS + 1]
        result = send_caption_batch(chunk, expected_foreground=target)
        if result.accepted != _batch_end(chunk) or result.uncertain:
            return False
        offset += result.accepted

    return True


class _Message(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("lPrivate", wintypes.DWORD),
    ]


_register_hotkey = _bind(
    _user32, "RegisterHotKey", wintypes.BOOL, wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT,
)
_unregister_hotkey = _bind(_user32, "UnregisterHotKey", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
_peek_message = _bind(
    _user32, "PeekMessageW", wintypes.BOOL, ctypes.POINTER(_Message),
    wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
)
_get_message = _bind(
    _user32, "GetMessageW", wintypes.BOOL, ctypes.POINTER(_Message),
    wintypes.HWND, wintypes.UINT, wintypes.UINT,
)
_post_thread_message = _bind(
    _user32, "PostThreadMessageW", wintypes.BOOL,
    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
)

_WM_QUIT = 0x0012
_WM_HOTKEY = 0x0312
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000
_HOTKEYS = ((0x77, "F8", "paste"), (0x78, "F9", "toggle"), (0x79, "F10", "stop"), (0x7A, "F11", "reset"))


@dataclass(frozen=True)
class HotkeyAction:
    command: str
    focus: tuple[int, int, int] | None = None


class Hotkeys:
    """Receive shortcut events on a private Win32 message loop."""

    def __init__(self):
        self.errors: list[str] = []
        self._actions: SimpleQueue[HotkeyAction] = SimpleQueue()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="Caption shortcuts", daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        registered: dict[int, str] = {}
        message = _Message()
        modifiers = _MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT
        try:
            # Force creation of the message queue before another thread can post to it.
            _peek_message(ctypes.byref(message), None, 0, 0, 0)
            for identifier, (key, label, action) in enumerate(_HOTKEYS, start=1):
                if _register_hotkey(None, identifier, modifiers, key):
                    registered[identifier] = action
                else:
                    error = ctypes.get_last_error()
                    self.errors.append(f"Could not register Ctrl+Shift+{label} (Windows error {error}).")

            self._ready.set()
            while registered:
                result = _get_message(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    self.errors.append(f"The shortcut listener stopped (Windows error {ctypes.get_last_error()}).")
                if result <= 0:
                    break
                if message.message == _WM_HOTKEY and message.wParam in registered:
                    action = registered[message.wParam]
                    focus = None
                    if action == "paste":
                        window = foreground()
                        if window:
                            child = focused_window(window)
                            if child:
                                focus = (*window, child)
                    self._actions.put(HotkeyAction(action, focus))
        finally:
            for identifier in registered:
                _unregister_hotkey(None, identifier)
            self._ready.set()

    def poll(self) -> list[HotkeyAction]:
        actions = []
        while True:
            try:
                actions.append(self._actions.get_nowait())
            except Empty:
                return actions

    def close(self) -> None:
        if self._thread.is_alive():
            thread_id = self._thread.native_id
            if thread_id is not None:
                _post_thread_message(thread_id, _WM_QUIT, 0, 0)
            self._thread.join(timeout=1.0)
