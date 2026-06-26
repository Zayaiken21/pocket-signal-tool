"""
Central settings for the Pocket Option Signal Tool.

This is the ONLY file you should need to touch for day-to-day tuning
(timeframe, Telegram credentials, signal thresholds).

ARCHITECTURE NOTE (updated): the live data connection now uses the
pocketoptionapi_async library (see core/api_client.py) with a raw SSID
auth string, rather than the Playwright browser approach this file's
comments used to describe. The Playwright/browser_client.py path is kept
in the repo for reference but is no longer the active data source -
core/worker.py now wires up core/api_client.py instead.

Everything here can be overridden by environment variables (see .env.example)
so secrets (Telegram token, SSID, etc.) never need to be hardcoded or
committed to GitHub.
"""

import os
from pathlib import Path

# Load .env if python-dotenv is available (optional dependency)
try:
    from dotenv import load_dotenv

    ROOT_DIR = Path(__file__).resolve().parent.parent
    load_dotenv(ROOT_DIR / ".env")
except ImportError:
    pass

ROOT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Pocket Option connection (pocketoptionapi_async, via core/api_client.py)
# ---------------------------------------------------------------------------

# Full SSID auth string copied from your browser's Network -> WS ->
# Messages tab while logged into Pocket Option - same format as before:
#   42["auth",{"session":"a:4:{...}<hash>","isDemo":0,"uid":123,...}]
# Paste it EXACTLY as copied into .env, no edits to the escaping inside it.
PO_SSID = os.getenv("PO_SSID", "")


# ---------------------------------------------------------------------------
# Browser session (legacy - core/browser_client.py + tools/login_session.py)
# ---------------------------------------------------------------------------

# Where Playwright stores your logged-in browser profile (cookies, local
# storage, etc.) so the tool can reconnect without you logging in every
# time. Created and populated by running: python tools/login_session.py
BROWSER_PROFILE_DIR = ROOT_DIR / "browser_profile"

# Run the controlled browser visibly (default - CONFIRMED via testing
# that headless mode gets treated as suspicious by Pocket Option even
# with stealth patches applied: a valid saved session that authenticates
# fine in a visible browser was rejected back to the login page when
# launched headless. Visible/headed is what actually works reliably
# against this specific target, so it's the default now, not just a
# debugging fallback.) Set BROWSER_HEADLESS=true to try headless anyway
# (e.g. if you want to experiment further, or Pocket Option's detection
# changes in the future).
BROWSER_HEADLESS = os.getenv("BROWSER_HEADLESS", "false").lower() == "true"

# The actual trading screen URL the browser navigates to once it reuses
# your saved session. Using the quick high/low screen since that's where
# Pocket Option's own chart + live feed is active.
POCKET_OPTION_TRADE_URL = "https://pocketoption.com/en/cabinet/quick-high-low/"

# Seconds to wait after page load before we start trusting that the
# WebSocket connection (which the PAGE establishes, not us) is live.
BROWSER_SETTLE_SECONDS = 6

# Seconds to wait before retrying if the browser/page needs to be
# relaunched after a crash or an expired session redirect to login.
BROWSER_RECONNECT_DELAY = 8

# How often (in seconds) core/ssid_sniffer.py reloads its browser page to
# force a fresh auth frame, if it hasn't naturally seen a recent one on
# its own. Pocket Option's own page re-authenticates periodically without
# any help, so this is mostly a safety net - keeping it well under typical
# SSID lifetimes means api_client.py should never end up trying to use a
# genuinely stale one.
SSID_REFRESH_INTERVAL_SECONDS = 300

# Hard ceiling on how long ui/app.py's Connect screen will keep
# auto-rerunning itself waiting for the login subprocess to report a
# result, before showing a manual "Check again" button instead. This
# exists specifically to survive Streamlit's own occasional session-
# continuity hiccups (see ui/app.py for details) without ever spinning
# forever - the actual login flow (the real browser window) can take
# up to 5 minutes (see core/browser_client.py's run_login_flow), so this
# is set comfortably above that.
LOGIN_UI_TIMEOUT_SECONDS = 360


# ---------------------------------------------------------------------------
# Pairs to track (regular + OTC) - AUTO-DISCOVERED at runtime
# ---------------------------------------------------------------------------

# core/browser_client.py populates the real, current list of tradeable
# pairs (regular + OTC) by observing the live feed once connected - this
# is more accurate than a hardcoded list, since Pocket Option adds/removes
# OTC pairs over time and availability shifts by day/time.
#
# This list is a FALLBACK ONLY, used to populate the UI's pair selector
# before live discovery completes (e.g. on first render, before the
# browser has connected). It is replaced in-memory once real pairs are
# discovered - nothing in the UI should assume this list is final.
FALLBACK_PAIRS = [
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "AUDUSD",
    "USDCAD",
    "EURUSD_otc",
    "GBPUSD_otc",
    "USDJPY_otc",
    "AUDUSD_otc",
    "USDCAD_otc",
    "EURJPY_otc",
    "NZDUSD_otc",
]

DEFAULT_PAIR = "EURUSD_otc"


# ---------------------------------------------------------------------------
# Candle / timer settings
# ---------------------------------------------------------------------------

# Candle timeframe in seconds. 60 = 1 minute candles.
CANDLE_TIMEFRAME_SECONDS = int(os.getenv("CANDLE_TIMEFRAME_SECONDS", "60"))

# How many historical candles to keep in memory per pair (for chart + engine).
CANDLE_HISTORY_LENGTH = 200


# ---------------------------------------------------------------------------
# Signal engine settings (strategy/signal_engine.py)
# ---------------------------------------------------------------------------

# Minimum number of candles of confirmed history required before the engine
# will evaluate signals at all (avoids garbage signals on startup).
MIN_CANDLES_FOR_SIGNAL = 20

# Lookback window used to determine recent swing high/low structure.
STRUCTURE_LOOKBACK = 10

# Minimum candle body size, as a fraction of the candle's full range
# (high-low), required for a candle to count as a valid "confirmation"
# candle rather than indecision/doji noise.
MIN_BODY_RATIO = 0.45

# Cooldown in number of candles after a signal fires before the engine
# will consider firing another signal on the SAME pair (prevents spam).
SIGNAL_COOLDOWN_CANDLES = 2


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# If True, also send a "waiting for next candle close" style heartbeat
# message when a new watch cycle begins. If False, Telegram only receives
# the actual precise signals (recommended to keep this False for a clean
# channel - the live timer/waiting state is meant for the on-screen UI).
TELEGRAM_SEND_WAITING_UPDATES = os.getenv("TELEGRAM_SEND_WAITING_UPDATES", "false").lower() == "true"


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

DATA_DIR = ROOT_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
LOG_FILE = DATA_DIR / "signal_tool.log"
