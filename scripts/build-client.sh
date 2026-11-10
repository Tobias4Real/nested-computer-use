#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/protocols
for xml in protocols/*.xml; do
    name=$(basename "$xml" .xml)
    wayland-scanner client-header "$xml" "build/protocols/$name.h"
    wayland-scanner private-code "$xml" "build/protocols/$name.c"
done
cc -std=c11 -O2 -g -Wall -Wextra -Wno-unused-parameter -Ibuild/protocols src/wayland.c build/protocols/*.c -o build/ncu-wayland $(pkg-config --cflags --libs wayland-client xkbcommon json-c libpng) -lm
pkg-config --atleast-version=4.14 gtk4
cc -std=c11 -O2 -g -Wall -Wextra -Wno-unused-parameter -Ibuild/protocols src/preview.c build/protocols/*.c -o build/ncu-preview $(pkg-config --cflags --libs gtk4 wayland-client xkbcommon gbm libdrm json-c) -lm
pkg-config --atleast-version=1.4 libadwaita-1
cargo build --locked --release --manifest-path rust/Cargo.toml
install -m755 rust/target/release/ncu-viewer build/ncu-preview-rust
