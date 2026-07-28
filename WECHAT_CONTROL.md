# Repository-Owned WeChat Control

The Bot controls the logged-in Windows WeChat 4.x client through code stored in
`wechat_control/`.

## Runtime dependencies

- Windows 10 or 11
- WeChat 4.x, logged in with its main window available
- Python 3.9-3.12
- `comtypes` for the Windows UI Automation COM interface
- `pywin32` for foreground-window, clipboard, keyboard, and background window messages
- Pillow for source-image clipboard extraction and screenshot fallback

These are general local Python/Windows dependencies.

`Run.bat` and `TestNativeWechat.bat` can locate supported Python installs from
PATH, the Windows `py` launcher, or the standard per-user and Program Files
installation directories.

## Bot API coverage

The built-in controller implements every WeChat-side API currently called by
`bot.py`:

- contact search and chat opening
- section-aware search-result selection plus a wrong-conversation send guard
- text and file sending
- exact send-button activation with `Alt+S` fallback and input-clear confirmation
- private-chat and group-chat listeners
- independent chat windows with main-window polling fallback
- listener recovery after a chat window is closed or replaced
- text, image, emotion, voice, link, quote, merge, and tickle message objects
- outgoing-message detection using bubble position plus a short echo ledger
- background-window bubble capture and configured self-nickname evidence
- per-monitor DPI awareness for scaled and multi-monitor Windows desktops
- repeated identical-message delivery even when WeChat reuses a runtime ID
- source-quality image copy with message-bubble screenshot fallback
- voice-to-text through the WeChat context menu
- link copying, merged-message expansion, tickle, recall, and voice-call actions
- `KeepRunning`, `StopListening`, `GetAllSubWindow`, and chat metadata

## Input behavior and shortcuts

The controller never moves or clicks the physical mouse pointer. It uses UIA
patterns first and keyboard shortcuts second. WeChat does not provide a
keyboard shortcut for opening an arbitrary conversation in an independent
window, so that one action is delivered directly to the WeChat window as a
background double-click message; the real cursor position is unchanged.

Shortcuts used or exposed by the tested WeChat 4.1.2 client:

- `Ctrl+F`: focus contact/conversation search
- `Ctrl+A`, `Ctrl+V`: replace and paste focused input text
- `Alt+S`: send the current message
- `Alt+A`: WeChat screenshot
- `Alt+E`: open the emoji panel
- `Shift+F10`: open the focused item's context menu
- `Esc`: close a popup or menu
- `Enter` / `Ctrl+Enter`: send or insert a line break according to the user's WeChat setting

WeChat dynamically reorders global search suggestions based on recent usage.
The controller therefore does not trust the first text match. It reads the
search popup's section headers, accepts direct rows only from contact/group
sections, counts earlier result rows, and uses `Down` plus `Enter` to open the
verified target. Official-account, chat-history, mini-program, video-channel,
and web-search sections are rejected even when they contain the same text.

For search diagnostics that never send a message:

```bat
python scripts\probe_wechat_search.py "Nickname"
python scripts\probe_wechat_search.py "Nickname" --verify-open
```

The global show/hide-WeChat shortcut is configurable in WeChat settings and is
not used by the Bot.

WeChat 4.x does not consistently expose a group member's sender name through
UI Automation. The controller uses visible child text when available and falls
back to the group name. Group access rules should therefore remain
conversation-level rather than member-level.

## Smoke test

Open and log in to WeChat, leave its main chat window visible, and stop any
running Bot instance before testing.

```bat
TestNativeWechat.bat
TestNativeWechat.bat --contact "Nickname" --watch 60
TestNativeWechat.bat --contact "Nickname" --send-text "native test"
TestNativeWechat.bat --contact "Nickname" --send-text "native test" --watch 60 --require-complete
TestNativeWechat.bat --contact "Nickname" --watch 300 --require-inbound --stop-after-inbound
```

The first command only writes a local UIA diagnostic snapshot. The second opens
one chat and watches it without sending. The third explicitly sends one test
message.

Every run also writes `native_wechat_test_report.json` and
`native_wechat_test.log`, including failures during controller startup. The
report does not store message content unless `--include-message-content` is
explicitly supplied. A complete real-desktop result has all four verification
fields set to `true`: control ready, contact opened, inbound verified, and
outbound verified. The fourth command is the complete smoke test: have the
other account send one message during its 60-second watch window. With
`--require-complete`, a missing inbound or outbound verification returns a
non-zero exit code while preserving the report.

Only a `friend`/`tickle` event whose sender is not `self` satisfies the inbound
check. The controller's own UI echo is recorded for diagnosis but cannot make a
complete run pass. The fifth command is a no-send inbound-only gate: it exits as
soon as a verified external message arrives and otherwise returns a non-zero
code after the watch period.

The controller can temporarily bring WeChat to the foreground and replace the
clipboard while searching or sending. It does not move the mouse pointer, but
typing during the short foreground-input interval can still interfere.

Text sending is considered successful only after UI Automation reports that
the pasted input has been cleared. The controller first dispatches a background
click to the exact `发送(S)` button, then tries UIA and `Alt+S` fallbacks. If the
input remains populated, `SendMsg` raises an error and does not record the text
as sent, preventing later reply segments from overwriting it silently. Run
`python scripts\probe_wechat_send_surface.py "Nickname"` to inspect the input
and send controls without typing or sending anything.

`Run.bat` checks installed modules before using the network, installs only
missing requirements, and does not run project update checks. For a preparation
check that does not start the panel, run:

```bat
set WECHATBOT_PREPARE_ONLY=1
Run.bat
```

## Troubleshooting

- A tray/background process is not enough. Open the WeChat main window.
- If the UIA dump contains very few controls, fully exit and restart WeChat once
  so it observes the Windows accessibility setting.
- Set "当前微信昵称" under the control panel's group-chat settings (stored as
  `WECHAT_SELF_NICKNAME`) when automatic nickname detection cannot read it.
- Run `python scripts\repair_pywin32.py` if required Win32 modules fail to
  import.
- Automation launched from an isolated Windows desktop cannot see windows on
  the user's Default desktop. Run `TestNativeWechat.bat` by double-clicking it
  in the normal signed-in desktop for the final UI smoke test.
