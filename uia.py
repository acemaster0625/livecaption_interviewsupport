"""Read Windows Live Captions and identify editable targets with UI Automation."""

import ctypes as ct
from contextlib import contextmanager
from ctypes import wintypes as wt
from threading import get_ident
from time import monotonic
from uuid import UUID


_PTR = ct.c_void_p
_HRESULT = ct.c_int32
_LONG = ct.c_int32
_PTR_OUT = ct.POINTER(_PTR)
_VT_I4, _VT_BSTR, _VT_BOOL, _VT_INT = 3, 8, 11, 22
_PROCESS_ID, _CONTROL_TYPE, _NAME = 30002, 30003, 30005
_HAS_FOCUS, _ENABLED, _AUTOMATION_ID, _CLASS_NAME = 30008, 30010, 30011, 30012
_PASSWORD, _OFFSCREEN = 30019, 30022
_EDIT, _DOCUMENT = 50004, 50030
_TEXT_HOSTS = (_EDIT, _DOCUMENT, 50025, 50026, 50033)  # Custom, Group, Pane
_VALUE_PATTERN, _TEXT_PATTERN, _TEXT_PATTERN2 = 10002, 10014, 10024
_IS_READ_ONLY = 40015
_DESCENDANTS = 4
_CAPTION_ID = "CaptionsTextBlock"
_READY_CAPTION_ID = "ReadyToCaptionTextBlock"
_BROWSER_NAVIGATION_IDS = {"addresseditbox", "omnibox", "urlbar-input", "searchbar-textbox"}
_BROWSER_NAVIGATION_CLASSES = {"omniboxviewviews", "locationbarview"}
_BROWSER_NAVIGATION_NAMES = {"address and search bar", "search or enter address"}


class _Guid(ct.Structure):
    _fields_ = [
        ("data1", ct.c_uint32),
        ("data2", ct.c_uint16),
        ("data3", ct.c_uint16),
        ("data4", ct.c_ubyte * 8),
    ]


class _VariantData(ct.Union):
    # The pointer pair reserves the full VARIANT record storage on x64.
    _fields_ = [
        ("integer", _LONG),
        ("boolean", ct.c_int16),
        ("bstr", _PTR),
        ("record", _PTR * 2),
        ("alignment", ct.c_int64),
    ]


class _Variant(ct.Structure):
    _fields_ = [
        ("type", ct.c_uint16),
        ("reserved", ct.c_uint16 * 3),
        ("data", _VariantData),
    ]


_CLSID_AUTOMATION = _Guid.from_buffer_copy(UUID("ff48dba4-60ef-4201-aa87-54103eef594e").bytes_le)
_IID_AUTOMATION = _Guid.from_buffer_copy(UUID("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee").bytes_le)
_IID_VALUE_PATTERN = _Guid.from_buffer_copy(UUID("a94cd8b1-0844-4cd6-9d2d-640537ab39e9").bytes_le)
_IID_TEXT_PATTERN = _Guid.from_buffer_copy(UUID("32eba289-3583-42c9-9c59-3b6d9a1e9b6a").bytes_le)
_IID_TEXT_PATTERN2 = _Guid.from_buffer_copy(UUID("506a921a-fcc9-409f-b23b-37eb74106872").bytes_le)


def _configure(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


def _check(status):
    if status < 0:
        raise OSError(f"Windows UI Automation returned HRESULT 0x{status & 0xFFFFFFFF:08X}")


def _call(interface, slot, result, arguments, *values):
    # The method slots follow the interfaces in the Windows SDK UIAutomationClient.h.
    vtable = ct.cast(interface, ct.POINTER(ct.POINTER(_PTR))).contents
    function = ct.WINFUNCTYPE(result, _PTR, *arguments)(vtable[slot])
    return function(interface, *values)


def _release(interface):
    if interface:
        _call(interface, 2, wt.ULONG, ())  # IUnknown::Release


@contextmanager
def _owned(interface):
    try:
        yield interface
    finally:
        _release(interface)


def _output(interface, slot, arguments=(), values=(), result_type=_PTR):
    result = result_type()
    status = _call(interface, slot, _HRESULT, (*arguments, ct.POINTER(result_type)), *values, ct.byref(result))
    _check(status)
    return result.value


class Automation:
    """Own a native UI Automation client on one worker thread."""

    def __init__(self):
        self._thread = None
        self._client = _PTR()
        self._caption_condition = None
        self._caption_element = None
        self._caption_ready = False
        self._caption_hwnd = 0
        self._caption_refresh = 0.0

    def __enter__(self):
        if self._thread is not None:
            raise RuntimeError("The UI Automation client is already open.")

        # Restrict DLL lookup to Windows' system directory.
        ole32 = ct.WinDLL("ole32", winmode=0x800)
        oleaut32 = ct.WinDLL("oleaut32", winmode=0x800)
        co_initialize = _configure(ole32, "CoInitializeEx", _HRESULT, _PTR, wt.DWORD)
        self._co_uninitialize = _configure(ole32, "CoUninitialize", None)
        co_create = _configure(ole32, "CoCreateInstance", _HRESULT, ct.POINTER(_Guid), _PTR, wt.DWORD, ct.POINTER(_Guid), _PTR_OUT)
        self._bstr_len = _configure(oleaut32, "SysStringLen", wt.UINT, _PTR)
        self._free_bstr = _configure(oleaut32, "SysFreeString", None, _PTR)
        self._clear_variant = _configure(oleaut32, "VariantClear", _HRESULT, ct.POINTER(_Variant))
        self._array_dimension = _configure(oleaut32, "SafeArrayGetDim", wt.UINT, _PTR)
        self._array_type = _configure(oleaut32, "SafeArrayGetVartype", _HRESULT, _PTR, ct.POINTER(ct.c_uint16))
        self._array_lower = _configure(oleaut32, "SafeArrayGetLBound", _HRESULT, _PTR, wt.UINT, ct.POINTER(_LONG))
        self._array_upper = _configure(oleaut32, "SafeArrayGetUBound", _HRESULT, _PTR, wt.UINT, ct.POINTER(_LONG))
        self._array_item = _configure(oleaut32, "SafeArrayGetElement", _HRESULT, _PTR, ct.POINTER(_LONG), _PTR)
        self._array_destroy = _configure(oleaut32, "SafeArrayDestroy", _HRESULT, _PTR)

        _check(co_initialize(None, 0))  # COINIT_MULTITHREADED
        try:
            _check(co_create(ct.byref(_CLSID_AUTOMATION), None, 1, ct.byref(_IID_AUTOMATION), ct.byref(self._client)))
            self._caption_condition = _output(self._client, 21)  # CreateTrueCondition
        except BaseException:
            self._close()
            raise
        self._thread = get_ident()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._require_thread()
        self._close()

    def _close(self):
        self._clear_caption_element()
        _release(self._caption_condition)
        _release(self._client)
        self._caption_condition = None
        self._client = _PTR()
        self._thread = None
        self._co_uninitialize()

    def _require_thread(self):
        if self._thread != get_ident():
            raise RuntimeError("Use the UI Automation client inside its context on the owning thread.")

    def _clear_caption_element(self):
        _release(self._caption_element)
        self._caption_element = None
        self._caption_ready = False
        self._caption_hwnd = 0

    def _decode_bstr(self, value):
        return ct.wstring_at(value, self._bstr_len(value)) if value else ""

    def _variant_value(self, interface, slot, identifier):
        value = _Variant()
        try:
            _check(_call(interface, slot, _HRESULT, (_LONG, ct.POINTER(_Variant)), identifier, ct.byref(value)))
            if value.type == _VT_I4:
                return value.data.integer
            if value.type == _VT_BOOL:
                return bool(value.data.boolean)
            if value.type == _VT_BSTR:
                return self._decode_bstr(value.data.bstr)
            return None
        finally:
            self._clear_variant(ct.byref(value))

    def _property(self, element, identifier):
        return self._variant_value(element, 10, identifier)  # GetCurrentPropertyValue

    @staticmethod
    def _pattern(element, pattern, iid):
        # IUIAutomationElement::GetCurrentPatternAs
        try:
            return _output(element, 14, (_LONG, ct.POINTER(_Guid)), (pattern, ct.byref(iid)))
        except OSError:
            return None

    @contextmanager
    def _document_range(self, element):
        with _owned(self._pattern(element, _TEXT_PATTERN, _IID_TEXT_PATTERN)) as pattern:
            document = _output(pattern, 7) if pattern else None  # get_DocumentRange
            with _owned(document):
                yield document

    def _pattern_text(self, pattern, slot, arguments=(), values=()):
        text = _output(pattern, slot, arguments, values)
        try:
            return self._decode_bstr(text)
        finally:
            self._free_bstr(text)

    def _read_caption_element(self, element):
        try:
            with self._document_range(element) as document:
                if document:
                    text = self._pattern_text(document, 12, (_LONG,), (32768,))  # GetText
                    if text:
                        return text
        except (OSError, UnicodeError):
            pass

        try:
            with _owned(self._pattern(element, _VALUE_PATTERN, _IID_VALUE_PATTERN)) as pattern:
                if pattern:
                    text = self._pattern_text(pattern, 4)  # get_CurrentValue
                    if text:
                        return text
        except (OSError, UnicodeError):
            pass

        name = self._property(element, _NAME)
        return name if isinstance(name, str) else ""

    def _find_caption_element(self, hwnd):
        ready = False
        # IUIAutomation::ElementFromHandle
        with _owned(_output(self._client, 6, (wt.HWND,), (hwnd,))) as root:
            if not root:
                return None, ready
            # IUIAutomationElement::FindAll
            children = _output(root, 6, (_LONG, _PTR), (_DESCENDANTS, self._caption_condition))
            with _owned(children):
                length = _output(children, 3, result_type=_LONG) if children else 0
                for index in range(length):
                    child = None
                    match = False
                    try:
                        child = _output(children, 4, (_LONG,), (index,))  # GetElement
                        if child:
                            identifier = self._property(child, _AUTOMATION_ID)
                            match = identifier == _CAPTION_ID
                            if identifier == _READY_CAPTION_ID:
                                ready = True
                    except (OSError, UnicodeError):
                        # An unrelated element can disappear while the tree is being enumerated.
                        continue
                    finally:
                        if not match:
                            _release(child)
                    if match:
                        return child, True
        return None, ready

    def read_caption(self, hwnd: int) -> str | None:
        """Read the caption element in the supplied Live Captions window."""
        self._require_thread()
        try:
            now = monotonic()
            if self._caption_hwnd != hwnd or now >= self._caption_refresh:
                self._clear_caption_element()
                if hwnd:
                    self._caption_element, self._caption_ready = self._find_caption_element(hwnd)
                self._caption_hwnd = hwnd
                self._caption_refresh = now + (2.0 if self._caption_element else 0.5)
            if self._caption_element:
                identifier = self._property(self._caption_element, _AUTOMATION_ID)
                if identifier == _CAPTION_ID:
                    return self._read_caption_element(self._caption_element)
                self._clear_caption_element()
                return "" if identifier == _READY_CAPTION_ID else None
            if self._caption_ready:
                return ""
        except (OSError, UnicodeError):
            # The window or its current accessibility provider may have exited.
            self._clear_caption_element()
        return None

    def _value_read_only(self, element):
        try:
            with _owned(self._pattern(element, _VALUE_PATTERN, _IID_VALUE_PATTERN)) as pattern:
                if pattern:
                    return bool(_output(pattern, 5, result_type=wt.BOOL))  # get_CurrentIsReadOnly
        except OSError:
            pass
        return None

    def _selection_state(self, pattern):
        """Check whether the provider reports a caret or selected text."""
        try:
            with _owned(_output(pattern, 5)) as ranges:  # GetSelection
                count = _output(ranges, 3, result_type=_LONG) if ranges else 0
                if count > 1:
                    return False, None
                if count == 1:
                    with _owned(_output(ranges, 4, (_LONG,), (0,))) as selection:
                        if selection:
                            # Compare the start and end without reading the editor contents.
                            distance = _output(selection, 5, (_LONG, _PTR, _LONG), (0, selection, 1), _LONG)
                            if distance != 0:
                                return False, None
                            return True, self._variant_value(selection, 9, _IS_READ_ONLY)
        except OSError:
            pass
        return None, None

    def _caret_state(self, pattern):
        try:
            active = wt.BOOL()
            caret = _output(pattern, 10, (ct.POINTER(wt.BOOL),), (ct.byref(active),))  # GetCaretRange
            with _owned(caret):
                if active.value and caret:
                    return True, self._variant_value(caret, 9, _IS_READ_ONLY)
        except OSError:
            pass
        return False, None

    def _allows_insertion(self, element, control) -> bool | None:
        """Return None when the provider cannot establish editability."""
        value_read_only = self._value_read_only(element)
        if value_read_only is True:
            return False
        writable_value = value_read_only is False and control in (_EDIT, _DOCUMENT)

        with _owned(self._pattern(element, _TEXT_PATTERN2, _IID_TEXT_PATTERN2)) as text2:
            text = None if text2 else self._pattern(element, _TEXT_PATTERN, _IID_TEXT_PATTERN)
            with _owned(text):
                pattern = text2 or text
                if not pattern:
                    return True if writable_value else None

                at_point, read_only = self._selection_state(pattern)
                if at_point is False:
                    return False
                if read_only is not None:
                    return read_only is False

                if text2:
                    active, read_only = self._caret_state(text2)
                    if read_only is not None:
                        return read_only is False
                    at_point = at_point or active

                if writable_value:
                    return True
                with _owned(_output(pattern, 7)) as document:  # get_DocumentRange
                    if document:
                        read_only = self._variant_value(document, 9, _IS_READ_ONLY)
                        if read_only is True or (read_only is False and at_point):
                            return not read_only
        return None

    def _safe_focus(self, element, process_id):
        if not element or self._property(element, _PROCESS_ID) != process_id:
            return False
        if (
            self._property(element, _HAS_FOCUS) is not True
            or self._property(element, _ENABLED) is not True
            or self._property(element, _PASSWORD) is not False
            or self._property(element, _OFFSCREEN) is not False
        ):
            return False

        for identifier, excluded in (
            (_AUTOMATION_ID, _BROWSER_NAVIGATION_IDS),
            (_CLASS_NAME, _BROWSER_NAVIGATION_CLASSES),
            (_NAME, _BROWSER_NAVIGATION_NAMES),
        ):
            label = self._property(element, identifier)
            if isinstance(label, str) and label.casefold() in excluded:
                return False
        return True

    def _runtime_id(self, element):
        runtime_id = _output(element, 4)  # GetRuntimeId
        if not runtime_id:
            return None
        try:
            if self._array_dimension(runtime_id) != 1:
                return None
            array_type = ct.c_uint16()
            _check(self._array_type(runtime_id, ct.byref(array_type)))
            if array_type.value not in (_VT_I4, _VT_INT):
                return None
            lower, upper = _LONG(), _LONG()
            _check(self._array_lower(runtime_id, 1, ct.byref(lower)))
            _check(self._array_upper(runtime_id, 1, ct.byref(upper)))
            values = []
            for index in range(lower.value, upper.value + 1):
                item = _LONG()
                _check(self._array_item(runtime_id, ct.byref(_LONG(index)), ct.byref(item)))
                values.append(item.value)
            return tuple(values) if values else None
        finally:
            self._array_destroy(runtime_id)

    def is_safe_manual_target(self, process_id: int) -> bool:
        """Check that the focused element is eligible for an explicit paste."""
        self._require_thread()
        try:
            with _owned(_output(self._client, 8)) as element:
                if not self._safe_focus(element, process_id):
                    return False
                control = self._property(element, _CONTROL_TYPE)
                if control in _TEXT_HOSTS:
                    return self._allows_insertion(element, control) is not False
                return True
        except (OSError, UnicodeError):
            return False

    def focused_editable(self, process_id: int) -> tuple[int, ...] | None:
        """Identify the current writable, visible target in the foreground process."""
        self._require_thread()
        try:
            with _owned(_output(self._client, 8)) as element:  # GetFocusedElement
                if self._safe_focus(element, process_id):
                    control = self._property(element, _CONTROL_TYPE)
                    if control not in _TEXT_HOSTS or not self._allows_insertion(element, control):
                        return None
                    return self._runtime_id(element)
        except (OSError, UnicodeError):
            # A target that disappeared or could not be inspected is ineligible.
            pass
        return None
