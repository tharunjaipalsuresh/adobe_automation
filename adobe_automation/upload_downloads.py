"""
upload_downloads.py — Upload all images in the downloads folder to Drive and generate an Excel report.

Usage:
    python upload_downloads.py

Reads DOWNLOAD_FOLDER (default: downloads/) from .env, uploads every image
file to Google Drive, then writes/updates the Excel report.

Parses the structured filename (AS{id}__{title}__{dest}__{cat}__{tod}.jpeg)
and EXIF tags/comment to populate all Excel columns — no LLM re-scoring needed.

No browser, no scraping, no LLM scoring — purely upload + report.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

import piexif
from dotenv import load_dotenv

from extractors import ImageResult
from upload_file import upload_to_drive, update_drive_file
from report import write_excel_report, read_existing_report
from utils import setup_logging

load_dotenv(os.getenv("ADOBE_ENV_FILE", ".env"), override=True)

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".tif"}

# AS{id}__ prefix written by metadata.py after rename
_STOCK_ID_RE = re.compile(r"^AS(\d{7,12})__", re.IGNORECASE)
# Raw Adobe download name before metadata rename: AdobeStock_123456789.jpeg
_ADOBE_RAW_RE = re.compile(r"^AdobeStock[_-](\d{7,12})", re.IGNORECASE)
# score={n} in XPComment
_SCORE_RE = re.compile(r"score=([\d.]+)")


def _find_images(folder: Path) -> list[Path]:
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in _IMAGE_EXTENSIONS
    )


def _deslugify(s: str) -> str:
    """Convert underscore-slug back to readable text."""
    return s.replace("_", " ").strip()


def _parse_filename(path: Path) -> dict:
    """
    Extract stock_id, title, destination, category, time_of_day from a filename.

    Handles two formats:
      • AS323302793__Thai_traditional_boat__Phuket__beach__golden_hour.jpeg
            → full metadata available from filename
      • AdobeStock_323302793.jpeg  (raw download, metadata step not yet run)
            → only stock_id extracted; title set to short preview "AdobeStock 323302793"

    Returns a dict with keys: stock_id, title, destination, category, time_of_day.
    """
    stem = path.stem

    # Format 1: renamed by metadata.py — full metadata in filename
    m = _STOCK_ID_RE.match(stem)
    if m:
        stock_id = m.group(1)
        body = _STOCK_ID_RE.sub("", stem)
        parts = [_deslugify(p) for p in body.split("__") if p]
        return dict(
            stock_id=stock_id,
            title=parts[0] if parts else stem,
            destination=parts[1] if len(parts) > 1 else "",
            category=parts[2] if len(parts) > 2 else "",
            time_of_day=parts[3] if len(parts) > 3 else "",
        )

    # Format 2: raw Adobe download name — extract stock_id for dedup, short preview as title
    m = _ADOBE_RAW_RE.match(stem)
    if m:
        stock_id = m.group(1)
        return dict(
            stock_id=stock_id,
            title=f"AdobeStock {stock_id}",
            destination="",
            category="",
            time_of_day="",
        )

    # Unknown format — no metadata available
    return dict(stock_id="", title=stem, destination="", category="", time_of_day="")


def _read_exif_metadata(path: Path) -> dict:
    """
    Read tags (XPKeywords) and score (XPComment) from a JPEG's EXIF.
    Returns a dict with keys: tags (list[str]), score (float).
    """
    tags: list[str] = []
    score = 0.0
    try:
        exif = piexif.load(str(path))
        zeroth = exif.get("0th", {})

        raw_kw = zeroth.get(piexif.ImageIFD.XPKeywords, b"")
        if raw_kw:
            kw_str = raw_kw.decode("utf-16-le", errors="ignore").rstrip("\x00")
            tags = [t.strip() for t in kw_str.split(";") if t.strip()]

        raw_comment = zeroth.get(piexif.ImageIFD.XPComment, b"")
        if raw_comment:
            comment_str = raw_comment.decode("utf-16-le", errors="ignore").rstrip("\x00")
            sm = _SCORE_RE.search(comment_str)
            if sm:
                score = float(sm.group(1))
    except Exception:
        pass
    return dict(tags=tags, score=score)


def _build_image_result(path: Path) -> ImageResult:
    """Build an ImageResult from a file's name and EXIF data."""
    fn_meta   = _parse_filename(path)
    exif_meta = _read_exif_metadata(path)
    return ImageResult(
        url="",
        file_path=path,
        title=fn_meta["title"],
        destination=fn_meta["destination"],
        category=fn_meta["category"],
        time_of_day=fn_meta["time_of_day"],
        tags=exif_meta["tags"],
        validation_score=exif_meta["score"],
    )


def main() -> int:
    setup_logging(logging.INFO)
    log = logging.getLogger("upload_downloads")

    download_folder = Path(os.getenv("DOWNLOAD_FOLDER", "downloads"))
    if not download_folder.is_absolute():
        download_folder = Path(__file__).parent / download_folder

    if not download_folder.exists():
        log.error("Download folder not found: %s", download_folder)
        return 1

    images = _find_images(download_folder)
    if not images:
        log.warning("No images found in %s", download_folder)
        return 0

    log.info("=" * 60)
    log.info("Upload Downloads Tool")
    log.info("  Folder : %s", download_folder)
    log.info("  Images : %d", len(images))
    log.info("=" * 60)

    upload_rows: list[tuple[ImageResult, str]] = []
    uploaded = failed = 0

    for img_path in images:
        log.info("Uploading: %s", img_path.name)
        link = upload_to_drive(img_path)
        if link:
            item = _build_image_result(img_path)
            upload_rows.append((item, link))
            uploaded += 1
        else:
            failed += 1

    log.info("Upload complete — %d uploaded, %d failed", uploaded, failed)

    report_path = download_folder / "upload_report_downloads.xlsx"
    existing_rows = read_existing_report(report_path)

    if upload_rows or existing_rows:
        write_excel_report(upload_rows, report_path, existing_rows=existing_rows)
        report_link = update_drive_file(report_path)
        if report_link:
            log.info("Excel report uploaded → Drive: %s", report_link)
        else:
            log.info("Excel report saved locally → %s", report_path)

    log.info("=" * 60)
    log.info("Done.")
    log.info("  Uploaded : %d images", uploaded)
    log.info("  Failed   : %d images", failed)
    log.info("  Report   : %s", report_path)
    log.info("=" * 60)

    return 0


if __name__ == "__main__":
    sys.exit(main())
