"""
state_manager.py — Persistent run-state for the Adobe Stock scheduler.

The state file records which keyword failed, how many retries have been
attempted, and when the next retry is scheduled.  It is written atomically
(write to a temp file, then os.replace) so a crash never leaves a
half-written file that would corrupt the resume logic.

State machine:
    idle  ──► running ──► success
                  │
                  └──► failed ──► (scheduler waits) ──► running …
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

STATE_FILE = Path(os.getenv("ADOBE_STATE_FILE", "run_state.json"))
log = logging.getLogger("adobe_tool.state")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunState:
    # ── Core status ──────────────────────────────────────────────────────────
    status: str = "idle"            # idle | running | failed | success
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    # ── Timing ───────────────────────────────────────────────────────────────
    started_at: Optional[str] = None
    last_updated_at: Optional[str] = None
    next_retry_at: Optional[str] = None

    # ── Retry tracking ───────────────────────────────────────────────────────
    retry_count: int = 0            # total retries attempted so far

    # ── Resume cursor ────────────────────────────────────────────────────────
    failed_keyword: Optional[str] = None
    failed_keyword_index: Optional[int] = None   # 0-based index into keywords list
    keywords_completed: List[str] = field(default_factory=list)

    # ── Progress ───────────────────────────────────────────────────────────
    images_completed: int = 0       # total images downloaded so far this run

    # ── Diagnostics ──────────────────────────────────────────────────────────
    consecutive_dl_failures: int = 0
    error_message: Optional[str] = None
    pid: Optional[int] = None


# ─────────────────────────────────────────────────────────────────────────────

def load_state(path: Path = STATE_FILE) -> RunState:
    """
    Load RunState from *path*.

    Returns a fresh idle RunState when the file is missing, empty, or
    contains JSON that cannot be decoded — never raises.
    """
    if not path.exists():
        return RunState()
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return RunState()
        data = json.loads(raw)
        valid = RunState.__dataclass_fields__.keys()
        return RunState(**{k: v for k, v in data.items() if k in valid})
    except Exception as exc:
        log.warning("State file %s unreadable (%s) — starting fresh", path, exc)
        return RunState()


def save_state(state: RunState, path: Path = STATE_FILE) -> None:
    """
    Atomically write *state* to *path*.

    Uses a sibling temp file + os.replace so readers never see a partial
    write, even if the process is killed mid-write.
    """
    state.last_updated_at = _utc_now()
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(
            json.dumps(asdict(state), indent=2, default=str),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        log.debug(
            "State saved — status=%s keyword=%r retry=%d",
            state.status,
            state.failed_keyword,
            state.retry_count,
        )
    except Exception as exc:
        log.error("Could not save state to %s: %s", path, exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def reset_state(path: Path = STATE_FILE) -> RunState:
    """Clear state file and return a fresh RunState."""
    fresh = RunState()
    save_state(fresh, path)
    return fresh
