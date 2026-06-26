"""
main.py

Thin client used by ui/app.py. Launches core/worker.py as its own
separate OS process (the real Playwright connection lives there now -
see core/worker.py for why) and exposes a simple read-only interface over
core/shared_store.py's SQLite file for the UI to poll.

This file does NOT import Playwright, browser_client, or anything that
touches the live browser connection directly - that separation is exactly
what fixes the reliability problems from running Playwright as a thread
inside Streamlit's own process.

Run the worker directly (no UI, e.g. for a server, Telegram-only):
    python core/worker.py

Run with the live chart dashboard (launches the worker for you):
    streamlit run ui/app.py

Before either will work, you need a saved login session:
    python tools/login_session.py
"""

import logging
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from config import settings
from core import shared_store
from strategy.outcome_tracker import Outcome
from strategy.signal_engine import Signal

logger = logging.getLogger("main")

PROJECT_ROOT = Path(__file__).resolve().parent
WORKER_SCRIPT = PROJECT_ROOT / "core" / "worker.py"

# If the worker hasn't written a heartbeat in this many seconds, treat it
# as dead/stalled rather than trusting stale data - this catches the
# worker process crashing without cleanly updating its own status.
WORKER_HEARTBEAT_TIMEOUT_SECONDS = 15


def _dict_to_signal(d: dict) -> Signal:
    return Signal(
        symbol=d["symbol"],
        direction=d["direction"],
        reason=d["reason"],
        candle_close_time=d["candle_close_time"],
        entry_price=d["entry_price"],
        payout_percent=d.get("payout_percent"),
    )


def _dict_to_outcome(d: dict) -> Outcome:
    return Outcome(
        signal=_dict_to_signal(d["signal"]),
        result=d["result"],
        exit_price=d["exit_price"],
        pip_movement=d["pip_movement"],
    )


class WorkerHandle:
    """
    Launches and monitors the worker subprocess, and provides read access
    to whatever state it's published to shared_store. One instance of
    this is created per Streamlit session (see ui/app.py) - it does NOT
    create a new worker process on every Streamlit rerun, only once.
    """

    def __init__(self):
        self._process: Optional[subprocess.Popen] = None

    def start(self):
        if not settings.BROWSER_PROFILE_DIR.exists() or not any(
            settings.BROWSER_PROFILE_DIR.iterdir()
        ):
            raise RuntimeError(
                "No saved browser session found. Connect first using the "
                "button on this page, or run:\n"
                "    python tools/login_session.py"
            )

        logger.info("Launching worker process...")
        self._process = subprocess.Popen(
            [sys.executable, str(WORKER_SCRIPT)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self):
        if self._process is not None:
            self._process.terminate()
            try:
                # Wait for the OS to actually finish tearing down the
                # process - terminate() only SENDS the signal, it doesn't
                # block until the process is gone. Without this wait, a
                # fresh worker could be launched (e.g. right after a
                # login completes) while the OLD worker's browser is
                # still mid-shutdown and still holding the Playwright
                # profile directory's lock file, causing the new
                # browser launch to fail with TargetClosedError.
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "Worker process did not exit within 10s of terminate() - "
                    "force-killing it so its browser profile lock is released."
                )
                self._process.kill()
                self._process.wait(timeout=5)
            self._process = None

    @property
    def is_running(self) -> bool:
        """
        True if the worker subprocess is alive AND has published a recent
        heartbeat - both conditions matter, since a hung-but-not-crashed
        process would pass the first check while serving stale data.
        """
        if self._process is None or self._process.poll() is not None:
            return False
        heartbeat = shared_store.get_value("worker_heartbeat")
        if heartbeat is None:
            return False
        return (time.time() - heartbeat) < WORKER_HEARTBEAT_TIMEOUT_SECONDS

    # ------------------------------------------------------------------
    # Read access (used by the UI) - all of this reads from SQLite, never
    # from the worker process directly.
    # ------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return bool(shared_store.get_value("is_connected", False))

    @property
    def last_status(self) -> str:
        return shared_store.get_value("connection_status", "disconnected")

    @property
    def account_mode_label(self) -> str:
        return shared_store.get_value("account_mode_label", "Detecting...")

    @property
    def sniffer_status(self) -> str:
        """
        Status of the background browser that's continuously capturing
        fresh SSIDs (see core/ssid_sniffer.py). Separate from
        last_status, which is the actual data connection's status -
        these can legitimately differ for a moment (e.g. sniffer
        connected and feeding SSIDs while the data client is still
        reconnecting with the latest one).
        """
        return shared_store.get_value("sniffer_status", "disconnected")

    @property
    def sniffer_ssid_age_seconds(self) -> Optional[float]:
        return shared_store.get_value("sniffer_ssid_age_seconds", None)

    def get_available_pairs(self) -> list:
        return shared_store.get_value("available_pairs", list(settings.FALLBACK_PAIRS))

    def get_closed_candles(self, symbol: str) -> list:
        candles_by_pair = shared_store.get_value("candles_by_pair", {})
        pair_data = candles_by_pair.get(symbol, {})
        return [_DictCandle(c) for c in pair_data.get("closed", []) if c]

    def get_current_candle(self, symbol: str):
        candles_by_pair = shared_store.get_value("candles_by_pair", {})
        pair_data = candles_by_pair.get(symbol, {})
        current = pair_data.get("current")
        return _DictCandle(current) if current else None

    def seconds_until_close(self, symbol: Optional[str] = None) -> float:
        # Identical math to CandleBuilder.seconds_until_close - kept here
        # too since the UI needs this every render and it's purely a
        # function of wall-clock time, not something that needs to round
        # -trip through the worker process at all.
        now = time.time()
        bucket_start = now - (now % settings.CANDLE_TIMEFRAME_SECONDS)
        return max(0.0, settings.CANDLE_TIMEFRAME_SECONDS - (now - bucket_start))

    def get_recent_signals(self, limit: int = 15) -> list:
        raw = shared_store.get_value("recent_signals", [])
        return [_dict_to_signal(d) for d in raw[-limit:]]

    def get_recent_outcomes(self, limit: int = 15) -> list:
        raw = shared_store.get_value("recent_outcomes", [])
        return [_dict_to_outcome(d) for d in raw[-limit:]]

    def get_latest_signal(self, symbol: str) -> Optional[Signal]:
        matches = [s for s in self.get_recent_signals(limit=100) if s.symbol == symbol]
        return matches[-1] if matches else None

    def waiting_description(self, symbol: str, closed_candles: list) -> str:
        # Mirrors SignalEngine.waiting_description's output shape without
        # needing the actual engine instance (which lives in the worker
        # process, not here) - this is intentionally a simplified version
        # since the UI uses it only for an informational caption.
        if len(closed_candles) < settings.STRUCTURE_LOOKBACK:
            return "Building candle history before structure can be evaluated..."
        lookback = closed_candles[-settings.STRUCTURE_LOOKBACK:]
        swing_high = max(c.high for c in lookback)
        swing_low = min(c.low for c in lookback)
        return (
            f"Waiting for next candle close. Watching for a break above "
            f"{swing_high:.5f} (CALL) or below {swing_low:.5f} (PUT) "
            f"with a strong confirmation candle."
        )


class _DictCandle:
    """
    Thin read-only wrapper that makes a plain dict (as read from SQLite)
    quack like a real core.candle_builder.Candle - this is what lets
    ui/chart.py and ui/app.py use the exact same attribute access
    (c.open, c.high, c.is_bullish, etc.) regardless of whether the candle
    came from a live in-process CandleBuilder or from shared_store.
    """

    def __init__(self, d: dict):
        self.open_time = d["open_time"]
        self.open = d["open"]
        self.high = d["high"]
        self.low = d["low"]
        self.close = d["close"]
        self.is_closed = d["is_closed"]

    @property
    def is_bullish(self) -> bool:
        return self.close > self.open

    @property
    def is_bearish(self) -> bool:
        return self.close < self.open

    @property
    def body_size(self) -> float:
        return abs(self.close - self.open)

    @property
    def full_range(self) -> float:
        return max(self.high - self.low, 1e-9)

    @property
    def body_ratio(self) -> float:
        return self.body_size / self.full_range
