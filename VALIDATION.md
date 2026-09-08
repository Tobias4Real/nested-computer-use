# Validation record — 2026-09-07

`./scripts/build.sh` and `./scripts/validate.sh --keep --preview` passed on Fedora
44 with the pinned labwc/wlroots versions. The tested GPU is AMD Radeon RX 9070 XT,
Mesa 26.1.8. labwc reports GLES 3.2; Blender reports OpenGL 4.6 on the same GPU.
The labwc patch changes 10 files, adding approximately 245 lines.

| Area | Observed result |
|---|---|
| MCP transport | Initialize, tool schemas, list/state, PNG image blocks, metadata |
| Blender | Click, MMB orbit, Shift+MMB pan, Ctrl+MMB zoom, Unicode object rename, keys, scroll |
| Observation | Fresh timestamped screenshots; temporal pixel sampling and bounded timeout |
| Windows | Discovery, distinct session/window IDs, activation and switching |
| Resize/scale | Stale-coordinate rejection, new dimensions, scale-2 pixel mapping |
| Mid-drag takeover | About 1 ms on the test run; releases Shift/MMB, rejects queued action |
| Manual ownership | Agent actions rejected; actual backend-forwarded host input accepted |
| F12 | Actual physical-input path toggles child ownership; agent F12 does not impersonate takeover |
| Host isolation | Child MCP actions left a separate test-host application unchanged |
| Privileged globals | Absent for ordinary clients connecting to the public session socket |
| Native preview | Works under the test host; fully covered/minimized output stops supplying capture frames |
| Native recovery | Capture resumes after the test host restores/unobscures its nested window |
| Headless preview | Blender tests pass with the real local GTK preview starting minimized |
| AT-SPI | GTK element click, text setting/selection, stale IDs; scroll interface result or explicit unsupported |
| Blender AT-SPI | No application registered on its private accessibility bus |
| Bridge failure | Active action aborts, compositor releases ownership, subsequent agent requests fail |
| Compositor failure | Active action aborts; no reconnection or host fallback |
| MCP client death/EOF/cancel | Active action revoked; Shift/MMB releases observed in GTK |
| Queued MCP requests | Old ownership epoch rejected even after manual → agent resume |

The integration tests use actual Wayland protocols. A headless labwc test host
contains another labwc using the native Wayland backend; input injected into
that *test host* becomes physical backend input in the child. This tests the
ownership filter without ever injecting into the real host desktop.

Raw runtime evidence is in `build/validation/`, including `mcp-results.json`,
`blender-state.json`, screenshots, `session-tests.json`, `native-tests.json`,
`failure-tests.json`, `mcp-lifecycle.json` and full wire captures under `wire/`.
A direct native session on the real host also returned a bounded capture timeout; its result is recorded in `build/validation/real-host-native.json`.
The final test session path is in `build/validated-session.txt`. Runtime paths
are diagnostic records, not reusable defaults after a reboot.

## Remaining limits

- The official installed Codex Computer Use binary is absent here. Its actual
  tool schemas/results remain unverified. The public-adapter baseline is
  explicitly provisional; the capture utility is supplied for a machine with
  the binary installed.
- One normal-transform output, integer scales, and full-output screenshots are
  supported. No per-window cropping/geometry, rotated outputs, fractional
  output scaling, clipboard injection or X11 application support is claimed.
- Pixel stability does not prove that an application completed delayed work.
  Already delivered input and already dispatched accessibility calls cannot be
  undone on takeover. AT-SPI support depends on the application, and Blender's
  tested build has none.
- The local control service trusts same-UID clients. Apps share the user's
  filesystem. This is not a sandbox for hostile apps or a formal security proof.
- The headless preview is deliberately view-only. Manual mode pauses its agent;
  use the native backend when interactive manual control is needed.
- The host compositor may throttle hidden native windows. Capture reports an
  explicit timeout in that case; headless rendering is an explicit new-session
  option, never an automatic reroute of an existing MCP session.
- The distro Blender build uses fallback color management because its packaged
  OpenColorIO library/config versions differ. Input and viewport tests passed;
  production color accuracy has not been assessed.
