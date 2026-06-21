"""
config.py \u2014 Centralised configuration loaded from .env.

All tuneable values live here. No other module should call os.getenv directly.

Configuration is validated at startup \u2014 missing required values raise
EnvironmentError immediately rather than failing silently during the run.

Selector Overrides:
  Any CSS selector can be overridden via SELECTOR_<KEY>=value in .env.
  This allows adapting to Adobe Stock DOM changes without modifying code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(os.getenv("ADOBE_ENV_FILE", ".env"), override=True)


def _require(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val:
        raise EnvironmentError(
            f"Required env var '{key}' is missing or empty. "
            f"Check your .env file."
        )
    return val


def _optional(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


def _bool(key: str, default: bool = False) -> bool:
    return os.getenv(key, str(default)).strip().lower() in ("1", "true", "yes")


def _float(key: str, default: float = 1.0) -> float:
    try:
        return float(os.getenv(key, str(default)))
    except ValueError:
        return default


def _int(key: str, default: int = 1) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except ValueError:
        return default


@dataclass
class Config:
    # -------------------------------------------------------------------------
    # Required
    # -------------------------------------------------------------------------
    base_url: str
    search_query: str

    # -------------------------------------------------------------------------
    # Download settings
    # -------------------------------------------------------------------------
    max_images: int = 10
    download_folder: Path = field(default_factory=lambda: Path.home() / "Downloads" / "adobe_stock")

    # -------------------------------------------------------------------------
    # Optional login  (only use credentials for accounts you own + authorize)
    # -------------------------------------------------------------------------
    login_email: str = ""
    login_password: str = ""
    session_file: Path = Path(".session_state.json")

    # -------------------------------------------------------------------------
    # Browser
    # -------------------------------------------------------------------------
    headless: bool = False
    scroll_count: int = 3

    # -------------------------------------------------------------------------
    # Timing  (all in seconds)
    # -------------------------------------------------------------------------
    min_delay: float = 1.5
    max_delay: float = 3.5
    rate_limit_delay: float = 1.0
    request_timeout: float = 90.0

    # -------------------------------------------------------------------------
    # AI image scoring
    # -------------------------------------------------------------------------
    openai_api_key: str = ""
    score_threshold: float = 7.0   # images scoring below this are skipped (1–10)

    # -------------------------------------------------------------------------
    # Pagination
    # -------------------------------------------------------------------------
    max_pages: int = 100
    max_consecutive_skips: int = 20  # bail on a keyword after this many LLM rejects in a row

    # -------------------------------------------------------------------------
    # Retry
    # -------------------------------------------------------------------------
    max_retries: int = 3

    # -------------------------------------------------------------------------
    # Selectors  (override via env if the site changes its DOM)
    # -------------------------------------------------------------------------
    selectors: dict = field(default_factory=dict)

    def __post_init__(self):
        self.download_folder = Path(self.download_folder)
        self.session_file = Path(self.session_file)
        self.download_folder.mkdir(parents=True, exist_ok=True)

        # Default selectors — prefer data-* and aria attributes over brittle
        # class names. Override any key via SELECTOR_<KEY>=value in .env.
        defaults = {
            "search_input": (
                'input[name="k"], '
                '#search-typeahead-input, '
                'input[type="search"][placeholder*="Search"], '
                'input[aria-label*="Search"]'
            ),
            "search_submit": (
                'button[type="submit"][aria-label*="Search"], '
                'button[type="submit"]'
            ),
            "cookie_accept": (
                "#onetrust-accept-btn-handler, "
                'button[data-id="onetrust-accept-btn-handler"]'
            ),
            "sign_in_button": (
                '[data-testid="header-sign-in"], '
                'a[href*="signin"], '
                'button:text("Sign in")'
            ),
            "email_input":    'input[type="email"]:visible, input[name="email"]:visible, input[name="username"]:visible',
            # Adobe IMS keeps a hidden <input name="passwd" aria-hidden="true">
            # in the DOM on the email screen. The :visible filter is mandatory
            # so .first does not lock onto that hidden placeholder before the
            # form transitions to the password step.
            "password_input": 'input[type="password"]:visible, input[name="password"]:visible, input[name="passwd"]:visible',
            "login_submit":   'button[type="submit"]',
            "logged_in_indicator": (
                '[data-testid="header-avatar"], '
                '[aria-label*="Account"], '
                '.profile-icon'
            ),
            # Image result selectors — ordered from most-specific to broadest
            "result_images": (
                'img[data-testid*="thumbnail"], '
                '.js-search-result-thumbnail img, '
                '[class*="SearchResult"] img, '
                '[class*="result"] img[src*="ftcdn"], '
                'img[src*="fotolia"], '
                'img[src*="as2.ftcdn"]'
            ),
            "lazy_src_attr":  "data-src",
            "title_attr":     "alt",
            # CAPTCHA presence — used to detect and stop gracefully, not bypass
            "captcha_indicator": (
                'iframe[src*="recaptcha"], '
                'iframe[src*="hcaptcha"], '
                '#captcha-container, '
                '[class*="captcha"]'
            ),
            # Download button — visible in the detail panel after clicking an image card
            "download_button": (
                'button[data-testid*="download"]:visible, '
                'a[data-testid*="download"]:visible, '
                'button:text-matches("(Re-)?[Dd]ownload"):visible, '
                '[class*="DownloadButton"]:visible, '
                '[class*="download-button"]:visible'
            ),
            # Pagination — next-page button
            "next_page_button": (
                'button[data-testid="pagination-next"], '
                'button[aria-label="Next page"], '
                'button[aria-label*="next" i], '
                'a[aria-label*="Next page" i], '
                '[class*="pagination" i] button:last-of-type, '
                '[class*="Pagination"] button:last-of-type, '
                'nav[aria-label*="pagination" i] button:last-child'
            ),
        }

        # Allow per-selector overrides from .env: SELECTOR_RESULT_IMAGES=...
        for key, default_val in defaults.items():
            env_key = f"SELECTOR_{key.upper()}"
            self.selectors[key] = os.getenv(env_key, default_val)

    @property
    def has_login(self) -> bool:
        return bool(self.login_email and self.login_password)


def load_config() -> Config:
    """Build and validate Config from environment."""
    return Config(
        openai_api_key=_optional("OPEN_API_KEY"),
        score_threshold=_float("SCORE_THRESHOLD", 7.0),
        base_url=_require("BASE_URL"),
        search_query=_require("SEARCH_QUERY"),
        max_images=_int("MAX_IMAGES", 10),
        download_folder=Path(_optional("DOWNLOAD_FOLDER", str(Path.home() / "Downloads" / "adobe_stock"))),
        login_email=_optional("LOGIN_EMAIL"),
        login_password=_optional("LOGIN_PASSWORD"),
        session_file=Path(_optional("SESSION_FILE", ".session_state.json")),
        headless=_bool("HEADLESS", False),
        scroll_count=_int("SCROLL_COUNT", 3),
        max_pages=_int("MAX_PAGES", 100),
        max_consecutive_skips=_int("MAX_CONSECUTIVE_SKIPS", 20),
        min_delay=_float("MIN_DELAY_S", 1.5),
        max_delay=_float("MAX_DELAY_S", 3.5),
        rate_limit_delay=_float("RATE_LIMIT_DELAY_S", 1.0),
        request_timeout=_float("REQUEST_TIMEOUT_S", 90.0),
        max_retries=_int("MAX_RETRIES", 3),
    )
