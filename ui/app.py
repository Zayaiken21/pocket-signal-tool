"""
ui/app.py

Main Streamlit dashboard:
  - Live candlestick chart for a selected pair (regular or OTC)
  - Live countdown ring showing time until the current candle closes
  - Status banner: either "waiting for close, watching for X" or, right
    after a signal fires, the confirmed signal (direction + pair)
  - Recent signal feed
  - Connection status + Telegram test button

Run with:
    streamlit run ui/app.py

This file is intentionally "dumb" - it only displays state and triggers
actions. The REAL connection (Playwright, headless + stealth) runs in
core/worker.py as its own separate OS process, launched and monitored via
main.WorkerHandle. This script never imports Playwright or
core/browser_client.py directly - everything it shows comes from reading
core/shared_store.py's SQLite file, which the worker process writes to.
That separation is what makes the live connection reliable: an earlier
version ran Playwright as a background thread inside this very process,
which had real, hard-to-fix reliability problems on Windows.
"""

import sys
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

# Make sure the project root (the folder containing config/, core/,
# strategy/, telegram/, main.py) is on sys.path. Streamlit runs this file
# directly via `streamlit run ui/app.py`, which does NOT automatically add
# the parent folder to sys.path the way `python main.py` from the root
# would - without this, every "from config import ..." style import below
# fails with ModuleNotFoundError. This must happen before any of our own
# package imports.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import streamlit as st

from config import settings
from core import shared_store
from main import WorkerHandle
from styles.loader import inject_theme
from telegram import notifier
from ui.chart import build_candle_chart
from ui.timer_widget import render_status_banner, render_timer_ring

st.set_page_config(
    page_title="Pocket Option Signal Tool",
    page_icon="📡",
    layout="wide",
)

# ---------------------------------------------------------------------------
# Global page styling - "Royal Sky" theme, all tokens/CSS live in
# styles/theme.css. Edit that file to change colors/spacing; this is just
# the one line that loads it.
# ---------------------------------------------------------------------------

inject_theme()


# ---------------------------------------------------------------------------
# Connect flow: if no saved browser session exists yet, show a button that
# launches the login flow AS A SEPARATE PYTHON PROCESS (subprocess.Popen).
#
# History: an earlier version forced Windows onto
# WindowsSelectorEventLoopPolicy before launching Playwright, based on a
# real but unrelated Windows asyncio issue. That was actively wrong for
# this codebase - Windows' actual default (WindowsProactorEventLoopPolicy,
# confirmed directly in the user's environment) already supports
# subprocess creation just fine, and the "fix" was overriding it with the
# one policy that does NOT support subprocesses. That code has been
# removed entirely - core/browser_client.py no longer touches the event
# loop policy at all, and Playwright runs the same correct default
# whether on the main thread, a background thread, or a subprocess.
#
# We still use a subprocess (not calling run_login_flow directly in a
# thread here) because it's the simplest way for a long-running,
# blocking, GUI-opening operation to coexist with Streamlit's own
# execution model without needing extra plumbing for that specific
# interaction - not because of the asyncio issue above, which is fully
# resolved.
#
# We read the subprocess's stdout line-by-line in a background thread
# (safe - that thread only does text I/O, never touches Playwright or
# asyncio itself) and poll its progress/exit code via session_state,
# across Streamlit's normal once-per-second rerun.
# ---------------------------------------------------------------------------

def _has_saved_session() -> bool:
    return settings.BROWSER_PROFILE_DIR.exists() and any(settings.BROWSER_PROFILE_DIR.iterdir())


def _worker_reports_expired_session() -> bool:
    """
    The worker process detects an expired session by being redirected to
    Pocket Option's login page instead of the trading screen, and reports
    "session_expired" via shared_store - but a saved (now-stale) profile
    folder still exists on disk, so _has_saved_session() alone wouldn't
    catch this. Checking both is what lets the Connect screen re-appear
    automatically instead of leaving a dead-end red status badge with no
    way to fix it short of a terminal command.
    """
    return (
        shared_store.get_value("connection_status") == "session_expired"
        or shared_store.get_value("sniffer_status") == "session_expired"
    )


_session_needs_reconnect = not _has_saved_session() or _worker_reports_expired_session()


class _LoginProgress:
    """
    Plain, ordinary Python object - NOT st.session_state - that the
    background reader thread writes into. Streamlit's session_state is
    scoped to a specific script run, and a background thread touching it
    after Streamlit has moved on to a new rerun can fail with
    "KeyError: ... has no key" or similar - session_state access from any
    thread other than the main script thread isn't reliably supported.
    A plain object with a lock sidesteps that entirely: the thread writes
    here, and the Streamlit script (on its own thread, every rerun) reads
    from here - never the other way around.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.lines: list = []
        self.latest_line: str = ""
        self.finished: bool = False
        self.success: Optional[bool] = None

    def reset(self):
        with self.lock:
            self.lines = []
            self.latest_line = ""
            self.finished = False
            self.success = None

    def add_line(self, line: str):
        with self.lock:
            self.latest_line = line
            self.lines.append(line)

    def mark_finished(self, success: bool):
        with self.lock:
            self.finished = True
            self.success = success

    def snapshot(self):
        with self.lock:
            return list(self.lines), self.latest_line, self.finished, self.success


if "_login_progress" not in st.session_state:
    st.session_state._login_progress = _LoginProgress()
_login_progress: _LoginProgress = st.session_state._login_progress

if "login_process" not in st.session_state:
    st.session_state.login_process = None
    st.session_state.login_result = None  # None = not run yet, True/False = finished

if _session_needs_reconnect and st.session_state.login_result is not True:
    connect_panel = st.container(border=True)
    with connect_panel:
        st.markdown(
            '<h2 style="color: var(--text-primary); margin-top: 0;">Connect to Pocket Option</h2>',
            unsafe_allow_html=True,
        )
        st.markdown(
            '<p style="color: var(--text-secondary); font-family: var(--font-sans); '
            'max-width: 560px; line-height: 1.6;">'
            "This tool connects through a real browser session so it behaves "
            "exactly like you logged in normally. Click below - a browser "
            "window will open. Log into your Pocket Option account there "
            "(demo or live, your choice), and this page will pick it up "
            "automatically once you reach the trading screen.</p>",
            unsafe_allow_html=True,
        )

        connect_clicked = st.button(
            "🔌 Connect to Pocket Option"
            if st.session_state.login_result is not False
            else "🔌 Try connecting again",
            disabled=st.session_state.login_process is not None,
            type="primary",
        )

        if connect_clicked and st.session_state.login_process is None:
            # Stop any existing worker FIRST, and wait for it to fully
            # exit, before launching the login flow's own browser - both
            # would otherwise be racing to launch a Playwright browser
            # against the exact same profile directory, which only one
            # process can hold a lock on at a time (this was the root
            # cause of a real TargetClosedError crash loop).
            if "engine" in st.session_state:
                with st.spinner("Stopping previous session..."):
                    st.session_state.engine.stop()
                del st.session_state["engine"]

            st.session_state.login_result = None
            st.session_state.login_started_at = time.time()
            _login_progress.reset()

            process = subprocess.Popen(
                [sys.executable, str(PROJECT_ROOT / "tools" / "login_session.py")],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            st.session_state.login_process = process

            def _read_output(proc, progress: _LoginProgress):
                # Writes ONLY to the plain _LoginProgress object above -
                # never touches st.session_state. This function runs on a
                # background thread for the lifetime of the subprocess,
                # potentially spanning many Streamlit reruns.
                for line in proc.stdout:
                    line = line.rstrip()
                    if line:
                        progress.add_line(line)
                proc.wait()
                progress.mark_finished(proc.returncode == 0)

            threading.Thread(target=_read_output, args=(process, _login_progress), daemon=True).start()
            time.sleep(0.3)

        lines, latest_line, finished, success = _login_progress.snapshot()

        # Hard ceiling on how long this screen will keep auto-rerunning
        # itself waiting for a result, regardless of WHY progress isn't
        # advancing - a known Streamlit framework bug ("Bad message
        # format: Tried to use SessionInfo before it was initialized",
        # streamlit/streamlit#9767) can disrupt session continuity mid-
        # flight, which could otherwise leave this polling loop spinning
        # forever with no way to recover except force-closing the tab.
        # login_started_at is read fresh from session_state each rerun
        # (not from the same closure/object the background thread writes
        # to), so even if _login_progress itself somehow gets replaced by
        # a fresh, never-updated instance, elapsed time still advances
        # and this ceiling still fires.
        login_started_at = st.session_state.get("login_started_at")
        elapsed = (time.time() - login_started_at) if login_started_at else 0
        timed_out = elapsed > settings.LOGIN_UI_TIMEOUT_SECONDS

        if st.session_state.login_process is not None and not finished and not timed_out:
            st.markdown(
                f'<p style="color: var(--text-muted); font-family: var(--font-mono); font-size: 13px;">'
                f"⏳ {latest_line or 'Starting...'}</p>",
                unsafe_allow_html=True,
            )
            time.sleep(1)
            st.rerun()
        elif timed_out and not finished:
            # Don't kill the actual subprocess - the real browser login
            # may still be in progress and the user may still be mid-
            # login. We just stop this screen from auto-rerunning forever
            # waiting on it, and let them manually retry, which re-checks
            # _has_saved_session() fresh - if the login actually completed
            # in the background despite this screen losing track of it,
            # the very next rerun will see the saved session and move on.
            st.warning(
                "This is taking longer than expected, or the page lost track "
                "of progress (a known Streamlit display issue, not necessarily "
                "a sign the login itself failed). If you finished logging in "
                "in the browser window, click below to check again."
            )
            if st.button("Check again"):
                st.session_state.login_process = None
                st.rerun()
        elif finished and success:
            st.session_state.login_process = None
            st.session_state.login_result = True
            # If a worker from a previous (now-stale) session is still
            # running, stop it BEFORE moving on - stop() now properly
            # waits for the old process to fully exit, which matters
            # because its browser holds a lock on the Playwright profile
            # directory that the NEXT worker's browser needs to acquire.
            # Skipping this wait was the root cause of a real bug: the
            # new worker's browser launch failing with TargetClosedError
            # because the old one hadn't released the lock yet.
            if "engine" in st.session_state:
                with st.spinner("Finishing previous session cleanup..."):
                    st.session_state.engine.stop()
                del st.session_state["engine"]
            st.success("✅ Connected! Loading the dashboard...")
            time.sleep(1.0)
            st.rerun()
        elif finished and not success:
            st.session_state.login_process = None
            st.session_state.login_result = False
            st.error(
                "Login wasn't completed. Here's exactly what happened, "
                "for troubleshooting:"
            )
            st.code("\n".join(lines) or "(no output captured)")

    st.stop()


# ---------------------------------------------------------------------------
# Worker bootstrap (singleton across reruns via session_state) - launches
# core/worker.py as its own separate process. This Streamlit script never
# imports Playwright or browser_client directly; engine.* below all reads
# from SQLite via main.WorkerHandle.
# ---------------------------------------------------------------------------

if "engine" not in st.session_state:
    st.session_state.engine = WorkerHandle()
    st.session_state.startup_error = None
    try:
        st.session_state.engine.start()
    except RuntimeError as exc:
        # Shouldn't normally happen now that the Connect button above
        # guarantees a session exists before we get here, but kept as a
        # safety net (e.g. the profile folder existing but being empty/
        # corrupted in some edge case).
        st.session_state.startup_error = str(exc)

engine = st.session_state.engine

if st.session_state.get("startup_error"):
    st.error(
        "**Couldn't start the connection.**\n\n"
        f"{st.session_state.startup_error}"
    )
    st.stop()


# ---------------------------------------------------------------------------
# Sidebar: pair selection + connection status + Telegram test
# ---------------------------------------------------------------------------

with st.sidebar:
    st.markdown('<div class="sidebar-brand">📡 Signal Tool</div>', unsafe_allow_html=True)
    st.caption("Pocket Option live data + signal engine")

    # Connection status badges - the browser client reports more granular
    # states than the old raw-socket client did, since launching a real
    # browser + page load + settle time takes a few seconds.
    status_badges = {
        "launching_browser": "🟡 Launching browser...",
        "loading_page": "🟡 Loading Pocket Option...",
        "connected": "🟢 Connected",
        "disconnected": "🟡 Reconnecting...",
        "session_expired": "🔴 Session expired - reconnecting...",
    }
    if not engine.is_running:
        connection_label = "🔴 Worker not responding"
    else:
        current_status = engine.last_status or ("connected" if engine.is_connected else "disconnected")
        connection_label = status_badges.get(current_status, f"🟡 {current_status}")
    st.markdown(f"**Status:** {connection_label}")
    st.caption(f"Account: {engine.account_mode_label}")

    sniffer_status = engine.sniffer_status
    ssid_age = engine.sniffer_ssid_age_seconds
    if sniffer_status == "connected" and ssid_age is not None:
        st.caption(f"🔑 Session auto-refreshed {int(ssid_age)}s ago")
    elif sniffer_status == "session_expired":
        st.caption("🔑 ⚠️ Saved session expired - use Connect to log in again")
    elif sniffer_status in ("launching_browser", "loading_page"):
        st.caption("🔑 Opening browser to refresh session...")
    else:
        st.caption(f"🔑 Session status: {sniffer_status}")

    st.markdown('<div class="sidebar-section-label">Pair</div>', unsafe_allow_html=True)
    available_pairs = engine.get_available_pairs()
    default_index = (
        available_pairs.index(settings.DEFAULT_PAIR)
        if settings.DEFAULT_PAIR in available_pairs
        else 0
    )
    selected_pair = st.selectbox(
        "Pair",
        options=available_pairs,
        index=default_index,
        label_visibility="collapsed",
    )
    if engine.get_available_pairs() == settings.FALLBACK_PAIRS:
        st.caption("Showing fallback list - waiting for live pairs to load...")
    else:
        st.caption(f"{len(available_pairs)} pairs live from your account")

    st.divider()
    st.markdown('<div class="sidebar-section-label">Telegram</div>', unsafe_allow_html=True)
    telegram_configured = bool(settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID)
    if telegram_configured:
        st.caption("✅ Bot token + chat ID configured")
    else:
        st.caption("⚠️ Not configured - see .env.example")

    if st.button("Send test message", disabled=not telegram_configured):
        success = notifier.send_test_message()
        if success:
            st.success("Test message sent.")
        else:
            st.error("Failed to send - check bot token/chat ID.")

    st.divider()
    st.markdown('<div class="sidebar-section-label">Settings</div>', unsafe_allow_html=True)
    st.caption(f"Timeframe: {settings.CANDLE_TIMEFRAME_SECONDS}s candles")
    st.caption(f"Mode: {engine.account_mode_label} (auto-detected)")


# ---------------------------------------------------------------------------
# Main panel: chart + timer + status + signal feed
#
# Uses st.container(border=True) rather than hand-rolled markdown divs -
# raw <div> tags from st.markdown do NOT actually wrap other Streamlit
# widgets (columns, plotly charts, etc.) since each widget renders into
# its own isolated DOM slot. st.container(border=True) is the real,
# version-stable way to get a single visual box around a group of
# widgets; styles/theme.css re-skins its default border into the frosted
# panel look.
# ---------------------------------------------------------------------------

main_panel = st.container(border=True)
with main_panel:
    st.markdown('<h2 style="color: var(--text-primary); margin-top: 0;">Live Chart</h2>', unsafe_allow_html=True)

    chart_col, timer_col = st.columns([3, 1])

    closed_candles = engine.get_closed_candles(selected_pair)
    current_candle = engine.get_current_candle(selected_pair)

    with chart_col:
        fig = build_candle_chart(closed_candles, current_candle, selected_pair)
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False})

    with timer_col:
        seconds_remaining = engine.seconds_until_close(selected_pair)
        st.markdown(
            render_timer_ring(seconds_remaining, settings.CANDLE_TIMEFRAME_SECONDS),
            unsafe_allow_html=True,
        )

        latest_signal = engine.get_latest_signal(selected_pair)
        just_fired = (
            latest_signal is not None
            and current_candle is not None
            and latest_signal.candle_close_time == (current_candle.open_time - settings.CANDLE_TIMEFRAME_SECONDS)
        )

        if just_fired:
            mode = "signal_call" if latest_signal.direction == "CALL" else "signal_put"
            arrow = "⬆️ CALL" if latest_signal.direction == "CALL" else "⬇️ PUT"
            banner_html = render_status_banner(
                f"<b>{arrow}</b><br>{latest_signal.reason}", mode=mode
            )
        else:
            description = engine.waiting_description(selected_pair, closed_candles)
            banner_html = render_status_banner(description, mode="waiting")

        st.markdown(banner_html, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Recent signal feed (all pairs)
# ---------------------------------------------------------------------------

st.markdown("<div style='height: 20px;'></div>", unsafe_allow_html=True)

feed_panel = st.container(border=True)
with feed_panel:
    st.markdown('<h3 style="color: var(--text-primary); margin-top: 0;">Recent Signals</h3>', unsafe_allow_html=True)

    recent = engine.get_recent_signals(limit=15)
    recent_outcomes = engine.get_recent_outcomes(limit=15)
    # Match each signal to its outcome (if resolved yet) by object identity -
    # both lists come from the same engine and an Outcome always wraps the
    # exact Signal object it resolved, so this lookup is reliable without
    # needing a separate id/key scheme.
    outcome_by_signal = {id(o.signal): o for o in recent_outcomes}

    if not recent:
        st.markdown(
            '<p style="color: var(--text-muted); font-family: var(--font-sans);">'
            "No signals fired yet this session.</p>",
            unsafe_allow_html=True,
        )
    else:
        rows_html = ""
        for sig in reversed(recent):
            ts = time.strftime("%H:%M:%S", time.localtime(sig.candle_close_time))
            direction_icon = "🟢⬆️" if sig.direction == "CALL" else "🔴⬇️"
            pretty = sig.symbol.replace("_otc", " (OTC)").upper()
            payout_text = f" · {sig.payout_percent:.0f}%" if sig.payout_percent is not None else ""

            outcome = outcome_by_signal.get(id(sig))
            if outcome is not None:
                if outcome.result == "WIN":
                    result_badge = (
                        f'<span class="result-badge result-win">WIN '
                        f"+{abs(outcome.pip_movement):.1f}p</span>"
                    )
                else:
                    result_badge = (
                        f'<span class="result-badge result-loss">LOSS '
                        f"{outcome.pip_movement:+.1f}p</span>"
                    )
            else:
                result_badge = '<span class="result-badge result-pending">PENDING</span>'

            rows_html += (
                f'<div class="signal-row">'
                f'<span class="timestamp">{ts}</span> &nbsp; {direction_icon} &nbsp; '
                f"<b>{pretty}</b>{payout_text} &nbsp; {result_badge}<br>"
                f'<span style="font-size: 12.5px; color: var(--text-muted);">{sig.reason}</span>'
                f"</div>"
            )
        st.markdown(rows_html, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Auto-refresh: rerun the script every second to keep the timer/chart live
# ---------------------------------------------------------------------------

time.sleep(1)
st.rerun()
