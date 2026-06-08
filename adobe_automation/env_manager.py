"""
env_manager.py — Read/write the whitelisted .env fields exposed by the dashboard.

Only the keys in FIELDS are ever read or written by the web UI.  Secrets that
are NOT in this list (OPEN_API_KEY, LOGIN_PASSWORD, DASHBOARD_PASSWORD, the
GDRIVE_CLIENT_SECRET / TOKEN_FILE paths) stay in the .env file and are never
shown to or editable from the browser.

Writes are *surgical*: each KEY=value line is rewritten in place, preserving the
file's comments, section banners, and inline comments.  Keys not already present
are appended at the end.
"""

from __future__ import annotations

import re
from pathlib import Path

from dotenv import dotenv_values

ENV_PATH = Path(__file__).parent / ".env"

# ──────────────────────────────────────────────────────────────────────────────
# Form field definitions — drives both the .env whitelist AND the HTML form.
# `key` must match the .env variable name read by config.py / the pipeline.
# ──────────────────────────────────────────────────────────────────────────────
FIELDS = [
    {"key": "SEARCH_QUERY",        "label": "Search keywords (comma-separated)", "type": "text",     "section": "Search"},
    {"key": "SCORE_THRESHOLD",     "label": "Score threshold (1–10)",            "type": "number",   "section": "Scoring", "step": "0.5"},
    {"key": "MAX_IMAGES",          "label": "Max images per keyword",            "type": "number",   "section": "Download"},
    {"key": "DOWNLOAD_FOLDER",     "label": "Download folder",                   "type": "text",     "section": "Download"},
    {"key": "UPSCALE",             "label": "Upscale downloaded images",         "type": "checkbox", "section": "Upscaling"},
    {"key": "UPSCALE_TARGET_WIDTH","label": "Upscale target width (px)",         "type": "number",   "section": "Upscaling"},
    {"key": "LOGIN_EMAIL",         "label": "Adobe login email",                 "type": "text",     "section": "Login"},
    {"key": "SCROLL_COUNT",        "label": "Scrolls per page",                  "type": "number",   "section": "Pagination"},
    {"key": "MAX_PAGES",           "label": "Max pages per keyword",             "type": "number",   "section": "Pagination"},
    {"key": "MIN_DELAY_S",         "label": "Min delay between actions (s)",     "type": "number",   "section": "Timing", "step": "0.1"},
    {"key": "MAX_DELAY_S",         "label": "Max delay between actions (s)",     "type": "number",   "section": "Timing", "step": "0.1"},
    {"key": "RATE_LIMIT_DELAY_S",  "label": "Delay between downloads (s)",        "type": "number",   "section": "Timing", "step": "0.1"},
    {"key": "REQUEST_TIMEOUT_S",   "label": "Request timeout (s)",               "type": "number",   "section": "Timing"},
    {"key": "MAX_RETRIES",         "label": "Max retries",                       "type": "number",   "section": "Retry"},
    {"key": "GDRIVE_FOLDER_ID",    "label": "Google Drive folder ID",            "type": "text",     "section": "Google Drive"},
]

WHITELIST = [f["key"] for f in FIELDS]
_FIELD_BY_KEY = {f["key"]: f for f in FIELDS}

# Matches:  [indent][export ]KEY = value [ # inline comment]
# Inline comment must be preceded by whitespace ( #...) so a '#' inside a value
# is never mistaken for a comment.  Our whitelisted values never contain '#'.
_LINE_RE = re.compile(
    r"^(?P<indent>\s*)"
    r"(?P<export>export\s+)?"
    r"(?P<key>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P<sep>\s*=\s*)"
    r"(?P<val>[^#\n]*?)"
    r"(?P<comment>\s+#.*)?"
    r"\s*$"
)


def read_form_values(path: Path = ENV_PATH) -> dict:
    """Return {key: value} for every whitelisted field, typed for the UI.

    Checkbox fields return a bool; everything else returns a string.  Missing
    keys fall back to "" (or DOWNLOAD_DIR for DOWNLOAD_FOLDER, since the older
    .env used that name).
    """
    raw = dotenv_values(path) if path.exists() else {}
    out: dict = {}
    for f in FIELDS:
        key = f["key"]
        val = raw.get(key)
        if val is None and key == "DOWNLOAD_FOLDER":
            val = raw.get("DOWNLOAD_DIR")  # legacy key name
        if f["type"] == "checkbox":
            out[key] = (str(val).strip().lower() in ("1", "true", "yes", "on")) if val is not None else False
        else:
            out[key] = val if val is not None else ""
    return out


def _write_pairs(path: Path, clean: dict) -> None:
    """Replace/append KEY=value lines for every key in *clean*, preserving the
    file's comments and layout. Keys not in *clean* are left untouched."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set = set()
    out_lines: list[str] = []

    for line in lines:
        m = _LINE_RE.match(line)
        if m and m.group("key") in clean:
            key = m.group("key")
            out_lines.append(
                f"{m.group('indent')}"
                f"{m.group('export') or ''}"
                f"{key}{m.group('sep')}{clean[key]}"
                f"{m.group('comment') or ''}"
            )
            seen.add(key)
        else:
            out_lines.append(line)

    missing = [k for k in clean if k not in seen]
    if missing:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        for k in missing:
            out_lines.append(f"{k}={clean[k]}")

    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def write_env(updates: dict, path: Path = ENV_PATH) -> None:
    """Write whitelisted *updates* back to .env, preserving comments/layout.

    `updates` values may be str or bool; checkbox fields are normalised to
    'true'/'false'.  Keys absent from `updates` are left untouched.
    """
    clean: dict = {}
    for key, val in updates.items():
        if key not in WHITELIST:
            continue
        if _FIELD_BY_KEY[key]["type"] == "checkbox":
            truthy = val is True or str(val).strip().lower() in ("1", "true", "yes", "on")
            clean[key] = "true" if truthy else "false"
        else:
            clean[key] = str(val)
    _write_pairs(path, clean)


def set_raw(path: Path, mapping: dict) -> None:
    """Set arbitrary (non-whitelisted) KEY=value pairs in an env file.

    Used to write per-account isolation keys (SESSION_FILE, ACCOUNT_LABEL, …)
    that are not part of the user-facing form.
    """
    _write_pairs(path, {k: str(v) for k, v in mapping.items()})
