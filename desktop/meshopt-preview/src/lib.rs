use meshopt::ffi;
use std::ffi::c_void;

/// 由调用方持有输入和输出缓冲，输出长度必须等于元素数乘以步长。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_meshopt_decode(
    output: *mut c_void,
    output_size: usize,
    count: usize,
    stride: usize,
    input: *const u8,
    input_size: usize,
    mode: u8,
    filter: u8,
) -> i32 {
    if output.is_null()
        || input.is_null()
        || count == 0
        || input_size == 0
        || count.checked_mul(stride) != Some(output_size)
        || output_size > 32 << 20
    {
        return -100;
    }
    let valid_filter = match filter {
        0 => true,
        1 | 4 => matches!(stride, 4 | 8),
        2 => stride == 8,
        3 => stride.is_multiple_of(4),
        _ => false,
    };
    if !valid_filter || (mode != 0 && filter != 0) {
        return -101;
    }
    let result = unsafe {
        match mode {
            0 if (4..=256).contains(&stride) && stride.is_multiple_of(4) => {
                ffi::meshopt_decodeVertexBuffer(output, count, stride, input, input_size)
            }
            1 if matches!(stride, 2 | 4) && count.is_multiple_of(3) => {
                ffi::meshopt_decodeIndexBuffer(output, count, stride, input, input_size)
            }
            2 if matches!(stride, 2 | 4) => {
                ffi::meshopt_decodeIndexSequence(output, count, stride, input, input_size)
            }
            _ => return -101,
        }
    };
    if result != 0 {
        return result;
    }
    unsafe {
        match filter {
            1 => ffi::meshopt_decodeFilterOct(output, count, stride),
            2 => ffi::meshopt_decodeFilterQuat(output, count, stride),
            3 => ffi::meshopt_decodeFilterExp(output, count, stride),
            4 => ffi::meshopt_decodeFilterColor(output, count, stride),
            _ => {}
        }
    }
    0
}
