use craft_affinity::model::{Document, Kind, Node, Pixels};
use image::{ImageBuffer, ImageReader, Limits as ImageLimits, Rgba};
use serde_json::{Value, json};
use std::{
    env,
    fs::File,
    io::{self, Cursor, Read},
    path::Path,
};

const MAX_SOURCE: u64 = 256 << 20;
const MAX_LAYER_PIXELS: u64 = 40_000_000;
const MAX_LAYER_COUNT: usize = 32_768;
const PREVIEW_EDGE: u32 = 1600;

struct Entry<'a> {
    name: String,
    node: Option<&'a Node>,
    depth: usize,
    visible: bool,
}

fn entries(document: &Document) -> io::Result<Vec<Entry<'_>>> {
    let multiple_spreads = document.spreads.len() > 1;
    let mut entries = Vec::new();
    for (number, spread) in document.spreads.iter().enumerate() {
        if multiple_spreads {
            entries.push(Entry {
                name: format!("版面 {}", number + 1),
                node: None,
                depth: 0,
                visible: true,
            });
        }
        let mut stack: Vec<_> = spread
            .nodes
            .iter()
            .map(|node| (node, usize::from(multiple_spreads), true))
            .collect();
        while let Some((node, depth, parent_visible)) = stack.pop() {
            if entries.len() >= MAX_LAYER_COUNT {
                return Err(io::Error::other("图层数量超出预览范围"));
            }
            let visible = parent_visible && node.visible;
            let name = if node.name.is_empty() {
                match node.kind {
                    Kind::Layer | Kind::Group => "图层组",
                    Kind::Artboard { .. } => "画板",
                    Kind::Shape { .. } => "形状",
                    Kind::Text(_) => "文字",
                    Kind::Table(_) => "表格",
                    Kind::Image(_) => "像素图层",
                    Kind::MasterInstance { .. } => "母版",
                    Kind::Unsupported => "未命名图层",
                }
                .to_string()
            } else {
                node.name.chars().take(240).collect()
            };
            entries.push(Entry { name, node: Some(node), depth, visible });
            stack.extend(node.children.iter().map(|child| (child, depth + 1, visible)));
        }
    }
    Ok(entries)
}

fn layer_image<'a>(entry: &Entry<'a>) -> Option<&'a craft_affinity::model::Image> {
    let Kind::Image(image) = &entry.node?.kind else {
        return None;
    };
    let pixels = u64::from(image.width) * u64::from(image.height);
    (pixels > 0 && pixels <= MAX_LAYER_PIXELS && matches!(image.pixels, Pixels::Rgba8(_) | Pixels::Encoded(_)))
        .then_some(image)
}

fn layer_json(entries: &[Entry<'_>]) -> Vec<Value> {
    entries
        .iter()
        .enumerate()
        .map(|(id, entry)| {
            let kind = match entry.node.map(|node| &node.kind) {
                Some(Kind::Artboard { .. }) => "artboard",
                None | Some(Kind::Layer | Kind::Group) => "group",
                _ => "layer",
            };
            json!({
                "id":id,"name":entry.name,"depth":entry.depth,"visible":entry.visible,
                "kind":kind,"previewable":layer_image(entry).is_some()
            })
        })
        .collect()
}

fn write_layer(entry: &Entry<'_>, target: &Path) -> Result<(), Box<dyn std::error::Error>> {
    let image = layer_image(entry).ok_or_else(|| io::Error::other("此图层没有独立的像素画面"))?;
    match &image.pixels {
        Pixels::Rgba8(bytes) => {
            let pixels = ImageBuffer::<Rgba<u8>, _>::from_raw(image.width, image.height, &bytes[..])
                .ok_or_else(|| io::Error::other("图层像素大小无效"))?;
            let edge = image.width.max(image.height);
            if edge <= PREVIEW_EDGE {
                pixels.save_with_format(target, image::ImageFormat::Png)?;
            } else {
                let width = (u64::from(image.width) * u64::from(PREVIEW_EDGE) / u64::from(edge)).max(1);
                let height = (u64::from(image.height) * u64::from(PREVIEW_EDGE) / u64::from(edge)).max(1);
                image::imageops::thumbnail(&pixels, width as u32, height as u32)
                    .save_with_format(target, image::ImageFormat::Png)?;
            }
        }
        Pixels::Encoded(bytes) => {
            let mut reader = ImageReader::new(Cursor::new(bytes)).with_guessed_format()?;
            let mut limits = ImageLimits::default();
            limits.max_alloc = Some(MAX_LAYER_PIXELS * 4);
            limits.max_image_width = Some(8192);
            limits.max_image_height = Some(8192);
            reader.limits(limits);
            reader.decode()?.thumbnail(PREVIEW_EDGE, PREVIEW_EDGE).to_rgba8()
                .save_with_format(target, image::ImageFormat::Png)?;
        }
        Pixels::Cmyka8(_) => return Err(io::Error::other("此图层需要使用工程色彩配置渲染").into()),
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut arguments = env::args_os().skip(1);
    let command = arguments.next().ok_or_else(|| io::Error::other("缺少读取操作"))?;
    let source = arguments.next().ok_or_else(|| io::Error::other("缺少 Affinity 工程路径"))?;
    let file = File::open(source)?;
    if file.metadata()?.len() > MAX_SOURCE {
        return Err(io::Error::other("此 Affinity 工程超出图层解析范围").into());
    }
    let mut bytes = Vec::new();
    file.take(MAX_SOURCE + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_SOURCE {
        return Err(io::Error::other("此 Affinity 工程超出图层解析范围").into());
    }
    let document = craft_affinity::read(&bytes, craft_affinity::Limits {
        max_entry: 64 << 20,
        max_total: 192 << 20,
        max_pixel_bytes: 192 << 20,
    })?;
    let layers = entries(&document)?;
    if command == "layers" {
        serde_json::to_writer(io::stdout().lock(), &layer_json(&layers))?;
    } else if command == "layer" {
        let index: usize = arguments.next().and_then(|value| value.into_string().ok())
            .and_then(|value| value.parse().ok()).ok_or_else(|| io::Error::other("图层编号无效"))?;
        let output = arguments.next().ok_or_else(|| io::Error::other("缺少图层预览路径"))?;
        write_layer(layers.get(index).ok_or_else(|| io::Error::other("图层编号无效"))?, Path::new(&output))?;
    } else {
        return Err(io::Error::other("Affinity 预览操作无效").into());
    }
    Ok(())
}
