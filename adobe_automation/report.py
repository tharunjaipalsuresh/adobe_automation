"""
report.py — Generate an Excel report of uploaded images.

Columns:
  Preview | Filename | Drive Link | Tags | Category | Destination | Time of Day | Score
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage

from extractors import ImageResult

log = logging.getLogger("adobe_tool.report")

_THUMB_W = 120   # pixels wide in the Excel cell
_THUMB_H = 80    # pixels tall in the Excel cell
_ROW_H   = 62    # row height in points (~82px at 96dpi)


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
) -> None:
    """
    Write an Excel file at output_path.
    rows is a list of (ImageResult, drive_link) for every successfully uploaded image.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Uploaded Images"

    # ── Header ────────────────────────────────────────────────────────────────
    headers = ["Preview", "Filename", "Drive Link", "Tags", "Category", "Destination", "Time of Day", "Score"]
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

    # ── Data rows ─────────────────────────────────────────────────────────────
    for row_idx, (item, drive_link) in enumerate(rows, start=2):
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
        ws.cell(row=row_idx, column=2, value=item.file_path.name if item.file_path else item.title)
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

    wb.save(output_path)
    log.info("Excel report saved → %s  (%d rows)", output_path, len(rows))
