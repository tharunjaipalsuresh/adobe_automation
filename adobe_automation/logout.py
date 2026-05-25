"""
logout.py — Sign out of Adobe Stock and clear the saved session file.

Usage:
    python logout.py
"""

import logging
import sys

from config import load_config
from browser import BrowserSession

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("adobe_tool.logout")


def main() -> int:
    cfg = load_config()

    if not cfg.session_file.exists():
        log.info("No saved session found (%s) — nothing to log out from.", cfg.session_file)
        return 0

    log.info("Opening browser to sign out of Adobe Stock...")
    with BrowserSession(cfg) as session:
        session.navigate(cfg.base_url)
        session.dismiss_cookies()
        session.dismiss_popups()   # clear any banner blocking the header
        session.logout()           # click avatar → Sign Out → delete session file

    log.info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
