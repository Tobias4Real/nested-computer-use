#!/usr/bin/env bash
set -euo pipefail
sudo dnf install -y gcc git meson ninja-build pkgconf-pkg-config rust cargo rustfmt clippy \
  wayland-devel wayland-protocols-devel wayland-utils \
  libxkbcommon-devel libinput-devel libxml2-devel cairo-devel pango-devel \
  libpng-devel json-c-devel libdrm-devel gtk4-devel libadwaita-devel mesa-libgbm-devel vulkan-headers vulkan-loader-devel \
  mesa-libEGL-devel mesa-libGLES-devel pixman-devel libseat-devel \
  libdisplay-info-devel libliftoff-devel hwdata-devel \
  python3 python3-gobject gtk3 python3-pyatspi python3-pillow dbus-daemon blender
