use std::{env, path::PathBuf};

fn main() {
    println!("cargo:rerun-if-env-changed=MATERIALCENTER_UFBX_SOURCE");
    println!("cargo:rerun-if-changed=src/preview.c");
    let source = PathBuf::from(env::var_os("MATERIALCENTER_UFBX_SOURCE").expect("缺少 ufbx 源码"));
    cc::Build::new()
        .include(&source)
        .file(source.join("ufbx.c"))
        .file("src/preview.c")
        .define("UFBX_NO_FORMAT_OBJ", None)
        .flag_if_supported("/utf-8")
        .warnings(false)
        .compile("ufbx_preview");
}
