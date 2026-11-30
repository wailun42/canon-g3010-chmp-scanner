import io
import re
import zipfile

import pytest
from fake_discovery import FakeDiscovery
from fastapi.testclient import TestClient

from chmp_web.app import create_app
from chmp_web.config import Settings
from chmp_web.pdf import PdfPage, jpegs_to_pdf, read_jpeg_frame
from chmp_web.storage import ScanStorage

SOF0_MARKER = b"\xff\xc0"
APP0_SEGMENT = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
ID_1 = "20260101-100000-300dpi-color-n1"
ID_2 = "20260101-100100-150dpi-gray-n2"
ID_3 = "20260101-100200-300dpi-color-n3"
ID_LEGACY_A = "20260101-090000-300dpi-color"
ID_LEGACY_B = "20260101-080000-300dpi-color"
MAX_IDS = 50
CATALOG_AND_PAGE_TREE_OBJECTS = 2
OBJECTS_PER_PAGE = 3
POINTS_PER_INCH = 72


def make_jpeg(width: int, height: int, components: int = 3, marker: bytes = b"") -> bytes:
    """Smallest byte string the PDF writer accepts: SOI, APP0, SOF0 header, a marker for identity, EOI."""
    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([components])
    frame += bytes([1, 0x11, 0] * components)
    segment = SOF0_MARKER + (len(frame) + 2).to_bytes(2, "big") + frame
    return b"\xff\xd8" + APP0_SEGMENT + segment + b"MARK" + marker + b"\xff\xd9"


def make_client(tmp_path):
    settings = Settings(printer_host="10.0.0.99", scans_dir=tmp_path, port=0, state_file=tmp_path / "state.json")
    return TestClient(create_app(settings, discovery=FakeDiscovery()))


def save_scans(tmp_path, scans: dict[str, bytes]) -> None:
    storage = ScanStorage(tmp_path)

    for scan_id, image in scans.items():
        storage.save(scan_id, image)


def bundle_url(kind: str, *scan_ids: str) -> str:
    return f"/api/scans/bundle.{kind}?ids={','.join(scan_ids)}"


def page_count(pdf: bytes) -> int:
    return int(re.search(rb"/Type /Pages /Kids \[[^\]]*\] /Count (\d+)", pdf).group(1))


def media_boxes(pdf: bytes) -> list[list[float]]:
    return [[float(value) for value in match.split()] for match in re.findall(rb"/MediaBox \[([^\]]+)\]", pdf)]


def test_zip_contains_each_original_jpeg_byte_identical(tmp_path):
    scans = {ID_1: make_jpeg(10, 10, marker=b"one"), ID_2: make_jpeg(20, 20, 1, b"two")}
    save_scans(tmp_path, scans)

    response = make_client(tmp_path).get(bundle_url("zip", ID_2, ID_1))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="scans-1-a-2.zip"'
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert sorted(archive.namelist()) == [f"{ID_1}.jpg", f"{ID_2}.jpg"]
    assert all(entry.compress_type == zipfile.ZIP_STORED for entry in archive.infolist())
    assert {name: archive.read(name) for name in archive.namelist()} == {
        f"{key}.jpg": value for key, value in scans.items()
    }


def test_pdf_has_one_page_per_scan_in_number_order(tmp_path):
    scans = {
        ID_1: make_jpeg(30, 30, marker=b"first"),
        ID_2: make_jpeg(30, 30, marker=b"second"),
        ID_3: make_jpeg(30, 30, marker=b"third"),
    }
    save_scans(tmp_path, scans)

    response = make_client(tmp_path).get(bundle_url("pdf", ID_3, ID_1, ID_2))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="scans-1-a-3.pdf"'
    pdf = response.content
    assert pdf.startswith(b"%PDF-1.4")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert page_count(pdf) == 3
    positions = [pdf.index(scans[scan_id]) for scan_id in (ID_1, ID_2, ID_3)]
    assert positions == sorted(positions)


def test_pdf_embeds_jpeg_untouched_with_dct_filter(tmp_path):
    image = make_jpeg(30, 30)
    pdf = jpegs_to_pdf([PdfPage(image, 300)])

    assert b"/Filter /DCTDecode" in pdf
    assert image in pdf


def test_pdf_media_box_is_pixels_over_dpi_in_points():
    pdf = jpegs_to_pdf([PdfPage(make_jpeg(2480, 3508), 300), PdfPage(make_jpeg(1240, 1754), 150)])

    first, second = media_boxes(pdf)
    assert first == pytest.approx([0, 0, 2480 / 300 * POINTS_PER_INCH, 3508 / 300 * POINTS_PER_INCH], abs=0.01)
    assert second == pytest.approx([0, 0, 1240 / 150 * POINTS_PER_INCH, 1754 / 150 * POINTS_PER_INCH], abs=0.01)
    assert b"/Width 2480 /Height 3508" in pdf


def test_pdf_falls_back_to_300_dpi_when_unknown():
    pdf = jpegs_to_pdf([PdfPage(make_jpeg(300, 600))])

    assert media_boxes(pdf) == [[0, 0, 72, 144]]


def test_pdf_xref_offsets_point_at_their_objects():
    pdf = jpegs_to_pdf([PdfPage(make_jpeg(30, 30), 300), PdfPage(make_jpeg(40, 40, 1), 150)])

    xref_start = int(re.search(rb"startxref\n(\d+)\n%%EOF", pdf).group(1))
    assert pdf[xref_start:].startswith(b"xref\n")
    entries = re.findall(rb"(\d{10}) 00000 n \n", pdf[xref_start:])
    assert len(entries) == CATALOG_AND_PAGE_TREE_OBJECTS + 2 * OBJECTS_PER_PAGE
    for number, offset in enumerate(entries, start=1):
        assert pdf[int(offset) :].startswith(f"{number} 0 obj\n".encode())
    assert f"/Size {len(entries) + 1}".encode() in pdf


@pytest.mark.parametrize(
    ("components", "color_space"),
    [
        (1, b"/ColorSpace /DeviceGray"),
        (3, b"/ColorSpace /DeviceRGB"),
        (4, b"/ColorSpace /DeviceCMYK /Decode [1 0 1 0 1 0 1 0]"),
    ],
)
def test_pdf_color_space_follows_jpeg_components(components, color_space):
    pdf = jpegs_to_pdf([PdfPage(make_jpeg(30, 30, components), 300)])

    assert color_space in pdf


def test_jpeg_frame_is_read_past_other_segments():
    frame = read_jpeg_frame(make_jpeg(123, 456, 1))

    assert (frame.width, frame.height, frame.components) == (123, 456, 1)


@pytest.mark.parametrize("data", [b"not a jpeg", b"\xff\xd8\xff\xd9", b"\xff\xd8" + APP0_SEGMENT])
def test_jpeg_without_frame_header_is_rejected(data):
    with pytest.raises(ValueError):
        read_jpeg_frame(data)


def test_pdf_without_pages_is_rejected():
    with pytest.raises(ValueError):
        jpegs_to_pdf([])


def test_unnumbered_scans_go_after_numbered_ones_ordered_by_id(tmp_path):
    scans = {
        ID_LEGACY_A: make_jpeg(30, 30, marker=b"legacyA"),
        ID_LEGACY_B: make_jpeg(30, 30, marker=b"legacyB"),
        ID_2: make_jpeg(30, 30, marker=b"numbered"),
    }
    save_scans(tmp_path, scans)

    response = make_client(tmp_path).get(bundle_url("pdf", ID_LEGACY_A, ID_LEGACY_B, ID_2))

    positions = [response.content.index(scans[scan_id]) for scan_id in (ID_2, ID_LEGACY_B, ID_LEGACY_A)]
    assert positions == sorted(positions)
    assert response.headers["content-disposition"] == 'attachment; filename="scans-2.pdf"'


def test_filename_without_numbers_is_plain_scans(tmp_path):
    save_scans(tmp_path, {ID_LEGACY_A: make_jpeg(30, 30)})

    client = make_client(tmp_path)

    assert 'filename="scans.zip"' in client.get(bundle_url("zip", ID_LEGACY_A)).headers["content-disposition"]
    assert 'filename="scans.pdf"' in client.get(bundle_url("pdf", ID_LEGACY_A)).headers["content-disposition"]


def test_repeated_ids_are_bundled_once(tmp_path):
    save_scans(tmp_path, {ID_1: make_jpeg(30, 30)})

    response = make_client(tmp_path).get(bundle_url("zip", ID_1, ID_1))

    assert zipfile.ZipFile(io.BytesIO(response.content)).namelist() == [f"{ID_1}.jpg"]


@pytest.mark.parametrize("kind", ["zip", "pdf"])
@pytest.mark.parametrize("query", ["", "?ids=", "?ids=,,"])
def test_missing_or_empty_ids_are_rejected(tmp_path, kind, query):
    response = make_client(tmp_path).get(f"/api/scans/bundle.{kind}{query}")

    assert response.status_code == 422
    assert response.json() == {"detail": "Escolha ao menos um scan"}


@pytest.mark.parametrize("kind", ["zip", "pdf"])
def test_more_than_fifty_ids_are_rejected(tmp_path, kind):
    scan_ids = [f"20260101-{index:06d}-300dpi-color-n{index}" for index in range(1, MAX_IDS + 2)]

    response = make_client(tmp_path).get(bundle_url(kind, *scan_ids))

    assert response.status_code == 422
    assert response.json() == {"detail": "Escolha no máximo 50 scans por vez"}


@pytest.mark.parametrize("kind", ["zip", "pdf"])
@pytest.mark.parametrize("unknown_id", ["20260101-120000-300dpi-color-n9", "../../etc/passwd", "bogus"])
def test_unknown_or_invalid_id_is_not_found(tmp_path, kind, unknown_id):
    save_scans(tmp_path, {ID_1: make_jpeg(30, 30)})

    response = make_client(tmp_path).get(bundle_url(kind, ID_1, unknown_id))

    assert response.status_code == 404
    assert response.json() == {"detail": f"Scan não encontrado: {unknown_id}"}


def test_fifty_ids_are_accepted(tmp_path):
    scans = {
        f"20260101-{index:06d}-300dpi-color-n{index}": make_jpeg(30, 30, marker=bytes([index]))
        for index in range(1, MAX_IDS + 1)
    }
    save_scans(tmp_path, scans)

    response = make_client(tmp_path).get(bundle_url("pdf", *scans))

    assert response.status_code == 200
    assert page_count(response.content) == MAX_IDS


def test_bundle_routes_do_not_shadow_single_scan_routes(tmp_path):
    save_scans(tmp_path, {ID_1: make_jpeg(30, 30)})
    client = make_client(tmp_path)

    assert client.get(f"/api/scans/{ID_1}/image").status_code == 200
    assert client.delete("/api/scans/bundle.zip").status_code in (404, 405)
