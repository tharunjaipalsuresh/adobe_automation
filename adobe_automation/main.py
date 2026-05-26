"""
main.py — Entry point for the Adobe Stock Image Automation Tool.

Orchestrates the full pipeline:
    Config → Browser → LLM Scoring → Download → Metadata → Upload → Report

Usage:
    python main.py

Prerequisites:
    pip install -r requirements.txt
    playwright install chromium

Environment:
    Copy .env.example to .env and fill in BASE_URL, SEARCH_QUERY, etc.

Multi-Keyword Flow
──────────────────
    SEARCH_QUERY is a comma-separated list of keywords (e.g. "dubai,dubai beach,dubai marina").
    MAX_IMAGES is the per-keyword limit (e.g. 15).

    For each keyword the tool runs the full cycle:
        search → scroll → score → download → metadata → upload to Drive

    A single Excel report is generated at the end covering ALL keywords.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone

from config import load_config
from browser import BrowserSession
from extractors import ImageResult
from scorer import filter_images
from metadata import save_metadata
from state_manager import RunState, load_state, save_state
from upload_file import upload_to_drive, update_drive_file, get_drive_stock_ids
from report import write_excel_report, read_existing_report
from utils import setup_logging


def _process_keyword_downloads(
    download_records: list[dict],
    pre_screen_map: dict[str, ImageResult],
    cfg,
    log,
    keyword: str,
) -> list[tuple]:
    """
    Post-download pipeline for one keyword's batch of images:
    match LLM metadata → write EXIF → upload to Drive.
    Returns list of (ImageResult, drive_link) tuples for the report.
    """
    if not download_records:
        return []

    # ── Match downloads to LLM pre-screen metadata ────────────────────────
    images: list[ImageResult] = []
    _matched = 0
    for r in download_records:
        sid = r.get("stock_id", "")
        pre = None
        if sid:
            pre = pre_screen_map.get(sid)
        if pre is None:
            pre = pre_screen_map.get(r["url"])
        if pre and pre.validation_score > 0:
            images.append(replace(pre, file_path=r["file_path"]))
            _matched += 1
        else:
            images.append(ImageResult(
                url=r["url"],
                file_path=r["file_path"],
                title=r["title"],
            ))

    log.info("[%s] Metadata lookup: %d/%d download records matched pre-screen data",
             keyword, _matched, len(download_records))

    # ── Write EXIF + Upload to Drive ──────────────────────────────────────
    upload_rows: list[tuple] = []
    uploaded = 0
    for item in images:
        if item.file_path and item.file_path.exists():
            item.file_path = save_metadata(item.file_path, item)
            link = upload_to_drive(item.file_path)
            if link:
                uploaded += 1
                upload_rows.append((item, link))

    log.info("[%s] Uploaded %d/%d images to Drive", keyword, uploaded, len(images))
    return upload_rows


def main() -> int:
    """Run the full Adobe Stock image automation pipeline. Returns exit code."""
    setup_logging(logging.INFO)
    log = logging.getLogger("adobe_tool.main")

    # ═══════════════════════════════════════════════════════════════════════════
    # STAGE 1: Configuration
    # ═══════════════════════════════════════════════════════════════════════════
    try:
        cfg = load_config()
    except EnvironmentError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    # Split SEARCH_QUERY into individual keywords
    keywords = [kw.strip() for kw in cfg.search_query.split(",") if kw.strip()]
    if not keywords:
        print("SEARCH_QUERY is empty — nothing to search.", file=sys.stderr)
        return 1

    # ── Resume state ────────────────────────────────────────────────────────
    # Load the persisted state so we can resume from the exact keyword that
    # caused the last auto-logout instead of restarting from the beginning.
    run_state = load_state()
    start_kw_index = 0   # 0-based; keywords before this index are skipped

    if run_state.status == "failed" and run_state.failed_keyword_index is not None:
        # Resuming after a scheduler-triggered auto-logout.
        # Keep retry_count intact — the scheduler uses it to calculate backoff.
        start_kw_index = run_state.failed_keyword_index
        log.info(
            "Resuming from keyword index %d/%d: %r  (scheduler retry #%d)",
            start_kw_index + 1,
            len(keywords),
            run_state.failed_keyword or "?",
            run_state.retry_count,
        )
    else:
        # Fresh run (idle / success / unexpected running state).
        # Reset everything including retry_count so the backoff schedule
        # starts from 5h → 3h → 1h on the first failure of this new run.
        start_kw_index = 0
        run_state.retry_count             = 0
        run_state.keywords_completed      = []
        run_state.failed_keyword          = None
        run_state.failed_keyword_index    = None
        run_state.consecutive_dl_failures = 0
        run_state.error_message           = None
        run_state.next_retry_at           = None
        run_state.started_at              = None   # will be set to now below

    run_state.status     = "running"
    run_state.pid        = os.getpid()
    run_state.started_at = run_state.started_at or datetime.now(timezone.utc).isoformat()
    save_state(run_state)

    log.info("=" * 64)
    log.info("Adobe Stock Image Tool")
    log.info("  URL      : %s", cfg.base_url)
    log.info("  Keywords : %s", keywords)
    log.info("  Per-kw   : %d images each", cfg.max_images)
    log.info("  Total    : up to %d images", cfg.max_images * len(keywords))
    log.info("  Folder   : %s", cfg.download_folder)
    log.info("  Login    : %s", "yes" if cfg.has_login else "no (anonymous)")
    log.info("=" * 64)

    # ═══════════════════════════════════════════════════════════════════════════
    # STAGE 2: Drive Pre-Check (skip already-uploaded images)
    # ═══════════════════════════════════════════════════════════════════════════
    drive_stock_ids = get_drive_stock_ids()

    # Accumulate upload rows across ALL keywords for a single final report
    all_upload_rows: list[tuple] = []
    total_downloaded = 0

    # ═══════════════════════════════════════════════════════════════════════════
    # STAGE 3–7: Per-Keyword Loop
    # ═══════════════════════════════════════════════════════════════════════════
    try:
        with BrowserSession(cfg) as session:
            session.navigate(cfg.base_url)
            session.dismiss_cookies()
            session.check_captcha()
            session.maybe_login()
            session.dismiss_popups()

            # Initialise dedup state once (persists across ALL keywords)
            session.init_download_state(cfg.download_folder, drive_stock_ids)

            consecutive_dl_failures = 0   # resets on any successful download

            for kw_idx, keyword in enumerate(keywords, start=1):
                kw_zero_idx = kw_idx - 1   # 0-based index used for state persistence

                # Skip keywords that were already completed in a prior run
                if kw_zero_idx < start_kw_index:
                    log.info(
                        "KEYWORD %d/%d: %r — skipped (completed in prior run)",
                        kw_idx, len(keywords), keyword,
                    )
                    continue

                log.info("─" * 64)
                log.info("KEYWORD %d/%d: \"%s\"  (limit: %d images)",
                         kw_idx, len(keywords), keyword, cfg.max_images)
                log.info("─" * 64)

                # ── Search for this keyword ────────────────────────────────
                session.search(keyword)
                session.check_captcha()

                # Per-keyword state
                kw_download_records: list[dict] = []
                kw_pre_screen_map: dict[str, ImageResult] = {}
                consecutive_skips = 0
                kw_early_exit = False

                page_num = 1
                while page_num <= cfg.max_pages:
                    session.scroll()

                    metas = session.collect_page_image_metas()

                    # ── Sequential per-image: score → download ─────────────
                    page_passed = page_rejected = page_errors = 0
                    page_downloaded = 0

                    for i, m in enumerate(metas, start=1):
                        if len(kw_download_records) >= cfg.max_images:
                            break

                        if not m["thumb_url"]:
                            continue

                        sid = m.get("stock_id", "")
                        if sid and sid in drive_stock_ids:
                            log.info(
                                "[%s] Page %d, image %d/%d — [SKIP-DRIVE] stock %s",
                                keyword, page_num, i, len(metas), sid,
                            )
                            continue

                        if session.check_image_editorial(m):
                            log.info(
                                "[%s] Page %d, image %d/%d — [SKIP-EDITORIAL] %s",
                                keyword, page_num, i, len(metas),
                                (m["title"] or m["thumb_url"][:60])[:80],
                            )
                            page_rejected += 1
                            continue

                        if session.check_image_ai_generated(m):
                            log.info(
                                "[%s] Page %d, image %d/%d — [SKIP-AI-GEN] %s",
                                keyword, page_num, i, len(metas),
                                (m["title"] or m["thumb_url"][:60])[:80],
                            )
                            page_rejected += 1
                            continue

                        log.info(
                            "[%s] Page %d, image %d/%d — scoring: %s",
                            keyword, page_num, i, len(metas),
                            (m["title"] or m["thumb_url"][:60])[:80],
                        )
                        item = ImageResult(url=m["thumb_url"], title=m["title"])
                        approved, _ = filter_images([item], cfg, thumbnail_mode=True, keyword=keyword)

                        if not approved:
                            log.info(
                                "[%s] Page %d, image %d/%d — [LLM REJECT] %s",
                                keyword, page_num, i, len(metas),
                                (m["title"] or m["thumb_url"][:60])[:80],
                            )
                            page_rejected += 1
                            consecutive_skips += 1
                            if consecutive_skips >= cfg.max_consecutive_skips:
                                log.info(
                                    "[%s] %d consecutive rejects — skipping remaining images for this keyword",
                                    keyword, consecutive_skips,
                                )
                                kw_early_exit = True
                                break
                            continue

                        consecutive_skips = 0  # reset on any pass
                        pre_item = approved[0]
                        if sid:
                            kw_pre_screen_map[sid] = pre_item
                        else:
                            kw_pre_screen_map[m["thumb_url"]] = pre_item

                        if pre_item.validation_score == 0:
                            page_errors += 1
                        else:
                            page_passed += 1

                        new_records = session.download_selected_images(
                            approved_metas=[m],
                            dest_dir=cfg.download_folder,
                            max_count=cfg.max_images,
                            downloaded_so_far=len(kw_download_records),
                        )
                        if new_records:
                            kw_download_records.extend(new_records)
                            page_downloaded += len(new_records)
                            consecutive_dl_failures = 0
                        else:
                            consecutive_dl_failures += 1
                            log.warning(
                                "[%s] Download failed (consecutive failures: %d/5)",
                                keyword, consecutive_dl_failures,
                            )
                            if consecutive_dl_failures >= 5:
                                log.error(
                                    "[%s] 5 consecutive download failures — session broken. "
                                    "Saving state and logging out for scheduler retry.",
                                    keyword,
                                )
                                run_state.status                  = "failed"
                                run_state.failed_keyword          = keyword
                                run_state.failed_keyword_index    = kw_zero_idx
                                run_state.consecutive_dl_failures = consecutive_dl_failures
                                run_state.error_message           = "5 consecutive download failures"
                                save_state(run_state)
                                # Navigate home first — the avatar is only reliably
                                # clickable from the Adobe Stock home/search page,
                                # not from a detail or asset page mid-scrape.
                                try:
                                    session.navigate(cfg.base_url)
                                    session.dismiss_cookies()
                                    session.dismiss_popups()
                                except Exception:
                                    pass
                                session.logout(keep_session=True)   # keep session; retry will restore it
                                sys.exit(2)        # scheduler retries after backoff

                    log.info(
                        "[%s] Page %d/%d — %d passed / %d rejected / %d errors / "
                        "%d downloaded (keyword total: %d)",
                        keyword, page_num, cfg.max_pages,
                        page_passed, page_rejected, page_errors,
                        page_downloaded, len(kw_download_records),
                    )

                    if kw_early_exit:
                        break

                    if len(kw_download_records) >= cfg.max_images:
                        log.info("[%s] Reached per-keyword limit (%d) — moving to next keyword",
                                 keyword, cfg.max_images)
                        break

                    if not session.has_next_page():
                        log.info("[%s] No further pages after page %d", keyword, page_num)
                        break

                    session.next_page()
                    session.check_captcha()
                    page_num += 1

                # ── Post-download: metadata + upload for this keyword ──────
                log.info("[%s] Keyword complete — %d images downloaded", keyword, len(kw_download_records))
                if keyword not in run_state.keywords_completed:
                    run_state.keywords_completed.append(keyword)
                    save_state(run_state)
                total_downloaded += len(kw_download_records)

                kw_upload_rows = _process_keyword_downloads(
                    kw_download_records, kw_pre_screen_map, cfg, log, keyword,
                )
                all_upload_rows.extend(kw_upload_rows)

                # Update drive_stock_ids so the next keyword skips freshly-uploaded images
                for _, link in kw_upload_rows:
                    pass  # dedup already handled by session._seen_stock_ids
                for r in kw_download_records:
                    sid = r.get("stock_id", "")
                    if sid:
                        drive_stock_ids.add(sid)

            # ── All keywords done — sign out but keep the session file ──
            # keep_session=True: the Adobe cookies stay on disk so the next
            # run restores them instantly without a full re-login sequence.
            run_state.status               = "success"
            run_state.retry_count          = 0
            run_state.failed_keyword       = None
            run_state.failed_keyword_index = None
            run_state.consecutive_dl_failures = 0
            run_state.error_message        = None
            run_state.next_retry_at        = None
            save_state(run_state)
            try:
                session.navigate(cfg.base_url)
                session.dismiss_cookies()
                session.dismiss_popups()
            except Exception:
                pass
            session.logout(keep_session=True)

    except RuntimeError as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        # BrowserSession.__exit__ has already called logout() before closing
        # the browser — nothing more to do here except log the interruption.
        log.info("Interrupted by user — %d images downloaded this session.", total_downloaded)
    except Exception as exc:
        log.exception("Unexpected browser error: %s", exc)
        return 1

    if total_downloaded == 0 and not all_upload_rows:
        log.warning("No images were downloaded. Check selectors or login status.")
        return 0

    log.info("All keywords complete — %d total images downloaded", total_downloaded)

    # ═══════════════════════════════════════════════════════════════════════════
    # STAGE 8: Excel Report (single report for ALL keywords)
    # ═══════════════════════════════════════════════════════════════════════════
    _dest_slug = (
        keywords[0].strip().lower().replace(" ", "_")
    ) if keywords else "run"
    report_path = cfg.download_folder / f"upload_report_{_dest_slug}.xlsx"
    report_drive_link: str | None = None

    existing_report_rows = read_existing_report(report_path)

    if all_upload_rows or existing_report_rows:
        write_excel_report(all_upload_rows, report_path, existing_rows=existing_report_rows)
        report_drive_link = update_drive_file(report_path)
        if report_drive_link:
            log.info("Excel report uploaded/updated → Drive: %s", report_drive_link)

    # ═══════════════════════════════════════════════════════════════════════════
    # STAGE 9: Summary
    # ═══════════════════════════════════════════════════════════════════════════
    log.info("=" * 64)
    log.info("Done.")
    log.info("  Keywords   : %d", len(keywords))
    log.info("  Downloaded : %d", total_downloaded)
    log.info("  Uploaded   : %d  → Google Drive", len(all_upload_rows))
    if report_drive_link:
        log.info("  Report     : %s", report_drive_link)
    else:
        log.info("  Report     : %s", report_path)
    log.info("  Folder     : %s", cfg.download_folder.resolve())
    log.info("=" * 64)

    return 0


if __name__ == "__main__":
    sys.exit(main())
