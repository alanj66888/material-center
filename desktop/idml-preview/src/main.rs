use std::collections::HashMap;
use std::env;
use std::fs::File;
use std::io::{self, Cursor, Read, Write};
use std::path::PathBuf;
use std::sync::{
    Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::UNIX_EPOCH;

use bytes::Bytes;
use fontdb::{Database, Family, Query, Style, Weight};
use image::{ExtendedColorType, ImageEncoder, codecs::png::PngEncoder};
use paged_compose::Color;
use paged_parse::{DesignMap, Spread};
use paged_renderer::{AssetResolver, Document, PipelineOptions, build_document, render_built_page};
use percent_encoding::percent_decode_str;
use serde::Deserialize;
use serde_json::json;
use zip::write::SimpleFileOptions;
use zip::{ZipArchive, ZipWriter};

const ENTRY_LIMIT: u64 = 32 * 1024 * 1024;
const LAYOUT_LIMIT: u64 = 128 * 1024 * 1024;

fn read_entry(archive: &mut ZipArchive<File>, name: &str, budget: &mut u64) -> io::Result<Vec<u8>> {
    let mut entry = archive.by_name(name)?;
    if entry.size() > ENTRY_LIMIT || entry.size() > *budget {
        return Err(io::Error::other("IDML 工程资源超出预览内存上限"));
    }
    let expected = entry.size();
    let mut data = Vec::with_capacity(expected as usize);
    entry.by_ref().take(expected + 1).read_to_end(&mut data)?;
    if data.len() as u64 != expected {
        return Err(io::Error::other("IDML 工程资源长度无效"));
    }
    *budget -= expected;
    Ok(data)
}

fn preview_package(
    archive: &mut ZipArchive<File>,
    designmap: &DesignMap,
    manifest: &[u8],
    budget: &mut u64,
) -> io::Result<Vec<u8>> {
    let mut package = ZipWriter::new(Cursor::new(Vec::new()));
    let options = SimpleFileOptions::default().compression_method(zip::CompressionMethod::Stored);
    package.start_file("mimetype", options)?;
    package.write_all(&read_entry(archive, "mimetype", budget)?)?;
    package.start_file("designmap.xml", options)?;
    package.write_all(manifest)?;
    // 从共享盘按清单定位排版资源，不拷贝整份 IDML，也不解包未引用的条目。
    for name in designmap
        .master_spreads
        .iter()
        .map(String::as_str)
        .chain(designmap.spreads.iter().map(|spread| spread.src.as_str()))
        .chain(designmap.stories.iter().map(|story| story.src.as_str()))
        .chain(
            ["Resources/Graphic.xml", "Resources/Styles.xml"]
                .into_iter()
                .filter(|name| archive.index_for_name(name).is_some())
                .collect::<Vec<_>>(),
        )
    {
        package.start_file(name, options)?;
        package.write_all(&read_entry(archive, name, budget)?)?;
    }
    Ok(package.finish()?.into_inner())
}

struct Assets {
    fonts: Database,
    images: HashMap<String, String>,
    archive: Mutex<(ZipArchive<File>, u64)>,
    linked: Option<LinkedAssets>,
    stale_link: AtomicBool,
}

#[derive(Deserialize)]
struct LinkedAssets {
    root: PathBuf,
    files: HashMap<String, (PathBuf, f64, u64)>,
}

impl LinkedAssets {
    fn read(path: impl AsRef<std::path::Path>) -> Result<Self, Box<dyn std::error::Error>> {
        let mut assets: Self = serde_json::from_reader(File::open(path)?)?;
        assets.root = assets.root.canonicalize()?;
        Ok(assets)
    }

    fn image(&self, uri: &str, budget: &mut u64) -> io::Result<Option<Bytes>> {
        let Some((path, modified, expected_size)) = self.files.get(uri) else {
            return Ok(None);
        };
        if *expected_size == 0 || *expected_size > ENTRY_LIMIT.min(*budget) {
            return Ok(None);
        }
        let path = path.canonicalize()?;
        if !path.starts_with(&self.root) || path == self.root {
            return Ok(None);
        }
        let mut stream = File::open(path)?;
        let before = stream.metadata()?;
        let stamp = before.modified()?;
        let seconds = stamp
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_secs_f64())
            .unwrap_or_else(|error| -error.duration().as_secs_f64());
        if !before.is_file() || before.len() != *expected_size || (seconds - modified).abs() > 1e-6
        {
            return Err(io::Error::other("IDML 链接素材已更新"));
        }
        let mut payload = Vec::with_capacity(*expected_size as usize);
        Read::by_ref(&mut stream)
            .take(expected_size + 1)
            .read_to_end(&mut payload)?;
        if payload.len() as u64 != *expected_size || stream.metadata()?.modified()? != stamp {
            return Err(io::Error::other("IDML 链接素材在读取期间已变化"));
        }
        *budget -= *expected_size;
        Ok(Some(Bytes::from(payload)))
    }
}

impl Assets {
    fn new(archive: ZipArchive<File>, budget: u64, linked: Option<LinkedAssets>) -> Self {
        let images = archive
            .file_names()
            .filter_map(|path| {
                let entry = path
                    .strip_prefix("Links/")
                    .or_else(|| path.strip_prefix("links/"))?;
                if entry.is_empty() || entry.contains(['/', '\\']) {
                    return None;
                }
                Some((entry.to_owned(), path.to_owned()))
            })
            .collect();
        let mut fonts = Database::new();
        fonts.load_system_fonts();
        Self {
            fonts,
            images,
            archive: Mutex::new((archive, budget)),
            linked,
            stale_link: AtomicBool::new(false),
        }
    }

    fn font(&self, families: &[Family<'_>], style: Option<&str>) -> Option<Bytes> {
        let style = style.unwrap_or_default().to_ascii_lowercase();
        let face = self.fonts.query(&Query {
            families,
            weight: if style.contains("bold") {
                Weight::BOLD
            } else {
                Weight::NORMAL
            },
            style: if style.contains("italic") {
                Style::Italic
            } else if style.contains("oblique") {
                Style::Oblique
            } else {
                Style::Normal
            },
            ..Query::default()
        })?;
        self.fonts
            .with_face_data(face, |bytes, index| {
                (index == 0).then(|| Bytes::copy_from_slice(bytes))
            })
            .flatten()
    }
}

impl AssetResolver for Assets {
    fn resolve_font(&self, family: &str, style: Option<&str>) -> Option<Bytes> {
        self.font(&[Family::Name(family)], style)
    }

    fn resolve_image(&self, uri: &str) -> Option<Bytes> {
        let mut guard = self.archive.lock().ok()?;
        let (archive, budget) = &mut *guard;
        // 包内图片优先，包外只加载索引清单列出的同库素材。
        if let Some(entry) = uri
            .rsplit(['/', '\\'])
            .next()
            .and_then(|name| percent_decode_str(name).decode_utf8().ok())
            .and_then(|name| self.images.get(name.as_ref()))
        {
            return read_entry(archive, entry, budget).ok().map(Bytes::from);
        }
        match self.linked.as_ref()?.image(uri, budget) {
            Ok(image) => image,
            Err(_) => {
                self.stale_link.store(true, Ordering::Relaxed);
                None
            }
        }
    }

    fn resolve_icc(&self, _name: &str) -> Option<Bytes> {
        None
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [command, path, rest @ ..] = args.as_slice() else {
        return Err("缺少 IDML 预览参数".into());
    };
    let mut archive = ZipArchive::new(File::open(path)?)?;
    let mut budget = LAYOUT_LIMIT;
    let manifest = read_entry(&mut archive, "designmap.xml", &mut budget)?;
    let design = DesignMap::parse(&manifest)?;
    let mut output = io::stdout().lock();
    match (command.to_str(), rest) {
        (Some("pages"), []) => {
            let mut count = 0;
            for reference in design.spreads {
                let data = read_entry(&mut archive, &reference.src, &mut budget)?;
                count += Spread::parse(&data)?.pages.len();
            }
            if count == 0 {
                return Err("IDML 工程没有页面".into());
            }
            serde_json::to_writer(&mut output, &json!({"preview_page_count": count}))?;
        }
        (Some("render"), [index, extent, optional @ ..]) if optional.len() <= 1 => {
            let index: usize = index.to_str().ok_or("无效的页码")?.parse()?;
            let extent: u32 = extent.to_str().ok_or("无效的预览尺寸")?.parse()?;
            if !(32..=1600).contains(&extent) {
                return Err("无效的预览尺寸".into());
            }
            let package = preview_package(&mut archive, &design, &manifest, &mut budget)?;
            let document = Document::open(&package)?;
            drop(package);
            let linked = optional.first().map(LinkedAssets::read).transpose()?;
            let assets = Assets::new(archive, budget, linked);
            let fallback = assets.font(
                &[
                    Family::Name("Arial"),
                    Family::Name("Helvetica"),
                    Family::SansSerif,
                ],
                None,
            );
            let options = PipelineOptions {
                assets: Some(&assets),
                font: fallback.as_deref(),
                ..PipelineOptions::default()
            };
            let built = build_document(&document, &options)?;
            if assets.stale_link.load(Ordering::Relaxed) {
                return Err("IDML 链接素材已变化，请刷新目录".into());
            }
            let page = built.pages.get(index).ok_or("无效的 IDML 页码")?;
            let longest = page.width_pt.max(page.height_pt);
            if !longest.is_finite() || page.width_pt <= 0.0 || page.height_pt <= 0.0 {
                return Err("无效的 IDML 页面尺寸".into());
            }
            let dpi = 72.0 * (extent as f32 / longest).min(4.0);
            let image = render_built_page(page, dpi, Color::WHITE);
            PngEncoder::new(&mut output).write_image(
                &image,
                image.width(),
                image.height(),
                ExtendedColorType::Rgba8,
            )?;
        }
        _ => return Err("不支持的 IDML 预览操作".into()),
    }
    output.flush()?;
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        eprintln!("{error}");
        std::process::exit(1);
    }
}
