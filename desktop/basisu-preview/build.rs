use std::{env, path::PathBuf};

fn main() {
    println!("cargo:rerun-if-env-changed=MATERIALCENTER_BASISU_SOURCE");
    println!("cargo:rerun-if-changed=src/decode.cpp");
    let source = PathBuf::from(
        env::var_os("MATERIALCENTER_BASISU_SOURCE").expect("缺少 Basis Universal 源码"),
    );
    let transcoder = source.join("transcoder");
    cc::Build::new()
        .cpp(true)
        .std("c++17")
        .include(&transcoder)
        .file(transcoder.join("basisu_transcoder.cpp"))
        .file("src/decode.cpp")
        .define("BASISD_SUPPORT_KTX2", "1")
        .define("BASISD_SUPPORT_KTX2_ZSTD", "1")
        .flag_if_supported("-fno-strict-aliasing")
        .warnings(false)
        .compile("basisu_transcoder");
    cc::Build::new()
        .file(source.join("zstd/zstddeclib.c"))
        .warnings(false)
        .compile("basisu_zstd");
}
