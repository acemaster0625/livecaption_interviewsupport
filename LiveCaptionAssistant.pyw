"""Queue new Windows Live Captions and paste them into the focused editor."""

import argparse
from collections import deque
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from caption_stream import StableCaptions
from paste import PasteClipboard
from uia import Automation
from win32 import (
    MAX_BATCH_CHARACTERS,
    Hotkeys,
    caption_windows,
    focused_native_editor,
    focused_window,
    foreground,
    send_caption_batch,
    typing_modifiers_pressed,
)


MAX_PASTE_CHARACTERS = 8192
FOCUS_SETTLE_SECONDS = 0.16


class PendingCaptions:
    """Hold captured chunks in order until delivery."""

    def __init__(self):
        self._chunks = deque()
        self.count = 0

    def append(self, text):
        if text:
            self._chunks.append(text)
            self.count += len(text)

    def peek(self, limit):
        pieces = []
        for chunk in self._chunks:
            piece = chunk[:limit]
            pieces.append(piece)
            limit -= len(piece)
            if limit == 0:
                break
        return "".join(pieces)

    def consume(self, count):
        self.count -= count
        while count:
            first = self._chunks.popleft()
            if count < len(first):
                self._chunks.appendleft(first[count:])
                break
            count -= len(first)


class Capture:
    def __init__(self, owner_window):
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._mode = "stopped"
        self._revision = 0
        self._status = "Ready to start."
        self._stream = StableCaptions()
        self._needs_baseline = True
        self._pending = PendingCaptions()
        self._clipboard = PasteClipboard(owner_window)
        self._blocked_target = None
        self._uncertain_count = 0
        self._requested_paste = None
        self._worker = threading.Thread(target=self._run, name="Caption capture", daemon=True)
        self._worker.start()

    @property
    def state(self):
        with self._lock:
            return self._mode, self._status

    @property
    def interrupted_text(self):
        with self._lock:
            return self._pending.peek(self._uncertain_count)

    def command(self, action, *, already_inserted=None):
        with self._lock:
            if self._closed.is_set() or self._mode == "unavailable":
                return
            if action == "reset":
                if self._uncertain_count and already_inserted is None:
                    return
                if already_inserted:
                    self._pending.consume(self._uncertain_count)
                self._uncertain_count = 0
                self._blocked_target = None
                return

            if action == "stop":
                self._mode = "stopped"
                self._status = "Stopped. Any queued text will be held until you start again."
            elif action == "toggle" and self._mode == "running":
                self._mode = "paused"
                self._status = "Paused. Any queued text will be held until you resume."
            else:
                self._mode = "running"
                self._status = "Looking for Windows Live Captions…"
                self._needs_baseline = True
            self._blocked_target = None
            self._requested_paste = None
            self._revision += 1

    def request_paste(self, focus):
        with self._lock:
            if focus and self._mode == "running" and self._pending.count:
                self._requested_paste = (focus, time.monotonic() + 2)

    def close(self):
        self._closed.set()

    @property
    def finished(self):
        return not self._worker.is_alive()

    def _run(self):
        try:
            for attempt in range(3):
                try:
                    with Automation() as automation:
                        self._poll(automation)
                    return
                except OSError as error:
                    if attempt == 2:
                        self._capture_failed(error)
                        return
                    if self._closed.wait(0.25):
                        return
                except Exception as error:
                    self._capture_failed(error)
                    raise
        finally:
            self._clipboard.close()

    def _capture_failed(self, error):
        with self._lock:
            self._mode = "unavailable"
            self._status = f"Caption capture stopped. Reopen the app.\n{error}"

    def _poll(self, automation):
        source = None
        previous_target = None
        target_since = 0.0

        while not self._closed.wait(0.08):
            clipboard_ready = self._clipboard.service()
            with self._lock:
                revision = self._revision
                mode = self._mode
            if mode != "running":
                previous_target = None
                continue

            windows = caption_windows()
            observed_source, caption = self._read_source(automation, windows, source)
            new_source = observed_source
            if new_source is None and source in windows:
                new_source = source
            now = time.monotonic()
            with self._lock:
                if revision != self._revision:
                    continue
                if self._needs_baseline or new_source != source:
                    self._stream.rebaseline()
                    self._needs_baseline = False
                source = new_source
                if caption is not None:
                    self._pending.append(self._stream.observe(caption, now))
                can_deliver = self._pending.count > 0 and not self._uncertain_count
                if self._requested_paste and self._requested_paste[1] <= now:
                    self._requested_paste = None
                manual = self._requested_paste

            target = None
            forced_focus = None
            if can_deliver:
                if manual:
                    target = self._focused_target(automation, windows, forced_focus=manual[0])
                    if target is not None:
                        forced_focus = manual[0]
                    else:
                        self._clear_paste_request(manual)
                if target is None:
                    target = self._focused_target(automation, windows)

            if target != previous_target:
                previous_target = target
                target_since = now
            if (
                target is not None
                and clipboard_ready
                and (forced_focus is not None or now - target_since >= FOCUS_SETTLE_SECONDS)
            ):
                if self._deliver(automation, windows, revision, target, forced_focus) and forced_focus is not None:
                    self._clear_paste_request(manual)

            with self._lock:
                if revision == self._revision:
                    self._status = self._message(windows, caption, target)

    @staticmethod
    def _read_source(automation, windows, preferred):
        if preferred in windows:
            windows = (preferred, *(window for window in windows if window != preferred))
        ready_window = None
        for window in windows:
            caption = automation.read_caption(window)
            if caption:
                return window, caption
            if caption == "" and ready_window is None:
                ready_window = window
        if ready_window is not None:
            return ready_window, ""
        return None, None

    def _clear_paste_request(self, request):
        with self._lock:
            if request == self._requested_paste:
                self._requested_paste = None

    def _message(self, source_windows, caption, target):
        waiting = f"{self._pending.count:,} characters queued."
        if self._uncertain_count:
            return f"{waiting} Windows interrupted delivery. Select Resolve or press Ctrl+Shift+F11."
        if target is not None and target == self._blocked_target:
            return f"{waiting} Windows blocked delivery here. Try another field or select Resolve."
        if self._pending.count:
            if target is None:
                return f"{waiting} Click inside an editable field to paste the backlog."
            return waiting
        if caption is None:
            if source_windows:
                return "Live Captions is open. Finish any setup and check that captions appear there."
            return "Waiting for Windows Live Captions. Press Windows+Ctrl+L to open it."
        if not caption:
            return "Live Captions is ready. Play audio in its selected language."
        return "Capturing captions. New text goes to the field with keyboard focus."

    @staticmethod
    def _focused_target(automation, source_windows, *, forced_focus=None):
        current = foreground()
        if not current:
            return None
        hwnd, pid = current
        if hwnd in source_windows or pid == os.getpid():
            return None
        child = focused_window(current)
        if child is None:
            return None
        if forced_focus is not None and forced_focus != (*current, child):
            return None
        native_editor, element = focused_native_editor(current)
        if native_editor and element is None:
            return None
        if not native_editor:
            element = automation.focused_editable(pid)
        if element is None and forced_focus is not None and automation.is_safe_manual_target(pid):
            element = "manual"
        if element is not None and focused_window(current) == child:
            return hwnd, pid, child, element
        return None

    def _deliver(self, automation, source_windows, revision, target, forced_focus):
        def still_focused():
            return (
                not self._closed.is_set()
                and revision == self._revision
                and not typing_modifiers_pressed()
                and self._focused_target(automation, source_windows, forced_focus=forced_focus) == target
                and revision == self._revision
                and not self._closed.is_set()
            )

        with self._lock:
            if revision != self._revision or (target == self._blocked_target and forced_focus is None):
                return False
            limit = self._pending.count if forced_focus is not None else MAX_PASTE_CHARACTERS
            batch = self._pending.peek(limit)
        if not batch or typing_modifiers_pressed():
            return False

        result = self._clipboard.paste(batch, still_focused)
        if result == "unsupported":
            if not still_focused():
                return False
            typed = send_caption_batch(batch[:MAX_BATCH_CHARACTERS + 1], expected_foreground=target[:2])
            with self._lock:
                self._pending.consume(typed.accepted)
                if typed.uncertain:
                    self._uncertain_count = 1
                elif not typed.accepted and not typed.focus_changed:
                    self._blocked_target = target
            return not typed.focus_changed

        with self._lock:
            if result == "sent":
                self._pending.consume(len(batch))
            elif result == "uncertain":
                self._uncertain_count = len(batch)
            elif result == "blocked":
                self._blocked_target = target
        return result != "retry"


def main():
    root = tk.Tk()
    root.title("Live Caption Assistant")
    root.resizable(False, False)
    root.columnconfigure(0, weight=1)

    frame = ttk.Frame(root, padding=20)
    frame.grid(sticky="nsew")
    status = tk.StringVar(value="Ready to start.")
    mic_off = tk.BooleanVar(value=False)
    ttk.Label(
        frame,
        text="Open Live Captions with Windows+Ctrl+L. In Settings → Preferences, turn off Include microphone audio.",
        wraplength=410,
        width=57,
    ).grid(sticky="w", pady=(0, 8))
    mic_check = ttk.Checkbutton(frame, text="Include microphone audio is off", variable=mic_off)
    mic_check.grid(sticky="w", pady=(0, 12))
    ttk.Label(frame, textvariable=status, wraplength=410, width=57).grid(sticky="w")

    controls = ttk.Frame(frame)
    controls.grid(sticky="w", pady=(12, 8))
    capture = Capture(root.winfo_id())

    def control(action, focus=None):
        if action == "paste":
            capture.request_paste(focus)
            return
        if action == "toggle" and not mic_off.get() and capture.state[0] != "running":
            return
        text = capture.interrupted_text if action == "reset" else ""
        if not text:
            capture.command(action)
            return

        preview = repr(text) if len(text) <= 120 else f"{text[:55]!r} … {text[-55:]!r}"
        already_inserted = messagebox.askyesnocancel(
            "Check the interrupted delivery",
            f"Did all of this text appear in the destination?\n\n{preview}\n\n"
            "Yes marks it delivered. No retries it. Cancel keeps it queued.",
            parent=root,
        )
        if already_inserted is not None:
            capture.command(action, already_inserted=already_inserted)

    def change_mic_confirmation():
        if not mic_off.get() and capture.state[0] == "running":
            capture.command("toggle")

    mic_check.configure(command=change_mic_confirmation)
    start = ttk.Button(controls, text="Start", command=lambda: control("toggle"))
    start.grid(row=0, column=0, padx=(0, 8))
    stop = ttk.Button(controls, text="Stop", command=lambda: control("stop"))
    stop.grid(row=0, column=1, padx=(0, 8))
    reset = ttk.Button(controls, text="Resolve", command=lambda: control("reset"))
    reset.grid(row=0, column=2)
    hotkeys = Hotkeys()
    shortcut_text = "Ctrl+Shift+F9 Start/Pause · F10 Stop · F11 Resolve\nCtrl+Shift+F8 Paste once into a custom editor"
    if hotkeys.errors:
        shortcut_text += "\n" + "\n".join(hotkeys.errors)
    ttk.Label(frame, text=shortcut_text, wraplength=410).grid(sticky="w")

    def refresh():
        if closing:
            return
        for action in hotkeys.poll():
            control(action.command, action.focus)
        mode, message = capture.state
        if status.get() != message:
            status.set(message)
        start.configure(text={"running": "Pause", "paused": "Resume"}.get(mode, "Start"))
        start.configure(state="normal" if mic_off.get() and mode != "unavailable" else "disabled")
        stop.configure(state="normal" if mode in ("running", "paused") else "disabled")
        reset.configure(state="disabled" if mode == "unavailable" else "normal")
        root.after(75, refresh)

    closing = False

    def close():
        nonlocal closing
        if closing:
            return
        closing = True
        root.withdraw()
        capture.close()
        hotkeys.close()
        finish_close()

    def finish_close():
        if capture.finished:
            root.destroy()
        else:
            root.after(25, finish_close)

    root.protocol("WM_DELETE_WINDOW", close)
    refresh()
    root.mainloop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Queue and paste Windows Live Captions.")
    parser.add_argument("--check", action="store_true", help="Check Python and Windows UI Automation without pasting.")
    if parser.parse_args().check:
        with Automation():
            print(f"Python {sys.version.split()[0]} and Windows UI Automation are available.")
        print("Live Captions window found." if caption_windows() else "Live Captions is currently closed.")
    else:
        main()
