#!/usr/bin/env bash
set -euo pipefail

runtime=(wayland-utils python3-gobject gtk3 python3-pyatspi python3-pillow dbus-daemon blender)
if (( $# == 1 )) && [[ $1 == --build-only ]]; then
    runtime=()
elif (( $# != 0 )); then
    echo "Usage: $0 [--build-only]" >&2
    exit 2
fi

# Fedora containers usually run as root and do not include sudo.
privilege=()
if (( EUID != 0 )); then privilege=(sudo); fi
"${privilege[@]}" dnf install -y gcc git meson ninja-build pkgconf-pkg-config rust cargo rustfmt clippy \
  python3 gettext glib2-devel systemd-devel wayland-devel wayland-protocols-devel \
  libxkbcommon-devel libinput-devel libxml2-devel cairo-devel pango-devel \
  libpng-devel json-c-devel libdrm-devel gtk4-devel libadwaita-devel mesa-libgbm-devel vulkan-headers vulkan-loader-devel \
  mesa-libEGL-devel mesa-libGLES-devel pixman-devel libseat-devel \
  libdisplay-info-devel libliftoff-devel hwdata-devel "${runtime[@]}"
