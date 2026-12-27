import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

if os.environ.get("SUCAIYU_MEDIA_LIBS"):
    sys.path.insert(0, os.environ["SUCAIYU_MEDIA_LIBS"])
from media_support import MediaSupport
from document_fixtures import make_documents
from document_previews import svg_source


class DocumentPreviewTest(unittest.TestCase):
    def test_mac_adobe_preview_scripts_generate_local_pages(self):
        import json
        from PIL import Image
        import adobe_script_host
        from illustrator_render import render_artboards
        from indesign_render import render_pages

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            applications = folder / "Applications"
            support = MediaSupport(folder / "index")
            host = Path("/usr/bin/osascript")
            for ext, program, renderer in (("ai", "Illustrator.Application", render_artboards),
                                           ("idml", "InDesign.Application", render_pages)):
                with self.subTest(ext=ext):
                    name, bundle, command = adobe_script_host.MAC_APPLICATIONS[program]
                    info = applications / f"{name} 2026" / f"{name} 2026.app" / "Contents/Info.plist"
                    self.assertFalse(adobe_script_host.mac_application_installed(program, (applications,)))
                    info.parent.mkdir(parents=True)
                    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle}))
                    self.assertTrue(adobe_script_host.mac_application_installed(program, (applications,)))
                    source = folder / f"王氏's 画册.{ext}"
                    source.write_bytes(b"original Adobe project")
                    stat = source.stat()
                    row = {"path": str(source), "ext": ext, "kind": "image" if ext == "ai" else "project",
                           "size": stat.st_size, "modified": stat.st_mtime}
                    target = support.generated_document_path(row)
                    target.parent.mkdir(exist_ok=True)
                    stage = target.parent / "本地 渲染"
                    stage.mkdir()
                    output = stage / "preview.pdf"

                    def simulate(arguments, timeout, cancelled):
                        self.assertEqual(timeout, 180)
                        self.assertEqual(arguments[:2], [str(host), "-e"])
                        self.assertIn(f'tell application id "{bundle}"', arguments[2])
                        self.assertIn(command, arguments[2])
                        script_path = Path(arguments[3])
                        self.assertEqual(script_path.parent, stage)
                        script = script_path.read_text(encoding="utf-8")
                        self.assertIn(f"var previewInput = {json.dumps(source.as_posix())};", script)
                        self.assertFalse(cancelled())
                        with Image.new("RGB", (180, 120), "red") as first, Image.new("RGB", (180, 120), "blue") as second:
                            if ext == "ai":
                                first.save(stage / "artboard-0.png")
                                second.save(stage / "artboard-1.png")
                                (stage / "artboards.tsv").write_text("0\t60\t40\n1\t60\t40\ncomplete\n", encoding="utf-8")
                            else:
                                first.save(output, "PDF", save_all=True, append_images=[second])
                                (stage / "page-count.txt").write_text("2", encoding="utf-8")
                        return SimpleNamespace(returncode=0, stderr=b"")

                    with patch.object(adobe_script_host, "sys", SimpleNamespace(platform="darwin")), patch.object(
                        adobe_script_host, "run", side_effect=simulate
                    ):
                        renderer(host, source, output, lambda: False)
                    output.replace(target)
                    self.assertEqual(source.read_bytes(), b"original Adobe project")
                    self.assertEqual(support.metadata(row)["page_count"], 2)
                    source.rename(source.with_name(source.name + ".offline"))
                    with Image.open(support.poster(row, document_page=1, local_document_only=True)) as page:
                        self.assertGreater(page.getpixel((20, 20))[2], 245)

    def test_native_illustrator_uses_saved_artwork_and_replaces_old_notice_cache(self):
        import base64
        import io
        from PIL import Image

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "原生工程.ai"
            with io.BytesIO() as buffer:
                Image.new("RGB", (90, 36), (42, 91, 222)).save(buffer, "PNG")
                artwork = base64.b64encode(buffer.getvalue())
            xmp = (b'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
                   b'xmlns:g="http://ns.adobe.com/xap/1.0/g/img/" xmlns:r="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                   b'<xmp:Thumbnails><r:Alt><r:li><g:image>' + artwork +
                   b'</g:image></r:li></r:Alt></xmp:Thumbnails></x:xmpmeta><?xpacket end="w"?>')

            def stream(payload, properties=b""):
                return b"<</Length %d " % len(payload) + properties + b">>\nstream\n" + payload + b"\nendstream"

            objects = [
                b"<</Type/Catalog/Pages 2 0 R/Metadata 7 0 R>>",
                b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 100]/Contents 4 0 R/Resources<</Font<</F 5 0 R>>>>>>",
                stream(b"BT /F 10 Tf 10 36 Td (This Adobe Illustrator file was saved without PDF Content.) Tj ET"),
                b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
                b"<</Creator(Adobe Illustrator)>>",
                stream(xmp, b"/Type/Metadata/Subtype/XML"),
            ]
            pdf = bytearray(b"%PDF-1.6\n")
            offsets = [0]
            for index, obj in enumerate(objects, 1):
                offsets.append(len(pdf))
                pdf.extend(b"%d 0 obj\n" % index + obj + b"\nendobj\n")
            xref = len(pdf)
            pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
            pdf.extend(b"".join(b"%010d 00000 n \n" % offset for offset in offsets[1:]))
            pdf.extend(b"trailer\n<</Size %d/Root 1 0 R/Info 6 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets), xref))
            source.write_bytes(pdf)
            support = MediaSupport(folder / "cache")
            stat = source.stat()
            row = {"path": str(source), "ext": "ai", "kind": "image", "size": stat.st_size, "modified": stat.st_mtime}
            legacy = support.cache_path(row, poster=True, legacy_poster=True)
            legacy.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (1280, 160), "black").save(legacy / "poster.jpg", "JPEG")
            support.save_metadata(support.folder(row), {"page_count": 1, "page_width": 600, "page_height": 100})
            self.assertIn(legacy / "poster.jpg", tuple(support.poster_candidates(row, allow_legacy=True)))
            preview = support.poster(row)
            with Image.open(preview) as image:
                self.assertEqual(image.size, (90, 36))
                self.assertGreater(image.getpixel((20, 20))[2], 210)
            self.assertEqual(support.metadata(row)["illustrator_preview_kind"], "embedded")
            self.assertNotIn(legacy / "poster.jpg", tuple(support.poster_candidates(row, allow_legacy=True)))
            self.assertEqual(source.read_bytes(), pdf)

    def test_pdf_and_illustrator_pages_cache_separately(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            pdf = folder / "文档.pdf"
            with Image.new("RGB", (240, 160), "red") as first, Image.new("RGB", (160, 240), "blue") as second:
                first.save(pdf, "PDF", save_all=True, append_images=[second])
            original = pdf.read_bytes()
            support = MediaSupport(folder / "data")
            for extension, kind in (("pdf", "document"), ("ai", "image"), ("ait", "image")):
                path = folder / f"文档.{extension}"
                path.write_bytes(original)
                row = {"path": str(path), "ext": extension, "kind": kind}
                self.assertEqual(support.metadata(row)["page_count"], 2)
                first = support.poster(row, document_page=0)
                second = support.poster(row, document_page=1)
                self.assertEqual(first, support.poster(row))
                self.assertNotEqual(first, second)
                self.assertEqual(second, support.poster(row, document_page=1))
                with Image.open(first) as landscape, Image.open(second) as portrait:
                    self.assertGreater(landscape.width, landscape.height)
                    self.assertGreater(portrait.height, portrait.width)
                    self.assertGreater(landscape.getpixel((20, 20))[0], 200)
                    self.assertGreater(portrait.getpixel((20, 20))[2], 200)
                self.assertEqual(support.metadata(row)["page_width"], 240)
                with self.assertRaisesRegex(ValueError, "页码"):
                    support.poster(row, document_page=2)
                self.assertEqual(path.read_bytes(), original)

    def test_generated_document_cache_can_render_unvisited_page_offline(self):
        from PIL import Image
        from illustrator_render import assemble_artboards

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            work = folder / "pages"
            work.mkdir()
            for index, color in enumerate(("red", "blue")):
                Image.new("RGB", (180, 120), color).save(work / f"artboard-{index}.png")
            (work / "artboards.tsv").write_text("0\t60\t40\n1\t60\t40\ncomplete\n", encoding="utf-8")
            support = MediaSupport(folder / "index")
            generated = work / "source.pdf"
            assemble_artboards(work, generated, lambda: False)
            for ext in ("ai", "ait", "indd", "indt", "idml"):
                with self.subTest(extension=ext):
                    row = {"path": str(folder / f"已经断开的原稿.{ext}"), "ext": ext,
                           "kind": "image" if ext in {"ai", "ait"} else "project",
                           "modified": 1720000000.0, "size": 129_000}
                    previous = {"illustrator_preview_kind": "embedded"} if ext in {"ai", "ait"} else {
                        "design_schema": 1, "preview_page_count": 1}
                    support.save_metadata(support.folder(row), previous)
                    target = support.generated_document_path(row)
                    target.parent.mkdir(exist_ok=True)
                    target.write_bytes(generated.read_bytes())
                    self.assertIsNone(support.cached_metadata(row, allow_legacy=True))
                    self.assertEqual(support.metadata(row)["page_count"], 2)
                    preview = support.poster(row, document_page=1, local_document_only=True)
                    with Image.open(preview) as image:
                        self.assertEqual(image.size, (180, 120))
                        self.assertGreater(image.getpixel((25, 25))[2], 245)
                    self.assertFalse(Path(row["path"]).exists())

    def test_actual_fonts_and_vectors_keep_original_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            files = make_documents(folder / "样片")
            support = MediaSupport(folder / "data")
            for path in files:
                with self.subTest(path=path.name):
                    original = path.read_bytes()
                    extension = path.suffix[1:]
                    row = {
                        "path": str(path),
                        "ext": extension,
                        "kind": "font"
                        if extension in {"ttf", "otf", "ttc", "woff", "woff2"}
                        else "document"
                        if extension == "pdf"
                        else "image",
                    }
                    information = support.metadata(row)
                    self.assertNotIn("error", information, information)
                    if row["kind"] == "font":
                        self.assertEqual(
                            information["font_family"], "Material Preview Fixture"
                        )
                    else:
                        self.assertEqual(information["page_count"], 1)
                    if extension == "eps" or path.name == "PostScript兼容矢量图.ai":
                        with self.assertRaisesRegex(ValueError, "内嵌预览"):
                            support.poster(row)
                        self.assertEqual(path.read_bytes(), original)
                        continue
                    poster = support.poster(row)
                    self.assertTrue(poster.read_bytes().startswith(b"\xff\xd8"))
                    from PIL import Image, ImageStat

                    with Image.open(poster) as image:
                        self.assertLessEqual(max(image.size), 1600)
                        self.assertGreater(max(ImageStat.Stat(image).var), 100)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(support.poster(row), poster)

    def test_eps_embedded_tiff_preview_without_postscript_execution(self):
        import io, struct
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            sample = Image.new("RGB", (80, 40), "white")
            ImageDraw.Draw(sample).rectangle((5, 5, 40, 35), fill="blue")
            stream = io.BytesIO()
            sample.save(stream, format="TIFF")
            data = stream.getvalue()
            postscript = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 80 40\n"
            header = struct.pack(
                "<7IH",
                0xC6D3D0C5,
                30,
                len(postscript),
                0,
                0,
                30 + len(postscript),
                len(data),
                0xFFFF,
            )
            source = folder / "sample.eps"
            source.write_bytes(header + postscript + data)
            row = {"path": str(source), "ext": "eps", "kind": "image"}
            output = MediaSupport(folder / "data").poster(row)
            with Image.open(output) as image:
                self.assertEqual(image.size, (80, 40))
            self.assertEqual(source.read_bytes(), header + postscript + data)

    def test_svg_external_resources_removed_and_svgz_bounded(self):
        import gzip

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unsafe.svg"
            path.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="240"><image href="file:///private/secret.png"/><style>@import url(https://invalid.test/style);</style><script>alert(1)</script></svg>'
            )
            text, width, height = svg_source({"path": str(path), "ext": "svg"})
            self.assertNotIn("secret.png", text)
            self.assertNotIn("@import", text)
            self.assertNotIn("script", text)
            self.assertEqual((width, height), (400, 240))
            compressed = path.with_suffix(".svgz")
            with gzip.open(compressed, "wb") as output:
                output.write(b" " * (16 * 1024 * 1024 + 1))
            with self.assertRaisesRegex(ValueError, "内容过大"):
                svg_source({"path": str(compressed), "ext": "svgz"})


if __name__ == "__main__":
    unittest.main()
