"""
scheduler.py — Production watchdog for the Adobe Stock pipeline.

Retry schedule after a download-failure exit (exit code 2):
    Retry 1 → wait 5 hours
    Retry 2 → wait 3 hours
    Retry 3+ → wait 1 hour  (polls indefinitely)

On every wake-up the scheduler:
  1. Checks that no stale main.py process is still running (PID guard).
  2. Launches main.py as a subprocess, streaming its stdout/stderr live.
  3. Re-reads run_state.json to get the failure cursor written by main.py.
  4. Decides whether to stop (success / hard error) or sleep & retry.

Exit codes from main.py:
    0   — full pipeline success; scheduler stops.
    2   — auto-logout after 5 consecutive download failures; scheduler retries.
    1   — unexpected crash / config error; scheduler stops for investigation.
    -N  — process killed by signal N (e.g. Ctrl+C = -2); scheduler stops cleanly.

Usage:
    python scheduler.py            # fresh start (ignores old state)
    python scheduler.py --resume   # honour existing state (skips wait if overdue)
    python scheduler.py --fresh    # force reset even if a failed state exists
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from state_manager import load_state, save_state, reset_state

# ─────────────────────────────────────────────────────────────────────────────
# RETRY SCHEDULE
# Index 0 → first retry delay, index 1 → second, index 2+ → all subsequent.
# ─────────────────────────────────────────────────────────────────────────────
_RETRY_DELAYS_SECONDS = [
    5 * 3600,   # retry 1 : 5 hours
    3 * 3600,   # retry 2 : 3 hours
    1 * 3600,   # retry 3+ : 1 hour (repeated)
]
_SLEEP_TICK = 60        # wake up every 60 s while waiting to log progress
_LOG_FILE   = Path("scheduler.log")

log = logging.getLogger("adobe_tool.scheduler")
_shutdown = False       # set True by SIGTERM / SIGINT


# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

def _setup_logging() -> None:
    fmt = logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(name)-24s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    rotating = logging.handlers.RotatingFileHandler(
        _LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    rotating.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(console)
    root.addHandler(rotating)


# ─────────────────────────────────────────────────────────────────────────────
# SIGNAL HANDLING
# ─────────────────────────────────────────────────────────────────────────────

def _on_signal(signum: int, _frame) -> None:
    global _shutdown
    log.warning("Signal %d received — will stop after current tick.", signum)
    _shutdown = True


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _retry_delay(retry_count: int) -> int:
    idx = min(retry_count, len(_RETRY_DELAYS_SECONDS) - 1)
    return _RETRY_DELAYS_SECONDS[idx]


def _sleep_until(target: datetime) -> None:
    """Sleep in _SLEEP_TICK-second ticks, logging a countdown each tick."""
    global _shutdown
    while not _shutdown:
        now = datetime.now(timezone.utc)
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            break
        chunk = min(_SLEEP_TICK, remaining)
        time.sleep(chunk)
        remaining -= chunk
        if remaining > 0:
            h, rem = divmod(int(remaining), 3600)
            m, s   = divmod(rem, 60)
            if h:
                log.info("Next retry in %dh %02dm %02ds …", h, m, s)
            elif m:
                log.info("Next retry in %dm %02ds …", m, s)
            else:
                log.info("Next retry in %ds …", s)


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


# ─────────────────────────────────────────────────────────────────────────────
# SUBPROCESS LAUNCHER
# ─────────────────────────────────────────────────────────────────────────────

def _run_main(state) -> int:
    """
    Launch main.py as a child process, wait for it to finish, and return
    its exit code.

    The PID is written to state immediately after launch (stale-process
    guard on scheduler restart).  After the process exits we RELOAD the
    state file — main.py may have updated it — and clear the PID so
    future stale-PID checks don't false-positive.
    """
    log.info("=" * 64)
    log.info("Launching main.py  (retry_count=%d)", state.retry_count)
    if state.failed_keyword:
        log.info(
            "Resuming from keyword %d: %r",
            (state.failed_keyword_index or 0) + 1,
            state.failed_keyword,
        )
    log.info("=" * 64)

    proc = subprocess.Popen([sys.executable, "main.py"])
    state.pid = proc.pid
    save_state(state)
    log.info("main.py started (PID %d)", proc.pid)

    proc.wait()

    # Reload what main.py wrote (failure cursor, status, etc.) then just
    # clear the PID.  Saving the original `state` object here would
    # overwrite the failure data that main.py just persisted.
    current = load_state()
    current.pid = None
    save_state(current)

    log.info("main.py exited  (code=%d)", proc.returncode)
    return proc.returncode


# ─────────────────────────────────────────────────────────────────────────────
# MAIN SCHEDULER LOOP
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    _setup_logging()
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT,  _on_signal)

    parser = argparse.ArgumentParser(
        description="Adobe Stock pipeline scheduler with automatic retry backoff."
    )
    parser.add_argument(
        "--resume", action="store_true",
        help="Honour the existing state file; skip the sleep if next_retry_at is past.",
    )
    parser.add_argument(
        "--fresh", action="store_true",
        help="Ignore saved state and start the pipeline from scratch.",
    )
    args = parser.parse_args()

    log.info("Adobe Stock Scheduler starting (PID %d)", os.getpid())

    # ── Load or initialise state ─────────────────────────────────────────────
    if args.fresh:
        state = reset_state()
        log.info("Fresh start — state reset to idle")
    else:
        state = load_state()
        log.info(
            "State loaded — status=%s  retry_count=%d  failed_keyword=%r",
            state.status, state.retry_count, state.failed_keyword or "—",
        )

    # ── Stale-process guard ──────────────────────────────────────────────────
    if state.status == "running" and _pid_alive(state.pid):
        log.error(
            "main.py appears to still be running (PID %d). "
            "Stop it first or run with --fresh.",
            state.pid,
        )
        sys.exit(1)

    # ── If resuming and next_retry_at is still in the future, honour it ──────
    if args.resume and state.status == "failed" and state.next_retry_at:
        try:
            next_retry = datetime.fromisoformat(state.next_retry_at)
            if datetime.now(timezone.utc) < next_retry:
                log.info(
                    "Resuming — sleeping until scheduled retry at %s UTC",
                    next_retry.strftime("%Y-%m-%d %H:%M:%S"),
                )
                _sleep_until(next_retry)
        except ValueError:
            pass   # malformed timestamp → proceed immediately

    # ════════════════════════════════════════════════════════════════════════
    # RETRY LOOP
    # ════════════════════════════════════════════════════════════════════════
    while not _shutdown:

        exit_code = _run_main(state)
        state = load_state()   # re-read state written by main.py

        # ── 0: Full success ──────────────────────────────────────────────
        if exit_code == 0:
            log.info("┌──────────────────────────────────────────────┐")
            log.info("│  Pipeline completed successfully ✓            │")
            log.info("└──────────────────────────────────────────────┘")
            break

        # ── 2: Auto-logout after 5 consecutive download failures ─────────
        if exit_code == 2:
            delay_s   = _retry_delay(state.retry_count)
            delay_h   = delay_s / 3600
            next_time = datetime.now(timezone.utc) + timedelta(seconds=delay_s)

            state.retry_count  += 1
            state.next_retry_at = next_time.isoformat()
            save_state(state)

            log.warning("─" * 64)
            log.warning(
                "DOWNLOAD FAILURES — keyword: %r  (index %s)",
                state.failed_keyword or "unknown",
                state.failed_keyword_index if state.failed_keyword_index is not None else "?",
            )
            log.warning(
                "Retry #%d in %.1f hour(s)  →  %s UTC",
                state.retry_count, delay_h,
                next_time.strftime("%Y-%m-%d %H:%M:%S"),
            )
            log.warning("─" * 64)

            if not _shutdown:
                _sleep_until(next_time)
            continue

        # ── Negative exit code: process killed by a signal (e.g. Ctrl+C) ─
        if exit_code < 0:
            try:
                sig_name = signal.Signals(-exit_code).name
            except ValueError:
                sig_name = str(-exit_code)
            if _shutdown:
                # The scheduler received the same Ctrl+C — clean stop.
                log.info(
                    "main.py stopped by signal %s (same Ctrl+C) — shutting down.",
                    sig_name,
                )
            else:
                # Unexpected signal kill (OOM killer, etc.) — log and stop.
                log.error(
                    "main.py was killed by signal %s unexpectedly — "
                    "stopping scheduler for investigation.",
                    sig_name,
                )
            break

        # ── 1 / other: Unexpected crash — stop for manual investigation ──
        log.error(
            "main.py exited with code %d — stopping scheduler. "
            "Review the logs above before restarting.",
            exit_code,
        )
        sys.exit(exit_code)

    if _shutdown:
        log.info("Scheduler stopped by signal.")


if __name__ == "__main__":
    main()
