use std::{env, path::PathBuf, process::Command};
fn main() {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    assert!(Command::new("/usr/bin/python3")
        .arg("protocols.py")
        .arg(&root)
        .arg(out.join("protocols.rs"))
        .status()
        .unwrap()
        .success());
    assert!(Command::new("glib-compile-resources")
        .args(["--sourcedir=resources", "--target"])
        .arg(out.join("icons.gresource"))
        .arg("resources/icons.gresource.xml")
        .status()
        .unwrap()
        .success());
    println!("cargo:rerun-if-changed=resources");
    let mut objects = Vec::new();
    let mut protocols: Vec<_> = std::fs::read_dir(root.join("protocols"))
        .expect("missing protocol XML directory")
        .map(|p| p.unwrap().path())
        .filter(|p| p.extension().is_some_and(|s| s == "xml"))
        .collect();
    protocols.sort();
    for xml in protocols {
        let source = out.join(xml.file_name().unwrap()).with_extension("c");
        assert!(Command::new("wayland-scanner")
            .arg("private-code")
            .arg(&xml)
            .arg(&source)
            .status()
            .expect("wayland-scanner is required to build the viewer")
            .success());
        let object = source.with_extension("o");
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
    let video = out.join("video.o");
    assert!(Command::new("cc")
        .args([
            "-std=c11",
            "-O2",
            "-fPIC",
            "-Wall",
            "-Wextra",
            "-c",
            "src/web/vulkan/video.c",
            "-o"
        ])
        .arg(&video)
        .status()
        .unwrap()
        .success());
    objects.push(video);
    println!("cargo:rerun-if-changed=src/web/vulkan");
    // Recreate the archive so removed XML files cannot leave stale members.
    let archive = out.join("libncu_protocols.a");
    if archive.exists() {
        std::fs::remove_file(&archive).unwrap();
    }
    assert!(Command::new("ar")
        .arg("crs")
        .arg(archive)
        .args(objects)
        .status()
        .unwrap()
        .success());
    println!("cargo:rustc-link-search=native={}", out.display());
    println!("cargo:rustc-link-lib=static=ncu_protocols");
    for lib in ["wayland-client", "xkbcommon", "gbm", "vulkan"] {
        println!("cargo:rustc-link-lib={lib}");
    }
    for path in [
        "protocols.py",
        "../../protocols",
        "/usr/share/wayland/wayland.xml",
    ] {
        println!("cargo:rerun-if-changed={path}");
    }
}
