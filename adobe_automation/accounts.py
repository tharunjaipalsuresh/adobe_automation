"""
accounts.py — Multi-account (one city per account) management for parallel runs.

Each account is a self-contained env file under accounts/<slug>.env, seeded from
the base .env (so it inherits shared secrets: OPEN_API_KEY, LOGIN_PASSWORD,
DASHBOARD_PASSWORD, Google client/token paths, …) and then given per-account
isolation so parallel runs never clobber each other:

    DOWNLOAD_FOLDER = downloads/<slug>     (separate images per city)
    SESSION_FILE    = .session_<slug>.json (separate Adobe login session)
    ACCOUNT_LABEL   = <display name>

At run time each job is launched with:
    ADOBE_ENV_FILE   = accounts/<slug>.env
    ADOBE_STATE_FILE = accounts/<slug>.run_state.json   (separate progress/stop state)

Shared across all accounts: the OpenAI key, the single Google token.json, and
the Adobe password (same password, different email per city).
"""

from __future__ import annotations

import re
from pathlib import Path

from dotenv import dotenv_values

from env_manager import ENV_PATH, set_raw

BASE_DIR = Path(__file__).parent
ACCOUNTS_DIR = BASE_DIR / "accounts"


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return s or "account"


def account_env_path(slug: str) -> Path:
    return ACCOUNTS_DIR / f"{slug}.env"


def account_state_path(slug: str) -> Path:
    return ACCOUNTS_DIR / f"{slug}.run_state.json"


def list_accounts() -> list[dict]:
    """Return [{name, label}] for every accounts/<slug>.env, sorted by slug."""
    if not ACCOUNTS_DIR.exists():
        return []
    out = []
    for p in sorted(ACCOUNTS_DIR.glob("*.env")):
        slug = p.stem
        vals = dotenv_values(p)
        out.append({"name": slug, "label": vals.get("ACCOUNT_LABEL") or slug})
    return out


def create_account(label: str) -> str:
    """Create accounts/<slug>.env seeded from the base .env + per-account isolation.
    Returns the slug. If it already exists, returns the existing slug untouched."""
    slug = slugify(label)
    ACCOUNTS_DIR.mkdir(exist_ok=True)
    path = account_env_path(slug)
    if not path.exists():
        base = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
        path.write_text(base, encoding="utf-8")
        set_raw(path, {
            "ACCOUNT_LABEL": label.strip() or slug,
            "DOWNLOAD_FOLDER": f"downloads/{slug}",
            "SESSION_FILE": f".session_{slug}.json",
        })
    return slug


def delete_account(slug: str) -> None:
    for p in (account_env_path(slug), account_state_path(slug)):
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
