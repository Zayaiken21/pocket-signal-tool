"""
telegram/notifier.py

Sends formatted signal messages to your Telegram bot/channel.

Uses Telegram's plain HTTP Bot API directly (no extra dependency needed
beyond `requests`) - one less moving part to break.

Per your settings, this only sends the PRECISE signal once a candle has
closed and the engine confirms a direction. It deliberately does NOT spam
"waiting" updates to Telegram by default (that live countdown belongs in
the on-screen UI) - see config/settings.py TELEGRAM_SEND_WAITING_UPDATES
if you want to change that.
"""

import logging
import time

import requests

from config import settings
from strategy.signal_engine import Signal

logger = logging.getLogger("telegram_notifier")

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/sendMessage"


def _format_pair_name(symbol: str) -> str:
    """EURUSD_otc -> EUR/USD (OTC)"""
    is_otc = symbol.endswith("_otc")
    base = symbol.replace("_otc", "")
    if len(base) == 6:
        pretty = f"{base[:3]}/{base[3:]}"
    else:
        pretty = base
    return f"{pretty} (OTC)" if is_otc else pretty


def format_signal_message(signal: Signal) -> str:
    direction_label = "CALL (UP) 🟢⬆️" if signal.direction == "CALL" else "PUT (DOWN) 🔴⬇️"
    pair = _format_pair_name(signal.symbol)
    close_time = time.strftime("%H:%M:%S", time.localtime(signal.candle_close_time))

    payout_line = ""
    if signal.payout_percent is not None:
        payout_line = f"<b>Payout:</b> {signal.payout_percent:.0f}%\n"

    return (
        f"<b>📡 SIGNAL CONFIRMED</b>\n\n"
        f"<b>Pair:</b> {pair}\n"
        f"<b>Direction:</b> {direction_label}\n"
        f"<b>Entry:</b> {signal.entry_price:.5f}\n"
        f"{payout_line}"
        f"<b>Candle closed:</b> {close_time}\n\n"
        f"<i>{signal.reason}</i>\n\n"
        f"⏳ Take the next candle."
    )


def format_outcome_message(outcome) -> str:
    """
    Sticker-style WIN/LOSS result message, sent automatically once the
    candle following a signal closes and the real outcome is known.

    Telegram's Bot API doesn't support custom CSS/gradients in plain
    messages (that's a platform limitation, not something we can work
    around) - this uses bold text, color-coded emoji, and block-character
    framing as the closest equivalent to a colored "sticker" within what
    Telegram actually renders.
    """
    signal = outcome.signal
    pair = _format_pair_name(signal.symbol)
    direction_label = "CALL (UP)" if signal.direction == "CALL" else "PUT (DOWN)"

    if outcome.result == "WIN":
        header = "🟩🟩🟩 <b>WIN</b> 🟩🟩🟩"
        pip_line = f"📈 <b>+{abs(outcome.pip_movement):.1f} pips</b> in your favor"
    else:
        header = "🟥🟥🟥 <b>LOSS</b> 🟥🟥🟥"
        pip_line = f"📉 <b>{outcome.pip_movement:+.1f} pips</b>"

    payout_line = ""
    if signal.payout_percent is not None:
        payout_line = f"<b>Payout was:</b> {signal.payout_percent:.0f}%\n"

    return (
        f"{header}\n\n"
        f"<b>Pair:</b> {pair}\n"
        f"<b>Direction:</b> {direction_label}\n"
        f"<b>Entry:</b> {signal.entry_price:.5f}\n"
        f"<b>Exit:</b> {outcome.exit_price:.5f}\n"
        f"{pip_line}\n"
        f"{payout_line}"
    )


def send_message(text: str) -> bool:
    """
    Send a raw message to the configured Telegram chat.

    Returns True on success, False on failure (logged, never raises - a
    Telegram outage should never crash the signal engine or the UI).
    """
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        logger.warning("Telegram not configured (missing bot token or chat id) - skipping send.")
        return False

    url = TELEGRAM_API_BASE.format(token=settings.TELEGRAM_BOT_TOKEN)
    payload = {
        "chat_id": settings.TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }

    try:
        response = requests.post(url, json=payload, timeout=10)
        if response.status_code != 200:
            logger.warning(f"Telegram send failed: {response.status_code} {response.text}")
            return False
        return True
    except requests.RequestException as exc:
        logger.warning(f"Telegram send error: {exc}")
        return False


def send_signal(signal: Signal) -> bool:
    """Convenience wrapper: format + send a Signal object."""
    return send_message(format_signal_message(signal))


def send_outcome(outcome) -> bool:
    """Convenience wrapper: format + send an Outcome object."""
    return send_message(format_outcome_message(outcome))


def send_test_message() -> bool:
    """Used by the 'Test Telegram connection' button in the UI."""
    return send_message("✅ Pocket Option Signal Tool is connected and ready.")
