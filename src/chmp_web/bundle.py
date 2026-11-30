"""Download several scans at once, as a ZIP of the original JPEGs or as a single PDF."""

import io
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .pdf import PdfPage, jpegs_to_pdf
from .storage import IMAGE_SUFFIX, ScanRecord

MAX_SCANS_PER_BUNDLE = 50


@dataclass(frozen=True)
class BundleFile:
    content: bytes
    filename: str
    media_type: str


def split_scan_ids(raw_ids: str) -> list[str]:
    """Comma-separated ids without blanks or repeats, keeping the first occurrence of each."""
    candidates = (candidate.strip() for candidate in raw_ids.split(","))
    return list(dict.fromkeys(candidate for candidate in candidates if candidate))


def in_number_order(records: Sequence[ScanRecord]) -> list[ScanRecord]:
    """Numbered scans by ascending number, then the unnumbered ones by id."""
    return sorted(records, key=lambda record: (record.number is None, record.number or 0, record.id))


def bundle_filename(records: Sequence[ScanRecord], extension: str) -> str:
    numbers = [record.number for record in records if record.number is not None]

    if not numbers:
        return f"scans.{extension}"

    first, last = min(numbers), max(numbers)

    if first == last:
        return f"scans-{first}.{extension}"

    return f"scans-{first}-a-{last}.{extension}"


def build_zip(records: Sequence[ScanRecord], directory: Path) -> BundleFile:
    """Original JPEGs stored without compression: JPEG data does not shrink."""
    buffer = io.BytesIO()

    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for record in records:
            archive.writestr(f"{record.id}{IMAGE_SUFFIX}", (directory / f"{record.id}{IMAGE_SUFFIX}").read_bytes())

    return BundleFile(buffer.getvalue(), bundle_filename(records, "zip"), "application/zip")


def build_pdf(records: Sequence[ScanRecord], directory: Path) -> BundleFile:
    pages = [PdfPage((directory / f"{record.id}{IMAGE_SUFFIX}").read_bytes(), record.dpi) for record in records]
    return BundleFile(jpegs_to_pdf(pages), bundle_filename(records, "pdf"), "application/pdf")
