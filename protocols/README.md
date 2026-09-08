# Protocol sources

The committed XML files are the build inputs. Their SHA-256 digests are pinned
in `versions.json`; they retain their original license notices.

- `wlr-screencopy-unstable-v1.xml` (v3), `wlr-virtual-pointer-unstable-v1.xml`
  (v2), `wlr-foreign-toplevel-management-unstable-v1.xml` (v3):
  https://github.com/swaywm/wlr-protocols/tree/master/unstable (retrieved 2026-09-07).
- `virtual-keyboard-unstable-v1.xml` (v1):
  https://github.com/swaywm/wlroots/blob/master/protocol/virtual-keyboard-unstable-v1.xml
  (retrieved 2026-09-07).
- `ncu-control-v1.xml` (interface v2): this project, private inherited-FD protocol. Requests
  set ownership, arm an epoch, disarm, and set output size/integer scale. State
  events invalidate every old arm. Version 2 adds a focused-client ping/pong
  barrier with a one-second timeout for bounded text input. Only the inherited
  client can bind it. The compositor observes the exact resource and ping serial
  through Wayland's protocol logger without changing wlroots' liveness pings.

The original authorized registry is recorded in `baseline/authorized-protocols.json`;
it predates the NCU interface v2 extension.
labwc 0.9.6 also advertises image-copy-capture v1, output-image-capture-source v1
and ext-foreign-toplevel-list v1. This implementation selects screencopy v3 and
wlr-foreign-toplevel-management v3 for capture and activation. Unsupported or
missing mandatory globals cause a startup error; they do not select host APIs.
