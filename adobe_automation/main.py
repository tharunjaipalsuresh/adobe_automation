"""
main.py — Entry point. Orchestrates config → browser download → score → report.

Run:
    python main.py

Prerequisites:
    pip install -r requirements.txt
    playwright install chromium

Environment:
    Copy .env.example to .env and fill in BASE_URL, SEARCH_QUERY, DOWNLOAD_FOLDER, etc.

Flow:
    1.  Load config from .env
    2.  Drive pre-check — fetch stock IDs already uploaded (skip re-downloads)
    3.  Launch browser (stealth, session-aware)
    4.  Navigate → dismiss cookies → login → search
    5.  For each page:
        a. Scroll to load all images
        b. Collect all image thumbnail URLs (no clicking)
        c. LLM pre-screen each thumbnail URL — reject unsuitable images BEFORE download
        d. Download only the LLM-approved images
    6.  Browser closes
    7.  JSON sidecar written for every saved image (using pre-screen AI metadata)
    8.  Upload to Google Drive
    9.  Final report
"""

from __future__ import annotations

import logging
import sys
from dataclasses import replace

from config import load_config
from browser import BrowserSession
from extractors import ImageResult
from scorer import filter_images
from metadata import save_metadata
from upload_file import upload_to_drive, get_drive_stock_ids
from report import write_excel_report
from utils import setup_logging


def main() -> int:
    setup_logging(logging.INFO)
    log = logging.getLogger("adobe_tool.main")

    # -------------------------------------------------------------------------
    # 1. Load config
    # -------------------------------------------------------------------------
    try:
        cfg = load_config()
    except EnvironmentError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    log.info("=" * 64)
    log.info("Adobe Stock Image Tool")
    log.info("  URL    : %s", cfg.base_url)
    log.info("  Query  : %s", cfg.search_query)
    log.info("  Limit  : %d images", cfg.max_images)
    log.info("  Folder : %s", cfg.download_folder)
    log.info("  Login  : %s", "yes" if cfg.has_login else "no (anonymous)")
    log.info("=" * 64)

    download_records: list[dict] = []
    # Maps stock_id → enriched ImageResult from the LLM pre-screen.
    # Keyed by stock_id (stable identifier) rather than thumbnail URL
    # (which can change between collection and download due to CDN rewrites).
    pre_screen_map: dict[str, ImageResult] = {}
    # Secondary map: thumbnail URL → stock_id, for images where stock_id
    # was not available during collection but might be resolved later.
    url_to_stock_id: dict[str, str] = {}

    # -------------------------------------------------------------------------
    # 2. Drive pre-check — fetch all stock IDs already uploaded so the browser
    #    phase can skip those images entirely (no click, no download, no scoring).
    # -------------------------------------------------------------------------
    drive_stock_ids = get_drive_stock_ids()

    # -------------------------------------------------------------------------
    # 3–5. Browser phase
    # -------------------------------------------------------------------------
    try:
        with BrowserSession(cfg) as session:
            session.navigate(cfg.base_url)
            session.dismiss_cookies()
            session.check_captcha()
            session.maybe_login()
            session.dismiss_popups()   # clear any stale payment/purchase modal after login
            session.search(cfg.search_query)
            session.check_captcha()

            # Initialise dedup state once (persists across pages)
            session.init_download_state(cfg.download_folder, drive_stock_ids)

            page_num = 1
            while page_num <= cfg.max_pages:
                session.scroll()

                # ── Phase A: collect thumbnail URLs, no clicking ───────────
                metas = session.collect_page_image_metas()

                # ── Phase B: LLM pre-screen on thumbnail URLs ──────────────
                # thumbnail_mode=True: ignore expected small stock watermarks
                thumb_items = [
                    ImageResult(url=m["thumb_url"], title=m["title"])
                    for m in metas
                    if m["thumb_url"]  # skip elements with no URL
                ]
                # Build URL → stock_id lookup for this page
                _page_url_sid: dict[str, str] = {
                    m["thumb_url"]: m["stock_id"]
                    for m in metas
                    if m["thumb_url"] and m["stock_id"]
                }
                url_to_stock_id.update(_page_url_sid)

                if thumb_items:
                    approved_items, pre_stats = filter_images(
                        thumb_items, cfg, thumbnail_mode=True
                    )
                    approved_urls: set[str] = {item.url for item in approved_items}
                    # Store in pre_screen_map keyed by stock_id (stable)
                    # with a URL fallback for images without a stock_id.
                    for item in approved_items:
                        sid = _page_url_sid.get(item.url, "")
                        if sid:
                            pre_screen_map[sid] = item
                        else:
                            # Fallback: key by URL (less reliable but better than nothing)
                            pre_screen_map[item.url] = item

                    # Log each LLM-rejected image so it's visible in the output
                    rejected = [m for m in metas
                                if m["thumb_url"] and m["thumb_url"] not in approved_urls]
                    for m in rejected:
                        log.info(
                            "Page %d — [LLM REJECT] %s",
                            page_num,
                            (m["title"] or m["thumb_url"][:60]),
                        )

                    log.info(
                        "Page %d — pre-screen: %d approved / %d LLM-rejected / %d errors "
                        "(threshold=%.0f)",
                        page_num,
                        pre_stats.passed,
                        pre_stats.skipped,
                        pre_stats.errors,
                        cfg.score_threshold,
                    )
                else:
                    approved_urls = set()

                # ── Phase B.5: Drive duplicate check for LLM-approved images ──
                # Use the in-memory drive_stock_ids set from startup instead of
                # making a live API call per image (avoids rate limiting and
                # massive slowdowns).  The browser's own init_download_state()
                # already has these IDs too, but this catches any that were
                # approved by the LLM before the browser phase checks them.
                approved_metas = []
                for m in metas:
                    if m["thumb_url"] not in approved_urls and m["thumb_url"]:
                        continue
                    sid = m.get("stock_id", "")
                    if sid and sid in drive_stock_ids:
                        log.info(
                            "Page %d — [SKIP] stock ID %s already in Drive",
                            page_num, sid,
                        )
                        continue
                    approved_metas.append(m)

                # ── Phase C: download only approved images ─────────────────
                page_records = session.download_selected_images(
                    approved_metas=approved_metas,
                    dest_dir=cfg.download_folder,
                    max_count=cfg.max_images,
                    downloaded_so_far=len(download_records),
                )
                download_records.extend(page_records)
                log.info(
                    "Page %d/%d — downloaded %d images this page (total: %d)",
                    page_num, cfg.max_pages, len(page_records), len(download_records),
                )

                if len(download_records) >= cfg.max_images:
                    log.info("Reached download limit (%d) — stopping pagination", cfg.max_images)
                    break

                if not session.has_next_page():
                    log.info("No further pages after page %d", page_num)
                    break

                session.next_page()
                session.check_captcha()
                page_num += 1

    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("Interrupted by user — continuing with %d downloaded images", len(download_records))
    except Exception as exc:
        log.exception("Unexpected browser error: %s", exc)
        return 1

    if not download_records:
        log.warning("No images were downloaded. Check selectors or login status.")
        return 0

    log.info("Browser phase complete — %d images downloaded to %s",
             len(download_records), cfg.download_folder)

    # -------------------------------------------------------------------------
    # 6. Build final ImageResult list, enriched with LLM pre-screen metadata.
    #    Lookup uses stock_id (stable) with URL fallback.
    # -------------------------------------------------------------------------
    images: list[ImageResult] = []
    _matched = 0
    for r in download_records:
        sid = r.get("stock_id", "")
        pre = None
        # Primary lookup: by stock_id (stable, survives URL rewrites)
        if sid:
            pre = pre_screen_map.get(sid)
        # Fallback: by thumbnail URL (for images without a stock_id)
        if pre is None:
            pre = pre_screen_map.get(r["url"])

        if pre and pre.validation_score > 0:
            images.append(replace(pre, file_path=r["file_path"]))
            _matched += 1
        else:
            # Fail-open record (API error during pre-screen) — include without metadata
            images.append(ImageResult(
                url=r["url"],
                file_path=r["file_path"],
                title=r["title"],
            ))

    log.info("Metadata lookup: %d/%d download records matched pre-screen data",
             _matched, len(download_records))

    if not images:
        log.warning("No images to process after download phase.")
        return 0

    # -------------------------------------------------------------------------
    # 7. Write JSON sidecars and upload to Drive
    # -------------------------------------------------------------------------
    uploaded = 0
    upload_rows: list[tuple] = []   # (ImageResult, drive_link)
    for item in images:
        if item.file_path and item.file_path.exists():
            item.file_path = save_metadata(item.file_path, item)
            link = upload_to_drive(item.file_path)
            if link:
                uploaded += 1
                upload_rows.append((item, link))

    # -------------------------------------------------------------------------
    # 8. Excel report
    # -------------------------------------------------------------------------
    # Append the destination (first segment of the search query) to the report
    # name so each run produces its own file: upload_report_dubai.xlsx, etc.
    _dest_slug = (
        (cfg.search_query or "").split(",")[0].strip().lower().replace(" ", "_")
    ) or "run"
    report_path = cfg.download_folder / f"upload_report_{_dest_slug}.xlsx"
    report_drive_link: str | None = None
    if upload_rows:
        write_excel_report(upload_rows, report_path)
        report_drive_link = upload_to_drive(report_path)
        if report_drive_link:
            log.info("Excel report uploaded → Drive: %s", report_drive_link)

    # -------------------------------------------------------------------------
    # 9. Final report
    # -------------------------------------------------------------------------
    log.info("=" * 64)
    log.info("Done.")
    log.info("  Downloaded : %d", len(download_records))
    log.info("  AI matched : %d", _matched)
    log.info("  Uploaded   : %d  → Google Drive", uploaded)
    if report_drive_link:
        log.info("  Report     : %s", report_drive_link)
    else:
        log.info("  Report     : %s", report_path)
    log.info("  Folder     : %s", cfg.download_folder.resolve())
    log.info("=" * 64)

    return 0


if __name__ == "__main__":
    sys.exit(main())
