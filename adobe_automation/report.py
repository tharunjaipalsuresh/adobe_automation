"""
report.py — Generate an Excel report of all uploaded images.

Produces a styled .xlsx file with embedded thumbnails and Drive links.
Supports APPENDING new rows to an existing report so that the Excel sheet
always reflects the complete set of images uploaded across multiple runs.

Columns:
  Preview | Filename | Drive Link | Tags | Category | Destination | Time of Day | Score

The report is uploaded to the same Drive folder as the images, providing a
single shareable artifact for the content team to review.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage

from extractors import ImageResult

log = logging.getLogger("adobe_tool.report")

_THUMB_W = 120   # pixels wide in the Excel cell
_THUMB_H = 80    # pixels tall in the Excel cell
_ROW_H   = 62    # row height in points (~82px at 96dpi)


@dataclass
class ExistingRow:
    """A row read back from a previously-generated report file."""
    filename: str
    drive_link: str
    tags: str
    category: str
    destination: str
    time_of_day: str
    score: float


def read_existing_report(report_path: Path) -> list[ExistingRow]:
    """
    Read an existing Excel report and return its data rows.

    Used to merge previous runs' data with new uploads so the report
    always reflects the complete state of the Drive folder.
    Returns an empty list if the file doesn't exist or can't be read.
    """
    if not report_path.exists():
        return []
    try:
        wb = load_workbook(str(report_path), read_only=True, data_only=True)
        ws = wb.active
        rows: list[ExistingRow] = []
        for row_idx in range(2, ws.max_row + 1):  # skip header
            filename    = str(ws.cell(row=row_idx, column=2).value or "").strip()
            drive_link  = str(ws.cell(row=row_idx, column=3).value or "").strip()
            tags        = str(ws.cell(row=row_idx, column=4).value or "").strip()
            category    = str(ws.cell(row=row_idx, column=5).value or "").strip()
            destination = str(ws.cell(row=row_idx, column=6).value or "").strip()
            time_of_day = str(ws.cell(row=row_idx, column=7).value or "").strip()
            try:
                score = float(ws.cell(row=row_idx, column=8).value or 0)
            except (ValueError, TypeError):
                score = 0.0
            if filename:  # skip completely empty rows
                rows.append(ExistingRow(
                    filename=filename,
                    drive_link=drive_link,
                    tags=tags,
                    category=category,
                    destination=destination,
                    time_of_day=time_of_day,
                    score=score,
                ))
        wb.close()
        log.info("Read existing report: %d rows from %s", len(rows), report_path.name)
        return rows
    except Exception as exc:
        log.warning("Could not read existing report %s: %s — starting fresh", report_path.name, exc)
        return []


def _make_thumb_bytes(file_path: Path) -> bytes | None:
    """Resize image to thumbnail and return as PNG bytes for embedding."""
    try:
        with PILImage.open(file_path) as img:
            img.thumbnail((_THUMB_W * 2, _THUMB_H * 2), PILImage.LANCZOS)
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="PNG")
            return buf.getvalue()
    except Exception as exc:
        log.debug("Thumbnail failed for %s: %s", file_path.name, exc)
        return None


def write_excel_report(
    rows: list[tuple[ImageResult, str]],   # (item, drive_link)
    output_path: Path,
    existing_rows: list[ExistingRow] | None = None,
) -> None:
    """
    Write an Excel file at output_path.

    rows:          new uploads from the current run — list of (ImageResult, drive_link).
    existing_rows: rows read back from a previous report via read_existing_report().
                   These are written first so the report always reflects ALL images.
    """
    # The download folder is the report's parent — existing images live there
    _download_dir = output_path.parent

    wb = Workbook()
    ws = wb.active
    ws.title = "Uploaded Images"

    # ── Header ────────────────────────────────────────────────────────────────
    headers = ["Preview", "Filename", "Drive Link", "Tags", "Category", "Destination", "Time of Day", "Score", "New"]
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_font = Font(bold=True, color="FFFFFF", size=11)

    for col, h in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws.row_dimensions[1].height = 20

    # Column widths
    ws.column_dimensions["A"].width = 18   # preview
    ws.column_dimensions["B"].width = 50   # filename
    ws.column_dimensions["C"].width = 60   # drive link (full URL)
    ws.column_dimensions["D"].width = 50   # tags
    ws.column_dimensions["E"].width = 16   # category
    ws.column_dimensions["F"].width = 22   # destination
    ws.column_dimensions["G"].width = 14   # time of day
    ws.column_dimensions["H"].width = 8    # score
    ws.column_dimensions["I"].width = 8    # new flag

    row_idx = 2
    _seen_filenames: set[str] = set()

    # ── Existing rows (from previous runs) ────────────────────────────────────
    for er in (existing_rows or []):
        if er.filename in _seen_filenames:
            continue
        _seen_filenames.add(er.filename)
        ws.row_dimensions[row_idx].height = _ROW_H

        # Col A — embedded thumbnail (look for the file on disk)
        _er_path = _download_dir / er.filename
        if _er_path.exists():
            thumb_bytes = _make_thumb_bytes(_er_path)
            if thumb_bytes:
                img = XLImage(io.BytesIO(thumb_bytes))
                img.width  = _THUMB_W
                img.height = _THUMB_H
                ws.add_image(img, f"A{row_idx}")

        ws.cell(row=row_idx, column=2, value=er.filename).alignment = Alignment(vertical="center", wrap_text=True)
        link_cell = ws.cell(row=row_idx, column=3, value=er.drive_link)
        if er.drive_link:
            link_cell.hyperlink = er.drive_link
            link_cell.font = Font(color="0563C1", underline="single")
        link_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.cell(row=row_idx, column=4, value=er.tags).alignment = Alignment(vertical="center", wrap_text=True)
        ws.cell(row=row_idx, column=5, value=er.category).alignment = Alignment(horizontal="center", vertical="center")
        ws.cell(row=row_idx, column=6, value=er.destination).alignment = Alignment(vertical="center")
        ws.cell(row=row_idx, column=7, value=er.time_of_day).alignment = Alignment(horizontal="center", vertical="center")
        score_cell = ws.cell(row=row_idx, column=8, value=round(er.score, 1))
        score_cell.alignment = Alignment(horizontal="center", vertical="center")
        row_idx += 1

    # ── New rows (current run) ────────────────────────────────────────────────
    for item, drive_link in rows:
        _fname = item.file_path.name if item.file_path else item.title
        if _fname in _seen_filenames:
            continue  # already in the report from a previous run
        _seen_filenames.add(_fname)

        ws.row_dimensions[row_idx].height = _ROW_H

        # Col A — embedded thumbnail
        if item.file_path and item.file_path.exists():
            thumb_bytes = _make_thumb_bytes(item.file_path)
            if thumb_bytes:
                img = XLImage(io.BytesIO(thumb_bytes))
                img.width  = _THUMB_W
                img.height = _THUMB_H
                cell_ref = f"A{row_idx}"
                ws.add_image(img, cell_ref)

        # Col B — filename
        ws.cell(row=row_idx, column=2, value=_fname)
        ws.cell(row=row_idx, column=2).alignment = Alignment(vertical="center", wrap_text=True)

        # Col C — Drive link (full URL, still clickable)
        link_cell = ws.cell(row=row_idx, column=3, value=drive_link or "")
        if drive_link:
            link_cell.hyperlink = drive_link
            link_cell.font = Font(color="0563C1", underline="single")
        link_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

        # Col D — tags
        ws.cell(row=row_idx, column=4, value="; ".join(item.tags) if item.tags else "")
        ws.cell(row=row_idx, column=4).alignment = Alignment(vertical="center", wrap_text=True)

        # Col E — category
        ws.cell(row=row_idx, column=5, value=item.category or "")
        ws.cell(row=row_idx, column=5).alignment = Alignment(horizontal="center", vertical="center")

        # Col F — destination
        ws.cell(row=row_idx, column=6, value=item.destination or "")
        ws.cell(row=row_idx, column=6).alignment = Alignment(vertical="center")

        # Col G — time of day
        ws.cell(row=row_idx, column=7, value=item.time_of_day or "")
        ws.cell(row=row_idx, column=7).alignment = Alignment(horizontal="center", vertical="center")

        # Col H — score
        score_cell = ws.cell(row=row_idx, column=8, value=round(item.validation_score, 1))
        score_cell.alignment = Alignment(horizontal="center", vertical="center")

        # Col I — "New" badge for rows added in this run
        new_cell = ws.cell(row=row_idx, column=9, value="New")
        new_cell.fill = PatternFill("solid", fgColor="00B050")
        new_cell.font = Font(bold=True, color="FFFFFF", size=10)
        new_cell.alignment = Alignment(horizontal="center", vertical="center")

        row_idx += 1

    total_rows = row_idx - 2  # subtract header row and 1-based offset
    wb.save(output_path)
    log.info("Excel report saved → %s  (%d total rows, %d new)", output_path, total_rows, len(rows))
