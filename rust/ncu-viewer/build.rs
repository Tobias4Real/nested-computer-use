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
    let mut protocols: Vec<_> = std::fs::read_dir(root.join("build/protocols"))
        .expect("run scripts/build-client.sh to generate protocol metadata")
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
        .arg(out.join("libncu_protocols.a"))
        .args(objects)
        .status()
        .unwrap()
        .success());
    println!("cargo:rustc-link-search=native={}", out.display());
    println!("cargo:rustc-link-lib=static=ncu_protocols");
    for lib in ["wayland-client", "xkbcommon", "gbm"] {
        println!("cargo:rustc-link-lib={lib}");
    }
    for path in ["protocols.py", "../../protocols", "../../build/protocols"] {
        println!("cargo:rerun-if-changed={path}");
    }
}
