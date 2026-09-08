#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
expected=12987307a5de32db5acbb3f59d41277373ab969e
if [[ $(pkg-config --modversion wlroots-0.19) != 0.19.3 ]]; then
    echo 'This patch requires exactly wlroots 0.19.3 (pkg-config wlroots-0.19).' >&2
    exit 1
fi
mkdir -p vendor build
if [[ ! -d vendor/labwc/.git ]]; then
    git clone --no-checkout https://github.com/labwc/labwc.git vendor/labwc
    git -C vendor/labwc checkout --detach "$expected"
fi
if [[ $(git -C vendor/labwc rev-parse HEAD) != "$expected" ]]; then
    echo 'Unexpected labwc checkout; preserve it and use the pinned commit in a clean checkout.' >&2
    exit 1
fi
patch_path=$(readlink -f patches/labwc-0.9.6-ncu.patch)
if git -C vendor/labwc apply --check "$patch_path" 2>/dev/null; then
    git -C vendor/labwc apply "$patch_path"
elif ! git -C vendor/labwc apply --reverse --check "$patch_path" 2>/dev/null; then
    echo 'labwc source does not match the patch. Refusing to overwrite local changes.' >&2
    exit 1
fi
if [[ -f build/labwc/build.ninja ]]; then
    meson configure build/labwc -Dbuildtype=debugoptimized -Dxwayland=disabled -Dsvg=disabled -Dman-pages=disabled
else
    meson setup build/labwc vendor/labwc --buildtype=debugoptimized -Dxwayland=disabled -Dsvg=disabled -Dman-pages=disabled
fi
ninja -C build/labwc
./scripts/build-client.sh
