# Live Caption Assistant for Windows

The assistant reads Windows 11 Live Captions and pastes newly spoken text at the keyboard caret. It keeps collecting while you click out of the editor. When you return to a writable field, it pastes the queued text in order and resumes from there.

## Set up before the meeting

1. On Windows 11 22H2 or later with Python 3.10 or later installed, double-click **Start Meeting Captions.cmd**.
2. Press **Windows+Ctrl+L** to open Live Captions. Complete Windows' first-time setup if prompted and select the meeting's spoken language.
3. In Live Captions, open **Settings → Preferences** and turn off **Include microphone audio**. Check the matching box in the assistant and select **Start**.
4. Click inside the destination editor. When you return to the same transcript, place the caret at its end to keep appending there. The assistant skips captions already on screen when you start or resume.

With microphone audio off, Live Captions transcribes audio played by the PC. In a one-to-one meeting, this captures the other person's audio if the call is the only thing playing and your microphone audio is absent from playback. Captions also pick up other voices or programs if you can hear them through the PC. [Microsoft's Live Captions guide](https://support.microsoft.com/en-us/accessibility/windows/use-live-captions-to-better-understand-audio)

## Choose where captions go

Automatic paste follows keyboard focus. Click inside your chat composer, Word document, Notepad++ editor, or other writing field. Clicking a button, leaving the field, or selecting existing text holds the queue until there is a writable caret again. Paste inserts text and leaves submission to you.

Some custom editors expose limited focus information to Windows. If you can type in the editor but the assistant keeps showing a queue, click at the insertion point and press **Ctrl+Shift+F8** to request one paste. Applications running with higher privileges can block simulated input. [Microsoft's Windows input documentation](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput)

| Shortcut           | Action                                                |
| ------------------ | ----------------------------------------------------- |
| **Ctrl+Shift+F8**  | Paste queued text once into the current field         |
| **Ctrl+Shift+F9**  | Start, pause, or resume                               |
| **Ctrl+Shift+F10** | Stop capture and hold the queue                       |
| **Ctrl+Shift+F11** | Resolve an interrupted paste or retry a blocked field |

The assistant holds the queue in memory while it runs. Save the transcript in the destination app before closing it. The assistant does not upload captions or store transcript files. It uses a temporary Windows clipboard entry for paste and falls back to typing if the existing clipboard data cannot be safely preserved.

To verify Python and Windows UI Automation, run `python -B .\LiveCaptionAssistant.pyw --check` from this folder.

### This will help you to support the other's interview successfully.
