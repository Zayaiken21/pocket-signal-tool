"""
core/ssid_sniffer.py

Keeps a REAL, persistent, logged-in Playwright browser open against Pocket
Option (reusing the exact same saved session from tools/login_session.py)
and passively watches its own outgoing WebSocket traffic for the
`42["auth",{...}]` frame the page itself sends every time it (re)connects.

Why this exists: pocketoptionapi_async (core/api_client.py) needs a raw
SSID string to authenticate, and that SSID can expire. Rather than make
you copy-paste a fresh one out of DevTools by hand every time, this
module gets it for you automatically and continuously - the browser
window itself proves the session is alive and well (Pocket Option's own
anti-bot checks already accepted it, since it's a real browser doing real
browsing), and we just listen for the exact same auth string it sends on
its own. No .env, no manual refresh, no expiry surprises: whenever the
page reconnects (which it does periodically on its own, or whenever you
reload/revisit it), we capture whatever fresh SSID it used.

This does NOT replace core/api_client.py - it feeds it. The browser here
never fetches candles or any trading data itself; that's still entirely
pocketoptionapi_async's job, exactly as proven working in
tools/test_api_library.py. This module's only output is a fresh SSID
string, available via get_latest_ssid().
"""

import logging
import re
import threading
import time
from typing import Callable, Optional

from playwright.sync_api import sync_playwright, WebSocket
from playwright_stealth import Stealth

from config import settings

logger = logging.getLogger("ssid_sniffer")

PRICE_SOCKET_PATTERN = re.compile(r"po\.market/socket\.io")

# Matches the auth frame the page itself sends: 42["auth",{...}]
# We capture the WHOLE thing (the part pocketoptionapi_async expects),
# not just the session field - same exact string format you'd otherwise
# copy out of DevTools by hand.
AUTH_FRAME_PATTERN = re.compile(r'42\["auth",\{.*?\}\]')


class SsidSniffer:
    """
    Owns a persistent, visible Playwright browser logged into Pocket
    Option. Runs forever (until stop()) on its own background thread,
    reloading the trading page periodically to force a fresh auth frame
    if none has been seen recently. Thread-safe access to the latest
    captured SSID via get_latest_ssid().
    """

    def __init__(self, on_status: Optional[Callable[[str], None]] = None):
        self.on_status = on_status or (lambda msg: None)
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._latest_ssid: Optional[str] = None
        self._latest_ssid_captured_at: float = 0.0

    def start(self):
        if not settings.BROWSER_PROFILE_DIR.exists() or not any(
            settings.BROWSER_PROFILE_DIR.iterdir()
        ):
            raise RuntimeError(
                "No saved browser session found. Run tools/login_session.py "
                "first, or use the Connect button in the app."
            )
        self._running = True
        self._thread = threading.Thread(target=self._run_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    def get_latest_ssid(self) -> Optional[str]:
        """
        Returns the most recently captured SSID string, or None if we
        haven't captured one yet. Thread-safe.
        """
        with self._lock:
            return self._latest_ssid

    def get_latest_ssid_age_seconds(self) -> Optional[float]:
        with self._lock:
            if self._latest_ssid_captured_at == 0.0:
                return None
            return time.time() - self._latest_ssid_captured_at

    def _set_latest_ssid(self, ssid: str):
        with self._lock:
            is_new = ssid != self._latest_ssid
            self._latest_ssid = ssid
            self._latest_ssid_captured_at = time.time()
        if is_new:
            logger.info("Captured fresh SSID from live browser session.")

    # ------------------------------------------------------------------
    # Browser lifecycle (runs on its own background thread)
    # ------------------------------------------------------------------

    def _run_forever(self):
        consecutive_failures = 0
        while self._running:
            try:
                self._run_session()
                consecutive_failures = 0  # a clean run resets the backoff
            except Exception as exc:
                consecutive_failures += 1
                logger.warning(
                    f"SSID sniffer error ({type(exc).__name__}): {exc} "
                    f"[consecutive failure #{consecutive_failures}]"
                )
                self.on_status("disconnected")
                if "TargetClosedError" in type(exc).__name__ or "closed" in str(exc).lower():
                    logger.warning(
                        "This looks like a browser-profile lock conflict (another "
                        "process is still holding browser_profile/). If this keeps "
                        "happening, fully close any other running instances of this "
                        "app and any lingering chrome.exe processes, then restart."
                    )

            if not self._running:
                break

            # Exponential backoff (capped) on repeated consecutive
            # failures - prevents a tight crash loop from hammering a
            # genuinely locked profile every couple seconds, which is
            # exactly what caused the original bug to be hard to read in
            # the logs (dozens of near-identical lines in a few seconds).
            delay = min(settings.BROWSER_RECONNECT_DELAY * (2 ** min(consecutive_failures, 4)), 120)
            time.sleep(delay)

    def _run_session(self):
        self.on_status("launching_browser")
        with Stealth().use_sync(sync_playwright()) as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.BROWSER_PROFILE_DIR),
                headless=settings.BROWSER_HEADLESS,
                viewport={"width": 1400, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.on("websocket", self._handle_new_websocket)

                self.on_status("loading_page")
                page.goto(settings.POCKET_OPTION_TRADE_URL, wait_until="domcontentloaded")
                logger.info(f"Page loaded, initial URL: {page.url}")

                # Same session-expiry detection as browser_client.py - if
                # this fires, the saved session is genuinely dead and no
                # amount of waiting will produce a fresh SSID. We stop
                # entirely here rather than busy-loop forever, exactly
                # like the live-data worker does.
                for attempt in range(1, 7):
                    time.sleep(1)
                    current_url = page.url.lower()
                    if "/login" in current_url or current_url.rstrip("/").endswith("/login"):
                        logger.warning(
                            "Saved session appears expired (redirected to login page). "
                            "Use the Connect button to log in again."
                        )
                        self.on_status("session_expired")
                        context.close()
                        return
                    if "cabinet" in current_url:
                        break

                time.sleep(settings.BROWSER_SETTLE_SECONDS)
                self.on_status("connected")
                logger.info("SSID sniffer browser connected and watching for auth frames.")

                # Stay open, periodically reloading to force a fresh auth
                # frame if we haven't seen one in a while - this is what
                # keeps SSIDs from ever going stale without you doing
                # anything. Pocket Option's own page already re-auths
                # periodically on its own too, so most of the time this
                # reload is just a safety net.
                last_reload = time.time()
                while self._running:
                    page.wait_for_timeout(1000)
                    ssid_age = self.get_latest_ssid_age_seconds()
                    stale = ssid_age is None or ssid_age > settings.SSID_REFRESH_INTERVAL_SECONDS
                    if stale and (time.time() - last_reload) > settings.SSID_REFRESH_INTERVAL_SECONDS:
                        logger.info("Reloading page to force a fresh auth frame.")
                        page.reload(wait_until="domcontentloaded")
                        last_reload = time.time()

            finally:
                context.close()

    def _handle_new_websocket(self, ws: WebSocket):
        if not PRICE_SOCKET_PATTERN.search(ws.url):
            return
        ws.on("framesent", self._handle_frame_sent)

    def _handle_frame_sent(self, payload):
        message = payload if isinstance(payload, str) else payload.decode("utf-8", errors="ignore")
        match = AUTH_FRAME_PATTERN.search(message)
        if match:
            self._set_latest_ssid(match.group(0))
