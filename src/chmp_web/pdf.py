"""Minimal PDF writer: one full-page JPEG per page, embedded as-is (DCTDecode, no re-encode)."""

from collections.abc import Sequence
from dataclasses import dataclass

POINTS_PER_INCH = 72
FALLBACK_DPI = 300
PDF_HEADER = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
FIRST_PAGE_OBJECT_NUMBER = 3
OBJECTS_PER_PAGE = 3
JPEG_MARKER_PREFIX = 0xFF
JPEG_START_OF_IMAGE = b"\xff\xd8"
JPEG_STANDALONE_MARKERS = frozenset({0x01, *range(0xD0, 0xDA)})
JPEG_NON_FRAME_MARKERS = frozenset({0xC4, 0xC8, 0xCC})
JPEG_FRAME_MARKERS = frozenset(range(0xC0, 0xD0)) - JPEG_NON_FRAME_MARKERS
JPEG_SEGMENT_LENGTH_SIZE = 2
JPEG_FRAME_HEADER_SIZE = 6
COLOR_SPACE_BY_COMPONENTS = {
    1: "/DeviceGray",
    3: "/DeviceRGB",
    4: "/DeviceCMYK /Decode [1 0 1 0 1 0 1 0]",
}


@dataclass(frozen=True)
class PdfPage:
    jpeg: bytes
    dpi: int | None = None


@dataclass(frozen=True)
class JpegFrame:
    width: int
    height: int
    components: int


def read_jpeg_frame(jpeg: bytes) -> JpegFrame:
    """Read width, height and component count from the first start-of-frame marker."""
    if not jpeg.startswith(JPEG_START_OF_IMAGE):
        raise ValueError("data is not a JPEG: missing start-of-image marker")

    position = len(JPEG_START_OF_IMAGE)

    while position + 1 < len(jpeg):
        if jpeg[position] != JPEG_MARKER_PREFIX:
            raise ValueError(f"corrupt JPEG: expected a marker at byte {position}")

        marker = jpeg[position + 1]

        if marker == JPEG_MARKER_PREFIX:
            position += 1
            continue

        if marker in JPEG_STANDALONE_MARKERS:
            position += 2
            continue

        length_start = position + 2
        header_start = length_start + JPEG_SEGMENT_LENGTH_SIZE

        if marker in JPEG_FRAME_MARKERS:
            return _parse_frame_header(jpeg[header_start : header_start + JPEG_FRAME_HEADER_SIZE])

        segment_length = int.from_bytes(jpeg[length_start:header_start], "big")
        position = length_start + segment_length

    raise ValueError("corrupt JPEG: no start-of-frame marker found")


def _parse_frame_header(header: bytes) -> JpegFrame:
    if len(header) < JPEG_FRAME_HEADER_SIZE:
        raise ValueError("corrupt JPEG: truncated frame header")

    height = int.from_bytes(header[1:3], "big")
    width = int.from_bytes(header[3:5], "big")
    components = header[5]

    if components not in COLOR_SPACE_BY_COMPONENTS:
        raise ValueError(f"unsupported JPEG component count: {components}")

    return JpegFrame(width=width, height=height, components=components)


def _points(pixels: int, dpi: int) -> str:
    return f"{pixels / dpi * POINTS_PER_INCH:.2f}"


def _stream_object(dictionary: str, data: bytes) -> bytes:
    return (
        b"<< " + dictionary.encode() + b" /Length " + str(len(data)).encode() + b" >>\nstream\n" + data + b"\nendstream"
    )


def _page_objects(page: PdfPage, page_object_number: int) -> list[bytes]:
    frame = read_jpeg_frame(page.jpeg)
    width_points = _points(frame.width, page.dpi or FALLBACK_DPI)
    height_points = _points(frame.height, page.dpi or FALLBACK_DPI)
    image_number = page_object_number + 1
    content_number = page_object_number + 2
    page_dictionary = (
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width_points} {height_points}] "
        f"/Resources << /XObject << /Im0 {image_number} 0 R >> >> /Contents {content_number} 0 R >>"
    )
    image_dictionary = (
        f"/Type /XObject /Subtype /Image /Width {frame.width} /Height {frame.height} "
        f"/ColorSpace {COLOR_SPACE_BY_COMPONENTS[frame.components]} /BitsPerComponent 8 /Filter /DCTDecode"
    )
    draw_full_page = f"q {width_points} 0 0 {height_points} 0 0 cm /Im0 Do Q".encode()

    return [
        page_dictionary.encode(),
        _stream_object(image_dictionary, page.jpeg),
        _stream_object("", draw_full_page),
    ]


def _serialize(objects: Sequence[bytes]) -> bytes:
    """Write numbered objects, the cross-reference table and the trailer (object 1 is the catalog)."""
    output = bytearray(PDF_HEADER)
    offsets = []

    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"

    xref_offset = len(output)
    output += f"xref\n0 {len(objects) + 1}\n".encode()
    output += b"0000000000 65535 f \n"

    for offset in offsets:
        output += f"{offset:010d} 00000 n \n".encode()

    output += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()

    return bytes(output)


def jpegs_to_pdf(pages: Sequence[PdfPage]) -> bytes:
    """Build a PDF 1.4 with one page per JPEG, sized pixels / dpi * 72 points."""
    if not pages:
        raise ValueError("a PDF needs at least one page")

    page_numbers = [FIRST_PAGE_OBJECT_NUMBER + index * OBJECTS_PER_PAGE for index in range(len(pages))]
    kids = " ".join(f"{number} 0 R" for number in page_numbers)
    catalog = b"<< /Type /Catalog /Pages 2 0 R >>"
    page_tree = f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode()
    page_objects = [
        body for page, number in zip(pages, page_numbers, strict=True) for body in _page_objects(page, number)
    ]

    return _serialize([catalog, page_tree, *page_objects])
