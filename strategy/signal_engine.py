"""
strategy/signal_engine.py

Signal logic: "Structure Break + Confirmation"

This is intentionally a simple, fully transparent model to start with - easy
to read, easy to tune, easy to verify against the chart by eye. It is NOT
the SMC/ICT engine from TradeSmart; it's a separate, independent strategy so
this tool has no dependency on that codebase at all.

Concept:
  1. Look at the last STRUCTURE_LOOKBACK closed candles and find the most
     recent swing high and swing low (simple local max/min).
  2. A signal is considered when the latest CLOSED candle breaks beyond that
     recent swing high (-> bullish break) or swing low (-> bearish break).
  3. The breaking candle itself must be a "confirmation" candle: a real-
     bodied candle (not a doji) in the direction of the break, with body
     size >= MIN_BODY_RATIO of its full range. This filters out weak wicks
     that poke through a level but close back inside it.
  4. If both conditions hold, a signal fires in the direction of the break,
     valid for the NEXT candle.
  5. A cooldown prevents re-firing on the same pair for a few candles after
     a signal, so the channel doesn't get spammed during choppy structure
     breaks back and forth.

This module only decides direction - it does not know about Telegram, the
UI, or the websocket. That separation is what lets you replace this file
entirely with a more advanced model later without anything else breaking.
"""

from dataclasses import dataclass
from typing import Optional

from config import settings
from core.candle_builder import Candle


@dataclass
class Signal:
    symbol: str
    direction: str  # "CALL" (up) or "PUT" (down)
    reason: str
    candle_close_time: float
    entry_price: float
    payout_percent: Optional[float] = None  # live payout % for this pair at signal time, if known
    direction: str  # "CALL" (up) or "PUT" (down)
    reason: str
    candle_close_time: float
    entry_price: float


class SignalEngine:
    def __init__(self):
        # Tracks, per symbol, how many candles ago the last signal fired -
        # used to enforce the cooldown.
        self._last_signal_index: dict[str, int] = {}

    def evaluate(self, symbol: str, closed_candles: list) -> Optional[Signal]:
        """
        Call this every time a candle closes for a given symbol.

        Args:
            symbol: e.g. "EURUSD_otc"
            closed_candles: list of Candle, oldest -> newest, the most
                            recent entry being the candle that JUST closed.

        Returns:
            A Signal if conditions are met, otherwise None.
        """
        if len(closed_candles) < settings.MIN_CANDLES_FOR_SIGNAL:
            return None

        current_index = len(closed_candles) - 1
        last_fired = self._last_signal_index.get(symbol)
        if last_fired is not None:
            candles_since = current_index - last_fired
            if candles_since < settings.SIGNAL_COOLDOWN_CANDLES:
                return None

        lookback = closed_candles[-(settings.STRUCTURE_LOOKBACK + 1):-1]
        if len(lookback) < settings.STRUCTURE_LOOKBACK:
            return None

        latest = closed_candles[-1]

        swing_high = max(c.high for c in lookback)
        swing_low = min(c.low for c in lookback)

        signal = None

        broke_up = latest.close > swing_high
        broke_down = latest.close < swing_low

        is_strong_bullish = latest.is_bullish and latest.body_ratio >= settings.MIN_BODY_RATIO
        is_strong_bearish = latest.is_bearish and latest.body_ratio >= settings.MIN_BODY_RATIO

        if broke_up and is_strong_bullish:
            signal = Signal(
                symbol=symbol,
                direction="CALL",
                reason=(
                    f"Bullish break of recent swing high "
                    f"({swing_high:.5f}) with strong confirmation candle "
                    f"(body {latest.body_ratio:.0%} of range)."
                ),
                candle_close_time=latest.open_time,
                entry_price=latest.close,
            )
        elif broke_down and is_strong_bearish:
            signal = Signal(
                symbol=symbol,
                direction="PUT",
                reason=(
                    f"Bearish break of recent swing low "
                    f"({swing_low:.5f}) with strong confirmation candle "
                    f"(body {latest.body_ratio:.0%} of range)."
                ),
                candle_close_time=latest.open_time,
                entry_price=latest.close,
            )

        if signal:
            self._last_signal_index[symbol] = current_index

        return signal

    def waiting_description(self, symbol: str, closed_candles: list) -> str:
        """
        Human-readable description of what the engine is currently waiting
        for on this pair - shown in the UI between signals, as requested:
        "waiting for a close of the candle" with context on what would
        trigger a signal.
        """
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
