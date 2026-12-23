# Nested Computer Use

Give an AI agent its own GPU-accelerated Wayland desktop while you keep using
yours. Nested Computer Use (NCU) runs Linux applications in the background,
exposes them over [MCP](https://modelcontextprotocol.io/), and lets you watch
or take control from a native GTK viewer.

![NCU Manager showing a lighthouse in Blender, a second session under agent control and a third asking for help](assets/blender-manager.png)

*The manager viewing a headless Blender session. Selecting a session lets you
watch. Press F12 to take control and press it again to hand control back.*

> [!IMPORTANT]
> **Experimental · Linux · Tested on Fedora 44 and 45.** NCU separates desktop
> input and session buses. Applications run as your user with access to your
> files and network. Only connect trusted agents and run trusted programs.
> Read the [security model](SECURITY.md) before enabling MCP.

## What you can do

- **Work in parallel.** Each desktop has its own pointer, keyboard focus and
  application windows. Sessions survive an MCP client reconnect. An agent can
  request help without opening a window or taking focus.
- **Operate a 3D viewport.** Use relative pointer motion, middle-button drags
  and modifiers to orbit, pan and zoom in Blender. The viewer mirrors pointer
  locks on compatible hosts.
- **Interrupt a gesture.** Taking control cancels ongoing agent input, releases
  held keys and buttons, and invalidates queued actions. The compositor checks
  who owns input. Events already delivered to an application cannot be undone.
- **Inspect the result.** Agents get whole-desktop screenshots and, where the
  app supports AT-SPI, accessibility information and actions. You can also
  [watch from a browser](docs/guide.md#read-only-web-manager).

## Build on Fedora

From the repository root, run the following commands. The dependency installer
uses `sudo dnf` and includes Blender. The build downloads pinned sources and
compiles a private copy of labwc. Your system compositor stays in place.

```bash
./scripts/install-deps-fedora.sh
./scripts/build.sh
```

You need a readable and writable GPU render node. The default is
`/dev/dri/renderD128`. If yours differs, export `NCU_RENDER_NODE` before
starting NCU. The native viewer needs a Wayland display. See the
[build guide](docs/guide.md#build) for dependencies and Toolbox instructions.

## Try Blender without an agent

On a Wayland desktop, start a standalone session and open its viewer.

```bash
session=$(./ncu start)
./ncu launch --session "$session" -- blender --factory-startup
./ncu preview --session "$session"
```

Press **F12** to take control. Dismiss Blender's splash screen if it appears,
then drag with the middle mouse button to orbit. Press **F12** again to return
control. Closing the viewer leaves Blender running. Save your work, close the
viewer and stop the session in the same terminal.

```bash
./ncu stop --session "$session"
```

## Connect an MCP client

Configure a local stdio server with the absolute path to `ncu` as its command
and `mcp` as its only argument. For Codex, run this once from the repository root.

```bash
codex mcp add nested_computer_use -- "$PWD/ncu" mcp
```

Restart the client if needed. Try this prompt in a new conversation.

> Use nested_computer_use to create a desktop named “Blender demo”. Launch
> Blender with --factory-startup, wait for the viewport, and orbit the cube
> with a middle-button drag. Show me a screenshot and leave the session open.

Run `./ncu manager` to see desktops created through MCP. Select **Blender demo**
to watch. Choose **End session** when you're done. Standalone sessions use
their own [preview](docs/guide.md#standalone-sessions-and-previews) and stay
outside the manager.

## Compatibility

Use applications with a native Wayland backend. NCU does not start Xwayland.
Each session has one output with integer scaling. Apps that reuse an existing
process may open outside the session. Use a separate
[launch profile](docs/guide.md#application-launch-profiles) for each browser
or other single-instance app. One viewer can connect to each session at a time.

## Documentation

- [Operating guide](docs/guide.md) · MCP tools, session lifecycle, launch profiles, clipboard and web viewing
- [Agent instructions](skills/nested-computer-use/SKILL.md) · observation, input and recovery
- [Contributing](CONTRIBUTING.md) · development setup and tests
- [Validation notes](VALIDATION.md) · recorded runs and limitations
- [Security](SECURITY.md) · trust boundaries and reporting

## License

NCU's original bridge and viewer code use the MIT license. The labwc patches
use GPL-2.0-only. The wlroots patches, protocol definitions and adapter reference
retain their respective notices. See [LICENSE](LICENSE) and
[third-party license texts](LICENSES/).
