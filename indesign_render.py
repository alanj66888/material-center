"""通过本机 InDesign 为 INDD 和 IDML 生成逐页预览。"""

from adobe_script_host import find_script_host, preview_script_error, run_preview_script
from document_previews import DOCUMENT_LOCK
from media_support import check_cancelled
from project_frame_jobs import ProjectFrameRenderer


EXPORT_SCRIPT = r'''
var source = File(previewInput);
var folder = Folder(previewFolder);
if (!folder.exists || !source.exists) throw new Error("source-unavailable");
var scriptPreferences = app.scriptPreferences;
var previousInteraction = scriptPreferences.userInteractionLevel;
var preferences = app.pdfExportPreferences;
var applied = [];
var doc = null;
var opened = false;

function setPreference(key, value) {
    applied.push([key, preferences[key]]);
    preferences[key] = value;
}

try {
    scriptPreferences.userInteractionLevel = UserInteractionLevels.NEVER_INTERACT;
    var insensitive = File.fs === "Windows";
    var sourceName = insensitive ? source.fsName.toLowerCase() : source.fsName;
    var originalCount = app.documents.length;
    for (var i = 0; i < originalCount; i++) {
        var candidate = app.documents.item(i);
        var name = null;
        try {
            name = candidate.fullName.fsName;
            if (insensitive) name = name.toLowerCase();
        } catch (unnamed) {}
        if (name === sourceName) { doc = candidate; break; }
    }
    if (!doc) {
        doc = app.open(source, false);
        opened = app.documents.length > originalCount;
    }
    if (!opened && doc.modified) throw new Error("unsaved-document");
    if (!folder.exists || File(folder + "/cancelled").exists) throw new Error("cancelled");
    setPreference("pageRange", PageRange.ALL_PAGES);
    setPreference("exportReaderSpreads", false);
    setPreference("exportAsSinglePages", false);
    setPreference("viewPDF", false);
    setPreference("useDocumentBleedWithPDF", false);
    setPreference("includeSlugWithPDF", false);
    setPreference("bleedTop", 0);
    setPreference("bleedBottom", 0);
    setPreference("bleedInside", 0);
    setPreference("bleedOutside", 0);
    setPreference("cropMarks", false);
    setPreference("bleedMarks", false);
    setPreference("registrationMarks", false);
    setPreference("colorBars", false);
    setPreference("pageInformationMarks", false);
    setPreference("useSecurity", false);
    doc.exportFile(ExportFormat.PDF_TYPE, File(folder + "/preview.pdf"), false);
    var complete = File(folder + "/page-count.txt");
    complete.encoding = "UTF-8";
    if (!complete.open("w")) throw new Error("unwritable-preview-cache");
    complete.write(String(doc.pages.length));
    complete.close();
} catch (error) {
    var report = File(folder + "/error.txt");
    report.encoding = "UTF-8";
    if (report.open("w")) { report.write(String(error.message || error)); report.close(); }
    throw error;
} finally {
    try {
        for (var n = applied.length - 1; n >= 0; n--) {
            preferences[applied[n][0]] = applied[n][1];
        }
    } finally {
        try {
            if (doc && opened) doc.close(SaveOptions.NO);
        } finally {
            scriptPreferences.userInteractionLevel = previousInteraction;
        }
    }
}
'''


def find_indesign_host():
    return find_script_host("InDesign.Application")


def render_pages(host, source, output, cancelled):
    import pypdfium2 as pdfium

    output = output.resolve()
    stage = output.parent
    process = run_preview_script(host, "InDesign.Application", "DoScript payload, 1246973031",
                                 source, stage, EXPORT_SCRIPT, cancelled, "InDesign")
    count_path = stage / "page-count.txt"
    if process.returncode or not output.is_file() or not count_path.is_file():
        detail = preview_script_error(process, stage)
        if detail == "unsaved-document":
            raise ValueError("InDesign 中有尚未保存的编辑。保存后可生成当前文件的页面预览。")
        message = "InDesign 未能生成页面预览"
        raise ValueError(f"{message} · {detail[:220]}" if detail else message)
    check_cancelled(cancelled)
    expected = int(count_path.read_text(encoding="utf-8-sig"))
    with DOCUMENT_LOCK, pdfium.PdfDocument(output) as document:
        if expected <= 0 or len(document) != expected:
            raise ValueError("生成的页面预览与 InDesign 文档页数不符")


class InDesignRenderer(ProjectFrameRenderer):
    cache_prefix = "indesign"
    selection_label = "页面"
    missing_renderer = "本机未找到 InDesign。安装后可生成页面预览。"

    def start_pages(self, row, *, cached_only=False):
        return self._submit(row, 0, 0, self.media.generated_document_path(row), cached_only, False, "页面")

    def find_renderer(self):
        return find_indesign_host()

    def render(self, executable, project, selection, offset, output, cancelled):
        render_pages(executable, project, output, cancelled)
