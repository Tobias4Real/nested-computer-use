#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
pinned_commit() {
    /usr/bin/python3 -c 'import json, sys
with open("versions.json") as pins:
    print(json.load(pins)[sys.argv[1]]["commit"])' "$1"
}
expected=$(pinned_commit labwc)
mkdir -p vendor build
if [[ ! -d vendor/labwc/.git ]]; then
    git clone --no-checkout https://github.com/labwc/labwc.git vendor/labwc
    git -C vendor/labwc checkout --detach "$expected"
fi
if [[ $(git -C vendor/labwc rev-parse HEAD) != "$expected" ]]; then
    echo 'Unexpected labwc checkout; preserve it and use the pinned commit in a clean checkout.' >&2
    exit 1
fi
apply_pinned_patch() {
    local source=$1 patch=$2 patch_path
    patch_path=$(readlink -f "$patch")
    if git -C "$source" apply --check "$patch_path" 2>/dev/null; then
        git -C "$source" apply "$patch_path"
    elif ! git -C "$source" apply --reverse --check "$patch_path" 2>/dev/null; then
        echo "$source does not match $patch. Refusing to overwrite local changes." >&2
        exit 1
    fi
}
for patch in patches/labwc-0.9.6-ncu.patch patches/labwc-0.9.6-bundled-deps.patch; do
    apply_pinned_patch vendor/labwc "$patch"
done
# Meson can retain an existing subproject checkout after its wrap pin changes.
check_subproject_pins() {
    local name commit source
    for name in wlroots libsfdo; do
        commit=$(pinned_commit "$name")
        source="vendor/labwc/subprojects/$name"
        if [[ -d "$source" ]] && [[ $(git -C "$source" rev-parse HEAD) != "$commit" ]]; then
            echo "Unexpected $name checkout; preserve it and move it aside to fetch the pinned source." >&2
            exit 1
        fi
    done
}
check_subproject_pins
meson_args=(--buildtype=debugoptimized --force-fallback-for=wlroots,libsfdo
    -Dwlroots:default_library=static -Dlibsfdo:default_library=static
    -Dxwayland=disabled -Dsvg=disabled -Dman-pages=disabled)
if [[ -f build/labwc/build.ninja ]]; then
    # Drop cached system dependencies when migrating an existing shared build.
    meson setup --reconfigure --clearcache build/labwc vendor/labwc "${meson_args[@]}"
else
    meson setup build/labwc vendor/labwc "${meson_args[@]}"
fi
check_subproject_pins
# Meson has now fetched the pinned wlroots checkout, including on clean builds.
apply_pinned_patch vendor/labwc/subprojects/wlroots patches/wlroots-0.19.3-headless-timing.patch
# libinput 1.33 adds a camera cover switch unknown to wlroots 0.19.3.
apply_pinned_patch vendor/labwc/subprojects/wlroots patches/wlroots-0.19.3-libinput-switch.patch
ninja -C build/labwc
./scripts/build-client.sh
