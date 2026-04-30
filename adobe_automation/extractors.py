"""
extractors.py \u2014 Extract image URLs and titles from a live Playwright page.

This module defines the ImageResult dataclass (used across the entire pipeline)
and provides URL extraction from the search results DOM.

URL Extraction Strategy (most-specific \u2192 broadest):
  1. data-src  (lazy-loaded images not yet in viewport)
  2. srcset    (responsive \u2014 take the highest-resolution variant)
  3. src       (already-loaded thumbnails, may be low-res placeholder)

All CSS selectors come from Config so they can be overridden via .env without
touching this file.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Page

from config import Config
from utils import is_valid_image_url

log = logging.getLogger("adobe_tool.extractor")


@dataclass
class ImageResult:
    url: str
    file_path: Path | None = None   # set after browser download
    title: str = ""
    source_selector: str = ""
    # Populated by scorer after filter_images() runs
    validation_score: float = 0.0
    destination: str = ""
    category: str = ""
    time_of_day: str = ""
    orientation: str = ""
    tags: list = field(default_factory=list)


def _best_from_srcset(srcset: str) -> str:
    """
    Parse a srcset attribute and return the URL of the highest-resolution
    candidate (the one with the largest 'w' descriptor, or the last entry).

    Example srcset:
        "img-320.jpg 320w, img-640.jpg 640w, img-1280.jpg 1280w"
    """
    candidates = []
    for part in srcset.split(","):
        parts = part.strip().split()
        if not parts:
            continue
        url = parts[0]
        width = 0
        if len(parts) > 1 and parts[1].endswith("w"):
            try:
                width = int(parts[1][:-1])
            except ValueError:
                pass
        candidates.append((width, url))
    if not candidates:
        return ""
    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


def _collect_from_selector(page: Page, selector: str, cfg: Config) -> list[ImageResult]:
    """Try one CSS selector and return all ImageResult objects it yields."""
    results: list[ImageResult] = []
    try:
        elements = page.locator(selector).all()
    except Exception as exc:
        log.debug("Selector '%s' failed: %s", selector, exc)
        return results

    for el in elements:
        url = ""
        title = ""

        # 1. Lazy-load attribute (highest priority — may be the real URL before
        #    the browser has loaded the viewport-visible version)
        lazy_attr = cfg.selectors.get("lazy_src_attr", "data-src")
        try:
            lazy = el.get_attribute(lazy_attr)
            if lazy and is_valid_image_url(lazy):
                url = lazy
        except Exception:
            pass

        # 2. srcset (responsive images — grab highest-res variant)
        if not url:
            try:
                srcset = el.get_attribute("srcset") or ""
                if srcset:
                    candidate = _best_from_srcset(srcset)
                    if is_valid_image_url(candidate):
                        url = candidate
            except Exception:
                pass

        # 3. src  (fallback — may be a low-res placeholder already loaded)
        if not url:
            try:
                src = el.get_attribute("src") or ""
                if is_valid_image_url(src):
                    url = src
            except Exception:
                pass

        if not url:
            continue

        # Title from alt, aria-label, or title attribute
        title_attr = cfg.selectors.get("title_attr", "alt")
        for attr in (title_attr, "aria-label", "title"):
            try:
                val = el.get_attribute(attr) or ""
                if val.strip():
                    title = val.strip()
                    break
            except Exception:
                pass

        results.append(ImageResult(url=url, title=title, source_selector=selector))

    return results


def extract_images(page: Page, cfg: Config) -> list[ImageResult]:
    """
    Run all configured image selectors against the page and return a
    deduplicated list of ImageResult objects.

    Deduplication is URL-based (exact string match after stripping query
    parameters that are only cache-busters — e.g., ?ts=...).
    """
    raw: list[ImageResult] = []

    for selector in cfg.selectors["result_images"].split(","):
        selector = selector.strip()
        if not selector:
            continue
        found = _collect_from_selector(page, selector, cfg)
        if found:
            log.debug("Selector '%s' → %d candidates", selector, len(found))
        raw.extend(found)

    # Dedup by canonical URL (strip query string — often just cache tokens)
    seen: set[str] = set()
    unique: list[ImageResult] = []
    for item in raw:
        # Use path-only key so query variants of the same image collapse
        parsed = urlparse(item.url)
        key = f"{parsed.netloc}{parsed.path}"
        if key not in seen:
            seen.add(key)
            unique.append(item)

    log.info("Extraction complete — %d unique image URLs found", len(unique))
    return unique
