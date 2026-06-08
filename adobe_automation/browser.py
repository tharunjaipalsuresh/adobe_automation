"""
browser.py — Playwright-based browser automation for Adobe Stock.

Architecture
────────────
This module owns the entire browser lifecycle:
  1. Launch → stealth-patched Chromium context
  2. Session restore/save (cookies + localStorage)
  3. Login (optional, credential-gated)
  4. Search → scroll → collect image metadata
  5. Click → download → verify

Key Design Decisions
────────────────────
• Synchronous Playwright API (playwright.sync_api) — keeps the calling code
  linear; no asyncio plumbing needed.
• Session persistence via context.storage_state() → .session_state.json. Avoids
  re-login on every run.
• Element re-location by stock_id before every click — Adobe's virtualized grid
  recycles DOM nodes during scroll, so stale element references are a known
  problem. The code re-finds the correct card in real-time.
• Post-download stock_id verification — the filename from Adobe's CDN is the
  single source of truth; any mismatch with the expected ID is rejected.
• Direct URL navigation as fallback — if the grid click fails entirely, we
  bypass the DOM and navigate to ?asset_id={id} directly.

Compliance
──────────
• Login only attempted when LOGIN_EMAIL + LOGIN_PASSWORD are set in .env.
• CAPTCHA detected → script stops, asks user to intervene. No bypass attempted.
• MFA / 2-FA prompts → early exit with clear message.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Optional

from PIL import Image as _PILImage

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PWTimeout,
    sync_playwright,
)

from config import Config
from utils import human_delay

log = logging.getLogger("adobe_tool.browser")

# ═══════════════════════════════════════════════════════════════════════════════
# CONSTANTS & PATTERNS
# ═══════════════════════════════════════════════════════════════════════════════

# Matches the Adobe Stock numeric ID embedded in filenames and thumbnail URLs.
# Examples:
#   "AdobeStock_323302793.jpeg" → 323302793
#   "960_F_323302793_abc.jpg"   → 323302793
#   "/189067134?ref=..."        → 189067134
_ADOBE_ID_RE = re.compile(r'(?:AdobeStock[_-]|[_/])([0-9]{7,12})(?=[^0-9]|$)', re.IGNORECASE)


# ═══════════════════════════════════════════════════════════════════════════════
# STEALTH INIT SCRIPT
# Applied via context.add_init_script so it runs before any page JS,
# including fingerprinting libraries loaded by the target site.
# ═══════════════════════════════════════════════════════════════════════════════

_STEALTH_JS = """
// 1. Hide the automation flag — most reliable single signal
Object.defineProperty(navigator, 'webdriver', {get: () => undefined, configurable: true});

// 2. Realistic plugin list (headless Chrome exposes zero plugins)
(function () {
  const _p = [
    {name: 'Chrome PDF Plugin',  filename: 'internal-pdf-viewer',            description: 'Portable Document Format'},
    {name: 'Chrome PDF Viewer',  filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: ''},
    {name: 'Native Client',      filename: 'internal-nacl-plugin',           description: ''},
  ];
  Object.defineProperty(navigator, 'plugins', {
    get() { return Object.assign([..._p], {item: i => _p[i] ?? null, namedItem: n => _p.find(p => p.name === n) ?? null}); },
    configurable: true,
  });
  Object.defineProperty(navigator, 'mimeTypes', {
    get() { return {length: 2, item: () => null, namedItem: () => null}; },
    configurable: true,
  });
})();

// 3. Chrome runtime stub (absent in headless — detected by ad-tech SDKs)
if (!window.chrome) {
  window.chrome = {runtime: {}, loadTimes: () => {}, csi: () => {}, app: {}};
}

// 4. Notification permissions query — common probe by fingerprinting libraries
const _origPermQuery = navigator.permissions.query.bind(navigator.permissions);
navigator.permissions.query = params =>
  params.name === 'notifications'
    ? Promise.resolve({state: Notification.permission, onchange: null})
    : _origPermQuery(params);

// 5. Consistent language list matching the context locale
Object.defineProperty(navigator, 'languages', {
  get: () => ['en-IN', 'en-US', 'en'],
  configurable: true,
});

// 6. Subtle canvas fingerprint noise — changes the hash each session without
//    altering visible rendering (one LSB flip on one random pixel).
(function () {
  const _orig = HTMLCanvasElement.prototype.toDataURL;
  HTMLCanvasElement.prototype.toDataURL = function (type, quality) {
    const ctx = this.getContext && this.getContext('2d');
    if (ctx && this.width > 16 && this.height > 16) {
      const x = (Math.random() * this.width)  | 0;
      const y = (Math.random() * this.height) | 0;
      const d = ctx.getImageData(x, y, 1, 1);
      d.data[0] ^= 1;
      ctx.putImageData(d, x, y);
    }
    return _orig.apply(this, arguments);
  };
})();

// 7. WebGL vendor/renderer — headless reports "Google SwiftShader" which is
//    a known bot signal; spoof to a common real GPU string.
(function () {
  const _getParam = WebGLRenderingContext.prototype.getParameter;
  WebGLRenderingContext.prototype.getParameter = function (param) {
    if (param === 37445) return 'Intel Inc.';
    if (param === 37446) return 'Intel Iris OpenGL Engine';
    return _getParam.apply(this, arguments);
  };
  const _getParam2 = WebGL2RenderingContext.prototype.getParameter;
  WebGL2RenderingContext.prototype.getParameter = function (param) {
    if (param === 37445) return 'Intel Inc.';
    if (param === 37446) return 'Intel Iris OpenGL Engine';
    return _getParam2.apply(this, arguments);
  };
})();
"""


# ═══════════════════════════════════════════════════════════════════════════════
# SESSION PERSISTENCE
# ═══════════════════════════════════════════════════════════════════════════════

# Markers in localStorage VALUES indicating a stuck checkout/payment state.
# We strip ONLY entries whose value contains these — preserving legitimate
# subscription keys like coreCheckout-stateData and unlimitedPlanInfo.
_STALE_LS_VALUE_MARKERS = (
    "unlimitedPlanRegionRestriction",
    "Purchase unsuccessful",
    '"halt":true',
)


def _is_stale_ls_entry(value: str) -> bool:
    if not value:
        return False
    return any(m in value for m in _STALE_LS_VALUE_MARKERS)


def _save_session(context: BrowserContext, path: Path) -> None:
    state = context.storage_state()
    # Strip ONLY localStorage entries whose value carries the stuck-checkout
    # payload. Legitimate plan / subscription keys are preserved.
    stripped = 0
    for origin in state.get("origins", []):
        before = origin.get("localStorage", [])
        kept = [item for item in before if not _is_stale_ls_entry(item.get("value", ""))]
        stripped += len(before) - len(kept)
        origin["localStorage"] = kept
    if stripped:
        log.info("Session save: stripped %d stuck-checkout localStorage entry(ies)", stripped)
    path.write_text(json.dumps(state, indent=2))
    log.info("Session saved → %s", path)


def _load_session(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    log.info("Restoring session from %s", path)
    state = json.loads(path.read_text())

    # Strip ONLY entries whose value carries the stuck "Purchase unsuccessful"
    # payload. Plan / subscription keys are kept intact so paid accounts can
    # actually download.
    cleaned = 0
    for origin in state.get("origins", []):
        kept = []
        for item in origin.get("localStorage", []):
            if _is_stale_ls_entry(item.get("value", "")):
                log.debug("Dropping stuck localStorage entry: %s", item.get("name"))
                cleaned += 1
            else:
                kept.append(item)
        origin["localStorage"] = kept

    if cleaned:
        log.info("Stripped %d stuck-checkout localStorage entry(ies) from session", cleaned)
    return state


# ═══════════════════════════════════════════════════════════════════════════════
# CAPTCHA DETECTION — stop and inform, NEVER bypass
# ═══════════════════════════════════════════════════════════════════════════════

def _check_for_captcha(page: Page, cfg: Config) -> None:
    """
    Detect common CAPTCHA frames on the page.

    If found, raise RuntimeError so the caller can surface a clear message.
    This tool does NOT attempt any CAPTCHA bypass — doing so would violate the
    operator's terms of service and potentially applicable law.
    """
    try:
        indicator = page.locator(cfg.selectors["captcha_indicator"])
        if indicator.count() > 0:
            raise RuntimeError(
                "CAPTCHA detected on the page.\n"
                "This script does not bypass CAPTCHAs.\n"
                "Options:\n"
                "  1. Run with HEADLESS=false and solve it manually.\n"
                "  2. Wait and retry later (the site may be rate-limiting your IP).\n"
                "  3. Use the site's official API if one exists."
            )
    except PWTimeout:
        pass  # locator timed out → no CAPTCHA visible


# ═══════════════════════════════════════════════════════════════════════════════
# COOKIE CONSENT
# ═══════════════════════════════════════════════════════════════════════════════

def _dismiss_cookie_banner(page: Page, cfg: Config) -> None:
    """Accept the cookie consent banner if it appears (GDPR / PDPA compliance UI)."""
    try:
        banner = page.locator(cfg.selectors["cookie_accept"]).first
        if banner.is_visible(timeout=4_000):
            log.info("Cookie consent banner detected — accepting")
            banner.click()
            page.wait_for_timeout(800)
    except PWTimeout:
        log.debug("No cookie banner visible")
    except Exception as exc:
        log.debug("Cookie banner handling: %s", exc)


# ═══════════════════════════════════════════════════════════════════════════════
# GENERIC POPUP / OVERLAY DISMISSAL
# ═══════════════════════════════════════════════════════════════════════════════

# Ordered from most specific (aria / data attrs) to broadest (class substrings).
# Short timeouts are intentional — we never want to block the main flow.
_POPUP_CLOSE_SELECTORS = [
    # ── Adobe Stock .mti-modal (e.g. "Purchase unsuccessful", payment errors) ──
    # These modals have no role="dialog" so they escape all scoped selectors.
    # The download panel never appears as .mti-modal, so matching all buttons
    # inside it is safe.
    '.mti-modal button:visible',
    '[class*="modal--with-header"] button:visible',
    # Aria-labeled close buttons — scoped to popup/dialog containers ONLY.
    # Bare 'button[aria-label="close"]' is intentionally NOT here because the
    # Adobe Stock image-detail / download panel has its own close button with
    # that label — matching it would close the panel we want to interact with.
    '[role="dialog"] button[aria-label="Close"]:visible',
    '[role="dialog"] button[aria-label="close"]:visible',
    '[class*="modal" i] button[aria-label="Close"]:visible',
    '[class*="modal" i] button[aria-label="close"]:visible',
    '[class*="overlay" i] button[aria-label="Close"]:visible',
    '[class*="overlay" i] button[aria-label="close"]:visible',
    '[class*="popup" i] button[aria-label="Close"]:visible',
    '[class*="popup" i] button[aria-label="close"]:visible',
    # Broader aria-label patterns still scoped
    '[role="dialog"] button[aria-label*="Close" i]:visible',
    '[role="dialog"] button[aria-label*="Dismiss" i]:visible',
    '[role="dialog"] button[aria-label*="No thanks" i]:visible',
    # NOT adding bare 'button[aria-label*="Close" i]:visible' here —
    # Adobe Stock's download panel's own X button carries aria-label="Close"
    # and would be incorrectly closed by that selector.
    'button[aria-label*="Dismiss" i]:visible',
    'button[aria-label*="No thanks" i]:visible',
    # data-testid patterns
    '[data-testid="modal-close"]:visible',
    '[data-testid*="close-button"]:visible',
    '[data-testid*="dismiss"]:visible',
    # Bootstrap / common modal patterns
    'button.close:visible',
    '[data-dismiss="modal"]:visible',
    # Generic class substrings
    '[class*="modal-close"]:visible',
    '[class*="popup-close"]:visible',
    '[class*="dialog-close"]:visible',
    '[class*="CloseButton"]:visible',
    '[class*="ModalClose"]:visible',
    '[class*="close-btn"]:visible',
    '[class*="closeBtn"]:visible',
    '[class*="overlay-close"]:visible',
    # Text-match dismiss buttons used in subscription / newsletter popups
    'button:text-matches("(?i)^(no thanks|not now|maybe later|skip|dismiss)$"):visible',
    # ── Buttons with literal "Close" / "Dismiss" / "OK" / "Got it" text ──────
    # Scoped to [role="dialog"] so they never match the download panel.
    # This covers Adobe Stock payment-error dialogs, confirmation popups, etc.
    '[role="dialog"]:visible button:text-matches("(?i)^(close|dismiss|ok|got it|done|accept)$"):visible',
    '[class*="modal" i]:visible button:text-matches("(?i)^(close|dismiss|ok|got it|done|accept)$"):visible',
    # Adobe Stock / Fotolia specific overlays
    '[class*="PremiumOverlay"] button:visible',
    '[class*="upsell"] button[class*="close"]:visible',
    '[class*="subscription"] button[class*="close"]:visible',
    '[class*="newsletter"] button[class*="close"]:visible',
    '[class*="promo"] button[class*="close"]:visible',
    '[class*="interstitial"] button[class*="close"]:visible',
    '[class*="survey"] button[class*="close"]:visible',
    # Adobe Stock video/audio upsell modals — close/dismiss only, never "Watch" or "Subscribe"
    '[class*="VideoModal"] button[aria-label*="close" i]:visible',
    '[class*="VideoModal"] button[class*="close" i]:visible',
    '[class*="video-modal" i] button[aria-label*="close" i]:visible',
    '[class*="video-modal" i] button[class*="close" i]:visible',
    '[class*="AudioModal"] button[aria-label*="close" i]:visible',
    '[class*="AudioModal"] button[class*="close" i]:visible',
    '[class*="audio-modal" i] button[aria-label*="close" i]:visible',
    '[class*="audio-modal" i] button[class*="close" i]:visible',
    '[class*="FootageUpsell"] button[aria-label*="close" i]:visible',
    '[class*="FootageUpsell"] button[class*="close" i]:visible',
    # ── Plan / upgrade / premium modals ──────────────────────────────────────
    # Adobe Stock shows these when download quota is exceeded or on first visit.
    # Scope to close/dismiss buttons only — never click Subscribe/Upgrade.
    '[class*="PlanModal"] button[class*="close" i]:visible',
    '[class*="PlanModal"] button[aria-label*="close" i]:visible',
    '[class*="plan-modal" i] button[class*="close" i]:visible',
    '[class*="UpgradeModal"] button[class*="close" i]:visible',
    '[class*="UpgradeModal"] button[aria-label*="close" i]:visible',
    '[class*="WelcomeModal"] button[class*="close" i]:visible',
    '[class*="WelcomeModal"] button[aria-label*="close" i]:visible',
    # ── Announcement bars and promotional banners ─────────────────────────────
    # Scope to close/dismiss buttons ONLY — never click the CTA/action button
    # (e.g. "Activate Plan", "Get Premium") which would trigger a purchase flow.
    '[class*="AnnouncementBar"] button[aria-label*="close" i]:visible',
    '[class*="AnnouncementBar"] button[class*="close" i]:visible',
    '[class*="AnnouncementBanner"] button[aria-label*="close" i]:visible',
    '[class*="AnnouncementBanner"] button[class*="close" i]:visible',
    '[class*="PromoBanner"] button[aria-label*="close" i]:visible',
    '[class*="PromoBanner"] button[class*="close" i]:visible',
    '[class*="PromoBanner"] button[aria-label*="dismiss" i]:visible',
    '[class*="promo-banner" i] button[aria-label*="close" i]:visible',
    '[class*="promo-banner" i] button[class*="close" i]:visible',
    # ── Toast / snackbar / notification dismiss ───────────────────────────────
    '[class*="toast" i] button[class*="close" i]:visible',
    '[class*="Snackbar"] button[class*="close" i]:visible',
    '[class*="notification" i] button[class*="close" i]:visible',
    # ── Additional dismiss-phrase buttons not covered above ───────────────────
    # These phrases never appear on download-related buttons.
    'button:text-matches("(?i)^(continue browsing|got it|understood|okay)$"):visible',
    # ── data-testid close patterns from Adobe / Creative Cloud ───────────────
    '[data-testid="banner-close"]:visible',
    '[data-testid*="promo-close"]:visible',
    '[data-testid*="announcement-close"]:visible',
    '[data-testid*="close-modal"]:visible',
    # ── × / ✕ / ✖ glyph buttons in modals and overlays ───────────────────────
    # These come after role="dialog" variants to avoid catching the download panel.
    '[class*="modal" i]:visible button:text("×")',
    '[class*="modal" i]:visible button:text("✕")',
    '[class*="modal" i]:visible button:text("✖")',
    '[class*="overlay" i]:visible button:text("×")',
    '[class*="popup" i]:visible button:text("×")',
    # ── Catch-all: any [role="dialog"] visible on the page. ──────────────────
    # These are placed last so they never accidentally close Adobe Stock's
    # download panel (which does not use role="dialog").
    '[role="dialog"]:visible button[aria-label="Close"]',
    '[role="dialog"]:visible button[aria-label="close"]',
    '[role="dialog"]:visible button[aria-label*="Close" i]',
    '[role="dialog"]:visible button[aria-label*="Dismiss" i]',
    # SVG × icon buttons inside any dialog (common pattern in React modals)
    '[role="dialog"]:visible button:has(svg):not([data-testid*="download"])',
    # Visible close glyphs as button text
    '[role="dialog"]:visible button:text("×")',
    '[role="dialog"]:visible button:text("✕")',
    '[role="dialog"]:visible button:text("✖")',
    # ── Adobe-specific error popups with literal "Close" text ──
    # Constrained to known error-modal containers only.  An UNSCOPED
    # 'button:has-text("Close"):visible' would also close the download
    # detail panel (its X is labelled "Close" in some Adobe Stock UI
    # versions), so it is intentionally absent here.
    '.mti-modal button:has-text("Close"):visible',
    '[class*="ErrorModal"] button:has-text("Close"):visible',
    '[class*="error-modal" i] button:has-text("Close"):visible',
    '[role="alertdialog"] button:has-text("Close"):visible',
]


def _dismiss_generic_popups(page: Page, max_rounds: int = 5) -> int:
    """
    Scan for visible popup/overlay close buttons and click them.

    Works in rounds: after one successful close it rescans in case a second
    overlay was hidden underneath.  Stops when nothing is found or max_rounds
    is reached.  Returns the total number of popups closed.

    Uses very short timeouts (200 ms) so the main flow is never delayed by
    more than a fraction of a second when no popup is present.
    """
    closed = 0
    for _ in range(max_rounds):
        clicked = False
        for sel in _POPUP_CLOSE_SELECTORS:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=200):
                    log.info("Auto-closing popup via: %s", sel)
                    btn.click()
                    page.wait_for_timeout(350)
                    closed += 1
                    clicked = True
                    break  # restart from top of selector list for next round
            except Exception:
                continue
        if not clicked:
            # JS fallback: find any visible button whose trimmed text is "Close",
            # "×", "✕", or "✖" inside a blocking overlay — bypasses CSS selector
            # matching entirely so unknown class names (e.g. Adobe's purchase-error
            # modal whose class we can't predict) are still dismissed.
            try:
                js_closed = page.evaluate("""() => {
                    const CLOSE_TEXTS = new Set(['close', '×', '✕', '✖', 'x']);
                    const buttons = Array.from(document.querySelectorAll('button'));
                    for (const btn of buttons) {
                        if (!btn.offsetParent) continue;  // skip hidden
                        const txt = (btn.textContent || '').trim().toLowerCase();
                        const lbl = (btn.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (CLOSE_TEXTS.has(txt) || CLOSE_TEXTS.has(lbl)) {
                            // Only click if the button is inside a modal-like overlay
                            const parent = btn.closest(
                                '[role="dialog"], [class*="modal" i], [class*="overlay" i], ' +
                                '[class*="popup" i], [class*="Modal"], .mti-modal'
                            );
                            if (parent) { btn.click(); return true; }
                        }
                    }
                    return false;
                }""")
                if js_closed:
                    page.wait_for_timeout(350)
                    closed += 1
                    clicked = True
            except Exception:
                pass

        if not clicked:
            # Final escape: if any visible dialog/modal remains after all button
            # attempts, press Escape — catches modals with unusual close mechanisms.
            try:
                remaining = page.locator(
                    '[role="dialog"]:visible, '
                    '.mti-modal:visible, '
                    '[class*="modal--with-header"]:visible'
                ).count()
                if remaining > 0:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(300)
                    closed += 1
                    clicked = True
            except Exception:
                pass
        if not clicked:
            break  # nothing found — we're clean
    return closed


# ═══════════════════════════════════════════════════════════════════════════════
# LOGIN FLOW
# ═══════════════════════════════════════════════════════════════════════════════

def _is_already_logged_in(page: Page, cfg: Config) -> bool:
    try:
        indicator = page.locator(cfg.selectors["logged_in_indicator"]).first
        return indicator.is_visible(timeout=3_000)
    except PWTimeout:
        return False


def _login(page: Page, cfg: Config) -> None:
    """
    Perform login using credentials from environment variables.

    Only called when:
      - LOGIN_EMAIL and LOGIN_PASSWORD are present in .env
      - The session file does not already contain a valid authenticated session

    MFA / 2-FA: if the site presents a second-factor prompt after password
    submission, this function detects it and raises so the user is informed.
    It does NOT attempt to bypass MFA.
    """
    log.info("Attempting login with provided credentials...")

    # Click Sign-in entry point
    try:
        sign_in = page.locator(cfg.selectors["sign_in_button"]).first
        sign_in.wait_for(state="visible", timeout=10_000)
        sign_in.click()
        human_delay(cfg.min_delay, cfg.max_delay)
    except PWTimeout:
        log.warning("Sign-in button not found — page may not require login")
        return

    # Fill email
    try:
        email_input = page.locator(cfg.selectors["email_input"]).first
        email_input.wait_for(state="visible", timeout=10_000)
        email_input.click()
        email_input.fill(cfg.login_email)
        human_delay(0.5, 1.2)
    except PWTimeout:
        log.error("Email input not found after clicking Sign-in")
        raise

    # Some sites split email + password across two screens
    try:
        # Try submitting email first (Adobe IMS uses a two-step flow)
        next_btn = page.locator('button[type="submit"]:visible').first
        next_btn.click()
        human_delay(cfg.min_delay, cfg.max_delay)
    except Exception:
        pass

    # Fill password
    try:
        pw_input = page.locator(cfg.selectors["password_input"]).first
        pw_input.wait_for(state="visible", timeout=10_000)
        pw_input.click()
        pw_input.fill(cfg.login_password)
        human_delay(0.5, 1.2)
    except PWTimeout:
        log.error("Password input not found")
        raise

    # Submit
    page.locator(cfg.selectors["login_submit"]).first.click()
    log.info("Login form submitted — waiting for navigation...")

    # Wait for post-login navigation
    try:
        page.wait_for_url(
            lambda url: "signin" not in url and "login" not in url,
            timeout=20_000,
        )
    except PWTimeout:
        # Check for MFA prompt
        mfa_signals = page.locator(
            'input[name*="code"], input[placeholder*="code"], [class*="mfa"], [class*="otp"]'
        )
        if mfa_signals.count() > 0:
            raise RuntimeError(
                "Multi-factor authentication prompt detected.\n"
                "This script does not handle MFA.\n"
                "Solve it manually in the browser window, then re-run with "
                "HEADLESS=false and an existing session file."
            )
        _check_for_captcha(page, cfg)
        raise RuntimeError("Login did not complete within timeout. Check credentials.")

    # Adobe's post-login JS (plan checks, purchase-state validation) runs
    # asynchronously after the OAuth redirect and can show a modal 1–2 s later.
    # Wait briefly then sweep — this is the earliest reliable dismissal point.
    page.wait_for_timeout(2_000)
    _dismiss_generic_popups(page)

    # Verify we are actually logged in now
    if _is_already_logged_in(page, cfg):
        log.info("Login successful")
    else:
        log.warning("Login navigation completed but logged-in indicator not found. "
                    "Check the 'logged_in_indicator' selector in config.")


# ═══════════════════════════════════════════════════════════════════════════════
# HUMAN-LIKE MOUSE MOVEMENT
# ═══════════════════════════════════════════════════════════════════════════════

def _simulate_mouse(page: Page, target_x: int, target_y: int) -> None:
    """
    Move the mouse to (target_x, target_y) along a cubic Bézier curve.

    Straight-line mouse movement at constant speed is a bot signal.
    A Bézier path with per-step timing jitter matches the variance of a
    real human moving toward a UI element.
    """
    vp_w, vp_h = 1366, 768
    start_x = max(0, min(target_x + random.randint(-250, 250), vp_w))
    start_y = max(0, min(target_y + random.randint(-150, 150), vp_h))

    dx, dy = target_x - start_x, target_y - start_y
    cp1x = start_x + dx * 0.25 + random.randint(-60, 60)
    cp1y = start_y + dy * 0.25 + random.randint(-60, 60)
    cp2x = start_x + dx * 0.75 + random.randint(-60, 60)
    cp2y = start_y + dy * 0.75 + random.randint(-60, 60)

    steps = random.randint(18, 28)
    page.mouse.move(start_x, start_y)
    for i in range(1, steps + 1):
        t = i / steps
        x = (1-t)**3*start_x + 3*(1-t)**2*t*cp1x + 3*(1-t)*t**2*cp2x + t**3*target_x
        y = (1-t)**3*start_y + 3*(1-t)**2*t*cp1y + 3*(1-t)*t**2*cp2y + t**3*target_y
        page.mouse.move(int(x), int(y))
        time.sleep(random.uniform(0.007, 0.018))


# ═══════════════════════════════════════════════════════════════════════════════
# EASED SCROLLING
# ═══════════════════════════════════════════════════════════════════════════════

def _eased_scroll_to(page: Page, target_y: int, steps: int = 10) -> None:
    """
    Scroll from the current position to target_y with an ease-in-out curve.

    Instant jumps via window.scrollTo(0, N) are a bot signal; eased,
    multi-step scrolling matches the momentum of a real scroll wheel.
    """
    current_y: int = page.evaluate("window.scrollY")
    for i in range(1, steps + 1):
        t = i / steps
        ease = t * t * (3.0 - 2.0 * t)  # smoothstep
        y = int(current_y + (target_y - current_y) * ease)
        page.evaluate(f"window.scrollTo(0, {y})")
        time.sleep(random.uniform(0.04, 0.10))


# ═══════════════════════════════════════════════════════════════════════════════
# SEARCH
# ═══════════════════════════════════════════════════════════════════════════════

def _locate_search_input(page: Page, cfg: Config) -> object:
    """Find the search input using each comma-separated selector in turn."""
    for sel in cfg.selectors["search_input"].split(","):
        sel = sel.strip()
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=3_000):
                log.debug("Search input found with selector: %s", sel)
                return el
        except PWTimeout:
            continue
    raise RuntimeError(
        "Search input not found. The site's DOM may have changed. "
        "Update SELECTOR_SEARCH_INPUT in your .env file."
    )


def _perform_search(page: Page, query: str, cfg: Config) -> None:
    log.info("Searching for: '%s'", query)
    search_el = _locate_search_input(page, cfg)
    search_el.click()
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    human_delay(0.4, 0.9)

    # Type character-by-character with realistic keystroke timing
    search_el.type(query, delay=60)  # 60 ms per character
    human_delay(0.6, 1.2)
    page.keyboard.press("Enter")
    log.info("Search submitted")


# ═══════════════════════════════════════════════════════════════════════════════
# WAIT FOR RESULTS
# ═══════════════════════════════════════════════════════════════════════════════

def _wait_for_results(page: Page, cfg: Config) -> None:
    log.info("Waiting for results to render...")

    # Dismiss any popup before we start waiting — catches modals that appeared
    # during the search keystroke / navigation before results load.
    _dismiss_generic_popups(page)

    for sel in cfg.selectors["result_images"].split(","):
        sel = sel.strip()
        # Poll in 2-second slices so popups (e.g. "Purchase unsuccessful") are
        # dismissed mid-wait instead of blocking the full 20-second timeout.
        _SLICE = 2_000
        _TOTAL = 20_000
        elapsed = 0
        found = False
        while elapsed < _TOTAL:
            try:
                page.wait_for_selector(sel, state="visible", timeout=_SLICE)
                found = True
                break
            except PWTimeout:
                elapsed += _SLICE
                _dismiss_generic_popups(page)  # clear any modal that appeared
        if found:
            log.info("Results visible")
            return
    log.warning(
        "No result images appeared with current selectors. "
        "The page may be blocking automated access or the selectors need updating."
    )


# ═══════════════════════════════════════════════════════════════════════════════
# INFINITE SCROLL
# ═══════════════════════════════════════════════════════════════════════════════

def _count_images(page: Page, cfg: Config) -> int:
    """Count how many result images are currently in the DOM."""
    total = 0
    for sel in cfg.selectors["result_images"].split(","):
        sel = sel.strip()
        try:
            total += page.locator(sel).count()
        except Exception:
            pass
    return total


def _scroll_for_more(page: Page, cfg: Config) -> None:
    """
    Scroll until no new images appear, then stop.

    cfg.scroll_count = max consecutive empty scrolls before giving up
    (NOT a total scroll limit).  As long as each scroll loads new images
    the loop continues indefinitely.  A hard safety cap of 200 scrolls
    prevents runaway loops on infinite-scroll pages with no end.
    """
    log.info(
        "Scrolling (stop after %d consecutive empty scrolls)...",
        cfg.scroll_count,
    )

    # Clear any popup that appeared after search navigation before touching the DOM
    _dismiss_generic_popups(page)

    stale_scrolls = 0   # consecutive scrolls that added nothing
    total_scrolls = 0
    _HARD_CAP = 200     # absolute safety ceiling

    while total_scrolls < _HARD_CAP:
        before = _count_images(page, cfg)
        page_height: int = page.evaluate(
            "document.body ? document.body.scrollHeight : document.documentElement.scrollHeight"
        )
        _eased_scroll_to(page, page_height)

        try:
            page.wait_for_load_state("networkidle", timeout=8_000)
        except PWTimeout:
            pass

        human_delay(cfg.min_delay, cfg.max_delay)
        _dismiss_generic_popups(page)  # sweep any overlay that appeared while scrolling

        after = _count_images(page, cfg)
        new_images = after - before
        total_scrolls += 1
        log.info("Scroll %d — %d new images loaded (total in DOM: %d, stale=%d/%d)",
                 total_scrolls, new_images, after, stale_scrolls + (0 if new_images else 1),
                 cfg.scroll_count)

        if new_images == 0:
            stale_scrolls += 1
            if stale_scrolls >= cfg.scroll_count:
                log.info(
                    "No new images after %d consecutive scrolls — page fully loaded",
                    cfg.scroll_count,
                )
                break
        else:
            stale_scrolls = 0  # reset: new images arrived, keep going

    # Return to top so extractors see the full document
    _eased_scroll_to(page, 0)
    page.wait_for_timeout(500)
    log.info("Scrolling complete")


# ═══════════════════════════════════════════════════════════════════════════════
# PAGINATION
# ═══════════════════════════════════════════════════════════════════════════════

_PAGINATION_JS = r"""() => {
    function isEnabled(el) {
        return el.offsetParent && !el.disabled &&
               el.getAttribute('aria-disabled') !== 'true' &&
               !el.classList.toString().toLowerCase().includes('disabled');
    }

    // Strategy 0: button whose ONLY visible text is a right-arrow glyph
    // Adobe Stock uses a plain ">" button flanking a page-number input.
    const ARROW_GLYPHS = new Set(['>', '›', '»', '→', '▶', '❯', '⟩', '⟫']);
    for (const el of document.querySelectorAll('button, a[href]')) {
        if (!isEnabled(el)) continue;
        const txt = (el.textContent || '').trim();
        if (ARROW_GLYPHS.has(txt)) return el;
    }

    // Strategy 1: button that comes AFTER the "of N pages" text node.
    // Handles the exact Adobe Stock pattern:  < [input] "of 100 pages" >
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
        if (/of\s+\d+\s+pages?/i.test(node.nodeValue || '')) {
            let el = node.parentElement;
            // Walk up until we find a container that has a sibling button
            for (let depth = 0; depth < 4 && el; depth++, el = el.parentElement) {
                let sibling = el.nextElementSibling;
                while (sibling) {
                    if ((sibling.tagName === 'BUTTON' || sibling.tagName === 'A') &&
                            isEnabled(sibling)) {
                        return sibling;
                    }
                    // Button may be a child of the next sibling element
                    const inner = sibling.querySelector('button, a[href]');
                    if (inner && isEnabled(inner)) return inner;
                    sibling = sibling.nextElementSibling;
                }
            }
        }
    }

    // Strategy 2: aria-label contains "next"
    const NEXT_LABELS = ['next', 'next page', 'go to next page'];
    for (const el of document.querySelectorAll('button, a[href]')) {
        if (!isEnabled(el)) continue;
        const lbl = (el.getAttribute('aria-label') || '').trim().toLowerCase();
        if (NEXT_LABELS.some(n => lbl === n || lbl.startsWith(n))) return el;
    }

    // Strategy 3: data-testid contains "next"
    for (const el of document.querySelectorAll('[data-testid]')) {
        if (!isEnabled(el)) continue;
        if ((el.getAttribute('data-testid') || '').toLowerCase().includes('next')) return el;
    }

    // Strategy 4: last enabled button in any pagination container
    for (const container of document.querySelectorAll(
            '[class*="pagination" i], [class*="Pagination"], nav[aria-label*="page" i]')) {
        const buttons = Array.from(container.querySelectorAll('button, a[href]'))
            .filter(isEnabled);
        if (buttons.length > 0) {
            const last = buttons[buttons.length - 1];
            const txt = (last.textContent || '').trim();
            if (!txt || isNaN(Number(txt))) return last;
        }
    }

    return null;
}"""


def _has_next_page(page: Page, cfg: Config) -> bool:
    """Return True if a visible, enabled next-page button exists."""
    # Scroll to bottom so the pagination bar renders and is in view
    try:
        ph = page.evaluate(
            "document.body ? document.body.scrollHeight : document.documentElement.scrollHeight"
        )
        _eased_scroll_to(page, ph)
        page.wait_for_timeout(800)
    except Exception:
        pass

    for sel in cfg.selectors["next_page_button"].split(","):
        sel = sel.strip()
        if not sel:
            continue
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2_000) and btn.is_enabled():
                log.debug("Next-page button found via CSS: %s", sel)
                return True
        except PWTimeout:
            continue
        except Exception:
            continue

    # JS fallback — evaluate_handle calls the function and returns the element
    try:
        handle = page.evaluate_handle(_PAGINATION_JS)
        if handle and handle.as_element():
            log.debug("Next-page button found via JS fallback")
            return True
    except Exception:
        pass

    return False


def _go_to_next_page(page: Page, cfg: Config) -> bool:
    """
    Click the next-page button and wait for new content to load.

    Scrolls to bottom first so the pagination bar renders, then tries CSS
    selectors from config before falling back to the JS finder.
    Returns True on success, False if no button was found.
    """
    # Scroll to bottom so the pagination bar renders and is clickable
    try:
        ph = page.evaluate(
            "document.body ? document.body.scrollHeight : document.documentElement.scrollHeight"
        )
        _eased_scroll_to(page, ph)
        page.wait_for_timeout(800)
    except Exception:
        pass

    def _click_and_wait(btn) -> bool:
        try:
            box = btn.bounding_box() if hasattr(btn, "bounding_box") else None
            if box:
                _simulate_mouse(page, int(box["x"] + box["width"] / 2),
                                int(box["y"] + box["height"] / 2))
            if hasattr(btn, "click"):
                btn.click()
            else:
                page.evaluate("el => el.click()", btn)
            human_delay(cfg.min_delay, cfg.max_delay)
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except PWTimeout:
                log.debug("networkidle timeout on next-page navigation — continuing")
            # Return to top so new page images are visible for scrolling
            _eased_scroll_to(page, 0)
            page.wait_for_timeout(500)
            _wait_for_results(page, cfg)
            log.info("Navigated to next page")
            return True
        except Exception as exc:
            log.debug("next-page click failed: %s", exc)
            return False

    # CSS selectors from config
    for sel in cfg.selectors["next_page_button"].split(","):
        sel = sel.strip()
        if not sel:
            continue
        try:
            btn = page.locator(sel).first
            if not (btn.is_visible(timeout=2_000) and btn.is_enabled()):
                continue
            if _click_and_wait(btn):
                return True
        except PWTimeout:
            continue
        except Exception as exc:
            log.debug("next-page selector '%s' failed: %s", sel, exc)
            continue

    # JS fallback — evaluate_handle invokes _PAGINATION_JS and returns the element
    try:
        handle = page.evaluate_handle(_PAGINATION_JS)
        if handle and handle.as_element():
            if _click_and_wait(handle.as_element()):
                return True
    except Exception:
        pass

    log.info("Next-page button not found — end of results")
    return False


# ═══════════════════════════════════════════════════════════════════════════════
# BrowserSession — PUBLIC API (used by main.py)
# ═══════════════════════════════════════════════════════════════════════════════

class BrowserSession:
    """
    Context manager encapsulating the full Playwright browser lifecycle.

    Responsibilities:
        - Launch stealth-patched Chromium
        - Restore/persist session state (cookies + localStorage)
        - Navigate, login, search, scroll, paginate
        - Collect image metadata from the grid
        - Click, download, and verify individual images

    Usage::

        with BrowserSession(cfg) as session:
            session.navigate(cfg.base_url)
            session.dismiss_cookies()
            session.maybe_login()
            session.search(cfg.search_query)
            session.scroll()
            metas = session.collect_page_image_metas()
            records = session.download_selected_images(...)
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self._overlay_locator = None
        self._closing = False   # set True in __exit__ so the handler becomes a no-op
        # Download dedup state — populated by init_download_state()
        self._seen_stock_ids: set[str] = set()
        self._saved_filenames: set[str] = set()

    def __enter__(self) -> "BrowserSession":
        log.info("Launching Chromium (headless=%s)", self.cfg.headless)
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=self.cfg.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )

        # Restore session if available, else create a clean context
        saved = _load_session(self.cfg.session_file)
        context_opts = dict(
            viewport={"width": 1366, "height": 768},
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            storage_state=saved,  # None is ignored by Playwright
            accept_downloads=True,
            ignore_https_errors=True,
        )
        self._context = self._browser.new_context(**context_opts)

        # Inject stealth patches into every page before any page JS runs
        self._context.add_init_script(_STEALTH_JS)

        # Purge ONLY localStorage entries whose VALUE carries the stuck-checkout
        # payload that triggers Adobe's "Purchase unsuccessful" / "system error"
        # modal.  Stripping by key name alone (the previous behaviour) also
        # deleted legitimate subscription state — coreCheckout-stateData and
        # unlimitedPlanInfo — which forced the checkout flow on every
        # "Re-download for free" click and broke downloads for paid accounts.
        self._context.add_init_script("""
(function () {
    try {
        var _BAD_VALUES = ['unlimitedPlanRegionRestriction', 'Purchase unsuccessful', '"halt":true'];
        Object.keys(localStorage).forEach(function (k) {
            var v = localStorage.getItem(k) || '';
            for (var i = 0; i < _BAD_VALUES.length; i++) {
                if (v.indexOf(_BAD_VALUES[i]) !== -1) {
                    localStorage.removeItem(k);
                    break;
                }
            }
        });
    } catch (e) {}
})();
""")

        self.page = self._context.new_page()

        # Auto-dismiss browser-level dialogs (alert / confirm / prompt)
        self.page.on("dialog", lambda dialog: dialog.dismiss())

        # Auto-dismiss subscription / newsletter / promo overlays whenever
        # Playwright detects they're blocking an interaction.
        # The catch-all '[role="dialog"]' ensures Adobe Stock video/audio upsell
        # modals are always caught regardless of their internal class names.
        _OVERLAY_BLOCKER_SEL = (
            '[role="dialog"]:visible, '
            '[id*="subscription"]:visible, '
            '[id*="newsletter"]:visible, '
            '[class*="newsletter"]:visible, '
            '[class*="promo-modal"]:visible, '
            '[class*="upsell-modal"]:visible, '
            '[class*="interstitial"]:visible, '
            '[class*="survey-modal"]:visible, '
            '[class*="VideoModal"]:visible, '
            '[class*="video-modal"]:visible, '
            '[class*="AudioModal"]:visible, '
            '[class*="audio-modal"]:visible, '
            '[class*="FootageUpsell"]:visible'
        )
        try:
            self._overlay_locator = self.page.locator(_OVERLAY_BLOCKER_SEL)
            self.page.add_locator_handler(
                self._overlay_locator,
                # Guard with _closing: during browser teardown the flag is True
                # so the handler returns immediately instead of trying to interact
                # with a page that is already closing (avoids TargetClosedError
                # and the "pending task" asyncio warning).
                lambda _: None if self._closing else _dismiss_generic_popups(self.page),
            )
        except Exception:
            pass  # add_locator_handler requires Playwright ≥ 1.42; skip gracefully

        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        # Tell the locator handler to be a no-op during teardown so it doesn't
        # try to interact with a closing page (avoids TargetClosedError and the
        # "pending task" asyncio warning from remove_locator_handler()).
        self._closing = True

        # Auto-logout on Ctrl+C: the browser is still fully open when __exit__
        # is called, so we can sign out cleanly before Playwright tears down.
        if exc_type is KeyboardInterrupt:
            log.warning("Ctrl+C — signing out of Adobe Stock before closing browser...")
            try:
                # logout() manages _closing internally (saves/restores it),
                # so no need to manually toggle it here.
                self.logout(keep_session=True)
                log.info("Signed out after Ctrl+C.")
            except BaseException:       # Catch even a second Ctrl+C
                self._closing = True
                log.debug("Logout on interrupt failed — closing anyway.")

        try:
            if self._context:
                self._context.close()
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
            log.info("Browser closed")
        except Exception as exc:
            log.debug("Browser teardown: %s", exc)

    # -------------------------------------------------------------------------
    # Public methods
    # -------------------------------------------------------------------------

    def navigate(self, url: str) -> None:
        log.info("Navigating to %s", url)
        self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            self.page.wait_for_load_state("networkidle", timeout=15_000)
        except PWTimeout:
            log.debug("networkidle timeout — continuing anyway")
        log.info("Page loaded: %s", self.page.title())
        human_delay(min_s=self.cfg.min_delay, max_s=self.cfg.max_delay)
        _dismiss_generic_popups(self.page)

    def maybe_login(self) -> None:
        """Login only if credentials are configured and not already authenticated."""
        if not self.cfg.has_login:
            log.info("No login credentials configured — skipping login")
            return
        if _is_already_logged_in(self.page, self.cfg):
            log.info("Already logged in (restored from session)")
            return
        _login(self.page, self.cfg)
        _save_session(self._context, self.cfg.session_file)

    def logout(self, keep_session: bool = True) -> None:
        """Sign out from Adobe Stock.

        The session file is always kept on disk (default keep_session=True) so
        that Adobe's device-recognition and any persistent tokens survive the
        sign-out.  The next run restores the file, detects it is no longer
        authenticated, and re-logs in without prompting for credentials.

        Pass keep_session=False only when a full wipe is explicitly required
        (e.g. switching accounts, testing a fresh session).
        """
        log.info("Signing out of Adobe Stock...")

        # Suppress the overlay locator-handler for the entire logout sequence.
        # Adobe Stock's account dropdown is role="dialog", which matches the
        # handler selector.  If the handler fires while the dropdown is open it
        # will dismiss it before we can click Sign Out.
        # Setting _closing=True makes the registered lambda return None
        # immediately (a no-op) without calling remove_locator_handler, which
        # can silently fail mid-session and leave the handler active anyway.
        _was_closing = self._closing
        self._closing = True

        # Wait for the header to fully render after session restore
        try:
            self.page.wait_for_load_state("networkidle", timeout=15_000)
        except PWTimeout:
            pass
        self.page.wait_for_timeout(1_000)

        # Dismiss any overlays BEFORE touching the header so they don't
        # interfere with the avatar click or the dropdown that follows.
        _dismiss_generic_popups(self.page)

        signed_out = False
        try:
            # ── Step 1: locate the avatar (coloured circle, top-right) ──
            _AVATAR_SELECTORS = [
                '[data-testid="header-avatar"]',
                '[data-testid*="avatar"]',
                '[data-testid*="user-menu"]',
                '[aria-label*="my account" i]',
                '[aria-label*="Account" i]',
                '[aria-label*="Profile" i]',
                'header [class*="Avatar"]',
                'header [class*="avatar"]',
                'header [class*="UserMenu"]',
                'header [class*="userMenu"]',
                'header [class*="ProfileButton"]',
                'nav [class*="Avatar"]',
                '.profile-icon',
            ]
            avatar = None
            for _sel in _AVATAR_SELECTORS:
                try:
                    _el = self.page.locator(_sel).first
                    if _el.is_visible(timeout=1_500):
                        avatar = _el
                        log.debug("Avatar matched: %s", _sel)
                        break
                except Exception:
                    continue

            # JS fallback: rightmost visible interactive element in the header
            if avatar is None:
                log.debug("CSS selectors missed — trying JS fallback for avatar")
                try:
                    _handle = self.page.evaluate_handle(
                        """() => {
                            const header = document.querySelector('header')
                                        || document.querySelector('nav')
                                        || document.body;
                            const btns = Array.from(
                                header.querySelectorAll('button, a[role="button"], [tabindex="0"]')
                            ).filter(el => {
                                const r = el.getBoundingClientRect();
                                return r.width > 10 && r.height > 10
                                    && r.right > window.innerWidth * 0.75;
                            });
                            return btns[btns.length - 1] || null;
                        }"""
                    )
                    if _handle:
                        avatar = _handle.as_element()
                except Exception as _je:
                    log.debug("JS avatar fallback failed: %s", _je)

            if avatar is None:
                log.warning("Could not locate the avatar button — may already be logged out")
            else:
                _SIGNOUT_SELECTORS = [
                    'text="Sign Out"',
                    'text="Sign out"',
                    'a:has-text("Sign Out")',
                    'button:has-text("Sign Out")',
                    'a:has-text("Sign out")',
                    'button:has-text("Sign out")',
                    'a:has-text("Log out")',
                    'button:has-text("Log out")',
                    '[data-testid*="sign-out"]',
                    '[data-testid*="signout"]',
                    '[data-testid*="logout"]',
                ]

                def _find_signout():
                    for _ssel in _SIGNOUT_SELECTORS:
                        try:
                            _el2 = self.page.locator(_ssel).first
                            if _el2.is_visible(timeout=1_500):
                                log.debug("Sign-out link matched: %s", _ssel)
                                return _el2
                        except Exception:
                            continue
                    return None

                # ── Step 2: click avatar, then wait for Sign Out to appear ──
                # Do NOT call _dismiss_generic_popups here — it will close
                # the dropdown that just opened.
                sign_out = None
                for _attempt in range(3):
                    try:
                        avatar.scroll_into_view_if_needed()
                        avatar.click(timeout=5_000)
                        log.debug("Avatar clicked (attempt %d) — waiting for dropdown", _attempt + 1)
                        # Give the dropdown time to animate in
                        self.page.wait_for_timeout(800)
                        sign_out = _find_signout()
                        if sign_out is not None:
                            break
                        # One more check after a longer wait
                        self.page.wait_for_timeout(1_200)
                        sign_out = _find_signout()
                        if sign_out is not None:
                            break
                    except Exception as _e:
                        log.debug("Avatar click attempt %d failed: %s", _attempt + 1, _e)
                        self.page.wait_for_timeout(600)

                # ── Step 3: click Sign Out (Adobe routes through IMS) ─────
                if sign_out is None:
                    log.warning("Sign Out option not found in dropdown after 3 attempts")
                else:
                    sign_out.click(timeout=5_000)
                    # Sign-out is handled by Adobe's IMS identity service, which
                    # redirects through accounts.adobe.com and often shows a
                    # second confirmation ("Sign out" / "Continue"). Wait for the
                    # navigation to settle, then click any confirmation that shows.
                    try:
                        self.page.wait_for_load_state("networkidle", timeout=15_000)
                    except PWTimeout:
                        pass
                    self.page.wait_for_timeout(1_500)
                    confirm = _find_signout()
                    if confirm is not None:
                        log.debug("IMS confirmation step detected — clicking it")
                        try:
                            confirm.click(timeout=5_000)
                            self.page.wait_for_load_state("networkidle", timeout=15_000)
                        except Exception:
                            pass
                    # Verify the avatar is actually gone before trusting it.
                    if self._verify_signed_out():
                        log.info("Signed out successfully (verified)")
                        signed_out = True
                    else:
                        log.warning("Clicked Sign Out but still appears logged in")

        except Exception as exc:
            log.warning("Logout attempt failed (%s)", exc)

        # If sign-out could not be confirmed, force it by clearing the auth
        # cookies so the session is GUARANTEED logged out. The next run then
        # detects no auth and does a full credential login.
        if not signed_out:
            log.warning("Sign-out not confirmed — clearing cookies to force logout")
            try:
                self._context.clear_cookies()
                if self._verify_signed_out(checks=3):
                    log.info("Cleared auth cookies — session is now signed out")
                    signed_out = True
                else:
                    log.warning("Still appears logged in even after clearing cookies")
            except Exception as _ce:
                log.warning("Could not clear cookies: %s", _ce)

        if keep_session:
            # Save the browser state AFTER sign-out.  Adobe preserves device-
            # recognition cookies and some identity tokens even after logout;
            # capturing them now means the next run can skip re-entering
            # credentials (it detects no auth → re-logs in automatically).
            try:
                _save_session(self._context, self.cfg.session_file)
            except Exception as _se:
                log.debug("Could not save post-logout session: %s", _se)
        else:
            try:
                session_path = self.cfg.session_file
                if session_path.exists():
                    session_path.unlink()
                    log.info("Session file cleared: %s", session_path)
            except Exception as exc:
                log.warning("Could not delete session file: %s", exc)

        # Restore the flag so the session remains usable if the caller continues.
        self._closing = _was_closing

    def _verify_signed_out(self, checks: int = 6, interval_ms: int = 800) -> bool:
        """Return True once the logged-in indicator (avatar) is no longer shown.

        Polls a few times so a slow post-sign-out redirect doesn't read as a
        false 'still logged in'. Used to confirm logout actually completed.
        """
        ind_sel = self.cfg.selectors.get("logged_in_indicator", "")
        if not ind_sel:
            return True
        for _ in range(max(1, checks)):
            try:
                still_in = self.page.locator(ind_sel).first.is_visible(timeout=1_000)
            except Exception:
                still_in = False
            if not still_in:
                return True
            self.page.wait_for_timeout(interval_ms)
        return False

    def dismiss_cookies(self) -> None:
        _dismiss_cookie_banner(self.page, self.cfg)

    def dismiss_popups(self) -> int:
        """Manually trigger popup dismissal. Returns the number of popups closed."""
        return _dismiss_generic_popups(self.page)

    def check_captcha(self) -> None:
        _check_for_captcha(self.page, self.cfg)

    def search(self, query: str) -> None:
        _perform_search(self.page, query, self.cfg)
        human_delay(self.cfg.min_delay, self.cfg.max_delay)
        _wait_for_results(self.page, self.cfg)
        _dismiss_generic_popups(self.page)  # catch any modal that appeared during search nav

    def scroll(self) -> None:
        _scroll_for_more(self.page, self.cfg)

    def has_next_page(self) -> bool:
        return _has_next_page(self.page, self.cfg)

    def next_page(self) -> bool:
        """Navigate to the next results page. Returns False when there are no more pages."""
        result = _go_to_next_page(self.page, self.cfg)
        _dismiss_generic_popups(self.page)
        return result

    # -------------------------------------------------------------------------
    # Download helpers (new three-phase API)
    # -------------------------------------------------------------------------

    def init_download_state(
        self,
        dest_dir: Path,
        drive_stock_ids: set[str] | None = None,
    ) -> None:
        """
        Pre-populate internal dedup state from disk files + Drive.
        Call once before the page loop, then reuse across pages.
        """
        _IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff"}
        self._saved_filenames: set[str] = {
            f.name for f in dest_dir.iterdir()
            if f.is_file() and f.suffix.lower() in _IMAGE_EXTS
        }
        # Track disk and Drive IDs separately so log messages say which source triggered a skip
        self._disk_stock_ids: set[str] = set()
        # _ADOBE_ID_RE matches original AdobeStock_* filenames and CDN URLs.
        # The renamed AS{id}__* format is matched by a separate anchor pattern.
        _AS_PREFIX_RE = re.compile(r'^AS(\d{7,12})__', re.IGNORECASE)
        for _fn in self._saved_filenames:
            _m = _ADOBE_ID_RE.search(_fn) or _AS_PREFIX_RE.match(_fn)
            if _m:
                self._disk_stock_ids.add(_m.group(1))
        self._drive_stock_ids: set[str] = set(drive_stock_ids) if drive_stock_ids else set()
        self._seen_stock_ids: set[str] = self._disk_stock_ids | self._drive_stock_ids
        log.info(
            "Download state: %d IDs on disk, %d IDs in Drive (%d unique total)",
            len(self._disk_stock_ids), len(self._drive_stock_ids), len(self._seen_stock_ids),
        )

    def collect_page_image_metas(self) -> list[dict]:
        """
        Collect element references + metadata from the currently-loaded page.

        This is a READ-ONLY operation — it does NOT click or download anything.
        It captures Playwright element handles along with their thumbnail URLs and
        stock IDs for later use in download_selected_images().

        Deduplication layers:
          - By card href (same element won't be counted twice)
          - By stock_id (images already downloaded/in Drive are skipped)
          - By page (same stock_id appearing twice on one page is deduplicated)

        Filters out:
          - Lazy-load placeholder/spacer images
          - Video and audio cards (detected via URL, data-attrs, and play buttons)

        Returns:
            List of dicts: {el, thumb_url, title, stock_id}
            where `el` is a Playwright ElementHandle (may go stale — see
            download_selected_images for the re-location strategy).

        Returns list of dicts: {el, thumb_url, title, stock_id}.
        """
        img_elements = []
        for sel in self.cfg.selectors["result_images"].split(","):
            sel = sel.strip()
            if not sel:
                continue
            try:
                els = self.page.locator(sel).all()
                if els:
                    img_elements = els
                    break
            except Exception:
                continue

        # Deduplicate: keep only the first <img> per card using the card's href
        seen_cards: set[str] = set()
        unique_elements = []
        for el in img_elements:
            try:
                key = el.evaluate(
                    "el => el.closest('a')?.href || el.getAttribute('src') || el.getAttribute('data-src') || ''"
                ).strip()
            except Exception:
                key = ""
            if key and key not in seen_cards:
                seen_cards.add(key)
                unique_elements.append(el)
            elif not key:
                unique_elements.append(el)

        metas: list[dict] = []
        # Local set: deduplicates same stock ID appearing twice on THIS page.
        # Must NOT write to self._seen_stock_ids here — that set is only updated
        # after a file is actually saved, so it can correctly gate download_selected_images.
        _seen_this_page: set[str] = set()

        # Placeholder / spacer patterns that Adobe Stock injects for lazy loading.
        # Sending these to the LLM returns HTTP 400.
        _PLACEHOLDER_PATTERNS = ("spacer.gif", "/placeholders/", "data:image", "blank.gif", "1x1.")

        for el in unique_elements:
            thumb_url = title = stock_id = ""
            try:
                thumb_url = (el.get_attribute("src") or el.get_attribute("data-src") or "").strip()
                title = (el.get_attribute("alt") or "").strip()
            except Exception:
                pass

            # Skip lazy-load placeholders and spacer images
            if any(p in thumb_url for p in _PLACEHOLDER_PATTERNS):
                continue

            # ── Skip video and audio cards ───────────────────────────────────
            # Adobe Stock surfaces video results on image search pages.  Reject
            # them here — before the LLM call — using the card href (most
            # reliable: stock.adobe.com/video/ path), data-asset-type attrs,
            # and play-button overlays as fallbacks.
            _is_video_card = any(
                p in thumb_url.lower()
                for p in ('/video/', '/footage/', '/audio/')
            )
            if not _is_video_card:
                try:
                    _is_video_card = bool(el.evaluate("""el => {
                        const a = el.closest('a');
                        if (a) {
                            const href = (a.href || '').toLowerCase();
                            if (href.includes('/video/') || href.includes('/footage/') ||
                                    href.includes('/audio/')) return true;
                        }
                        const card = el.closest('[data-asset-type]') ||
                                     el.closest('[data-type]');
                        if (card) {
                            const t = (card.getAttribute('data-asset-type') ||
                                       card.getAttribute('data-type') || '').toLowerCase();
                            if (t === 'video' || t === 'audio' || t === 'footage') return true;
                        }
                        const root = el.closest('[class*="SearchResult"]') ||
                                     el.closest('[class*="search-result"]') ||
                                     el.closest('[class*="result-item"]') ||
                                     el.parentElement;
                        if (root && root.querySelector(
                                '[class*="play"][class*="button" i], [class*="PlayButton"], ' +
                                '[data-testid*="play"], [class*="video-badge" i], ' +
                                '[class*="VideoOverlay"], [aria-label*="Play video" i]'))
                            return true;
                        return false;
                    }"""))
                except Exception:
                    pass
            if _is_video_card:
                log.debug("Skipping video/audio card: %s", thumb_url[:80])
                continue

            # Extract stock ID with multiple fallbacks.  Adobe rotates which
            # card variants expose the ID where: thumbnail URL, anchor href,
            # data-asset-id on an ancestor card, or data-id / id attributes.
            # Missing any of these = the dup escapes the pre-filter and
            # gets unnecessarily scored + clicked before the post-click URL
            # reveals it as a known image.
            _m = _ADOBE_ID_RE.search(thumb_url)
            if _m:
                stock_id = _m.group(1)
            if not stock_id:
                try:
                    # Walk up to the nearest card-like ancestor and try every
                    # known place Adobe stashes the asset ID.
                    sid_from_dom = el.evaluate(r"""el => {
                        const card = el.closest('a[href*="adobe"]')
                                  || el.closest('a[href*="stock"]')
                                  || el.closest('[data-asset-id]')
                                  || el.closest('[data-id]')
                                  || el.closest('[data-stock-id]')
                                  || el.closest('[class*="SearchResult"]')
                                  || el.closest('[class*="search-result"]')
                                  || el.closest('[class*="result-item"]')
                                  || el.parentElement;
                        if (!card) return '';
                        const candidates = [
                            card.getAttribute && card.getAttribute('data-asset-id'),
                            card.getAttribute && card.getAttribute('data-id'),
                            card.getAttribute && card.getAttribute('data-stock-id'),
                            card.getAttribute && card.getAttribute('id'),
                            card.href || ''
                        ];
                        for (const v of candidates) {
                            if (!v) continue;
                            const m = String(v).match(/(\d{7,12})/);
                            if (m) return m[1];
                        }
                        return '';
                    }""")
                    if sid_from_dom and re.fullmatch(r'\d{7,12}', str(sid_from_dom)):
                        stock_id = str(sid_from_dom)
                except Exception:
                    pass

            # Skip if already downloaded in a prior page/run
            if stock_id and stock_id in self._seen_stock_ids:
                _src = "Drive" if stock_id in self._drive_stock_ids else "disk"
                log.info("[SKIP] stock ID %s already in %s — skipping pre-filter", stock_id, _src)
                continue

            # Skip if duplicate element for the same stock ID on this page
            if stock_id and stock_id in _seen_this_page:
                continue
            if stock_id:
                _seen_this_page.add(stock_id)

            metas.append({"el": el, "thumb_url": thumb_url, "title": title, "stock_id": stock_id})

        log.info(
            "collect_page_image_metas: %d unique candidates (from %d total on page)",
            len(metas), len(img_elements),
        )
        return metas

    def check_image_editorial(self, meta: dict) -> bool:
        """
        Open the detail panel for one image, check if it is editorial-only,
        then close the panel.  Returns True if editorial (should be skipped).

        Called before LLM scoring to avoid wasting API calls on editorial images.
        The panel is re-opened later by download_selected_images if the image passes LLM.
        """
        log = logging.getLogger("adobe_tool.browser")
        el = meta["el"]
        stock_id = meta.get("stock_id", "")
        title = meta.get("title", "")

        _PANEL_READY = (
            'button[data-testid="download-comp-button"]:visible, '
            'button:has-text("Re-download for free"):visible, '
            'button:has-text("Re-download"):visible, '
            '[class*="detail" i] button:has-text("Download"):visible, '
            '[class*="panel" i] button:has-text("Download"):visible, '
            '[class*="drawer" i] button:has-text("Download"):visible, '
            '[class*="asset" i] button:has-text("Download"):visible, '
            'button:has-text("Buy license"):visible, '
            'a:has-text("Buy license"):visible'
        )

        # Re-locate element to avoid stale refs
        if stock_id:
            try:
                _fresh = self.page.locator(
                    f'a[href*="{stock_id}"] img, '
                    f'[data-asset-id="{stock_id}"] img, '
                    f'[data-id="{stock_id}"] img, '
                    f'img[src*="{stock_id}"]'
                ).first
                if _fresh.is_visible(timeout=2_000):
                    el = _fresh
            except Exception:
                pass

        try:
            el.scroll_into_view_if_needed(timeout=5_000)
            box = el.bounding_box()
            if box:
                _simulate_mouse(self.page,
                                int(box["x"] + box["width"] / 2),
                                int(box["y"] + box["height"] / 2))

            _clicked = False
            try:
                _clicked = el.evaluate(
                    """el => {
  const card = el.closest('a[href*="adobe"]')
           || el.closest('a[href*="stock"]')
           || el.closest('[data-testid*="result"]')
           || el.closest('[class*="SearchResult"]')
           || el.closest('[class*="search-result"]')
           || el.closest('[class*="result-item"]');
  if (card) { card.click(); return true; }
  return false;
}"""
                )
            except Exception:
                pass
            if not _clicked:
                el.click()

            try:
                self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                self.page.wait_for_timeout(300)
            except PWTimeout:
                # Panel didn't open — can't determine editorial status, assume OK
                try:
                    self.page.keyboard.press("Escape")
                except Exception:
                    pass
                return False

            # Check panel URL for editorial path
            try:
                _panel_url = self.page.url
                if re.search(r'/editorial', _panel_url, re.IGNORECASE):
                    log.info("[EDITORIAL] %s — panel URL: %s", title[:60], _panel_url)
                    self.page.keyboard.press("Escape")
                    return True
            except Exception:
                pass

            # Check for "Editorial use only" text in the panel
            try:
                if self.page.locator(':text("Editorial use only")').count() > 0:
                    log.info("[EDITORIAL] %s", title[:60])
                    self.page.keyboard.press("Escape")
                    return True
            except Exception:
                pass

            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(300)
            return False

        except Exception:
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            return False

    def check_image_ai_generated(self, meta: dict) -> bool:
        """
        Check whether an image is AI-generated before sending it to the LLM scorer.

        Two-stage check (fastest first):
          1. Card-level DOM scan — no panel click, instant.
             Looks for Generative AI badges, href paths, and data attributes
             that Adobe Stock exposes directly on the search-result card.
          2. Panel-level scan — opens the detail panel (same as editorial check).
             Checks the panel URL, visible text, and badge elements.

        Returns True if the image is detected as AI-generated (should be skipped).
        Called before LLM scoring to avoid wasting API calls.
        """
        log = logging.getLogger("adobe_tool.browser")
        el = meta["el"]
        stock_id = meta.get("stock_id", "")
        title = meta.get("title", "")

        # ── Stage 1: fast card-level DOM check (no panel click) ───────────
        try:
            _is_ai_card = bool(el.evaluate("""el => {
                // Check card anchor href for generative-ai path
                const a = el.closest('a');
                if (a) {
                    const href = (a.href || '').toLowerCase();
                    if (href.includes('/generative-ai/') || href.includes('generative_ai'))
                        return true;
                }
                // Check for AI badge elements anywhere inside the card root
                const root = el.closest('[class*="SearchResult"]')
                          || el.closest('[class*="search-result"]')
                          || el.closest('[class*="result-item"]')
                          || el.parentElement;
                if (root) {
                    const aiSelectors = [
                        '[class*="generative" i]',
                        '[class*="AiBadge" i]',
                        '[class*="ai-badge" i]',
                        '[class*="GenAI" i]',
                        '[class*="gen-ai" i]',
                        '[data-testid*="generative" i]',
                        '[data-testid*="ai-badge" i]',
                        '[aria-label*="generative ai" i]',
                        '[aria-label*="ai generated" i]',
                    ];
                    for (const sel of aiSelectors) {
                        if (root.querySelector(sel)) return true;
                    }
                    // Check visible text of badge/label elements inside the card
                    const textNodes = root.querySelectorAll(
                        '[class*="badge" i], [class*="label" i], [class*="tag" i], [class*="chip" i]'
                    );
                    for (const node of textNodes) {
                        const t = (node.textContent || '').toLowerCase();
                        if (t.includes('generated with ai') || t.includes('generative ai')
                                || t.includes('ai generated') || t.includes('adobe firefly')) return true;
                    }
                }
                return false;
            }"""))
            if _is_ai_card:
                log.info("[AI-GEN] %s — detected via card DOM", title[:60])
                return True
        except Exception:
            pass

        # ── Stage 2: panel-level check (same approach as editorial) ───────
        _PANEL_READY = (
            'button[data-testid="download-comp-button"]:visible, '
            'button:has-text("Re-download for free"):visible, '
            'button:has-text("Re-download"):visible, '
            '[class*="detail" i] button:has-text("Download"):visible, '
            '[class*="panel" i] button:has-text("Download"):visible, '
            '[class*="drawer" i] button:has-text("Download"):visible, '
            '[class*="asset" i] button:has-text("Download"):visible, '
            'button:has-text("Buy license"):visible, '
            'a:has-text("Buy license"):visible'
        )

        # Re-locate element to avoid stale refs
        if stock_id:
            try:
                _fresh = self.page.locator(
                    f'a[href*="{stock_id}"] img, '
                    f'[data-asset-id="{stock_id}"] img, '
                    f'[data-id="{stock_id}"] img, '
                    f'img[src*="{stock_id}"]'
                ).first
                if _fresh.is_visible(timeout=2_000):
                    el = _fresh
            except Exception:
                pass

        try:
            el.scroll_into_view_if_needed(timeout=5_000)
            box = el.bounding_box()
            if box:
                _simulate_mouse(self.page,
                                int(box["x"] + box["width"] / 2),
                                int(box["y"] + box["height"] / 2))

            _clicked = False
            try:
                _clicked = el.evaluate(
                    """el => {
  const card = el.closest('a[href*="adobe"]')
           || el.closest('a[href*="stock"]')
           || el.closest('[data-testid*="result"]')
           || el.closest('[class*="SearchResult"]')
           || el.closest('[class*="search-result"]')
           || el.closest('[class*="result-item"]');
  if (card) { card.click(); return true; }
  return false;
}"""
                )
            except Exception:
                pass
            if not _clicked:
                el.click()

            try:
                self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                self.page.wait_for_timeout(300)
            except PWTimeout:
                try:
                    self.page.keyboard.press("Escape")
                except Exception:
                    pass
                return False

            # Check panel URL for generative-ai path
            try:
                _panel_url = self.page.url
                if re.search(r'/generative-ai/', _panel_url, re.IGNORECASE):
                    log.info("[AI-GEN] %s — panel URL: %s", title[:60], _panel_url)
                    self.page.keyboard.press("Escape")
                    return True
            except Exception:
                pass

            # Check for AI-related text and badges in the panel
            _AI_TEXT_SELECTORS = [
                ':text("Generated with AI")',
                ':text("Generative AI")',
                ':text("AI Generated")',
                ':text("AI generated")',
                ':text("Created with generative AI")',
                ':text("Adobe Firefly")',
                ':text("Content credentials")',
                '[class*="generative" i]:visible',
                '[class*="AiBadge" i]:visible',
                '[class*="ai-badge" i]:visible',
                '[class*="GenAI" i]:visible',
                '[data-testid*="generative" i]:visible',
            ]
            for _ai_sel in _AI_TEXT_SELECTORS:
                try:
                    if self.page.locator(_ai_sel).count() > 0:
                        log.info("[AI-GEN] %s — matched: %s", title[:60], _ai_sel)
                        self.page.keyboard.press("Escape")
                        return True
                except Exception:
                    continue

            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(300)
            return False

        except Exception:
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            return False

    def download_selected_images(
        self,
        approved_metas: list[dict],
        dest_dir: Path,
        max_count: int,
        downloaded_so_far: int,
    ) -> list[dict]:
        """
        Click and download only LLM-approved images from the search grid.

        This is the most complex method in the pipeline.  For each approved image it:
          1. Re-locates the card element by stock_id in the live DOM (prevents stale refs)
          2. Clicks the card to open the detail/download panel
          3. Falls back to direct URL navigation if the panel doesn't open
          4. Verifies the opened asset_id matches the expected stock_id
          5. Triggers the download and saves the file
          6. Post-download: verifies the filename's stock_id matches expected

        Args:
            approved_metas: Output of collect_page_image_metas(), filtered by scorer.
                            Each dict has keys: el, thumb_url, title, stock_id.
            dest_dir:       Destination folder for saved images.
            max_count:      Global download limit.
            downloaded_so_far: How many images have been downloaded before this call.

        Returns:
            List of dicts with {file_path, title, url, stock_id} for each saved image.

        Side Effects:
            Updates self._seen_stock_ids and self._saved_filenames in-place
            so duplicates are caught across pages within the same run.
        """
        _DL_SELECTORS = [
            # NOTE: 'button[data-testid="download-comp-button"]' is intentionally
            # excluded — "comp" means the free watermarked preview, not the
            # licensed file.  It appears in _PANEL_READY for detection only.
            'button[data-testid="download-button"]',
            'button[data-testid*="download"]:not([data-testid*="comp"]):not([data-testid*="preview"])',
            'a[data-testid*="download"]:not([data-testid*="comp"]):not([data-testid*="preview"])',
            '[class*="DownloadButton"] button:not([aria-label*="preview" i])',
            '[class*="download-button"] button:not([aria-label*="preview" i])',
            'button:has-text("Re-download for free")',
            'button:has-text("Re-download")',
            '[class*="detail" i] button:has-text("Download"):not([aria-label*="preview" i])',
            '[class*="panel" i] button:has-text("Download"):not([aria-label*="preview" i])',
            '[class*="drawer" i] button:has-text("Download"):not([aria-label*="preview" i])',
            '[class*="sidebar" i] button:has-text("Download"):not([aria-label*="preview" i])',
            '[class*="asset" i] button:has-text("Download"):not([aria-label*="preview" i])',
            '[class*="detail" i] a:has-text("Download"):not([aria-label*="preview" i])',
        ]

        remaining = max_count - downloaded_so_far
        results: list[dict] = []
        _in_progress: set[str] = set()  # stock IDs currently being attempted in this batch

        # ── Click every approved image, download, save ──
        for i, meta in enumerate(approved_metas):
            if len(results) >= remaining:
                break

            # Dismiss any blocking modal or random popup before the next click
            try:
                modal = self.page.locator(
                    '.mti-modal:visible, '
                    '[class*="modal--with-header"]:visible, '
                    '#core-checkout:visible'
                )
                if modal.count() > 0:
                    log.debug("Blocking modal detected — dismissing before next click")
                    self.page.keyboard.press("Escape")
                    self.page.wait_for_timeout(400)
            except Exception:
                pass
            # Also sweep for subscription / promo / survey popups
            _dismiss_generic_popups(self.page)

            # Pull pre-collected metadata from the approved meta dict
            el = meta["el"]
            thumb_url = meta["thumb_url"]
            title = meta["title"]
            stock_id = meta["stock_id"]

            # Check if this stock ID was already downloaded (prior page/run)
            # or is already in-progress within this batch.  Use a local set
            # (_in_progress) to prevent duplicate clicks within the same
            # approved_metas list WITHOUT permanently claiming the ID — that
            # only happens after a successful save so failed downloads can
            # be retried on the next page or run.
            if stock_id:
                if stock_id in self._seen_stock_ids:
                    log.info("[SKIP] %d — stock ID %s already downloaded this run", i + 1, stock_id)
                    continue
                if stock_id in _in_progress:
                    log.info("[SKIP] %d — stock ID %s already in-progress this batch", i + 1, stock_id)
                    continue
                _in_progress.add(stock_id)

            # ── RE-LOCATE ELEMENT BY STOCK_ID ──────────────────────────────────
            # The DOM element reference captured during collect_page_image_metas()
            # can become stale if Adobe's grid re-renders while we process earlier
            # images (LLM calls + downloads take 10-60s per image).  Rather than
            # blindly clicking a potentially recycled element, re-find the correct
            # card by stock_id in the live DOM.  Fall back to the original `el`
            # only if re-location fails.
            if stock_id:
                try:
                    _fresh_el = self.page.locator(
                        f'a[href*="{stock_id}"] img, '
                        f'[data-asset-id="{stock_id}"] img, '
                        f'[data-id="{stock_id}"] img, '
                        f'img[src*="{stock_id}"]'
                    ).first
                    if _fresh_el.is_visible(timeout=2_000):
                        log.debug("%d — re-located element for stock %s in live DOM", i + 1, stock_id)
                        el = _fresh_el
                    else:
                        log.debug("%d — re-locate by stock_id %s not visible, using original ref", i + 1, stock_id)
                except Exception:
                    log.debug("%d — re-locate by stock_id %s failed, using original ref", i + 1, stock_id)

            try:
                el.scroll_into_view_if_needed(timeout=5_000)

                box = el.bounding_box()
                if box:
                    _simulate_mouse(self.page,
                                    int(box["x"] + box["width"] / 2),
                                    int(box["y"] + box["height"] / 2))

                # Click the card's <a> container (where Adobe Stock's click
                # handler lives), not the raw <img>.  Clicking <img> directly
                # often opens a lightbox/preview instead of the download panel.
                _clicked = False
                try:
                    _clicked = el.evaluate(
                        """el => {
  const card = el.closest('a[href*="adobe"]')
           || el.closest('a[href*="stock"]')
           || el.closest('[data-testid*="result"]')
           || el.closest('[class*="SearchResult"]')
           || el.closest('[class*="search-result"]')
           || el.closest('[class*="result-item"]');
  if (card) { card.click(); return true; }
  return false;
}"""
                    )
                except Exception:
                    pass
                if not _clicked:
                    el.click()  # fallback: click the <img> directly

                # ── Constants used both in initial open and retry loop ──────
                _PANEL_READY = (
                    'button[data-testid="download-comp-button"]:visible, '
                    'button:has-text("Re-download for free"):visible, '
                    'button:has-text("Re-download"):visible, '
                    # Scoped "Download" selectors for first-time downloads —
                    # bare 'button:has-text("Download")' is intentionally omitted
                    # because it matches grid-card hover buttons and nav too.
                    '[class*="detail" i] button:has-text("Download"):visible, '
                    '[class*="panel" i] button:has-text("Download"):visible, '
                    '[class*="drawer" i] button:has-text("Download"):visible, '
                    '[class*="asset" i] button:has-text("Download"):visible, '
                    # Premium / paid images show "Buy license" instead of Download
                    'button:has-text("Buy license"):visible, '
                    'a:has-text("Buy license"):visible'
                )
                _PREVIEW_INDICATORS = (
                    '[class*="lightbox"]:visible, '
                    '[class*="Lightbox"]:visible, '
                    '[class*="fullscreen-preview"]:visible, '
                    '[class*="FullscreenPreview"]:visible, '
                    '[class*="zoom-modal"]:visible, '
                    '[aria-label="Full screen preview"]:visible'
                )
                _panel_opened = False
                try:
                    self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                    # Brief stabilization — button may still be mid-animation
                    self.page.wait_for_timeout(300)
                    _panel_opened = True
                except PWTimeout:
                    pass

                if not _panel_opened:
                    # Detect if a lightbox/preview opened instead of the download panel
                    _is_preview = False
                    try:
                        _is_preview = self.page.locator(_PREVIEW_INDICATORS).count() > 0
                    except Exception:
                        pass
                    if _is_preview:
                        log.debug("%d — preview/lightbox opened instead of download panel; "
                                  "closing and will retry via parent element", i + 1)
                    else:
                        log.debug("%d — panel slow or not opened; will retry", i + 1)
                    # Close whatever opened and try clicking the card's parent <a>/<div>
                    try:
                        self.page.keyboard.press("Escape")
                        self.page.wait_for_timeout(500)
                    except Exception:
                        pass
                    _dismiss_generic_popups(self.page)
                    try:
                        # Click card container (parent <a> or <div>) rather than inner <img>
                        el.evaluate(
                            "el => {"
                            "  const card = el.closest('a[href*=\"stock\"]')"
                            "           || el.closest('[data-testid*=\"result\"]')"
                            "           || el.closest('[class*=\"SearchResult\"]')"
                            "           || el.closest('[class*=\"search-result\"]')"
                            "           || el.parentElement;"
                            "  if (card) card.click();"
                            "}"
                        )
                        self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                        # Brief stabilization after panel opens
                        self.page.wait_for_timeout(300)
                        _panel_opened = True
                    except PWTimeout:
                        pass
                    except Exception:
                        pass

                if not _panel_opened and stock_id:
                    # ── DIRECT NAVIGATION FALLBACK ────────────────────────────────
                    # Grid click failed (element may be stale/recycled, or Adobe's
                    # event handler didn't fire).  Navigate directly to the asset
                    # URL — this is 100% reliable because it doesn't depend on DOM
                    # element references at all.
                    log.info(
                        "%d — grid click failed for stock %s, navigating directly to asset page",
                        i + 1, stock_id,
                    )
                    try:
                        self.page.keyboard.press("Escape")
                        self.page.wait_for_timeout(300)
                    except Exception:
                        pass
                    try:
                        _direct_url = f"{self.cfg.base_url.rstrip('/')}/?asset_id={stock_id}"
                        self.page.goto(_direct_url, timeout=15_000)
                        self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                        self.page.wait_for_timeout(500)
                        _dismiss_generic_popups(self.page)
                        _panel_opened = True
                    except (PWTimeout, Exception) as _nav_exc:
                        log.info("[SKIP] %d — direct navigation also failed for stock %s (%s)",
                                 i + 1, stock_id, _nav_exc)

                if not _panel_opened:
                    log.info("[SKIP] %d — download panel did not open after card click (%s)",
                             i + 1, title)
                    try:
                        self.page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue

                # Dismiss any overlay/popup that appeared alongside the detail panel
                _dismiss_generic_popups(self.page)

                # ── URL-based video/audio detection ───────────────────────────
                # When the detail panel opens, Adobe Stock updates the URL to the
                # asset page.  Video/audio pages always contain /video/ or /audio/
                # in the path — skip immediately without touching the Download btn.
                try:
                    _panel_url = self.page.url
                    if re.search(r'/(?:video|videos|footage|audio)/', _panel_url, re.IGNORECASE):
                        log.info("[SKIP] %d — video/audio URL in panel (%s)", i + 1, title)
                        try:
                            self.page.keyboard.press("Escape")
                        except Exception:
                            pass
                        continue
                    if re.search(r'/editorial', _panel_url, re.IGNORECASE):
                        log.info("[SKIP] %d — editorial URL in panel (%s)", i + 1, title)
                        try:
                            self.page.keyboard.press("Escape")
                        except Exception:
                            pass
                        continue
                except Exception:
                    pass

                # Skip editorial-only (text check as final fallback)
                try:
                    if self.page.locator(':text("Editorial use only")').count() > 0:
                        log.info("[SKIP] %d — editorial (%s)", i + 1, title)
                        self.page.keyboard.press("Escape")
                        continue
                except Exception:
                    pass

                # ── Pre-download Drive/disk duplicate check ───────────────────────────
                # Adobe Stock rewrites the URL to ?asset_id=XXXXXXXXX when the
                # detail panel opens, giving us a reliable stock ID before any
                # download is triggered — no API calls required.
                # NOTE: _ADOBE_ID_RE matches AdobeStock_ID or /ID patterns but NOT
                # ?asset_id=ID, so we use a dedicated regex for the URL query param.
                _ASSET_ID_RE = re.compile(r'[?&]asset_id=(\d{7,12})', re.IGNORECASE)
                # Wait for URL to actually update — Adobe's SPA push is async
                # and may not have completed within the 300ms stabilization above.
                if stock_id:
                    try:
                        # Capture stock_id by value (default arg) to avoid closure pitfalls.
                        # Check for our SPECIFIC asset_id first; fall back to any asset_id
                        # appearing (means the SPA navigated somewhere — correction code
                        # below will handle a mismatch).
                        self.page.wait_for_url(
                            lambda u, _sid=stock_id: f'asset_id={_sid}' in u or 'asset_id=' in u,
                            timeout=3_000,
                        )
                    except PWTimeout:
                        pass  # URL may not update for side-panel UIs; continue with check
                try:
                    _cur_url = self.page.url
                    _url_id_m = _ASSET_ID_RE.search(_cur_url) or _ADOBE_ID_RE.search(_cur_url)
                    if _url_id_m:
                        _url_stock_id = _url_id_m.group(1)
                        # ── CLICK-TARGET MISMATCH AUTO-CORRECT ────────────────────────
                        # Adobe re-renders the grid during scrolling.  By the time we
                        # click, the element reference can point to a different card
                        # than the one the LLM scored.  Rather than skip the image,
                        # navigate the browser directly to the correct asset URL and
                        # let the download flow continue from there.
                        if stock_id and _url_stock_id != stock_id:
                            log.info(
                                "[CORRECTION] %d — Click opened stock %s but LLM scored stock %s — "
                                "navigating directly to the correct asset.",
                                i + 1, _url_stock_id, stock_id,
                            )
                            # Build the corrected URL by rebuilding the query
                            # string — safer than regex substitution which can
                            # drop the leading `&` separator.
                            from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse
                            try:
                                _parsed = urlparse(_cur_url)
                                _qs = dict(parse_qsl(_parsed.query, keep_blank_values=True))
                                _qs['asset_id'] = str(stock_id)
                                _target_url = urlunparse(_parsed._replace(query=urlencode(_qs)))
                            except Exception:
                                # Fallback: build a fresh asset URL on Adobe Stock
                                _target_url = f"{self.cfg.base_url.rstrip('/')}/?asset_id={stock_id}"
                            try:
                                self.page.goto(_target_url, timeout=15_000)
                                self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                                self.page.wait_for_timeout(500)
                                _dismiss_generic_popups(self.page)
                                # Re-read URL so subsequent checks see the corrected one
                                _cur_url = self.page.url
                                _url_id_m2 = _ASSET_ID_RE.search(_cur_url) or _ADOBE_ID_RE.search(_cur_url)
                                _url_stock_id = _url_id_m2.group(1) if _url_id_m2 else stock_id
                                # If the navigation still didn't land on the right
                                # asset, give up on this image (Adobe may have
                                # delisted it or the URL pattern changed).
                                if _url_stock_id != stock_id:
                                    log.warning(
                                        "[MISMATCH-CORRECTION-FAIL] %d — navigation landed on stock %s, "
                                        "expected %s. Skipping.",
                                        i + 1, _url_stock_id, stock_id,
                                    )
                                    try:
                                        self.page.keyboard.press("Escape")
                                    except Exception:
                                        pass
                                    continue
                            except Exception as _nav_exc:
                                log.warning(
                                    "[MISMATCH-CORRECTION-FAIL] %d — could not navigate to stock %s (%s). Skipping.",
                                    i + 1, stock_id, _nav_exc,
                                )
                                try:
                                    self.page.keyboard.press("Escape")
                                except Exception:
                                    pass
                                continue
                        if _url_stock_id in self._seen_stock_ids:
                            _skip_src = (
                                "Drive" if _url_stock_id in self._drive_stock_ids
                                else "disk"
                            )
                            log.info("[SKIP] %d — stock ID %s already in %s (pre-download check)",
                                     i + 1, _url_stock_id, _skip_src)
                            try:
                                self.page.keyboard.press("Escape")
                            except Exception:
                                pass
                            continue
                        # Claim from URL if meta stock_id was unavailable
                        if not stock_id:
                            stock_id = _url_stock_id
                            self._seen_stock_ids.add(stock_id)
                except Exception:
                    pass

                # ── Pre-download video/audio detection ────────────────────────────
                # The detail panel lists "FILE TYPE" (e.g. MOV, MP4, AVI) and
                # shows a DURATION field only for video/audio assets.  Check
                # these before clicking Download — avoids triggering the Adobe
                # "system error" modal that appears when downloading a video
                # under an images-only subscription.
                _VIDEO_MIME_EXTS = {"mov", "mp4", "avi", "wmv", "mkv", "m4v",
                                    "webm", "flv", "mts", "m2ts", "mp3", "aac",
                                    "wav", "ogg", "flac"}
                _VECTOR_MIME_EXTS = {"ai", "eps", "svg", "pdf", "cdr", "indd"}
                _is_video_asset = False
                _ft_text = ""
                try:
                    # Method 1: FILE TYPE field in the panel (e.g. "MOV", "MP4", "AI")
                    _ft_loc = self.page.locator(
                        '[class*="detail" i] [class*="file-type" i]:visible, '
                        '[class*="panel" i] [class*="file-type" i]:visible, '
                        '[class*="drawer" i] [class*="file-type" i]:visible, '
                        '[class*="asset" i] [class*="file-type" i]:visible'
                    )
                    if _ft_loc.count() > 0:
                        _ft_text = _ft_loc.first.inner_text(timeout=800).strip().lower()
                        if _ft_text in _VIDEO_MIME_EXTS:
                            _is_video_asset = True
                        elif _ft_text in _VECTOR_MIME_EXTS:
                            log.info("[SKIP] %d — vector/illustration file type '%s' (%s)",
                                     i + 1, _ft_text.upper(), title)
                            try:
                                self.page.keyboard.press("Escape")
                            except Exception:
                                pass
                            continue
                except Exception:
                    pass
                if not _is_video_asset:
                    try:
                        # Method 2: DURATION field present → it's a video
                        _dur_loc = self.page.locator(
                            ':text("DURATION"):visible, '
                            ':text("Duration"):visible'
                        )
                        if _dur_loc.count() > 0:
                            _is_video_asset = True
                    except Exception:
                        pass
                if not _is_video_asset:
                    try:
                        # Method 3: video-type badge INSIDE the detail panel only.
                        # Do NOT use ':text("Similar in Videos")' — that section
                        # appears on IMAGE pages too as a recommendation widget and
                        # causes false positives.  Scope to the panel container only.
                        _panel_root = self.page.locator(
                            '[class*="detail" i], [class*="panel" i], '
                            '[class*="drawer" i], [class*="asset" i]'
                        ).first
                        if _panel_root.locator(
                            '[class*="video-badge" i]:visible, '
                            '[data-testid*="video-badge"]:visible'
                        ).count() > 0:
                            _is_video_asset = True
                    except Exception:
                        pass
                if _is_video_asset:
                    log.info("[SKIP] %d — video/audio asset detected in panel, skipping (%s)",
                             i + 1, title)
                    try:
                        self.page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue

                # Find download button — panel is confirmed open so timeouts can be short
                dl_btn = None
                for sel in _DL_SELECTORS:
                    try:
                        btn = self.page.locator(sel).first
                        if btn.is_visible(timeout=1_500) and btn.is_enabled():
                            dl_btn = btn
                            break
                    except PWTimeout:
                        continue
                    except Exception:
                        continue

                # ── Pre-check: skip images that require purchase / premium ──
                # If the panel shows a "Buy license" button or a premium/checkout
                # overlay, this image is not available on the current plan — skip
                # immediately without attempting a download.
                _BUY_LICENSE_SEL = (
                    'button:has-text("Buy license"):visible, '
                    'a:has-text("Buy license"):visible, '
                    '[data-testid*="buy"]:visible, '
                    '[class*="BuyButton" i]:visible, '
                    '[class*="buy-button" i]:visible, '
                    'button:has-text("Buy"):has-text("license"):visible, '
                    '#core-checkout:visible, '
                    '[id*="checkout"]:visible, '
                    '[class*="checkout" i]:visible, '
                    '[class*="Upsell" i]:visible, '
                    'button:has-text("Subscribe to download"):visible, '
                    'button:has-text("See plans"):visible, '
                    'button:has-text("Choose a plan"):visible, '
                    'button:has-text("Upgrade"):visible, '
                    '[class*="PremiumBadge" i]:visible, '
                    '[class*="premium-badge" i]:visible'
                )
                _needs_purchase_early = False
                try:
                    if self.page.locator(_BUY_LICENSE_SEL).count() > 0:
                        # Only skip if no real licensed-download button is also visible.
                        # Adobe Stock shows both "Download" (plan-included) and
                        # "Buy license" (extended/upgrade) — the latter must not
                        # block images that are already covered by the subscription.
                        _dl_sel_combined = ", ".join(_DL_SELECTORS)
                        _has_dl_btn = self.page.locator(_dl_sel_combined).count() > 0
                        _needs_purchase_early = not _has_dl_btn
                except Exception:
                    pass
                if _needs_purchase_early:
                    log.info("[SKIP] %d — requires purchase/premium ('Buy license' detected) (%s)",
                             i + 1, title)
                    try:
                        self.page.keyboard.press("Escape")
                        self.page.wait_for_timeout(300)
                    except Exception:
                        pass
                    continue

                # ── Retry loop: find button → trigger download → save ─────────
                # Attempt 0 uses dl_btn already located above.
                # Attempts 1+ escape the panel, sweep popups, re-click the card,
                # and re-locate the button before trying the download again.
                _MAX_ATTEMPTS = max(1, self.cfg.max_retries)
                _dl_obj = None
                _skipped_no_license = False  # set True when purchase/upsell detected

                for _attempt in range(_MAX_ATTEMPTS):
                    if _attempt > 0:
                        # ── Recovery ────────────────────────────────────────────
                        try:
                            self.page.keyboard.press("Escape")
                            self.page.wait_for_timeout(700)
                        except Exception:
                            pass
                        _dismiss_generic_popups(self.page)
                        human_delay(0.9, 1.6)
                        try:
                            el.scroll_into_view_if_needed(timeout=3_000)
                            _box2 = el.bounding_box()
                            if _box2:
                                _simulate_mouse(
                                    self.page,
                                    int(_box2["x"] + _box2["width"] / 2),
                                    int(_box2["y"] + _box2["height"] / 2),
                                )
                            # Use card-anchor JS click, same as the initial click path.
                            # Raw el.click() on <img> opens a lightbox instead of the panel.
                            _retry_clicked = False
                            try:
                                _retry_clicked = el.evaluate(
                                    """el => {
  const card = el.closest('a[href*="adobe"]')
           || el.closest('a[href*="stock"]')
           || el.closest('[data-testid*="result"]')
           || el.closest('[class*="SearchResult"]')
           || el.closest('[class*="search-result"]')
           || el.closest('[class*="result-item"]');
  if (card) { card.click(); return true; }
  return false;
}"""
                                )
                            except Exception:
                                pass
                            if not _retry_clicked:
                                el.click()  # fallback only
                            # Wait for panel to open (same logic as initial click)
                            _retry_panel = False
                            try:
                                self.page.wait_for_selector(_PANEL_READY, timeout=5_000)
                                # Brief stabilization — button may still be mid-animation
                                self.page.wait_for_timeout(250)
                                _retry_panel = True
                            except PWTimeout:
                                pass
                            if not _retry_panel:
                                # Try parent element fallback
                                try:
                                    self.page.keyboard.press("Escape")
                                    self.page.wait_for_timeout(400)
                                except Exception:
                                    pass
                                try:
                                    el.evaluate(
                                        "el => {"
                                        "  const card = el.closest('a[href*=\"stock\"]')"
                                        "           || el.closest('[data-testid*=\"result\"]')"
                                        "           || el.closest('[class*=\"SearchResult\"]')"
                                        "           || el.closest('[class*=\"search-result\"]')"
                                        "           || el.parentElement;"
                                        "  if (card) card.click();"
                                        "}"
                                    )
                                    self.page.wait_for_selector(_PANEL_READY, timeout=4_000)
                                    self.page.wait_for_timeout(250)
                                except Exception:
                                    pass
                        except Exception as _exc:
                            log.debug("[RETRY] %d/%d card re-click failed: %s",
                                      _attempt + 1, _MAX_ATTEMPTS, _exc)
                            continue

                        # Re-locate download button with a longer timeout
                        dl_btn = None
                        for _sel in _DL_SELECTORS:
                            try:
                                _btn = self.page.locator(_sel).first
                                if _btn.is_visible(timeout=2_500) and _btn.is_enabled():
                                    dl_btn = _btn
                                    break
                            except PWTimeout:
                                continue
                            except Exception:
                                continue

                    if dl_btn is None:
                        log.debug("[RETRY] %d/%d — download button not found for: %s",
                                  _attempt + 1, _MAX_ATTEMPTS, title)
                        continue

                    # ── Pre-click: clear any lingering error/system modal ────────────
                    # CRITICAL: this must NOT match the detail panel's own Close button.
                    # Only target containers that are unambiguously error/alert popups:
                    #   - .mti-modal (Adobe's specific error modal class)
                    #   - role="alertdialog" (ARIA's dedicated alert role)
                    #   - explicit Error/SystemError class names
                    # Skip on attempt 0 — no prior failure means no error to clear,
                    # and the detail panel is still open with our dl_btn ready to click.
                    _ERROR_MODAL_SEL = (
                        '.mti-modal:visible button:has-text("Close"), '
                        '.mti-modal:visible button:has-text("OK"), '
                        '[role="alertdialog"]:visible button:has-text("Close"), '
                        '[role="alertdialog"]:visible button:has-text("OK"), '
                        '[class*="ErrorModal"]:visible button:has-text("Close"), '
                        '[class*="error-modal" i]:visible button:has-text("Close"), '
                        '[class*="SystemError"]:visible button:has-text("Close")'
                    )
                    if _attempt > 0:
                        try:
                            _pre_err = self.page.locator(_ERROR_MODAL_SEL).first
                            if _pre_err.is_visible(timeout=400):
                                log.debug("Clearing lingering error modal before attempt %d", _attempt + 1)
                                _pre_err.click()
                                self.page.wait_for_timeout(500)
                        except Exception:
                            pass

                    try:
                        with self.page.expect_download(timeout=15_000) as _dl_info:
                            dl_btn.click()
                            # After clicking the download button, Adobe Stock sometimes shows
                            # a second-stage confirmation that must be clicked to trigger the
                            # actual file download.  This confirmation may appear as:
                            #   - a role="dialog" modal
                            #   - a CSS-modal (class*="modal")
                            #   - a popover/dropdown (NOT a dialog)
                            #   - an inline confirmation inside the detail drawer
                            # Use ONE combined wait so we don't burn multiple seconds per
                            # selector — total budget is ~3 s inside the 15 s expect window.
                            _CONFIRM_COMBINED = (
                                '[role="dialog"] button:has-text("Re-download"):visible, '
                                '[class*="modal" i] button:has-text("Re-download"):visible, '
                                '[role="dialog"] button:has-text("Download"):visible, '
                                '[class*="modal" i] button:has-text("Download"):visible, '
                                '[class*="popover" i] button:has-text("Download"):visible, '
                                '[class*="dropdown" i] button:has-text("Download"):visible, '
                                '[class*="flyout" i] button:has-text("Download"):visible, '
                                'button[data-testid*="confirm"]:visible, '
                                'button[data-testid="download-action"]:visible'
                            )
                            try:
                                _c = self.page.wait_for_selector(_CONFIRM_COMBINED, timeout=3_000)
                                if _c:
                                    _c.click()
                            except PWTimeout:
                                pass  # no confirmation step — single-click download
                            except Exception:
                                pass
                            # Dismiss the "Your asset is ready! / Also included in
                            # your subscription" upsell modal that Adobe shows for
                            # paid accounts.  This modal blocks the actual file
                            # delivery — closing its X button releases the download.
                            _ASSET_READY_CLOSE = (
                                '[role="dialog"]:has-text("Your asset is ready") [aria-label="Close"], '
                                '[role="dialog"]:has-text("Your asset is ready") button[class*="CloseButton" i], '
                                '[role="dialog"]:has-text("Download has been requested") [aria-label="Close"], '
                                '[role="dialog"]:has-text("Download has been requested") button[class*="CloseButton" i], '
                                '[role="dialog"]:has-text("Also included in your subscription") [aria-label="Close"], '
                                '[role="dialog"]:has-text("Also included in your subscription") button[class*="CloseButton" i], '
                                '[class*="modal" i]:has-text("Your asset is ready") [aria-label="Close"], '
                                '[class*="modal" i]:has-text("Your asset is ready") button[class*="CloseButton" i]'
                            )
                            try:
                                _ar = self.page.wait_for_selector(_ASSET_READY_CLOSE, timeout=2_500)
                                if _ar:
                                    log.debug("Closing 'asset ready' upsell modal to release download")
                                    _ar.click()
                            except PWTimeout:
                                pass  # no upsell modal — download fires directly
                            except Exception:
                                pass
                            # Dismiss any error / system-error modal that appeared
                            # instead of triggering a download.
                            try:
                                _err_btn = self.page.locator(_ERROR_MODAL_SEL).first
                                if _err_btn.is_visible(timeout=1_500):
                                    log.debug("Error/system modal detected during download attempt %d — dismissing",
                                              _attempt + 1)
                                    _err_btn.click()
                            except Exception:
                                pass
                        _dl_obj = _dl_info.value
                        break  # success — exit retry loop
                    except PWTimeout:
                        log.debug("[RETRY] %d/%d — download not triggered for: %s",
                                  _attempt + 1, _MAX_ATTEMPTS, title)
                        # Check if a system/payment error modal appeared — requires
                        # extra wait + dismiss before any retry, as clicking too quickly
                        # will hit the same modal again.
                        _system_error = False
                        try:
                            _se_loc = self.page.locator(_ERROR_MODAL_SEL).first
                            if _se_loc.is_visible(timeout=800):
                                _system_error = True
                                log.warning("[ERROR-MODAL] %d — Adobe system/payment error modal on attempt %d/%d (%s)",
                                            i + 1, _attempt + 1, _MAX_ATTEMPTS, title)
                                _se_loc.click(timeout=2_000)
                                # Extra back-off so Adobe's backend can settle
                                self.page.wait_for_timeout(2_000)
                        except Exception:
                            pass
                        # Check if clicking the button opened a subscription / upsell
                        # modal instead of triggering a download.  If so, this image
                        # is not free — skip it immediately rather than retrying.
                        _needs_purchase = False
                        try:
                            _needs_purchase = self.page.locator(
                                '[id*="checkout"]:visible, '
                                '[id*="core-checkout"]:visible, '
                                '[class*="checkout" i]:visible, '
                                '[class*="Upsell" i]:visible, '
                                'button:has-text("Subscribe to download"):visible, '
                                'button:has-text("See plans"):visible, '
                                'button:has-text("Choose a plan"):visible'
                            ).count() > 0
                        except Exception:
                            pass
                        if _needs_purchase:
                            log.info("[SKIP] %d — requires subscription/purchase (%s)",
                                     i + 1, title)
                            _skipped_no_license = True
                            try:
                                self.page.keyboard.press("Escape")
                                self.page.wait_for_timeout(300)
                            except Exception:
                                pass
                            break  # no point retrying, will fall through to dl_obj is None
                        # Close the panel with Escape — do NOT call _dismiss_generic_popups
                        # here because it would match the panel's own aria-label="close"
                        # button and preemptively close the panel we re-open next attempt.
                        try:
                            self.page.keyboard.press("Escape")
                            self.page.wait_for_timeout(400)
                        except Exception:
                            pass
                        continue

                if _dl_obj is None:
                    if not _skipped_no_license:
                        log.warning("[FAIL] %d — download not triggered after %d attempt(s) (%s)",
                                    i + 1, _MAX_ATTEMPTS, title)
                    try:
                        self.page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue

                # Close the panel immediately — download is already in progress
                try:
                    self.page.keyboard.press("Escape")
                except Exception:
                    pass

                # Check for a browser-level download failure (e.g. 404, network drop)
                _fail_msg = _dl_obj.failure()
                if _fail_msg:
                    log.warning("[FAIL] %d — download error: %s (%s)", i + 1, _fail_msg, title)
                    continue

                # Build destination path
                filename = (_dl_obj.suggested_filename or
                            f"adobe_stock_{downloaded_so_far + len(results) + 1}.jpg")

                # ── Definitive duplicate / Drive check using the actual filename ──
                # The suggested_filename is always reliable (e.g. AdobeStock_83902545.jpeg)
                # even when thumbnail URL parsing failed to extract the stock ID earlier.
                # This is the last line of defence against re-downloading Drive images.
                _fn_id_m = _ADOBE_ID_RE.search(filename)
                if _fn_id_m:
                    _fn_stock_id = _fn_id_m.group(1)
                    # ── POST-DOWNLOAD STOCK_ID MISMATCH CHECK ─────────────────────
                    # If the downloaded file's stock_id differs from what the LLM
                    # scored, the DOM recycled our element reference and we got the
                    # wrong image.  Reject it — the metadata would be wrong and the
                    # Excel report would lie.
                    if stock_id and _fn_stock_id != stock_id:
                        log.warning(
                            "[MISMATCH] %d — LLM scored stock %s but downloaded file is stock %s "
                            "(DOM element recycling). Discarding wrong file — retrying via direct navigation.",
                            i + 1, stock_id, _fn_stock_id,
                        )
                        try:
                            _dl_obj.cancel()
                        except Exception:
                            pass

                        # ── RETRY: navigate directly to the correct asset ─────────
                        # The grid click landed on the wrong image due to DOM recycling.
                        # Bypass the grid entirely and load the correct asset page by URL.
                        _retry_direct_url = f"{self.cfg.base_url.rstrip('/')}/?asset_id={stock_id}"
                        _retry_success = False
                        try:
                            self.page.goto(_retry_direct_url, timeout=15_000)
                            self.page.wait_for_selector(_PANEL_READY, timeout=8_000)
                            self.page.wait_for_timeout(500)
                            _dismiss_generic_popups(self.page)

                            # Re-locate and click the download button
                            _retry_dl_btn = None
                            for _retry_sel in _DL_SELECTORS:
                                try:
                                    _rbtn = self.page.locator(_retry_sel).first
                                    if _rbtn.is_visible(timeout=2_000) and _rbtn.is_enabled():
                                        _retry_dl_btn = _rbtn
                                        break
                                except (PWTimeout, Exception):
                                    continue

                            if _retry_dl_btn:
                                with self.page.expect_download(timeout=15_000) as _retry_dl_info:
                                    _retry_dl_btn.click()
                                    # Handle confirmation dialogs
                                    try:
                                        _c = self.page.wait_for_selector(
                                            '[role="dialog"] button:has-text("Re-download"):visible, '
                                            '[role="dialog"] button:has-text("Download"):visible, '
                                            '[class*="modal" i] button:has-text("Download"):visible',
                                            timeout=3_000,
                                        )
                                        if _c:
                                            _c.click()
                                    except PWTimeout:
                                        pass
                                    # Handle "Your asset is ready" upsell modal —
                                    # its close button must be clicked to release
                                    # the actual file delivery.
                                    try:
                                        _ar = self.page.wait_for_selector(
                                            '[role="dialog"]:has-text("Your asset is ready") [aria-label="Close"], '
                                            '[role="dialog"]:has-text("Download has been requested") [aria-label="Close"], '
                                            '[role="dialog"]:has-text("Also included in your subscription") [aria-label="Close"]',
                                            timeout=2_500,
                                        )
                                        if _ar:
                                            _ar.click()
                                    except PWTimeout:
                                        pass
                                    except Exception:
                                        pass
                                _retry_dl = _retry_dl_info.value
                                _retry_fail = _retry_dl.failure()
                                if not _retry_fail:
                                    _retry_fn = _retry_dl.suggested_filename or f"adobe_stock_{stock_id}.jpg"
                                    # Verify the retry download matches
                                    _retry_fn_m = _ADOBE_ID_RE.search(_retry_fn)
                                    _retry_fn_id = _retry_fn_m.group(1) if _retry_fn_m else ""
                                    if _retry_fn_id == stock_id or not _retry_fn_id:
                                        _retry_dest = dest_dir / _retry_fn
                                        if _retry_fn not in self._saved_filenames:
                                            _retry_dl.save_as(str(_retry_dest))
                                            self._saved_filenames.add(_retry_fn)
                                            self._seen_stock_ids.add(stock_id)
                                            log.info(
                                                "[%04d] SAVED (retry) %s  (%s)",
                                                downloaded_so_far + len(results) + 1,
                                                _retry_fn, title or "no title",
                                            )
                                            results.append({
                                                "file_path": _retry_dest,
                                                "title": title,
                                                "url": thumb_url,
                                                "stock_id": stock_id,
                                            })
                                            _retry_success = True
                                    else:
                                        log.warning(
                                            "[MISMATCH-RETRY] %d — direct nav also returned wrong stock %s (expected %s). Giving up.",
                                            i + 1, _retry_fn_id, stock_id,
                                        )
                                        try:
                                            _retry_dl.cancel()
                                        except Exception:
                                            pass
                        except PWTimeout:
                            log.info("[MISMATCH-RETRY] %d — direct navigation timeout for stock %s", i + 1, stock_id)
                        except Exception as _retry_exc:
                            log.info("[MISMATCH-RETRY] %d — direct navigation failed for stock %s: %s", i + 1, stock_id, _retry_exc)

                        # Close panel and cool off regardless of retry outcome
                        try:
                            self.page.keyboard.press("Escape")
                        except Exception:
                            pass
                        if _retry_success:
                            human_delay(3.0, 3.8)
                        continue
                    if _fn_stock_id in self._seen_stock_ids:
                        log.info("[SKIP] %d — stock ID %s already in Drive/disk (caught via filename)",
                                 i + 1, _fn_stock_id)
                        try:
                            _dl_obj.cancel()
                        except Exception:
                            pass
                        continue
                    # Claim immediately so any later meta with the same ID is blocked
                    self._seen_stock_ids.add(_fn_stock_id)

                # Skip preview/watermarked files — Adobe Stock appends _Preview
                # to the suggested filename when the full licensed file is not
                # available for download (e.g. the asset requires an upgrade).
                if "_Preview" in filename or "_preview" in filename:
                    log.info("[SKIP] %d — preview/watermarked file, not a licensed download (%s)",
                             i + 1, filename)
                    try:
                        _dl_obj.cancel()
                    except Exception:
                        pass
                    try:
                        self.page.keyboard.press("Escape")
                    except Exception:
                        pass
                    continue

                # Skip non-image files — only JPEG/PNG/WebP raster images are wanted.
                _NON_IMAGE_EXTS = {
                    ".mp4", ".mov", ".avi", ".wmv", ".mkv", ".webm", ".flv", ".m4v",
                    ".mp3", ".wav", ".aac", ".ogg", ".flac",
                    ".ai", ".eps", ".svg", ".pdf", ".cdr", ".indd", ".psd", ".psb",
                }
                _file_suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                if f".{_file_suffix}" in _NON_IMAGE_EXTS:
                    log.info("[SKIP] %d — non-image file ignored (%s)", i + 1, filename)
                    try:
                        _dl_obj.cancel()
                    except Exception:
                        pass
                    continue

                dest_path = dest_dir / filename
                if filename in self._saved_filenames:
                    log.info("[SKIP] duplicate file %s — already saved this run", filename)
                    try:
                        _dl_obj.cancel()
                    except Exception:
                        pass
                    continue

                # save_as with one retry on transient filesystem errors
                _saved = False
                for _save_attempt in range(2):
                    try:
                        _dl_obj.save_as(str(dest_path))
                        _saved = True
                        break
                    except Exception as _exc:
                        log.debug("save_as attempt %d failed for %s: %s",
                                  _save_attempt + 1, filename, _exc)
                        if _save_attempt == 0:
                            time.sleep(1.0)

                if not _saved:
                    log.warning("[FAIL] save failed after 2 attempts: %s", filename)
                    continue

                # ── File-size guard: reject suspiciously large files ──────
                # Videos that slip through extension checks are typically
                # >30 MB.  Licensed stock photos rarely exceed 30 MB.
                try:
                    _file_size_mb = dest_path.stat().st_size / (1024 * 1024)
                    if _file_size_mb > 50:
                        log.info("[SKIP] %d — file too large (%.1f MB), likely video: %s",
                                 i + 1, _file_size_mb, filename)
                        try:
                            dest_path.unlink()
                        except Exception:
                            pass
                        continue
                except Exception:
                    pass

                # ── Minimum file-size guard: reject comp/preview files ────
                # Licensed stock photos are typically 3-15 MB.
                # Comp (watermarked free preview) files are usually < 1 MB.
                try:
                    _file_size_mb = dest_path.stat().st_size / (1024 * 1024)
                    if _file_size_mb < 2.0:
                        log.info(
                            "[SKIP] %d — file too small (%.1f MB), likely a comp/preview: %s",
                            i + 1, _file_size_mb, filename,
                        )
                        try:
                            dest_path.unlink()
                        except Exception:
                            pass
                        continue
                except Exception:
                    pass

                # ── Minimum pixel-dimension guard ────────────────────────
                # Licensed photos from Adobe Stock are 4000-6000 px on the
                # long side.  Anything below 3000 px is a low-res or preview file.
                try:
                    with _PILImage.open(dest_path) as _img:
                        _w, _h = _img.size
                    _long_side = max(_w, _h)
                    if _long_side < 3000:
                        log.info(
                            "[SKIP] %d — image too small (%dx%d px), low-res file rejected: %s",
                            i + 1, _w, _h, filename,
                        )
                        try:
                            dest_path.unlink()
                        except Exception:
                            pass
                        continue
                    log.info("[QUALITY] %s — %dx%d px, %.1f MB", filename, _w, _h, _file_size_mb)
                except Exception:
                    pass

                self._saved_filenames.add(filename)
                _id_m2 = _ADOBE_ID_RE.search(filename)
                _saved_stock_id = stock_id  # prefer the ID we already extracted
                if _id_m2:
                    _saved_stock_id = _id_m2.group(1)
                if _saved_stock_id:
                    self._seen_stock_ids.add(_saved_stock_id)
                log.info("[%04d] SAVED  %s  (%s)",
                         downloaded_so_far + len(results) + 1,
                         filename, title or "no title")
                results.append({
                    "file_path": dest_path,
                    "title": title,
                    "url": thumb_url,
                    "stock_id": _saved_stock_id or "",
                })

                # Cool-off after each successful save so request cadence does
                # not look automated.  Slight jitter (3.0–3.8 s) avoids the
                # constant-interval signature that triggers Adobe's bot checks.
                human_delay(3.0, 3.8)

            except Exception as exc:
                log.warning("Image %d error: %s", i + 1, exc)
                try:
                    self.page.keyboard.press("Escape")
                except Exception:
                    pass

        return results
