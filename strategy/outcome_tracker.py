"""
strategy/outcome_tracker.py

Tracks the real outcome of each fired Signal: once the NEXT candle after a
signal closes, this determines WIN or LOSS by comparing that candle's
close price to the signal's entry price in the predicted direction, and
calculates the pip movement for context.

Kept completely separate from signal_engine.py (which only decides
direction) and from telegram/notifier.py (which only knows how to format
and send messages) - this module's only job is judging what already
happened. Swapping out the win/loss rule (e.g. comparing against the
candle's high/low instead of close, for a "touched in profit at any
point" rule) only requires editing this one file.

Win/loss rule used: classic Fixed-Time-Trade style, matching how Pocket
Option itself resolves these trades - compare the close price of the
candle immediately following the signal to the signal's entry price:
    CALL wins if next_close > entry_price
    PUT  wins if next_close < entry_price
    Exact tie (next_close == entry_price) counts as a loss, matching
    Pocket Option's own settlement rule for an unchanged price.
"""

import logging
from dataclasses import dataclass
from typing import Optional

from config import settings
from core.candle_builder import Candle
from strategy.signal_engine import Signal

logger = logging.getLogger("outcome_tracker")


# Pip size by pair - this is the standard convention (JPY pairs use 2
# decimal places for a pip, everything else uses 4). OTC pairs use the
# same convention as their non-OTC counterpart since they track the same
# underlying instrument.
def _pip_size(symbol: str) -> float:
    base = symbol.replace("_otc", "")
    if "JPY" in base.upper():
        return 0.01
    return 0.0001


@dataclass
class Outcome:
    signal: Signal
    result: str  # "WIN" or "LOSS"
    exit_price: float
    pip_movement: float  # signed: positive = price moved up, negative = moved down


class OutcomeTracker:
    """
    Call register_signal() right after a Signal fires. Call
    check_for_resolution() every time a candle closes - it will resolve
    any pending signal whose "next candle" is the one that just closed,
    and return the Outcome if one was resolved.
    """

    def __init__(self):
        # One pending signal per symbol at a time - if a new signal fires
        # on a symbol before the previous one resolved, the new one
        # simply replaces tracking for the old one (this matches the
        # signal engine's own cooldown, which prevents rapid re-firing on
        # the same pair anyway, so overlap shouldn't normally happen).
        self._pending: dict = {}

    def register_signal(self, signal: Signal):
        self._pending[signal.symbol] = signal

    def check_for_resolution(self, symbol: str, closed_candle: Candle) -> Optional[Outcome]:
        pending_signal = self._pending.get(symbol)
        if pending_signal is None:
            return None

        # The signal was generated from the candle that closed at
        # pending_signal.candle_close_time. The candle we're resolving
        # against must be the very next one - if this closed candle's
        # open_time isn't exactly one timeframe after the signal's candle,
        # it's not the right candle yet (or something else closed first).
        expected_open_time = pending_signal.candle_close_time + settings.CANDLE_TIMEFRAME_SECONDS
        if closed_candle.open_time != expected_open_time:
            return None

        exit_price = closed_candle.close
        pip_size = _pip_size(symbol)
        raw_movement = exit_price - pending_signal.entry_price
        pip_movement = raw_movement / pip_size

        if pending_signal.direction == "CALL":
            result = "WIN" if exit_price > pending_signal.entry_price else "LOSS"
        else:  # PUT
            result = "WIN" if exit_price < pending_signal.entry_price else "LOSS"

        outcome = Outcome(
            signal=pending_signal,
            result=result,
            exit_price=exit_price,
            pip_movement=pip_movement,
        )

        del self._pending[symbol]
        logger.info(
            f"OUTCOME: {symbol} {pending_signal.direction} -> {result} "
            f"({pip_movement:+.1f} pips, entry {pending_signal.entry_price:.5f} -> exit {exit_price:.5f})"
        )
        return outcome
