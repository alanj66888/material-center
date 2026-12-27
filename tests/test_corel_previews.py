import io
import struct
from zipfile import ZipFile

from PIL import Image
import pytest

from design_previews import DesignPreviewUnavailable
from media_support import MediaSupport
from server import file_kind


def bitmap(size, color, encoding):
    with io.BytesIO() as output:
        Image.new("RGB", size, color).save(output, encoding)
        return output.getvalue()


@pytest.mark.parametrize("extension", ["cdr", "cdt"])
def test_corel_separates_grid_cover_from_pages_and_reopens_them_offline(tmp_path, extension):
    path = tmp_path / f"图册.{extension}"
    with ZipFile(path, "w") as archive:
        archive.writestr("content/root.dat", b"drawing data")
        archive.writestr("previews/page10.png", bitmap((240, 230), "blue", "PNG"))
        archive.writestr("previews/page2.png", bitmap((200, 190), "green", "PNG"))
        archive.writestr("metadata/thumbnails/page1.bmp", bitmap((300, 180), "red", "BMP"))
        archive.writestr("metadata/thumbnails/thumbnail.bmp", bitmap((64, 64), "black", "BMP"))
    status = path.stat()
    row = {"path": str(path), "ext": extension, "kind": file_kind(path.suffix),
           "size": status.st_size, "modified": status.st_mtime}
    assert row["kind"] == "project"
    support = MediaSupport(tmp_path / "index")
    assert support.metadata(row)["preview_page_count"] == 3
    with Image.open(support.poster(row, grid=True)) as cover:
        assert cover.size == (64, 64)
    for page, dimensions in enumerate(((300, 180), (200, 190), (240, 230))):
        with Image.open(support.poster(row, document_page=page)) as preview:
            assert preview.size == dimensions
    with pytest.raises(DesignPreviewUnavailable):
        support.poster(row, document_page=3)
    path.rename(tmp_path / "已断开的原件")
    with Image.open(support.poster(row, document_page=2)) as preview:
        assert preview.size == (240, 230)


def test_corel_legacy_riff_reads_dib_and_rejects_truncated_chunks(tmp_path):
    path = tmp_path / "老工程.cdr"
    dib = bitmap((96, 48), "orange", "BMP")[14:]
    riff = b"CDr9" + b"junk\x01\0\0\0y\0" + struct.pack("<4sI", b"DISP", len(dib) + 4) + b"\x08\0\0\0" + dib
    path.write_bytes(b"RIFF" + struct.pack("<I", len(riff)) + riff)
    row = {"path": str(path), "ext": "cdr", "kind": "project"}
    support = MediaSupport(tmp_path / "index")
    with Image.open(support.poster(row, grid=True)) as preview:
        assert preview.size == (96, 48)
    path.write_bytes(path.read_bytes()[:-8])
    assert support.metadata(row)["preview_page_count"] == 0
    with pytest.raises(DesignPreviewUnavailable):
        support.poster(row)
