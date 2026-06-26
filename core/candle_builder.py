"""
core/candle_builder.py

Converts a raw tick stream (symbol, price, timestamp) into clean OHLC
candles, one per pair, aligned to wall-clock boundaries (e.g. every minute
on the minute - same as Pocket Option's own charts).

This module also tracks the "live timer" state for each pair: how many
seconds remain until the current candle closes. The UI and signal engine
both read this so the countdown shown on screen and the countdown driving
signal evaluation are always the exact same number.
"""

import time
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

from config import settings


@dataclass
class Candle:
    open_time: float
    open: float
    high: float
    low: float
    close: float
    is_closed: bool = False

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
        return max(self.high - self.low, 1e-9)  # avoid div-by-zero

    @property
    def body_ratio(self) -> float:
        return self.body_size / self.full_range


@dataclass
class PairState:
    symbol: str
    candles: list = field(default_factory=list)  # closed candles, oldest -> newest
    current: Optional[Candle] = None
    last_price: Optional[float] = None
    last_update: float = 0.0


class CandleBuilder:
    """
    Maintains rolling OHLC candle history for every watched pair.

    Thread-safe: ticks arrive from the WS client's background thread, while
    the UI and signal engine read from the main/UI thread.
    """

    def __init__(self, on_candle_close: Optional[Callable[[str, Candle], None]] = None):
        self.timeframe = settings.CANDLE_TIMEFRAME_SECONDS
        self.max_history = settings.CANDLE_HISTORY_LENGTH
        self.on_candle_close = on_candle_close or (lambda symbol, candle: None)

        self._states: dict[str, PairState] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Tick ingestion (called by browser_client.PocketOptionBrowserClient on_tick)
    # ------------------------------------------------------------------

    def on_tick(self, symbol: str, price: float, timestamp: float):
        bucket_start = self._bucket_start(timestamp)

        with self._lock:
            state = self._states.get(symbol)
            if state is None:
                state = PairState(symbol=symbol)
                self._states[symbol] = state

            state.last_price = price
            state.last_update = timestamp

            current = state.current

            if current is None:
                state.current = Candle(
                    open_time=bucket_start, open=price, high=price, low=price, close=price
                )
                return

            if current.open_time == bucket_start:
                # Same candle, update high/low/close.
                current.high = max(current.high, price)
                current.low = min(current.low, price)
                current.close = price
                return

            # A new bucket has started -> close out the old candle.
            current.is_closed = True
            state.candles.append(current)
            if len(state.candles) > self.max_history:
                state.candles.pop(0)

            state.current = Candle(
                open_time=bucket_start, open=price, high=price, low=price, close=price
            )

        # Fire outside the lock to avoid holding it during callback work
        # (e.g. signal engine evaluation, Telegram send).
        self.on_candle_close(symbol, current)

    def _bucket_start(self, timestamp: float) -> float:
        return timestamp - (timestamp % self.timeframe)

    # ------------------------------------------------------------------
    # Read access for UI / strategy
    # ------------------------------------------------------------------

    def get_state(self, symbol: str) -> Optional[PairState]:
        with self._lock:
            return self._states.get(symbol)

    def get_closed_candles(self, symbol: str, count: Optional[int] = None) -> list:
        with self._lock:
            state = self._states.get(symbol)
            if not state:
                return []
            candles = state.candles
            return candles[-count:] if count else list(candles)

    def get_current_candle(self, symbol: str) -> Optional[Candle]:
        with self._lock:
            state = self._states.get(symbol)
            return state.current if state else None

    def seconds_until_close(self, symbol: Optional[str] = None) -> float:
        """
        Seconds remaining until the current candle closes.

        Since all pairs share the same wall-clock-aligned timeframe, this
        doesn't actually depend on which symbol you pass - it's purely a
        function of the current time. The symbol arg exists for API clarity
        and in case per-pair timeframes are added later.
        """
        now = time.time()
        bucket_start = self._bucket_start(now)
        elapsed = now - bucket_start
        return max(0.0, self.timeframe - elapsed)

    def known_symbols(self) -> list:
        with self._lock:
            return list(self._states.keys())
