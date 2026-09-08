# Text input investigation and receiver batching

Updated 2026-09-08. `type_text` now sends bounded keyboard batches and waits for
receiver feedback instead of sleeping after every character. It retains keyboard
semantics and does not use the clipboard.

## Implemented behavior

- At most 64 characters (128 key events) are sent per batch. The C helper validates
  the entire batch before emitting any events.
- The compositor sends a fresh XDG ping to the focused application's connection
  after the preceding input. Only a pong for that exact resource and serial
  completes the barrier. A Wayland protocol logger observes the pong without
  replacing wlroots' own liveness ping handling.
- There is one outstanding barrier, with a 1,000 ms deadline. Short helper polls
  leave the RPC lock available for cancellation and takeover; they are not fixed
  inter-character sleeps. The typing deadline is 120 seconds, including queue
  time. Local tool-call connections allow 140 seconds, and generated/example
  MCP configurations allow 150 seconds for cleanup/observation headroom.
- Keymaps use 48 printable physical key positions, with dedicated Tab/Return
  positions for control characters. They remain stable until the printable slots
  are exhausted. Barriers
  bracket keymap changes. The next valid input lease restores the default map,
  including after a previous action was cancelled with a temporary map installed.
- The first barrier pins keyboard focus for the arm lease. Input is refused if
  focus changes. Disconnect, takeover, and disarm cancel outstanding barriers;
  target destruction completes the barrier with an error.
- Success reports `text_input.characters_sent`, `batches`, and
  `acknowledgement: "client_read"`. Errors can leave partial text; no automatic
  retry is performed.

A pong is a client responsiveness/read marker, **not an acknowledgement that all
application edits or rendering have completed**. Toolkits may have additional
queues. Exact application text was checked in the tests below, but this is not a
universal delivery guarantee for every application. The final screenshot and
available accessibility observation remain important.

The [virtual keyboard protocol](https://github.com/swaywm/wlroots/blob/master/protocol/virtual-keyboard-unstable-v1.xml)
requires timestamps and a keymap but no minimum inter-key delay.
[XDG ping/pong](https://github.com/wayland-mirror/wayland-protocols/blob/main/stable/xdg-shell/xdg-shell.xml)
is a liveness mechanism, and
[Wayland sync](https://github.com/wayland-mirror/wayland/blob/main/protocol/wayland.xml)
orders requests on the requesting client's connection. Neither specifies text
insertion acknowledgement.

## Live results

Tests used fresh, headless nested sessions on the recorded Fedora/AMD setup.
Fixtures set up text fields and sampled their contents without performing edits.
Received length and SHA-256 were compared with the exact expected UTF-8 payload.
Payloads included ASCII, accented letters, Greek, Chinese, emoji, and newlines;
separate cases forced repeated keymap changes with 513 distinct characters.
Times include activation and observation, rather than only event transmission.

| Case | Result |
| --- | --- |
| GTK, 2,000 mixed characters | Exact, about 1.28 s |
| Blender Text Editor, 2,000 mixed characters | Exact, about 0.64 s |
| GTK, 128,000 mixed characters | Exact, 57.16 s |
| Blender Text Editor, 128,000-character request | Stopped at 120.02 s; 86,272 characters observed; subsequent edit succeeded |
| Keymap changes, GTK and Blender | Exact |
| GTK with 5 ms application work per key | Exact, 256 characters in 1.62 s |
| Receiver stopped with SIGSTOP | Error at about 1 s; no initial text delivered; recovery succeeded |
| Manual takeover, MCP cancellation, MCP EOF during a pending pong | About 11 ms; recovery succeeded |
| Takeover during actual typing | About 11 ms; subsequent normal chords and typing succeeded |
| Focus change while waiting | Error; text did not move into the new application |
| Receiver closes while waiting | Error promptly; compositor remains responsive |

The expensive Blender case demonstrates why the overall deadline remains:
reading events can be fast while per-key editing grows costly. Larger accepted
payloads do not promise completion within the deadline. Bulk clipboard insertion
remains a potential separate feature; this change implements receiver-paced
keyboard input as requested.

Run `python3 tests/text_input.py` for delivery, slow-receiver, timeout, focus,
closure, cancellation, and recovery checks. Add `--full` for maximum-size trials;
the Blender trial accepts either exact completion or a correctly enforced
120-second deadline followed by successful recovery. Results are written to
`build/validation/text-input.json` and `text-input-full.json`. The normal test is
also included in `scripts/validate.sh`.

## Helium punctuation regression

The reported `https://www.youtube.com/@DoshDoshington/videos` reproduced as
`https://wwwyoutubecom/@DoshDoshington/videos` in Helium. The previous sequential
allocator assigned the eighth distinct character, `.`, to evdev keycode 15:
the physical Tab position. A standalone `.` worked because it received another
keycode. `abcdefg.hij` reproduced the same missing-dot behavior.

The allocator now uses only 48 ordinary printable key positions. Actual tabs
use evdev 15 and CR/LF use evdev 28 (Return), with one definition when both CR
and LF occur. The C helper also validates the restricted keycode set. This
fixes the reported URL without changing batching or timeouts.

`tests/helium_text.py` checks the exact URL, standalone and embedded dots, ASCII
letters/digits/punctuation across keymap changes, spaces, and BMP Unicode in
both the address bar and an HTML text field: 12 exact-delivery cases. It uses a
fresh profile/session and the private clipboard only to read back selected
text; insertion is always through MCP `type_text`. The test runs from
`scripts/validate.sh` when optional `helium` and `wl-paste` binaries are present.
It disables Chromium's `/dev/shm` usage in the fixture to fit this container's
small shared-memory allocation. Results are in `build/validation/helium-text.json`.

A separate limitation was observed: typing `😀` into Helium through these key
events produced U+F600 instead of U+1F600. This punctuation change does not fix
that supplementary-plane character issue. The earlier GTK/Blender emoji results
do not establish universal browser emoji support. Also, copying international
hostnames from the omnibox can return a normalized/punycode URL, so the BMP
Unicode case uses non-URL text to measure insertion rather than URL formatting.

## Earlier experiments

The original implementation slept 3 ms per character and used two synchronous
RPCs per character. A 2,000-character GTK test took 6.91 s. The explicit sleeps
alone would require 384 s at 128,000 characters.

Simply removing the sleep intermittently lost characters at 2,000 characters.
At 128,000 characters, the GTK client was disconnected after the compositor's
1 MiB outgoing event buffer filled. Those experiments did not include receiver
barriers or stable keymaps. Session-local clipboard experiments inserted 128,000
characters exactly in GTK and Blender in approximately 0.5–0.6 s.

The exploratory scripts and results remain under ignored `build/typing-study/`.
All test sessions were stopped afterward; host input and clipboard tools were
not used against the host desktop.
