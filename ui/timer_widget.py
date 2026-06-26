"""
ui/timer_widget.py

The signature visual element of this tool: a live countdown ring showing
exactly how much time remains until the current candle closes, plus a
status line describing what the engine is waiting for.

Rendered as inline SVG (crisp at any size, no extra JS dependency) and
injected via st.markdown. Pure presentation - takes plain numbers/strings
in, returns an HTML string. No data fetching or state lives here.

Styling lives in styles/theme.css (.timer-wrap, .timer-ring-container,
.status-banner, etc.) - this file only builds the markup and picks which
classes apply. Colors are NOT hardcoded here; the only color decision made
in Python is which named state ("closing-soon" vs normal) applies, and the
CSS file decides what that state actually looks like.
"""


def render_timer_ring(seconds_remaining: float, timeframe_seconds: int) -> str:
    """
    Returns an HTML string with an SVG ring that drains as the candle
    approaches close, plus the numeric countdown inside it.
    """
    fraction_remaining = max(0.0, min(1.0, seconds_remaining / timeframe_seconds))

    radius = 54
    circumference = 2 * 3.14159265 * radius
    dash_offset = circumference * (1 - fraction_remaining)

    is_closing_soon = seconds_remaining <= 3
    progress_class = "timer-progress closing-soon" if is_closing_soon else "timer-progress"
    ring_pulse_class = "pulse" if is_closing_soon else ""

    seconds_display = f"{int(seconds_remaining):02d}"

    return f"""
    <div class="timer-wrap">
        <div class="timer-ring-container {ring_pulse_class}">
            <svg width="120" height="120" viewBox="0 0 120 120">
                <circle class="timer-track" cx="60" cy="60" r="{radius}" stroke-width="8" fill="none" />
                <circle class="{progress_class}" cx="60" cy="60" r="{radius}" stroke-width="8" fill="none"
                        stroke-dasharray="{circumference:.2f}"
                        stroke-dashoffset="{dash_offset:.2f}"
                        stroke-linecap="round" />
            </svg>
            <div class="timer-number">{seconds_display}</div>
        </div>
        <div>
            <div class="timer-label">Candle closes in</div>
        </div>
    </div>
    """


def render_status_banner(status_text: str, mode: str = "waiting") -> str:
    """
    mode: "waiting", "signal_call", or "signal_put" - maps to the
    .status-banner.waiting / .signal-call / .signal-put classes in
    styles/theme.css.
    """
    mode_class = {
        "waiting": "waiting",
        "signal_call": "signal-call",
        "signal_put": "signal-put",
    }.get(mode, "waiting")

    return f'<div class="status-banner {mode_class}">{status_text}</div>'
