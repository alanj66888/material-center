use std::collections::{HashMap, HashSet};
use std::env;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};

use figstudio_fig::{Document, Guid, MAX_FILE_BYTES, Val, archive};
use figstudio_render::encoding::{ImageFormat, encode_pixmap};
use figstudio_render::kurbo::Affine;
use figstudio_render::{Renderer, Viewport, content_bounds, page_background};
use serde::Serialize;

const IMAGE_LIMIT: u64 = 24 * 1024 * 1024;
const RENDER_IMAGE_BUDGET: u64 = 96 * 1024 * 1024;

fn read_document(source: &mut File) -> Result<Document, Box<dyn std::error::Error>> {
    let stat = source.metadata()?;
    if !stat.is_file() {
        return Err("请选择 Figma 文件".into());
    }
    let mut magic = [0; 2];
    source.read_exact(&mut magic)?;
    if &magic == b"PK" {
        // 目录、画布和后续图像沿用同一文件句柄，解析时无需加载工程封面及其他资源。
        let entries = archive::read_entries(source, stat.len())?;
        let canvas = entries
            .iter()
            .find(|entry| entry.name == "canvas.fig")
            .ok_or("Figma 文件缺少画布")?;
        let content = archive::read_entry(source, canvas)?;
        Ok(Document::from_lazy(
            entries,
            HashMap::from([("canvas.fig".into(), content)]),
        )?)
    } else {
        if stat.len() > MAX_FILE_BYTES as u64 {
            return Err("Figma 画布超出可读取大小".into());
        }
        source.seek(SeekFrom::Start(0))?;
        let mut content = Vec::new();
        source
            .take(MAX_FILE_BYTES as u64 + 1)
            .read_to_end(&mut content)?;
        Ok(Document::from_bytes(&content)?)
    }
}

#[derive(Serialize)]
struct Board<'a> {
    #[serde(skip)]
    node: Guid,
    #[serde(skip)]
    canvas: Guid,
    name: &'a str,
    page: &'a str,
}

fn boards(document: &Document) -> Vec<Board<'_>> {
    let mut result = Vec::new();
    let mut visited = HashSet::new();
    for &canvas in &document.pages {
        let Some(page) = document.node(canvas) else {
            continue;
        };
        let page_name = if page.name.is_empty() {
            "未命名页面"
        } else {
            &page.name
        };
        let children = document.children(canvas);
        if children.is_empty() {
            continue;
        }
        result.push(Board {
            node: canvas,
            canvas,
            name: "整页",
            page: page_name,
        });
        let mut pending: Vec<Guid> = children.iter().rev().copied().collect();
        // 展开分区里的同级画板，画板内部的普通分组和实例继续交给渲染器处理。
        while let Some(id) = pending.pop() {
            if !visited.insert(id) {
                continue;
            }
            let Some(node) = document.node(id) else {
                continue;
            };
            if node.data.get("visible").and_then(Val::as_bool) == Some(false) {
                continue;
            }
            match node.kind.as_str() {
                "SECTION" => pending.extend(document.children(id).iter().rev().copied()),
                "FRAME" | "COMPONENT" | "COMPONENT_SET" | "SYMBOL" | "INSTANCE" => {
                    let name = if node.name.is_empty() {
                        "未命名画板"
                    } else {
                        &node.name
                    };
                    result.push(Board {
                        node: id,
                        canvas,
                        name,
                        page: page_name,
                    });
                }
                _ => {}
            }
        }
    }
    result
}

fn render(
    document: &Document,
    source: &mut File,
    board: &Board<'_>,
    extent: u16,
) -> io::Result<Vec<u8>> {
    let bounds = content_bounds(document, board.node)
        .ok_or_else(|| io::Error::other("所选页面没有可显示的画面"))?;
    let longest = bounds.width().max(bounds.height());
    if !longest.is_finite() || !bounds.x0.is_finite() || !bounds.y0.is_finite() || longest <= 0.0 {
        return Err(io::Error::other("Figma 画板范围无效"));
    }
    let scale = (f64::from(extent) / longest).min(2.0);
    let viewport = Viewport {
        width: (bounds.width() * scale)
            .ceil()
            .clamp(1.0, f64::from(extent)) as u16,
        height: (bounds.height() * scale)
            .ceil()
            .clamp(1.0, f64::from(extent)) as u16,
        transform: Affine::scale(scale) * Affine::translate((-bounds.x0, -bounds.y0)),
        background: (board.node == board.canvas).then(|| page_background(document, board.canvas)),
    };
    let mut budget = RENDER_IMAGE_BUDGET;
    let frame = Renderer::new().render_complete(document, board.node, &viewport, |request| {
        // 只有当前画板用到的图片才读取，限制单张及累计解压字节数。
        let entry = &request.entry;
        if entry.size > IMAGE_LIMIT || entry.compressed_size > IMAGE_LIMIT || entry.size > budget {
            return None;
        }
        budget -= entry.size;
        archive::read_entry(source, entry).ok()
    });
    encode_pixmap(frame.pixmap, ImageFormat::Png)
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [command, path, rest @ ..] = args.as_slice() else {
        return Err("缺少预览参数".into());
    };
    let mut source = File::open(path)?;
    let document = read_document(&mut source)?;
    let available = boards(&document);
    let mut output = io::stdout().lock();
    match (command.to_str(), rest) {
        (Some("boards"), []) => serde_json::to_writer(&mut output, &available)?,
        (Some("render"), [index, extent]) => {
            let index: usize = index.to_str().ok_or("无效的画板编号")?.parse()?;
            let extent: u16 = extent.to_str().ok_or("无效的预览尺寸")?.parse()?;
            let board = available.get(index).ok_or("无效的画板编号")?;
            if !(32..=1600).contains(&extent) {
                return Err("无效的预览尺寸".into());
            }
            output.write_all(&render(&document, &mut source, board, extent)?)?;
        }
        _ => return Err("不支持的 Figma 预览操作".into()),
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
