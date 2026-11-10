use std::{env, path::PathBuf, process::Command};

fn main() {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let packages = [
        "gtk4",
        "wayland-client",
        "xkbcommon",
        "gbm",
        "libdrm",
        "json-c",
    ];
    let flags = Command::new("pkg-config")
        .arg("--cflags")
        .args(packages)
        .output()
        .unwrap();
    assert!(
        flags.status.success(),
        "install native viewer development packages"
    );
    let mut cc = Command::new("cc");
    cc.args(["-std=c11", "-O2", "-g", "-fPIC", "-Wno-unused-function"])
        .args(String::from_utf8(flags.stdout).unwrap().split_whitespace())
        .arg(format!("-I{}", root.join("build/protocols").display()))
        .arg("-c")
        .arg(root.join("src/viewer-core.c"))
        .arg("-o")
        .arg(out.join("viewer-core.o"));
    assert!(
        cc.status().unwrap().success(),
        "native viewer compilation failed"
    );
    let mut objects = vec![out.join("viewer-core.o")];
    let mut protocols: Vec<_> = std::fs::read_dir(root.join("build/protocols"))
        .unwrap()
        .map(|p| p.unwrap().path())
        .filter(|p| p.extension().is_some_and(|s| s == "c"))
        .collect();
    protocols.sort();
    for source in protocols {
        let object = out.join(source.file_name().unwrap()).with_extension("o");
        assert!(Command::new("cc")
            .args(["-fPIC", "-c"])
            .arg(&source)
            .arg("-o")
            .arg(&object)
            .status()
            .unwrap()
            .success());
        objects.push(object);
    }
    assert!(Command::new("ar")
        .arg("crs")
        .arg(out.join("libncu_viewer_core.a"))
        .args(objects)
        .status()
        .unwrap()
        .success());
    println!("cargo:rustc-link-search=native={}", out.display());
    println!("cargo:rustc-link-lib=static=ncu_viewer_core");
    for lib in ["wayland-client", "xkbcommon", "gbm", "drm", "json-c", "m"] {
        println!("cargo:rustc-link-lib={lib}");
    }
    for file in [
        "src/preview.c",
        "src/viewer-core.c",
        "src/viewer-core.h",
        "build/protocols",
    ] {
        println!("cargo:rerun-if-changed={}", root.join(file).display());
    }
}
