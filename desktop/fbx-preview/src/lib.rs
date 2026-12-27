use std::ffi::c_void;

type Part = Option<unsafe extern "C" fn(*const c_void) -> i32>;
type Check = Option<unsafe extern "C" fn() -> i32>;
type Texture = Option<unsafe extern "C" fn(*const u8, usize) -> i32>;
type Clip = Option<unsafe extern "C" fn(u32, *const u8, usize, u32) -> i32>;

unsafe extern "C" {
    fn preview_fbx(
        data: *const u8,
        length: usize,
        stats: *mut u32,
        part: Part,
        check: Check,
        clips: Clip,
    ) -> i32;
    fn fbx_external_textures(data: *const u8, length: usize, emit: Texture, check: Check) -> i32;
    fn open_animated_fbx(data: *const u8, length: usize, check: Check) -> *mut c_void;
    fn close_animated_fbx(scene: *mut c_void);
    fn animated_fbx_bounds(scene: *const c_void, clip: u32, bounds: *mut f32, check: Check) -> i32;
    fn animated_fbx_frame(
        scene: *const c_void,
        clip: u32,
        time_ms: u32,
        part: Part,
        check: Check,
    ) -> i32;
}

/// 输入与两个统计数字的缓冲由调用方持有。贴图和顶点借用仅在回调返回前有效。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_preview(
    data: *const u8,
    length: usize,
    stats: *mut u32,
    part: Part,
    check: Check,
    clips: Clip,
) -> i32 {
    unsafe { preview_fbx(data, length, stats, part, check, clips) }
}

/// 只读取底色贴图引用。回调中的文件名指针由解析器持有。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_external_textures(
    data: *const u8,
    length: usize,
    emit: Texture,
    check: Check,
) -> i32 {
    unsafe { fbx_external_textures(data, length, emit, check) }
}

/// 打开动画场景，由调用方在最后一次采样后释放。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_animation_open(
    data: *const u8,
    length: usize,
    check: Check,
) -> *mut c_void {
    unsafe { open_animated_fbx(data, length, check) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_animation_close(scene: *mut c_void) {
    unsafe { close_animated_fbx(scene) }
}

/// 把动画片段的预览范围写入六个连续浮点数。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_animation_bounds(
    scene: *const c_void,
    clip: u32,
    bounds: *mut f32,
    check: Check,
) -> i32 {
    unsafe { animated_fbx_bounds(scene, clip, bounds, check) }
}

/// 采样动画片段中的一个姿态。回调返回后顶点和贴图指针即失效。
#[unsafe(no_mangle)]
pub unsafe extern "C" fn materialcenter_fbx_animation_frame(
    scene: *const c_void,
    clip: u32,
    time_ms: u32,
    part: Part,
    check: Check,
) -> i32 {
    unsafe { animated_fbx_frame(scene, clip, time_ms, part, check) }
}
