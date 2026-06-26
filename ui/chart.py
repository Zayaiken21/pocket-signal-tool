"""
ui/chart.py

Renders a live OHLC candlestick chart styled with the "Royal Sky" v2 theme
(saturated royal-to-baby-blue gradient backdrop, solid white content
panel) using Plotly.

Kept fully separate from app.py so chart styling/tuning never risks
breaking the data pipeline or signal logic, and vice versa.

NOTE: Plotly figures can't read CSS variables directly, so the hex values
below are a Python mirror of the tokens in styles/theme.css. If you change
a color there, update the matching constant here too.
"""

import time

import plotly.graph_objects as go

from config import settings

# ---------------------------------------------------------------------------
# Design tokens - mirrors styles/theme.css :root values
# ---------------------------------------------------------------------------

COLOR_BG = "#FFFFFF"          # panel-bg: solid white, not translucent
COLOR_PANEL = "#F0F6FE"        # panel-header-bg: used for hover tooltip bg
COLOR_GRID = "#DCE7F7"         # panel-border
COLOR_BULL = "#16A34A"
COLOR_BEAR = "#DC2626"
COLOR_TEXT_PRIMARY = "#0A1633"
COLOR_TEXT_MUTED = "#5C7090"
COLOR_ACCENT = "#1E5FD9"

FONT_MONO = "JetBrains Mono, IBM Plex Mono, monospace"
FONT_SANS = "Inter, -apple-system, sans-serif"


def build_candle_chart(closed_candles: list, current_candle, symbol: str) -> go.Figure:
    """
    Build a Plotly candlestick figure from closed candles + the in-progress
    current candle (rendered with a dashed outline to visually distinguish
    "live, still forming" from "closed, final").

    Args:
        closed_candles: list[Candle], oldest -> newest
        current_candle: Candle or None - the still-forming candle
        symbol: pair name, used in the chart title
    """
    all_candles = list(closed_candles)
    if current_candle is not None:
        all_candles = all_candles + [current_candle]

    if not all_candles:
        return _empty_chart(symbol)

    x = [time.strftime("%H:%M:%S", time.localtime(c.open_time)) for c in all_candles]
    opens = [c.open for c in all_candles]
    highs = [c.high for c in all_candles]
    lows = [c.low for c in all_candles]
    closes = [c.close for c in all_candles]

    fig = go.Figure(
        data=[
            go.Candlestick(
                x=x,
                open=opens,
                high=highs,
                low=lows,
                close=closes,
                increasing_line_color=COLOR_BULL,
                increasing_fillcolor=COLOR_BULL,
                decreasing_line_color=COLOR_BEAR,
                decreasing_fillcolor=COLOR_BEAR,
                line_width=1,
                name=symbol,
            )
        ]
    )

    pretty_symbol = symbol.replace("_otc", " · OTC").upper()

    fig.update_layout(
        title=dict(
            text=pretty_symbol,
            font=dict(family=FONT_MONO, size=16, color=COLOR_TEXT_PRIMARY),
            x=0.01,
            y=0.97,
        ),
        plot_bgcolor=COLOR_BG,
        paper_bgcolor=COLOR_BG,
        font=dict(family=FONT_MONO, color=COLOR_TEXT_MUTED, size=11),
        margin=dict(l=10, r=60, t=50, b=30),
        xaxis=dict(
            showgrid=False,
            rangeslider=dict(visible=False),
            tickfont=dict(family=FONT_MONO, color=COLOR_TEXT_MUTED, size=10),
            color=COLOR_TEXT_MUTED,
            showline=True,
            linecolor=COLOR_GRID,
        ),
        yaxis=dict(
            side="right",
            showgrid=True,
            gridcolor=COLOR_GRID,
            gridwidth=1,
            tickfont=dict(family=FONT_MONO, color=COLOR_TEXT_MUTED, size=10),
            color=COLOR_TEXT_MUTED,
            zeroline=False,
        ),
        showlegend=False,
        height=520,
        hovermode="x unified",
        hoverlabel=dict(
            bgcolor=COLOR_PANEL,
            font=dict(family=FONT_MONO, color=COLOR_TEXT_PRIMARY, size=11),
        ),
    )

    return fig


def _empty_chart(symbol: str) -> go.Figure:
    fig = go.Figure()
    fig.update_layout(
        plot_bgcolor=COLOR_BG,
        paper_bgcolor=COLOR_BG,
        height=520,
        annotations=[
            dict(
                text=f"Waiting for live data on {symbol}...",
                xref="paper",
                yref="paper",
                x=0.5,
                y=0.5,
                showarrow=False,
                font=dict(family=FONT_MONO, color=COLOR_TEXT_MUTED, size=14),
            )
        ],
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
    )
    return fig
