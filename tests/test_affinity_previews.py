import io

from PIL import Image
import pytest

from affinity_previews import HEADER, RECORD, THUMBNAILS, read_affinity_preview
from design_previews import DesignPreviewUnavailable, render_design
from media_support import MediaSupport


def _png(size, color):
    with Image.new("RGB", size, color) as image, io.BytesIO() as buffer:
        image.save(buffer, "PNG")
        return buffer.getvalue()


def _sample(path, *, missing=False):
    unrelated = _png((160, 90), (245, 20, 40))
    unrelated_offset = 80
    offset = unrelated_offset + len(unrelated)
    small = _png((3, 2), (20, 140, 70))
    saved = _png((32, 24), (26, 70, 210))
    records = RECORD.pack(29, 0, len(small), 1) + small + RECORD.pack(29, 0, len(saved), 1) + saved
    header = HEADER.pack(b"\x00\xffKA", 12, 4, b"nsrP", b"#Inf", 0, 0 if missing else offset)
    path.write_bytes(header.ljust(unrelated_offset, b"\x00") + unrelated +
                     THUMBNAILS.pack(b"\xff" * 4, b"Thmb", 2, len(records)) + records)
    return saved


@pytest.mark.parametrize("extension", ["af", "afdesign", "afphoto", "afpub"])
def test_affinity_uses_saved_canvas_record_and_reuses_disk_cache(tmp_path, extension):
    path = tmp_path / f"设计.{extension}"
    saved = _sample(path)
    details, raw = read_affinity_preview(path, pixels=True)
    assert raw == saved
    assert details == {"affinity_container_version": 12, "preview_width": 32, "preview_height": 24}
    status = path.stat()
    row = dict(path=str(path), kind="project", ext=extension, size=status.st_size, modified=status.st_mtime)
    media = MediaSupport(tmp_path / "本机缓存")
    poster = media.poster(row)
    assert media.metadata(row)["affinity_container_version"] == 12
    path.rename(path.with_suffix(".offline"))
    assert media.poster_path(row) == poster
    with Image.open(poster) as image:
        assert image.size == (32, 24) and image.getpixel((10, 10))[2] > 200


def test_affinity_missing_thumb_ignores_other_images_and_can_use_explicit_sidecar(tmp_path):
    path = tmp_path / "设计.af"
    _sample(path, missing=True)
    row = {"path": str(path), "ext": "af"}
    canvas = tmp_path / "preview.jpg"
    with pytest.raises(DesignPreviewUnavailable, match="未保存合成预览"):
        render_design(row, canvas, 512, 90)
    path.with_name("设计.af.preview.png").write_bytes(_png((40, 35), (20, 150, 70)))
    render_design(row, canvas, 512, 90)
    with Image.open(canvas) as image:
        assert image.size == (40, 35)
