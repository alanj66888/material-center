unsafe extern "C" {
    fn decode_basisu_rgba(
        data: *const u8,
        length: u32,
        output: *mut u8,
        pixels: u32,
        level: u32,
    ) -> i32;
}

/// 调用方持有输入缓冲，以及长度为 `pixels * 4` 的可写 RGBA 缓冲。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_basisu_rgba(
    data: *const u8,
    length: u32,
    output: *mut u8,
    pixels: u32,
    level: u32,
) -> i32 {
    unsafe { decode_basisu_rgba(data, length, output, pixels, level) }
}
