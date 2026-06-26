"""
core/worker.py

Standalone worker process. This is what actually owns the live data
connection, the candle builder, signal engine, outcome tracker, and
Telegram delivery - run as its OWN separate OS process (the same pattern
used elsewhere in this app for process isolation).

DATA SOURCE (updated): now uses core/api_client.py, which wraps the
pocketoptionapi_async library, rather than the Playwright browser
approach this docstring used to describe. That approach (core/
browser_client.py) is kept in the repo for reference but is no longer
wired in here - after extensive debugging, we switched to a dedicated,
actively-maintained Pocket Option client library instead of continuing
to reverse-engineer the protocol/browser-automation ourselves.

This process periodically writes its current state (connection status,
account mode, discovered pairs, live candles per pair, recent signals,
recent outcomes) into core/shared_store.py's SQLite file. ui/app.py (via
main.py) only ever reads from that file.

Run standalone (no UI, e.g. for a server, or just to test the connection
in isolation):
    python core/worker.py

Normally, you don't run this directly - ui/app.py launches and manages it
for you via main.py's WorkerHandle.
"""

import logging
import signal
import sys
import time
from pathlib import Path

# Force stdout/stderr to UTF-8 before anything logs - same reasoning as
# tools/login_session.py: Windows' default console encoding can crash on
# emoji/Unicode the moment something tries to print one, especially when
# output is being piped/captured (which is how main.py launches this
# process). No emoji are currently logged here, but this is cheap
# insurance against that crash if one's ever added later.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import settings
from core import shared_store
from core.api_client import PocketOptionAPIClient
from core.candle_builder import CandleBuilder
from core.ssid_sniffer import SsidSniffer
from strategy.outcome_tracker import OutcomeTracker
from strategy.signal_engine import SignalEngine
from telegram import notifier

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[
        logging.FileHandler(settings.LOG_FILE),
        logging.StreamHandler(),
    ],
)

logger = logging.getLogger("worker")

# How often the worker pushes its current state to SQLite. Candle ticks
# happen far more often than this - we don't write on every single tick
# (that would hammer the SQLite file pointlessly), just at a steady
# interval that's fast enough to feel live in the UI.
STATE_PUSH_INTERVAL_SECONDS = 1.0


class SignalToolEngine:
    """
    Holds the live browser client, candle builder, signal engine, outcome
    tracker, and a rolling history of fired signals/outcomes. Identical in
    spirit to the version that used to live in main.py - moved here
    because this IS the thing that needs to run as its own process now.
    """

    def __init__(self):
        self.candle_builder = CandleBuilder(on_candle_close=self._on_candle_close)
        self.signal_engine = SignalEngine()
        self.outcome_tracker = OutcomeTracker()

        # Sniffer keeps a real, visible, logged-in browser open and
        # continuously captures fresh SSIDs from its own outgoing auth
        # frames - this is what lets api_client.py authenticate without
        # you ever typing or pasting an SSID, and without it ever going
        # stale, since the browser itself keeps re-proving the session
        # is alive.
        self.ssid_sniffer = SsidSniffer(on_status=self._on_sniffer_status)

        self.browser_client = PocketOptionAPIClient(
            on_tick=self.candle_builder.on_tick,
            on_status=self._on_connection_status,
            on_pairs_discovered=self._on_pairs_discovered,
            ssid_provider=self.ssid_sniffer.get_latest_ssid,
        )

        self._signals_history = []
        self._outcomes_history = []
        self._discovered_pairs = list(settings.FALLBACK_PAIRS)
        self.last_status = "disconnected"
        self.last_sniffer_status = "disconnected"

    def start(self):
        logger.info("Starting Pocket Option Signal Tool worker...")
        self.ssid_sniffer.start()
        self.browser_client.start()

    def stop(self):
        self.browser_client.stop()
        self.ssid_sniffer.stop()

    def _on_sniffer_status(self, status: str):
        self.last_sniffer_status = status
        logger.info(f"SSID sniffer status: {status}")

    def _on_connection_status(self, status: str):
        self.last_status = status
        logger.info(f"Connection status: {status}")

    def _on_pairs_discovered(self, pairs: list):
        self._discovered_pairs = pairs

    def _on_candle_close(self, symbol: str, closed_candle):
        closed_candles = self.candle_builder.get_closed_candles(symbol)

        outcome = self.outcome_tracker.check_for_resolution(symbol, closed_candle)
        if outcome:
            self._outcomes_history.append(outcome)
            notifier.send_outcome(outcome)

        signal_result = self.signal_engine.evaluate(symbol, closed_candles)

        if signal_result:
            signal_result.payout_percent = self.browser_client.get_payout_percent(symbol)
            logger.info(f"SIGNAL: {symbol} -> {signal_result.direction} | {signal_result.reason}")
            self._signals_history.append(signal_result)
            self.outcome_tracker.register_signal(signal_result)
            notifier.send_signal(signal_result)
        elif settings.TELEGRAM_SEND_WAITING_UPDATES:
            description = self.signal_engine.waiting_description(symbol, closed_candles)
            notifier.send_message(f"⏳ {symbol}: {description}")

    def get_available_pairs(self) -> list:
        return self._discovered_pairs if self._discovered_pairs else list(settings.FALLBACK_PAIRS)

    @property
    def account_mode_label(self) -> str:
        is_demo = self.browser_client.is_demo
        if is_demo is None:
            return "Detecting..."
        return "DEMO" if is_demo else "LIVE"


def _candle_to_dict(candle):
    if candle is None:
        return None
    return {
        "open_time": candle.open_time,
        "open": candle.open,
        "high": candle.high,
        "low": candle.low,
        "close": candle.close,
        "is_closed": candle.is_closed,
    }


def _signal_to_dict(sig):
    return {
        "symbol": sig.symbol,
        "direction": sig.direction,
        "reason": sig.reason,
        "candle_close_time": sig.candle_close_time,
        "entry_price": sig.entry_price,
        "payout_percent": sig.payout_percent,
    }


def _outcome_to_dict(outcome):
    return {
        "signal": _signal_to_dict(outcome.signal),
        "result": outcome.result,
        "exit_price": outcome.exit_price,
        "pip_movement": outcome.pip_movement,
    }


def push_state(engine: SignalToolEngine):
    """
    Snapshots the engine's current state into SQLite. Called on a steady
    interval from the main loop below - this is the ENTIRE interface
    between this worker process and the Streamlit UI; nothing else
    crosses the process boundary.
    """
    shared_store.set_value("connection_status", engine.last_status)
    shared_store.set_value("is_connected", engine.browser_client.is_connected)
    shared_store.set_value("account_mode_label", engine.account_mode_label)
    shared_store.set_value("available_pairs", engine.get_available_pairs())
    shared_store.set_value("sniffer_status", engine.last_sniffer_status)
    shared_store.set_value(
        "sniffer_ssid_age_seconds", engine.ssid_sniffer.get_latest_ssid_age_seconds()
    )

    candles_by_pair = {}
    for symbol in engine.candle_builder.known_symbols():
        candles_by_pair[symbol] = {
            "closed": [
                _candle_to_dict(c)
                for c in engine.candle_builder.get_closed_candles(symbol, count=settings.CANDLE_HISTORY_LENGTH)
            ],
            "current": _candle_to_dict(engine.candle_builder.get_current_candle(symbol)),
        }
    shared_store.set_value("candles_by_pair", candles_by_pair)

    shared_store.set_value(
        "recent_signals",
        [_signal_to_dict(s) for s in engine._signals_history[-30:]],
    )
    shared_store.set_value(
        "recent_outcomes",
        [_outcome_to_dict(o) for o in engine._outcomes_history[-30:]],
    )
    shared_store.set_value("worker_heartbeat", time.time())


def main():
    shared_store.clear_all()
    engine = SignalToolEngine()
    engine.start()

    running = {"flag": True}

    def _handle_shutdown(signum, frame):
        logger.info("Received shutdown signal, stopping worker...")
        running["flag"] = False

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    logger.info(
        f"Worker running. {settings.CANDLE_TIMEFRAME_SECONDS}s candles. "
        f"Pairs will populate from live data once connected."
    )

    try:
        while running["flag"]:
            push_state(engine)
            time.sleep(STATE_PUSH_INTERVAL_SECONDS)
    finally:
        engine.stop()
        logger.info("Worker stopped.")


if __name__ == "__main__":
    main()
