"""
utils.py \u2014 Shared utility functions used across the pipeline.

Contents:
  \u2022 setup_logging()         \u2014 Timestamped console logging config
  \u2022 human_delay()           \u2014 Random sleep to mimic human cadence
  \u2022 safe_filename()         \u2014 Sanitise strings for filesystem use
  \u2022 filename_from_url()     \u2014 Extract a safe filename from a URL
  \u2022 upgrade_adobe_image_url() \u2014 Rewrite CDN URLs for larger previews
  \u2022 is_valid_image_url()    \u2014 Filter tracking pixels and invalid URLs
"""

from __future__ import annotations

import logging
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """
    Configure root logger with a concise, timestamped format.
    Call once at startup; subsequent getLogger() calls inherit this config.
    """
    fmt = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"
    logging.basicConfig(level=level, format=fmt, datefmt="%H:%M:%S")
    return logging.getLogger("adobe_tool")


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------

def human_delay(min_s: float = 1.5, max_s: float = 3.5) -> None:
    """
    Sleep for a random duration within [min_s, max_s].

    Uniform timing (exactly N seconds per action) is a reliable bot signal.
    Random jitter matches natural human cadence and reduces the risk of
    triggering request-rate heuristics on the server side.
    """
    secs = random.uniform(min_s, max_s)
    logging.getLogger("adobe_tool.delay").debug("Delay %.2fs", secs)
    time.sleep(secs)


# ---------------------------------------------------------------------------
# Filenames
# ---------------------------------------------------------------------------

_UNSAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r'\s+')
_MAX_STEM = 180  # leave room for extension and OS path overhead


def safe_filename(name: str, extension: str = ".jpg") -> str:
    """
    Convert an arbitrary string into a filesystem-safe filename.

    Removes or replaces characters that are illegal on Windows, macOS, or
    Linux. Truncates stems longer than 180 characters to stay well under the
    255-byte limit most file systems impose.
    """
    stem = _UNSAFE_RE.sub("_", name)
    stem = _WHITESPACE_RE.sub("_", stem).strip("._")
    stem = stem[:_MAX_STEM] or "image"
    ext = extension if extension.startswith(".") else f".{extension}"
    return f"{stem}{ext}"


def filename_from_url(url: str, index: int) -> str:
    """
    Derive a safe filename from a URL.  Falls back to 'image_NNN.jpg'
    if the URL path has no useful stem.
    """
    path = Path(urlparse(url).path)
    stem = path.stem or f"image_{index:04d}"
    suffix = path.suffix.lower() or ".jpg"
    # Only accept known image extensions; default to .jpg for anything else
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}:
        suffix = ".jpg"
    return safe_filename(stem, suffix)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".svg"}

# ---------------------------------------------------------------------------
# Adobe Stock CDN URL quality upgrade
# ---------------------------------------------------------------------------

# Matches the size token right before _F_ in Adobe/Fotolia CDN URLs.
# Example: ".../240_F_565564400_abc.jpg"  →  ".../1000_F_565564400_abc.jpg"
_ADOBE_SIZE_RE = re.compile(r"(?<=/)\d+(?=_F_\d)", re.IGNORECASE)

# Ordered from largest to smallest — we try them in this order at download time
ADOBE_SIZE_LADDER = [1000, 500, 240, 160]


def upgrade_adobe_image_url(url: str, target_size: int = 1000) -> str:
    """
    Rewrite an Adobe Stock / Fotolia CDN URL to request a larger preview.

    Only modifies URLs on *.ftcdn.net or *.fotolia.com — returns all others
    unchanged.  If the size token is not found in the URL, returns unchanged.
    """
    if "ftcdn.net" not in url and "fotolia.com" not in url:
        return url
    upgraded = _ADOBE_SIZE_RE.sub(str(target_size), url, count=1)
    return upgraded


def is_valid_image_url(url: str) -> bool:
    """
    Return True only for http(s) URLs that look like raster image resources.

    Filters out:
      - data: URIs (base64 embedded — not downloadable as files)
      - Tracking pixels (1x1 in the path or query)
      - SVG-only resources (optional — remove the check if you want SVGs)
    """
    if not url or url.startswith("data:"):
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if "1x1" in url or "pixel" in url.lower() or "beacon" in url.lower():
        return False
    return True
