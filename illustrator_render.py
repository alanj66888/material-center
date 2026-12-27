"""通过本机 Illustrator 生成独立于源文件的画板预览缓存。"""

import io
import math

from adobe_script_host import find_script_host, preview_script_error, run_preview_script
from document_previews import DOCUMENT_LOCK
from media_support import check_cancelled
from project_frame_jobs import ProjectFrameRenderer


# 只调用 exportFile。打开的源文档保持原路径，用户正在编辑的文档也不会被关闭。
EXPORT_SCRIPT = r'''
var source = File(previewInput);
var folder = Folder(previewFolder);
if (!folder.exists || !source.exists) throw new Error("source-unavailable");
var previousInteraction = app.userInteractionLevel;
var previousDocument = app.documents.length ? app.activeDocument : null;
var originalCount = app.documents.length;
var originalArtboard = null;
var doc = null;
var opened = false;
var log = File(folder + "/artboards.tsv");
try {
    app.userInteractionLevel = UserInteractionLevel.DONTDISPLAYALERTS;
    var insensitive = File.fs === "Windows";
    var originalPath = insensitive ? source.fsName.toLowerCase() : source.fsName;
    for (var i = 0; i < originalCount; i++) {
        var candidate = app.documents[i];
        var candidatePath = null;
        try {
            candidatePath = candidate.fullName.fsName;
            if (insensitive) candidatePath = candidatePath.toLowerCase();
        } catch (missingFilename) {}
        if (candidatePath === originalPath) { doc = candidate; break; }
    }
    if (!doc) {
        doc = app.open(source);
        opened = app.documents.length > originalCount;
    }
    if (!opened && !doc.saved) throw new Error("unsaved-document");
    originalArtboard = doc.artboards.getActiveArtboardIndex();
    doc.activate();
    log.encoding = "UTF-8";
    if (!log.open("w")) throw new Error("unwritable-preview-cache");
    var options = new ExportOptionsPNG24();
    options.artBoardClipping = true;
    options.transparency = false;
    options.antiAliasing = true;
    for (var index = 0; index < doc.artboards.length; index++) {
        if (!folder.exists || File(folder + "/cancelled").exists) throw new Error("cancelled");
        var box = doc.artboards[index].artboardRect;
        var width = Math.abs(box[2] - box[0]);
        var height = Math.abs(box[1] - box[3]);
        if (!(width > 0 && height > 0)) throw new Error("invalid-artboard-size");
        var scale = Math.min(160000 / Math.max(width, height), 300);
        options.horizontalScale = scale;
        options.verticalScale = scale;
        doc.artboards.setActiveArtboardIndex(index);
        doc.exportFile(File(folder + "/artboard-" + index), ExportType.PNG24, options);
        log.writeln([index, width, height].join("\t"));
    }
    log.writeln("complete");
} catch (error) {
    var report = File(folder + "/error.txt");
    report.encoding = "UTF-8";
    if (report.open("w")) { report.write(String(error.message || error)); report.close(); }
    throw error;
} finally {
    log.close();
    try {
        if (doc && opened) doc.close(SaveOptions.DONOTSAVECHANGES);
        else if (doc && originalArtboard !== null) doc.artboards.setActiveArtboardIndex(originalArtboard);
        if (previousDocument) previousDocument.activate();
    } finally {
        app.userInteractionLevel = previousInteraction;
    }
}
'''


def find_illustrator_host():
    return find_script_host("Illustrator.Application")


def assemble_artboards(stage, output, cancelled):
    from PIL import Image
    import pypdfium2 as pdfium

    lines = (stage / "artboards.tsv").read_text(encoding="utf-8-sig").splitlines()
    if len(lines) < 2 or lines[-1] != "complete":
        raise ValueError("Illustrator 尚未生成完整的画板预览")
    # 逐页加入本机 PDF 缓存。图片转换阶段留出 PDFium 给其他预览任务。
    with DOCUMENT_LOCK:
        document = pdfium.PdfDocument.new()
    try:
        for expected, line in enumerate(lines[:-1]):
            check_cancelled(cancelled)
            index, width, height = line.split("\t")
            width, height = float(width), float(height)
            if int(index) != expected or not all(math.isfinite(n) and n > 0 for n in (width, height)):
                raise ValueError("Illustrator 返回的画板编号或尺寸无效")
            with Image.open(stage / f"artboard-{expected}.png", formats=["PNG"]) as image, io.BytesIO() as page:
                if not 0 < image.width * image.height <= 1604**2:
                    raise ValueError("Illustrator 返回的预览图尺寸超出预期")
                with image.convert("RGB") as pixels:
                    dpi = (72 * pixels.width / width, 72 * pixels.height / height)
                    pixels.save(page, "PDF", dpi=dpi, quality=92)
                with DOCUMENT_LOCK, pdfium.PdfDocument(page.getvalue()) as source:
                    document.import_pages(source, pages=[0])
        with DOCUMENT_LOCK:
            document.save(output)
    finally:
        with DOCUMENT_LOCK:
            document.close()


def render_artboards(host, source, output, cancelled):
    output = output.resolve()
    stage = output.parent
    process = run_preview_script(host, "Illustrator.Application", "DoJavaScript payload", source,
                                 stage, EXPORT_SCRIPT, cancelled, "Illustrator")
    if process.returncode or not (stage / "artboards.tsv").is_file():
        detail = preview_script_error(process, stage)
        if detail == "unsaved-document":
            raise ValueError("Illustrator 中有尚未保存的编辑。保存后可生成当前文件的画板预览。")
        message = "Illustrator 未能生成画板预览"
        raise ValueError(f"{message} · {detail[:220]}" if detail else message)
    assemble_artboards(stage, output, cancelled)


class IllustratorRenderer(ProjectFrameRenderer):
    cache_prefix = "illustrator"
    selection_label = "画板"
    missing_renderer = "本机未找到 Illustrator。安装后可生成画板预览。"

    def start_artboards(self, row, *, cached_only=False):
        return self._submit(row, 0, 0, self.media.generated_document_path(row), cached_only, False, "画板")

    def find_renderer(self):
        return find_illustrator_host()

    def render(self, executable, project, selection, offset, output, cancelled):
        render_artboards(executable, project, output, cancelled)
