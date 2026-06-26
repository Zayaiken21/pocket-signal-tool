"""
core/browser_client.py

Replaces core/ws_client.py entirely.

Instead of a raw Python WebSocket pretending to be a browser (which Pocket
Option's backend was silently dropping ~150ms after every auth attempt,
on every region, with zero error frames - the signature of TLS/connection
fingerprint detection, not a fixable protocol bug), this launches a REAL
Playwright-controlled Chromium browser using your saved login session
(see tools/login_session.py), lets the PAGE itself establish the
WebSocket connection exactly like it would for a normal logged-in user,
and passively listens to that connection's traffic.

We never construct or send our own Socket.IO frames. We only listen. This
is the entire fix: a real browser has a real TLS/JS fingerprint, so there
is nothing for an anti-bot layer to flag.

Public interface intentionally mirrors the old PocketOptionWSClient
(on_tick callback, on_status callback, is_connected property, start/stop)
so core/candle_builder.py and main.py did not need to change how they
consume this.
"""

import json
import logging
import re
import threading
import time
from typing import Callable, Optional

from playwright.sync_api import sync_playwright, Page, WebSocket
from playwright_stealth import Stealth

from config import settings

logger = logging.getLogger("browser_client")

# Pocket Option's live feed sockets all live on *.po.market - this also
# excludes chat-po.site (live chat widget) and events-po.com (analytics),
# the same two non-price sockets we had to filter out manually before.
PRICE_SOCKET_PATTERN = re.compile(r"po\.market/socket\.io")

# Matches isDemo:0 / isDemo:1 (or with spaces) inside any frame, so we can
# detect demo vs. live straight from real traffic instead of asking the
# user to read it out of DevTools themselves.
IS_DEMO_PATTERN = re.compile(r'"isDemo"\s*:\s*(0|1)')

POCKET_OPTION_LOGIN_URL = "https://pocketoption.com/en/login/"

# How the login flow knows you've actually finished logging in: once the
# page's URL contains this fragment, you've reached the real trading
# screen (as opposed to still sitting on the login/captcha page). This
# lets both the CLI script and the in-app button detect success WITHOUT
# requiring you to press Enter or click anything to confirm it manually.
LOGGED_IN_URL_FRAGMENT = "cabinet"


def run_login_flow(on_progress: Optional[Callable[[str], None]] = None) -> bool:
    """
    Opens a real, visible Chromium window for the user to log into Pocket
    Option, and automatically detects when they've reached the trading
    screen (URL contains "cabinet") rather than requiring a manual
    "press Enter when done" step - this is what makes it safe to drive
    from a Streamlit button click instead of only a terminal script.

    Runs synchronously (blocking) - callers that need this to not freeze
    their own UI (e.g. Streamlit) should run this in a background thread
    and poll on_progress / the return value instead of calling it directly
    on the main thread.

    Args:
        on_progress: optional callback(message: str) for status updates,
                     e.g. for a Streamlit spinner caption.

    Returns:
        True if login was detected successfully, False if the window was
        closed before that happened or something went wrong.
    """
    progress = on_progress or (lambda msg: None)
    settings.BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    progress("Opening browser...")
    try:
        with Stealth().use_sync(sync_playwright()) as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.BROWSER_PROFILE_DIR),
                headless=False,
                viewport={"width": 1400, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(POCKET_OPTION_LOGIN_URL)
                progress("Log in to Pocket Option in the window that opened...")

                # Poll the URL rather than blocking on keyboard input -
                # this is the actual mechanism that makes a one-click
                # "Connect" button possible instead of requiring a
                # terminal. Up to 5 minutes to allow for 2FA/captcha.
                max_wait_seconds = 300
                poll_interval = 1.0
                waited = 0.0
                while waited < max_wait_seconds:
                    if context.pages and LOGGED_IN_URL_FRAGMENT in context.pages[0].url:
                        progress("Login detected - saving session...")
                        time.sleep(2)  # let the page finish settling
                        return True
                    if not context.pages:
                        # User closed the window before finishing.
                        return False
                    time.sleep(poll_interval)
                    waited += poll_interval

                progress("Timed out waiting for login.")
                return False
            finally:
                context.close()
    except Exception as exc:
        logger.warning(f"Login flow error ({type(exc).__name__}): {exc}")
        progress(f"Error ({type(exc).__name__}): {exc}")
        return False


class PocketOptionBrowserClient:
    """
    Manages a persistent, real-browser connection to Pocket Option and
    passively observes its live price feed.

    Usage:
        client = PocketOptionBrowserClient(on_tick=cb, on_status=status_cb)
        client.start()   # runs in a background thread, returns immediately
        ...
        client.stop()
    """

    def __init__(
        self,
        on_tick: Callable[[str, float, float], None],
        on_status: Optional[Callable[[str], None]] = None,
        on_pairs_discovered: Optional[Callable[[list], None]] = None,
    ):
        """
        Args:
            on_tick: callback(symbol, price, timestamp) for every live
                     price update observed on the page's WebSocket.
            on_status: optional callback(status_message) for connection
                       state changes - the UI hooks this for a status badge.
            on_pairs_discovered: optional callback(list[str]) called once
                       we've seen enough live traffic to know the real,
                       current set of tradeable pairs (regular + OTC).
        """
        self.on_tick = on_tick
        self.on_status = on_status or (lambda msg: None)
        self.on_pairs_discovered = on_pairs_discovered or (lambda pairs: None)

        self._running = False
        self._connected = False
        self._is_demo: Optional[bool] = None
        self._thread: Optional[threading.Thread] = None
        self._discovered_pairs: set = set()
        self._payouts: dict = {}
        self._event_name_counts: dict = {}
        self._pairs_announced = False

    # ------------------------------------------------------------------
    # Public controls
    # ------------------------------------------------------------------

    def start(self):
        if not settings.BROWSER_PROFILE_DIR.exists() or not any(
            settings.BROWSER_PROFILE_DIR.iterdir()
        ):
            raise RuntimeError(
                "No saved browser session found. Run this first:\n"
                "    python tools/login_session.py\n"
                "to log in once and save your session - see README.md "
                "'Getting connected' section."
            )
        self._running = True
        self._thread = threading.Thread(target=self._run_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_demo(self) -> Optional[bool]:
        """None until we've observed real traffic confirming one way or the other."""
        return self._is_demo

    # ------------------------------------------------------------------
    # Browser lifecycle
    # ------------------------------------------------------------------

    def _run_forever(self):
        while self._running:
            try:
                session_expired = self._run_session()
            except Exception as exc:
                logger.warning(f"Browser session error ({type(exc).__name__}): {exc}")
                session_expired = False

            self._connected = False

            if session_expired:
                # Retrying immediately (or even every few seconds) against
                # a session we just confirmed is expired is pointless -
                # nothing changes between attempts, since only a fresh
                # login can fix this, and that's a separate process
                # entirely (tools/login_session.py / the UI's Connect
                # button). Sit here reporting "session_expired" and stop
                # actively retrying - ui/app.py watches for this status
                # and shows the Connect screen again, which (on success)
                # stops this worker and starts a fresh one against the
                # new session. We still loop on self._running so the
                # worker can be cleanly stopped, but we don't burn cycles
                # relaunching a browser that will just hit the same wall.
                self.on_status("session_expired")
                while self._running:
                    time.sleep(1)
                break

            self.on_status("disconnected")

            if not self._running:
                break

            time.sleep(settings.BROWSER_RECONNECT_DELAY)

    def _run_session(self) -> bool:
        """
        Runs one full browser session attempt.

        Returns:
            True if the session was found to be expired (caller should
            stop retrying - see _run_forever). False for any other exit
            path (clean shutdown, transient error worth retrying, etc).
        """
        self.on_status("launching_browser")
        # Stealth().use_sync(...) wraps the Playwright instance itself
        # (not individual pages) and patches the JS-level fingerprint
        # signals that mark a browser as automated: navigator.webdriver,
        # the HeadlessChrome User-Agent string, missing plugin arrays,
        # etc. This matters most when BROWSER_HEADLESS is true, since
        # headless Chromium has historically been the easiest case for
        # anti-bot systems to fingerprint - a visible/headed browser is
        # already much closer to indistinguishable from normal use.
        with Stealth().use_sync(sync_playwright()) as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(settings.BROWSER_PROFILE_DIR),
                headless=settings.BROWSER_HEADLESS,
                viewport={"width": 1400, "height": 900},
                # Additional args that reduce automation tells beyond what
                # the stealth patches handle at the JS level - these are
                # launch-time Chromium flags, not page-level patches.
                args=[
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.on("websocket", self._handle_new_websocket)

                self.on_status("loading_page")
                page.goto(settings.POCKET_OPTION_TRADE_URL, wait_until="domcontentloaded")
                logger.info(f"Page loaded, initial URL: {page.url}")

                # If the saved session genuinely expired, Pocket Option
                # redirects to its login page instead of the trading
                # screen. We poll for a few seconds rather than checking
                # once immediately after domcontentloaded - a single
                # quick check was prone to false positives: the page can
                # still be mid-redirect (e.g. briefly passing through an
                # intermediate URL) when we look, which would wrongly
                # report "expired" even with a perfectly valid session.
                # We also require the URL to specifically be a login PATH
                # (not just contain the substring "login" anywhere, which
                # could coincidentally match other URLs).
                #
                # Production-grade visibility: this is headless by default
                # (no window to look at), so every poll attempt is logged
                # with the URL it saw - this is the equivalent diagnostic
                # signal to "watching the browser," just in the log file
                # instead of on screen.
                session_confirmed_valid = False
                session_expired = False
                poll_attempts = 6
                for attempt in range(1, poll_attempts + 1):
                    time.sleep(1)
                    current_url = page.url.lower()
                    logger.info(f"Session check {attempt}/{poll_attempts}: {current_url}")
                    if "/login" in current_url or current_url.rstrip("/").endswith("/login"):
                        session_expired = True
                        break
                    if "cabinet" in current_url:
                        session_confirmed_valid = True
                        break

                if session_expired and not session_confirmed_valid:
                    logger.warning(
                        "Saved session appears expired (redirected to login page). "
                        "Waiting for a fresh login via the Connect button - not "
                        "retrying automatically, since nothing changes between "
                        "attempts without one."
                    )
                    self._save_debug_screenshot(page, "session_expired")
                    context.close()
                    return True

                if not session_confirmed_valid:
                    # Didn't land on /login, but also never confirmed
                    # "cabinet" in the URL within the poll window - this
                    # is a real, distinct case worth its own log line
                    # rather than silently treating it as "fine": it
                    # could be a slow network, an unexpected intermediate
                    # page, or a layout/URL change on Pocket Option's
                    # side that our "cabinet" check no longer matches.
                    logger.warning(
                        f"Session check inconclusive after {poll_attempts}s - "
                        f"never saw 'cabinet' or '/login' in the URL. "
                        f"Final URL was: {page.url}. Proceeding as if connected; "
                        f"if data doesn't start flowing, this is the first place to look."
                    )
                    self._save_debug_screenshot(page, "inconclusive_session_check")

                time.sleep(settings.BROWSER_SETTLE_SECONDS)
                self._connected = True
                self.on_status("connected")

                # Keep the browser alive and responsive to page events for
                # as long as we're supposed to be running. Playwright's
                # event handlers fire on Playwright's own internal thread
                # via the sync API's message loop, which page.wait_for_timeout
                # keeps pumping in small increments.
                last_summary_log = time.time()
                while self._running:
                    page.wait_for_timeout(1000)
                    if time.time() - last_summary_log > 30:
                        self._log_data_flow_summary()
                        last_summary_log = time.time()

                return False

            finally:
                context.close()

    def _save_debug_screenshot(self, page, label: str):
        """
        Saves a screenshot to data/ whenever something diagnostically
        interesting happens (session expired, inconclusive session check)
        - this is the production-appropriate equivalent of "just look at
        the browser window": since we run headless by default, a saved
        image is the actual visual evidence of what the browser was
        seeing at that moment, available after the fact in logs/data/
        without needing a live display at all.

        Never raises - a failed screenshot attempt (e.g. disk full, page
        already closed) should never crash the connection logic around it.
        """
        try:
            timestamp = int(time.time())
            screenshot_path = settings.DATA_DIR / f"debug_{label}_{timestamp}.png"
            page.screenshot(path=str(screenshot_path))
            logger.info(f"Saved debug screenshot: {screenshot_path}")
        except Exception as exc:
            logger.debug(f"Could not save debug screenshot: {exc}")

    def _log_data_flow_summary(self):
        """
        One-line, easy-to-spot summary of what's actually flowing,
        logged every 30s while connected - the fastest way to confirm
        "is anything happening at all" without scrolling through every
        individual event log line.
        """
        total_events = sum(self._event_name_counts.values())
        event_names = sorted(self._event_name_counts.keys())
        logger.info(
            f"Data flow summary: {total_events} total WS events seen, "
            f"event types: {event_names}, "
            f"{len(self._discovered_pairs)} pairs discovered, "
            f"{len(self._payouts)} payouts captured"
        )

    # ------------------------------------------------------------------
    # WebSocket observation (passive - we never send anything ourselves)
    # ------------------------------------------------------------------

    def _handle_new_websocket(self, ws: WebSocket):
        # Log EVERY websocket the page opens, before filtering - this is
        # the key diagnostic if ticks/pairs never populate: if the real
        # price-feed URL doesn't match PRICE_SOCKET_PATTERN (e.g. Pocket
        # Option changed their domain/path since this was written), we'd
        # otherwise silently never observe it at all, with no log trace
        # to explain why.
        logger.info(f"Page opened a websocket: {ws.url}")

        if not PRICE_SOCKET_PATTERN.search(ws.url):
            logger.info(f"  -> not matched by PRICE_SOCKET_PATTERN, ignoring this one")
            return  # chat widget / analytics socket, not the price feed

        logger.info(f"  -> matched PRICE_SOCKET_PATTERN, observing for live data")
        ws.on("framereceived", self._handle_frame_received)
        ws.on("framesent", self._handle_frame_sent)
        ws.on("close", lambda: logger.info(f"Price WebSocket closed: {ws.url}"))

    def _handle_frame_sent(self, payload):
        """
        We don't act on frames the page sends, but checking them is how we
        detect isDemo without parsing an SSID ourselves - the page's own
        auth frame contains it, and we just read it off the wire.
        """
        if self._is_demo is None and isinstance(payload, str):
            match = IS_DEMO_PATTERN.search(payload)
            if match:
                self._is_demo = match.group(1) == "1"
                logger.info(f"Detected account mode from live traffic: {'DEMO' if self._is_demo else 'LIVE'}")

    def _handle_frame_received(self, payload):
        if not isinstance(payload, str):
            return  # binary frames not used for price data here

        try:
            self._parse_received_frame(payload)
        except Exception as exc:
            logger.debug(f"Could not parse frame: {payload[:150]} ({exc})")

    def _parse_received_frame(self, message: str):
        if not message.startswith("42"):
            return

        try:
            data = json.loads(message[2:])
        except json.JSONDecodeError:
            return

        if not isinstance(data, list) or len(data) < 1:
            return

        event_name = data[0]
        event_payload = data[1] if len(data) > 1 else None

        # Diagnostic: log every DISTINCT event name the first few times we
        # see it, with a short sample of its payload shape. This is the
        # key piece of evidence for figuring out why ticks/pairs aren't
        # populating - if the real event names don't match what we guess
        # below (updateStream/tick/price, updateAssets/assets/payoutData),
        # we'll see the real ones here instead of silently missing them.
        self._log_event_sample(event_name, event_payload)

        if event_name in ("updateStream", "tick", "price"):
            self._route_tick_payload(event_payload)
        elif event_name in ("updateAssets", "assets", "payoutData"):
            self._route_pairs_payload(event_payload)

    def _log_event_sample(self, event_name: str, payload):
        """
        Logs each distinct event name the first 3 times it's seen, with a
        truncated payload sample - enough to identify the real shape of
        Pocket Option's live traffic without flooding the log on every
        single tick once we know what we're looking at.
        """
        count = self._event_name_counts.get(event_name, 0)
        if count < 3:
            sample = str(payload)
            if len(sample) > 300:
                sample = sample[:300] + "...(truncated)"
            logger.info(f"WS event seen: '{event_name}' (#{count + 1}) payload sample: {sample}")
        self._event_name_counts[event_name] = count + 1

    def _route_tick_payload(self, payload):
        if payload is None:
            return

        items = payload if isinstance(payload, list) else [payload]

        for item in items:
            try:
                if isinstance(item, list) and len(item) >= 3:
                    symbol, ts, price = item[0], float(item[1]), float(item[2])
                elif isinstance(item, dict):
                    symbol = item.get("asset") or item.get("symbol")
                    ts = float(item.get("time") or item.get("timestamp") or time.time())
                    price = float(item.get("price") or item.get("value"))
                else:
                    continue

                if symbol is None or price is None:
                    continue

                self._note_pair_seen(symbol)
                self.on_tick(symbol, price, ts)
            except (TypeError, ValueError, IndexError):
                continue

    def _route_pairs_payload(self, payload):
        """
        Pocket Option periodically pushes the full list of currently
        tradeable assets (which changes - OTC pairs rotate, majors close
        on weekends, etc), including each asset's current payout
        percentage. We use this both to keep the UI's pair selector
        accurate without maintaining a hardcoded list ourselves, AND to
        attach the real live payout % to each signal at the moment it
        fires (see get_payout_percent below) - Pocket Option pays a fixed
        percentage per correct trade rather than a pip-based amount, so
        this is the number that actually matters for judging a signal's
        real-world value, not pips alone.
        """
        if not isinstance(payload, list):
            return

        for item in payload:
            symbol = None
            payout = None
            if isinstance(item, dict):
                symbol = item.get("symbol") or item.get("asset") or item.get("name")
                payout = item.get("payout") or item.get("profit") or item.get("percentProfit")
            elif isinstance(item, list) and item:
                symbol = item[0]
                # Defensive: some feeds put payout at a fixed index in the
                # list form - try a couple of plausible positions without
                # assuming one exact schema, same approach as tick parsing.
                for idx in (1, 2, 3):
                    if len(item) > idx and isinstance(item[idx], (int, float)):
                        payout = item[idx]
                        break

            if symbol:
                self._note_pair_seen(symbol)
                if payout is not None:
                    try:
                        self._payouts[symbol] = float(payout)
                    except (TypeError, ValueError):
                        pass

    def get_payout_percent(self, symbol: str) -> Optional[float]:
        """
        Returns the most recently observed live payout % for this symbol,
        or None if we haven't seen one yet (e.g. right after startup,
        before the asset list has streamed in).
        """
        return self._payouts.get(symbol)

    def _note_pair_seen(self, symbol: str):
        if symbol in self._discovered_pairs:
            return
        self._discovered_pairs.add(symbol)
        # Re-announce on every new pair rather than debouncing - the
        # callback is cheap (just updates a list the UI reads) and this
        # keeps the selector current as pairs rotate in/out through the day.
        self.on_pairs_discovered(sorted(self._discovered_pairs))
