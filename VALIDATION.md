# Fedora 45 publication checks — 2026-12-23

The local graphics run used GTK 4.24.2, libadwaita 1.10.0, Rust 1.85.0,
Python 3.15.2, Blender 5.3.0 and an AMD Radeon RX 9070 XT with Mesa 26.2.8.
These results describe one system. The older entries below record earlier
versions of the project and may describe different behavior. See the
[operating guide](docs/guide.md) for current usage.

- A fresh Fedora 45 container ran the CI commands with the build-only
  dependencies, including libinput 1.33.1 and Fedora Rust 1.100.1. The
  patched compositor built with warnings treated as errors in wlroots.
  All 32 Python and 14 display-independent Rust tests passed.
- A clean source build fetched the pinned compositor dependencies. The
  [Blender quick start](README.md#try-blender-without-an-agent) opened the
  native viewer on a disposable headless host. F12 transferred control in
  both directions.
- `./scripts/validate.sh` passed formatting, Clippy, 32 Python tests, 14 Rust
  unit tests and the two display-dependent Rust tests. Integration coverage
  included broker recovery, stale input, clipboard, DMA-BUF and shared
  memory, AT-SPI, Blender, Helium, Foot and software web streaming.
- One repeat timed out in `tests/background_sessions.py` while waiting for
  the first frame after a helper crash. The broker still reported the session
  as viewable. The same check passed on the preceding run and again on retry
  without changing the test or increasing its timeout. The cause is unresolved.
- `/usr/bin/python3 tests/web_manager.py --vulkan --fps 60` passed AV1 and
  H.264 playback checks, resize, ownership and session switching. The
  configured 60 FPS target is not a measured throughput guarantee.

# Batched pointer-event ordering fix — 2026-11-10

Host relative-motion callbacks and delayed GTK button delivery previously let
movement after a press reach the session before that press. The viewer now
records native button boundaries with an owned host pointer and drains only the
motion prefix preceding the next unhandled GTK button. Buttons outside the
picture consume their boundaries without forwarding input; ownership cleanup
releases the monitor and discards obsolete input events. No crates, protocols or
host-display dispatcher were added.

A Rust production-queue test covers press/release boundaries and identical
millisecond timestamps. The preview integration test pauses only its disposable
viewer, batches movement/press/movement/release, and checks the receiver's actual
press and release coordinates. Both normal and identical timestamps passed,
along with the existing Blender restoration, ownership and GPU/SHM regressions.
The receiver is a test fixture launched inside the disposable child session.

The original review reproducer inferred the press location from Blender's final
cursor. A wire trace after this fix confirms correct forwarded ordering, but
that final-cursor assertion still includes legitimate post-press motion when
Blender never acquires a pointer lock for the short batched click. The committed
regression therefore observes the position at button delivery directly.

Final validation: `scripts/validate.sh` passed end to end, including formatting,
Clippy, eight normal Rust unit tests, 20 Python tests, direct DMA-BUF/SHM lifetime
checks, manager/input/preview tests, application tests, isolation and failure
cleanup. The display-dependent ninth Rust test ran explicitly through the
interop runner. No optional-application skips were reported.
Log: `build/batch-order-validation.log`.

The receiver-coordinate regression also failed at the new press-position
assertion against the preserved C viewer, confirming that it detects the
pre-existing bug. Log: `build/batch-baseline-regression.log`.

# Native Rust viewer cutover — 2026-11-10

The production `build/ncu-preview` now implements the manager, standalone UI,
Wayland connection/setup, DMA-BUF/SHM capture and manual input in Rust. The C
viewer/manager, transitional core and C-source-inclusion tests were removed.
The C agent helper and Python backend were retained. No direct or transitive
Cargo dependencies were added; the existing three direct crates remain.

Validation environment: Fedora 45, GTK 4.24.1, libadwaita 1.10.0, pinned Rust
1.85.0, and `/dev/dri/renderD128`. Tests use disposable sessions and nested
headless hosts; no test input targets the real host desktop.

- `scripts/build-client.sh`: passed; the installed production binary links
  directly to Wayland, GBM, xkbcommon, GTK/libadwaita and their native dependencies.
- Cargo fmt and Clippy with warnings denied: passed. Seven normal Rust tests
  cover launch parsing, lifecycle eligibility, selection generations, coordinate
  mapping and buffer ownership. The ownership tests force an interleaving inside
  the production release destructor and exercise one million renderer releases.
- `tests/viewer_interop.py`: passed with both real DMA-BUF and SHM textures.
  Retained textures remain downloadable after disconnect/reconnect, old releases
  cannot free replacement buffers, and retired GBM devices eventually release.
  This runs the eighth Rust test, intentionally ignored in displayless Cargo
  unit-test runs and explicitly executed by `scripts/validate.sh`.
- Python unit tests: all 20 passed, including the default Rust executable and
  explicit rejection of removed/unknown viewer selectors.
- Final default-selector `scripts/validate.sh`: passed end to end, with no
  reported optional-application skips. This includes the direct native lifetime
  test, manager, scale-1/2 input, startup diagnostics, GPU/SHM preview, Blender
  pointer restoration, Helium/text delivery, cancellation/EOF, isolation and
  helper/compositor/frontend failure cleanup.
  Log: `build/rust-native-cutover-validation.log`.

The preview regression caught an ordering issue during development: polling
host relative-motion callbacks could forward a following GTK button event first.
The viewer now drains copied host events before forwarding GTK input. The full
standalone regression passed afterward, including Blender orbit/pan/zoom,
repeated clicks at the restored position and continuous subsequent movement.
The manager suite also passed with direct Rust capture/input: switching,
contention, timeout/Stop responsiveness, terminal selection/focus changes,
failed-session diagnostics and session survival after UI close.

Light/dark/high-contrast and 480-pixel layouts were exercised during development.
Compact-layout issues were corrected by applying sidebar collapse at the compact
breakpoint and giving the window an explicit minimum size.
Minimum-library compilation passed with GTK 4.14.5/libadwaita 1.4.7. Additional
container/Toolbox and accessibility qualification was stopped at the user's
request; full minimum-version runtime qualification is not claimed. Comparative
performance tests and acceptance thresholds were also explicitly dropped.
These extra checks are not part of the final release path.

The older candidate records below describe the earlier C-backed milestone and
its baseline; their references to C as default are historical.

# Rust/libadwaita candidate validation — 2026-11-10

Review fixes: unviewable selections replace the native status label with the
current lifecycle title, and asynchronous standalone failures print their reason
to stderr before closing. The Fedora installer includes the separate rustfmt
and clippy packages. Cargo formatting, Clippy with warnings denied, all three
Rust unit tests, the client build, and installer shell syntax checks passed.
`tests/preview_startup.py` passed with both `NCU_VIEWER=c` and `NCU_VIEWER=rust`:
a paused compositor produces exit 1 and a timeout diagnostic on stderr. This
regression is included in `scripts/validate.sh`.

The Rust shell is the plan's C-backed intermediate implementation, selected by
`NCU_VIEWER=rust`. The default remains C; this record does not establish native
Rust capture/input parity, native runtime-floor testing or a production cutover.
Architecture, contracts and remaining gates are in
[docs/rust-libadwaita-status.md](docs/rust-libadwaita-status.md).

Environment: Fedora 45 container, `/dev/dri/renderD128`, GTK 4.24.1,
libadwaita 1.10.0. UI input used disposable nested headless test hosts only.
Rust 1.85.0 is pinned and `cargo +1.85.0 check --locked --manifest-path
rust/Cargo.toml` passed. The candidate was also built/checked with Rust 1.95.0.

- `./scripts/build.sh`: passed, including pinned/patched labwc and both UI
  implementations. `ldd build/ncu-preview-rust` reported no missing libraries.
- Cargo formatting, Clippy with warnings denied, and all three Rust unit tests:
  passed. Tests cover launch parsing, terminal eligibility, and stale replies
  after selecting away and back to the same session.
- `/usr/bin/python3 tests/unit.py`: all 20 passed.
- C lifecycle predicate and forced texture-release interleaving/one million
  unoptimized slot reuses: passed, still testing the shared production core.
- `NCU_VIEWER=rust ./scripts/validate.sh`: passed end to end, with no reported
  skips. This includes broker/manager, input events at scales 1/2, menus,
  preview, Helium and GTK/Blender text, accessibility, Unicode, cancellation/EOF,
  privilege filtering, isolation and helper/compositor/frontend failure tests.
  Log: `build/rust-validation.log`.
- `NCU_VIEWER=c ./scripts/validate.sh`: also passed end to end with no reported
  skips after the shared test corrections. Log: `build/rust-c-validation.log`.
- Candidate standalone preview: DMA-BUF and forced SHM, color/orientation,
  resize/scale, control changes, focus loss, Blender orbit/pan/zoom and repeated
  pointer-lock restoration all passed. No more than three allocations per
  output generation. Artifacts: `build/validation/preview-rust/`.
- Candidate manager: observational opening/selection, inherited lock, attention,
  standalone contention, switching during setup, three-second setup timeout,
  Stop while a compositor is paused, explicit desktop resizing, failed/viewable
  diagnostics, agent-stopped focus loss and session survival after UI close all
  passed. Artifacts: `build/validation/background-sessions-rust/`.
- `/usr/bin/python3 tests/viewer_resources.py`: passed for both implementations,
  DMA-BUF/SHM, active/idle/minimized. Each retained three allocations; no sampled
  RSS growth occurred. Idle/minimized sample frame rates were zero. The short
  active samples were about 59 FPS for DMA-BUF and 46–48 FPS for SHM. Rust used
  about 5.5 MiB more RSS in this workload. CPU samples and full measurements are
  in `build/validation/viewer-resources/results.json`; these single short runs
  are diagnostics, not a statistically supported performance acceptance gate.

Baseline findings: the original 19 Python tests and client build passed. The
original full suite stopped at the manager's stale second-row click coordinate.
After fixing layout targets and replacing a click on a removed terminal row with
an actual selected-session stop regression, manager integration passed for both
C and Rust. The initial standalone baseline reached resize/scale checks, then
failed at Blender startup because Blender was absent; Blender was subsequently
installed and its checks passed in the full candidate suite. These were recorded
before interpreting candidate results. Baseline logs:
`build/rust-baseline-validation.log`, `build/rust-baseline-preview.log`, and
`build/rust-baseline-manager-corrected.log`.

A first candidate run overlapped the old preview test's shared statistics path
and was discarded. C/Rust preview and manager artifact directories are now
separate; the final successful runs use those separate paths.

Remaining validation: visual/accessibility review across light, dark and high
contrast, narrow-width keyboard navigation, GTK 4.14/libadwaita 1.4 runtimes,
the actual Toolbox-build/host-runtime arrangement, repeated performance sampling
and agreed cutover tolerances. None is inferred from passing on newer libraries
inside a container. Python orchestration, agent helper and protocols were not
migrated.

---

# Validation record — 2026-10-24

## Failed-session stop clears reconnect eligibility

The client build, all 18 unit tests, the native manager eligibility test, and
background-session integration passed. The live regression kills a helper,
waits for its failed desktop to remain viewable, stops the session, and verifies
that both the registry response and supervisor lifecycle clear `viewable`.
Unit tests cover repeated stop, persisted records, and repair of legacy stopped
or cleaned records carrying a stale true flag. The native predicate test verifies
that terminal states reject reconnect even with stale metadata, while running
sessions and viewable failed sessions remain eligible. It opens no host window.
Log: `build/failed-stop-viewable-validation.log`.

## Previous record — 2026-10-23

## Stopped-session presentation

The client build, all 16 unit tests, and background-session integration passed.
A stopped desktop was selected, the manager lost focus to a test application,
and the manager was reactivated inside a disposable headless host. The reviewed
screenshot preserves the stopped message, shows no active desktop, and disables
reconnect, resolution and stop controls. It no longer reports agent ownership,
0 × 0 dimensions or a transport for an empty viewer. Duplicate status/health
text is omitted, and the retained owner label is identified separately.
Evidence: `build/stopped-focus-validation.log` and
`build/validation/background-sessions/stopped-after-focus-change.png`.

## Stalled-session cancellation and asynchronous viewer setup

`./scripts/build-client.sh`, all 16 unit tests, and `./scripts/validate.sh` passed.
Receipt checks and revocation RPCs now run outside the MCP stdin reader. The
integration regression pauses one supervisor with active input and a pending
status receipt, then verifies another session releases held Shift+A on both
cancellation and EOF before the paused supervisor resumes. Existing queued-epoch
and per-session ordering checks still pass.

The manager regression pauses a compositor before selecting it. Switching away
remains responsive, setup fails within its three-second deadline, and Stop can
be requested while the compositor is still paused. Connection setup uses a
nonblocking Unix socket and asynchronous Wayland sync callbacks. Setup, timeout
and deferred failure sources are cancelled when switching viewer contexts.

The texture callback saves its owner before publishing the slot as reusable.
`tests/texture_release.py` compiles the actual viewer callback with `-O0`, forces
slot clearing between publication and callback completion, and then exercises
one million ordinary slot reuses. The original callback reproduced SIGSEGV under
the forced interleaving; the corrected callback passes. This harness needs no
host window or input. The full-suite log is `build/stall-full-validation.log`.

## Background sessions and session manager

`./scripts/build-client.sh`, the unit checks, and `./scripts/validate.sh` passed
with fresh isolated sessions. No compositor protocol change was needed.
Background-session integration verifies concurrent retry-safe creation, durable
IDs across broker restart, manifest-free MCP routing, cross-session concurrency,
limits, launch-profile directories, and distinct process/window readiness.
Killing an MCP frontend cancels its active input and leaves other desktops alone.

The manager runs inside a disposable headless test host. Checks cover its empty
initial selection, observing without takeover, attention without focus/selection
changes, explicit takeover, switching without returning ownership, standalone
preview contention, display scaling versus output resizing, and closing without
stopping applications. Failed input helpers leave their desktops viewable for
manual inspection. Compositor crashes retain failed records; explicit stop and
cleanup terminate application descendants and preserve creation retry keys.

The existing preview, Blender navigation, pointer lock, input timing, scale,
Unicode/Helium typing, AT-SPI, native isolation, queued cancellation and process
failure checks pass. The final full-suite log is
`build/background-final-validation.log`; manager screenshots and results are in
`build/validation/background-sessions/`. The skill metadata validator also passed.

## Earlier input validation — 2026-10-23

`./scripts/build.sh`, `/usr/bin/python3 tests/unit.py` (11 tests), and
`./scripts/validate.sh` passed with fresh isolated sessions. The optional Helium
regression was skipped because Helium and/or `wl-paste` was unavailable.
The compositor patch reverse-checks against the patched pinned checkout; unit
checks verify the committed control XML matches its patch copy and SHA-256 pin.
The helper now requires control protocol v5; existing sessions must be restarted.

The new native Wayland event receiver verifies pointer lock activation and
unlock, cursor-position hint restoration, unlocked and locked relative motion
at scales 1 and 2, confinement without locking, and rejection of positioned
click/scroll/drag before application button or axis events. Test-only supervisor
instrumentation bypasses bridge validation to verify the helper independently
rejects locked absolute positioning and stale-epoch absolute/relative movement.

Application key events verify the 150 ms default, explicit 1 ms and 300 ms holds,
modifier ordering, duration bounds, and fast batched text entry. Takeover,
resize, MCP cancellation and disconnect interrupt a 10,000 ms modified key hold
with an active pointer lock. Tests verify application unlock, key/modifier
release, current-epoch pointer metadata, stale observation refusal, and that
queued stale keypresses never reach the application. The test supervisor now
signals when the second request reaches the held action lock, after capturing
its receipt epoch. Revocation waits for that signal and verifies both epochs
and the queued action's epoch-cancellation error; no enqueue delay is assumed.
Pointer, duration, fast-text, and interruption checks have separate named
checks and contextual failures.

Test-only hold polling measurements with one fixture window recorded median
status RPC times of 0.102 ms at scale 1 and 0.103 ms at scale 2, with a maximum
of 0.341 ms across both runs. The 10 ms polling interval remains unchanged.
Samples and enqueue receipts are preserved in
`build/validation/input-scale-*-hold-status.jsonl` and
`input-scale-*-queue-receipts.json`. Coordinate validation reuses one status
snapshot for output geometry and lock state; the helper still checks fresh
state independently. Unavailable pointer state now directs callers to refresh
an observation, while locking directs callers to relative movement.

Full validation also covers preview DMA-BUF/shared-memory rendering, Blender
navigation and pointer locks, text delivery and receiver timeouts, accessibility,
native isolation, cancellation, and process-failure recovery. Logs and event
artifacts are in `build/validation/input-*.json*`, `input-build.log`, and
`input-full-validation.log`.

## Previous validation — 2026-10-22

Bundled static dependencies: `./scripts/build.sh` passed in a Fedora 44 container
without wlroots or libsfdo runtime/development packages. The existing build
directory migrated from system dependencies; a separate clean Meson setup and
build also passed. Both patches apply cleanly to pinned upstream labwc.
The source checkouts match the wlroots 0.19.3 and libsfdo 0.1.4 commit pins in
`versions.json`. Both compositor builds and both C clients have no unresolved
libraries and no `libwlroots` or `libsfdo` dependencies in `ldd` output;
`readelf -d` also confirms neither dependency in the compositor.

`./scripts/validate.sh` passed, including nine unit tests, preview DMA-BUF and
shared-memory rendering, Blender pointer locks/navigation, text delivery,
accessibility, native isolation, cancellation, and process-failure recovery.
The optional Helium regression was skipped because Helium and/or `wl-paste`
was unavailable. Validation used fresh isolated sessions. Host overlay removal
was not tested. Build and linkage logs are in `build/bundled-*.log` and
`build/bundled-linkage.json`; integration artifacts are in `build/validation/`.

## Previous validation — 2026-09-11

Application-driven preview pointer locking: `./scripts/build.sh` and
`./scripts/validate.sh` passed, including all nine unit tests. The compositor
patch applies to the pinned upstream commit; the control protocol XML copies
and SHA-256 pins agree.

The preview regression sends raw input only to a disposable headless test host.
It verifies Blender orbit followed by three middle clicks without movement:
the compositor's restored cursor position and Blender rotation remain unchanged.
It also checks continuity of the next real movement, stale host absolute
coordinates (emulating an ignored restoration hint), re-entry into the preview,
and ownership revocation while both application and host pointer locks are active.
Existing preview rendering, focus-loss/disconnect cleanup, Blender navigation,
text, accessibility, native isolation, and process-failure checks also pass.
Artifacts are under `build/validation/`, including `preview/results.json`.

The preview now requires NCU control v4. Use a fresh session and preview after
rebuilding; existing compositor processes retain the older protocol and behavior.

## Previous validation — 2026-09-08

Helium punctuation follow-up: the rebuilt client and `./scripts/validate.sh`
passed, including nine unit tests and 12 browser cases. The exact reported
YouTube URL, embedded dots, ASCII punctuation across keymap changes, and BMP
Unicode now arrive exactly in both the address bar and a page text field.
Printable text no longer uses physical control-key positions. A separate Helium
supplementary-plane emoji limitation is recorded in the
[investigation](docs/text-input-investigation.md#helium-punctuation-regression).
The full-size measurements below are from the earlier receiver-batching trials.

`./scripts/build.sh`, `./scripts/validate.sh`, and
`python3 tests/text_input.py --full` passed for receiver-paced text input. The
labwc patch also applies cleanly to the pinned upstream commit, and the protocol
copies and SHA-256 pins agree. Eight unit tests passed.

The new live tests verify exact Unicode delivery and keymap changes in GTK and
Blender, a slow GTK receiver, the one-second pong timeout, recovery after timeout,
MCP cancellation/EOF, mid-text takeover, focus changes, and receiver closure.
The existing Blender, accessibility, native input isolation, and failure-path
regression tests also passed. Test sessions were stopped after validation.

The full-size GTK trial delivered all 128,000 characters in 57.16 seconds.
Blender's Text Editor hit the 120-second deadline with 86,272 characters observed;
the test verified successful subsequent editing. This is an enforced limit,
not a claim of completed delivery. The full test accepts exact completion or,
for that expensive Blender case, a clean deadline followed by successful recovery.
See [the investigation](docs/text-input-investigation.md) and
`build/validation/text-input{,-full}.json` for details.

## Original validation — 2026-09-07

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
- Each session allows one preview connection. Manager selection observes only;
  manual input requires explicit Take control, and preview contention requires
  closing the existing viewer before reconnecting.
- The host compositor may throttle hidden native windows. Capture reports an
  explicit timeout in that case; headless rendering is an explicit new-session
  option, never an automatic reroute of an existing MCP session.
- The distro Blender build uses fallback color management because its packaged
  OpenColorIO library/config versions differ. Input and viewport tests passed;
  production color accuracy has not been assessed.
