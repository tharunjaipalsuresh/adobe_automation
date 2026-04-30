"""
metadata.py — Embed AI-generated metadata into downloaded images and rename.

What This Does
──────────────
After download, each image file is:
  1. Tagged with EXIF metadata (JPEG only — non-JPEG silently skipped)
  2. Renamed with a structured filename for easy browsing

EXIF Fields Written:
  - ImageDescription / XPTitle  : original Adobe Stock title
  - XPKeywords                  : AI-generated tags (semicolon-separated)
  - XPSubject                   : category (monument, cityscape, beach, etc.)
  - XPComment                   : score + destination + time_of_day
  - Artist                      : \"TripFactory\"
  - Copyright                   : \"Licensed via Adobe Stock\"

Rename Format:
  AS{stock_id}__{Title}__{Destination}__{Category}__{TimeOfDay}.jpeg

  The AS{id}__ prefix is the stable identity anchor — same stock image always
  produces the same prefix regardless of AI metadata variation between runs.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import piexif
from PIL import Image as PILImage

from extractors import ImageResult

log = logging.getLogger("adobe_tool.metadata")

_STOCK_ID_FROM_FILENAME_RE = re.compile(r"AdobeStock_(\d+)", re.IGNORECASE)
_STOCK_ID_FROM_URL_RE      = re.compile(r"_F_(\d+)_")


def _stock_id(dest: Path, url: str) -> str:
    m = _STOCK_ID_FROM_FILENAME_RE.search(dest.name)
    if m:
        return m.group(1)
    m = _STOCK_ID_FROM_URL_RE.search(url)
    return m.group(1) if m else ""


def _slugify(text: str, max_len: int = 80) -> str:
    s = re.sub(r"[^\w\s-]", "", text)
    s = re.sub(r"[\s,]+", "_", s).strip("_")
    return s[:max_len]


def _utf16le(s: str) -> bytes:
    """Windows XP EXIF tags expect UTF-16LE with a null terminator."""
    return s.encode("utf-16-le") + b"\x00\x00"


def save_metadata(dest: Path, item: ImageResult) -> Path:
    """
    Embed AI metadata into the JPEG's EXIF and rename with key info.
    Returns the (possibly renamed) new Path.
    """
    sid = _stock_id(dest, item.url)

    # ── Build new filename ────────────────────────────────────────────────────
    # Format: AS{id}__{Title}__{Destination}__{Category}__{TimeOfDay}.jpeg
    # The AS{id}__ prefix is the stable identity anchor — same stock image always
    # produces the same prefix regardless of variation in AI-generated metadata.
    # e.g. : AS323302793__Thai_traditional_wooden_longtail_boat__Phuket__beach.jpeg
    title_slug   = _slugify(item.title or "")
    dest_slug    = _slugify(item.destination or "")
    cat_slug     = _slugify(item.category or "")
    tod_slug     = _slugify(item.time_of_day or "")

    parts = [p for p in [title_slug, dest_slug, cat_slug, tod_slug] if p]

    # Avoid duplicate adjacent segments (e.g. title == destination)
    deduped = [parts[0]] + [p for i, p in enumerate(parts[1:], 1) if p != parts[i - 1]] if parts else []

    body = "__".join(deduped)[:200]
    id_prefix = f"AS{sid}__" if sid else ""
    raw_name = id_prefix + body
    if not raw_name:
        raw_name = dest.stem  # no metadata — keep the original filename stem
    new_name = raw_name + dest.suffix
    new_path  = dest.parent / new_name

    # ── Write EXIF ────────────────────────────────────────────────────────────
    try:
        exif_dict = piexif.load(str(dest))
    except Exception:
        exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}}

    zeroth = exif_dict.get("0th", {})

    title    = item.title or new_name
    keywords = "; ".join(item.tags) if item.tags else ""
    comment  = (
        f"score={item.validation_score:.1f} | "
        f"{item.category} | "
        f"{item.destination} | "
        f"{item.time_of_day}"
    )

    zeroth[piexif.ImageIFD.ImageDescription] = title.encode("utf-8")
    zeroth[piexif.ImageIFD.XPTitle]          = _utf16le(title)
    zeroth[piexif.ImageIFD.XPKeywords]       = _utf16le(keywords)
    zeroth[piexif.ImageIFD.XPSubject]        = _utf16le(item.category or "")
    zeroth[piexif.ImageIFD.XPComment]        = _utf16le(comment)
    zeroth[piexif.ImageIFD.Artist]           = b"TripFactory"
    zeroth[piexif.ImageIFD.Copyright]        = b"Licensed via Adobe Stock"
    exif_dict["0th"] = zeroth

    try:
        with PILImage.open(str(dest)) as _img:
            _fmt = _img.format  # 'JPEG', 'PNG', 'WEBP', etc.
        if _fmt == "JPEG":
            exif_bytes = piexif.dump(exif_dict)
            piexif.insert(exif_bytes, str(dest))
            log.debug("EXIF written → %s", dest.name)
        else:
            log.debug("Non-JPEG (%s) — skipping EXIF write for %s", _fmt, dest.name)
    except Exception as exc:
        log.warning("EXIF write failed for %s: %s", dest.name, exc)

    # ── Rename ────────────────────────────────────────────────────────────────
    if new_path != dest:
        # Handle collision: if a file with the target name already exists,
        # append a numeric suffix (_2, _3, ...) instead of overwriting or failing.
        if new_path.exists() and new_path != dest:
            counter = 2
            stem = new_path.stem
            suffix = new_path.suffix
            while new_path.exists():
                new_path = dest.parent / f"{stem}_{counter}{suffix}"
                counter += 1
            log.debug("Rename collision: using %s instead", new_path.name)
        try:
            dest.rename(new_path)
            log.info("Renamed: %s → %s", dest.name, new_path.name)
        except Exception as exc:
            log.warning("Rename failed (%s): %s", new_path.name, exc)
            new_path = dest

    return new_path
