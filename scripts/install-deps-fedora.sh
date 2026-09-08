#!/usr/bin/env bash
set -euo pipefail
sudo dnf install -y gcc git meson ninja-build pkgconf-pkg-config \
  wlroots0.19-devel wayland-devel wayland-protocols-devel wayland-utils \
  libxkbcommon-devel libinput-devel libxml2-devel cairo-devel pango-devel \
  libsfdo-devel libpng-devel json-c-devel libdrm-devel gtk4-devel mesa-libgbm-devel \
  python3 python3-gobject gtk3 python3-pyatspi dbus-daemon blender
