use std::env;
use std::fs::{self, File};
use std::io::BufWriter;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use image::{RgbaImage, imageops::FilterType};
use jxl_oxide::{
    AllocTracker, EnumColourEncoding, JxlImage, JxlThreadPool, Moxcms, RenderingIntent,
};

const INPUT_LIMIT: u64 = 128 * 1024 * 1024;
const PIXEL_LIMIT: u64 = 64 * 1024 * 1024;
const PREVIEW_PIXELS: usize = 24 * 1024 * 1024;
const DECODE_MEMORY: usize = 384 * 1024 * 1024;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

fn save_frame(path: &Path, image: &RgbaImage) -> Result<()> {
    let mut encoder = png::Encoder::new(
        BufWriter::new(File::create(path)?),
        image.width(),
        image.height(),
    );
    encoder.set_color(png::ColorType::Rgba);
    encoder.set_depth(png::BitDepth::Eight);
    encoder.set_source_srgb(png::SrgbRenderingIntent::RelativeColorimetric);
    encoder.set_compression(png::Compression::Fast);
    let mut writer = encoder.write_header()?;
    writer.write_image_data(image.as_raw())?;
    writer.finish()?;
    Ok(())
}

fn write_animation(input: &Path, manifest: &Path) -> Result<()> {
    if fs::metadata(input)?.len() > INPUT_LIMIT {
        return Err("JPEG XL 源文件超过动图预览大小范围".into());
    }
    let cpu_count = std::thread::available_parallelism().map_or(1, |count| count.get());
    let workers = (cpu_count / 3).clamp(1, 4);
    let pool = if workers == 1 {
        JxlThreadPool::none()
    } else {
        JxlThreadPool::rayon(Some(workers))
    };
    let mut source = JxlImage::builder()
        .pool(pool)
        .alloc_tracker(AllocTracker::with_limit(DECODE_MEMORY))
        .open(input)?;
    if !source.is_loading_done()
        || u64::from(source.width()) * u64::from(source.height()) > PIXEL_LIMIT
    {
        return Err("JPEG XL 文件不完整或画布过大".into());
    }
    let count = source.num_loaded_keyframes();
    let timing = source
        .image_header()
        .metadata
        .animation
        .as_ref()
        .ok_or("此 JPEG XL 没有动画")?;
    let plays = timing.num_loops;
    if timing.tps_numerator == 0
        || timing.tps_denominator == 0
        || !(2..=PREVIEW_PIXELS).contains(&count)
    {
        return Err("JPEG XL 动画时基或帧数无效".into());
    }
    let milliseconds_per_tick =
        1000.0 * f64::from(timing.tps_denominator) / f64::from(timing.tps_numerator);
    let extent = (PREVIEW_PIXELS / count).isqrt().min(720) as u32;
    let output = manifest.parent().ok_or("缺少 JPEG XL 帧缓存目录")?;

    source.set_cms(Moxcms);
    source.request_color_encoding(EnumColourEncoding::srgb(RenderingIntent::Relative));
    let mut durations = Vec::with_capacity(count);
    let mut samples = Vec::new();
    for index in 0..count {
        let frame = source.render_frame(index)?;
        let delay = milliseconds_per_tick * f64::from(frame.duration());
        // 零时长的合成帧已由 JPEG XL 解码器处理，只有可见帧进入播放序列。
        if delay <= 0.0 {
            continue;
        }
        let mut pixels = frame.stream();
        let (width, height, channels) = (pixels.width(), pixels.height(), pixels.channels());
        if !(1..=4).contains(&channels) || u64::from(width) * u64::from(height) > PIXEL_LIMIT {
            return Err("JPEG XL 动画帧的尺寸或颜色通道不受支持".into());
        }
        samples.resize(width as usize * height as usize * channels as usize, 0u8);
        if pixels.write_to_buffer(&mut samples) != samples.len() {
            return Err("JPEG XL 动画的像素数据不完整".into());
        }
        let rgba: Vec<u8> = samples
            .chunks_exact(channels as usize)
            .flat_map(|pixel| match pixel {
                [gray] => [*gray, *gray, *gray, 255],
                [gray, alpha] => [*gray, *gray, *gray, *alpha],
                [r, g, b] => [*r, *g, *b, 255],
                [r, g, b, alpha] => [*r, *g, *b, *alpha],
                _ => unreachable!(),
            })
            .collect();
        let mut image =
            RgbaImage::from_raw(width, height, rgba).ok_or("无法构造 JPEG XL 预览画面")?;
        let longest = width.max(height);
        if longest > extent {
            let scaled =
                |side| (u64::from(side) * u64::from(extent) / u64::from(longest)).max(1) as u32;
            let width = scaled(width);
            let height = scaled(height);
            image = image::imageops::resize(&image, width, height, FilterType::Triangle);
        }
        save_frame(
            &output.join(format!("frame-{}.png", durations.len())),
            &image,
        )?;
        durations.push(delay);
    }
    if durations.len() < 2 {
        return Err("JPEG XL 文件没有多个可播放的画面".into());
    }
    let manifest = fs::File::create(manifest)?;
    serde_json::to_writer(
        manifest,
        &serde_json::json!({"plays": plays, "durations_ms": durations}),
    )?;
    Ok(())
}

fn main() -> ExitCode {
    let arguments: Vec<PathBuf> = env::args_os().skip(1).map(PathBuf::from).collect();
    let result = match arguments.as_slice() {
        [input, manifest] => write_animation(input, manifest),
        _ => Err("用法：materialcenter-jxl-preview <JPEG XL 文件> <播放清单>".into()),
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
