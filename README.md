# Pocket Option Signal Tool

A standalone signal tool that connects to Pocket Option through a real,
stealth-patched, headless browser session running as its own background
process, builds live candles for any pair (regular or OTC, auto-discovered
from your account), evaluates a structure-break signal model on every
candle close, sends precise signals to Telegram with the live payout %,
automatically tracks whether each signal won or lost once the next candle
closes, and posts that result back to Telegram - all shown live in a
Streamlit dashboard with a chart and countdown timer.

This is a **separate, self-contained project** - it does not share code,
config, or dependencies with any of your other apps.

---

## Architecture: why a worker process

This tool launches a real Chromium browser to connect to Pocket Option
(see "Why a real browser" below). Running that browser directly inside
Streamlit's own process - even on a background thread - turned out to be
unreliable in practice on Windows. The fix: the browser connection now
runs as its own genuinely separate background process
(`core/worker.py`), the same proven pattern already used for the one-time
login flow. That worker process writes its live state (connection status,
candles, signals, outcomes) into a small SQLite file
(`data/shared_state.db`), and the Streamlit app only ever *reads* from
that file - it never imports Playwright directly.

```
core/worker.py  --writes-->  SQLite file  <--reads--  ui/app.py
(owns Playwright,            (shared_store.py)         (Streamlit)
 headless+stealth)
```

`ui/app.py` launches the worker process for you automatically and shows
you whether it's connected - you never run `core/worker.py` yourself
unless you want to (e.g. for a headless server with no UI at all).

---

## Why a real browser, and why headless + stealth

Pocket Option has no official public API. An early version of this tool
used a raw Python WebSocket pretending to be a browser - it completed the
entire connection handshake correctly but got silently dropped ~150ms
after every auth attempt, on every regional server, with zero error
frames. That pattern is the signature of TLS/browser-fingerprint
detection, not a fixable protocol bug.

The fix: a real, Playwright-controlled Chromium browser, using your
actual saved login session, so the connection has a genuine browser
fingerprint. By default it now runs **headless** (no visible window) with
**stealth patches** applied (via `playwright-stealth`) that mask the
JavaScript-level signals that mark a browser as automated -
`navigator.webdriver`, the headless User-Agent string, missing plugin
arrays, and similar tells. This matters most in headless mode, since a
visible/headed browser is already much closer to indistinguishable from
normal use.

Worth knowing honestly: stealth patches fix property-level JS signals,
not everything. They don't randomize canvas/WebGL fingerprints or
simulate human behavioral patterns. For this tool's actual use case
(reusing your own real, already-authenticated session - not anonymous
scraping) that's a reasonable tradeoff, but it's not a guarantee against
every possible detection method.

---

## How it behaves

1. While a candle is forming, the UI shows a live countdown ring to its
   close, plus a status line describing what the engine is watching for.
2. The instant a candle closes, the signal engine evaluates it.
3. If a valid setup is confirmed, a signal (pair, direction, live payout %)
   is sent to Telegram immediately.
4. The tool tracks that signal against the very next candle. The moment
   that candle closes, it's automatically scored WIN or LOSS by comparing
   the entry price to the exit price in the predicted direction, with pip
   movement shown for context - and that result is posted to Telegram
   automatically, styled distinctly for wins vs. losses.
5. The tool resets to step 1, waiting for the next setup.

---

## Project structure

```
pocket-signal-tool/
config/settings.py        - all tunables (timeframe, thresholds, Telegram)
core/
  worker.py                - standalone process: owns Playwright, runs everything
  shared_store.py            - SQLite read/write layer between worker and UI
  browser_client.py           - headless+stealth browser connection logic
  candle_builder.py            - turns ticks into OHLC candles + timer state
strategy/
  signal_engine.py           - decides direction (swap/tune freely)
  outcome_tracker.py           - judges WIN/LOSS once the next candle closes
telegram/notifier.py        - sends formatted signal + outcome messages
styles/
  theme.css                  - ALL colors/fonts/spacing ("Royal Sky" theme)
  loader.py                    - injects theme.css into the Streamlit app
ui/
  app.py                      - Streamlit dashboard (launches/reads the worker)
  chart.py                      - candlestick chart (Plotly)
  timer_widget.py                 - the countdown ring widget
tools/login_session.py      - ONE-TIME setup: log in, save your session
main.py                     - thin worker launcher + SQLite reader (no Playwright)
browser_profile/            - your saved login session (gitignored)
data/shared_state.db        - SQLite file the worker writes to (gitignored)
requirements.txt
.env.example
```

**To change the strategy:** edit only `strategy/signal_engine.py`.

**To change how WIN/LOSS is judged:** edit only `strategy/outcome_tracker.py`.

**To change pairs/timeframe:** edit `config/settings.py`.

**To change the look of the app:** edit `styles/theme.css`.

**To change stealth/headless behavior:** edit `core/browser_client.py`
(the `Stealth().use_sync(...)` wrapping and launch `args=[...]`) or set
`BROWSER_HEADLESS=false` in `.env` to watch the live connection's browser
window for debugging.

---

## Setup

### 1. Install dependencies

```bash
cd pocket-signal-tool
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

(Windows: `venv\Scripts\activate` instead of the `source` line above.)

That last command downloads the actual Chromium browser binary Playwright
controls - separate from any Chrome you already have, one-time only. If
you ever see an error like "Executable doesn't exist at .../chrome.exe",
re-run this command.

### 2. Log in once

```bash
python tools/login_session.py
```

A real, visible Chromium window opens. Log into your Pocket Option
account exactly as you normally would. Once you're on the trading screen,
the script detects it automatically and saves your session to
`browser_profile/`. Never commit this folder - it's already gitignored.

You can also do this from inside the app: if no session is saved yet,
`streamlit run ui/app.py` shows a "Connect to Pocket Option" button that
runs this same flow without needing a terminal.

Sessions eventually expire, the same way they do in a normal browser.
Re-run this script whenever the tool reports your session has expired -
that's normal maintenance, not a sign anything's broken.

### 3. Setting up Telegram

1. Open Telegram, search for @BotFather, send `/newbot`, follow the
   prompts. You'll get a token like `123456789:ABCdefGhIjKlmNoPQRstuVwxyZ`.
2. Get a chat ID: message your bot once, then visit
   `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` - your chat ID is
   the number under `"chat":{"id": ...}`. For a channel, add your bot as
   admin and use the channel's numeric ID (starts with `-100...`).
3. Copy `.env.example` to `.env`, fill in `TELEGRAM_BOT_TOKEN` and
   `TELEGRAM_CHAT_ID`.
4. Run the dashboard and click "Send test message" in the sidebar.

Treat your bot token like a password - if it's ever exposed, revoke it
via BotFather (`/mybots` -> your bot -> API Token -> Revoke).

### 4. Run it

With the live chart dashboard (this launches the worker process for you
automatically):
```bash
streamlit run ui/app.py
```

Headless, no UI at all (Telegram signals + outcomes only - good for a
server with no display):
```bash
python core/worker.py
```

---

## A note on Streamlit Cloud

This tool's live data connection needs to launch a real Chromium browser
process, which Streamlit Cloud's hosting environment does not support the
same way a local machine does, and the one-time login step specifically
needs a real, visible browser window for you to log into - something a
remote cloud container has no way to show you.

The realistic split: run the login step and the worker process locally
(or on your own server where you control the environment), and treat
Streamlit Cloud, if you use it, as just the dashboard view on top of data
that's already flowing from elsewhere - not as the thing that owns the
live browser connection itself.

---

## Tuning the signal engine

Everything is in `config/settings.py`:

- `STRUCTURE_LOOKBACK` - how many candles back to look for the swing high/low
- `MIN_BODY_RATIO` - how decisive the confirmation candle must be (0-1)
- `SIGNAL_COOLDOWN_CANDLES` - candles to wait after a signal before allowing another on the same pair
- `MIN_CANDLES_FOR_SIGNAL` - minimum history required before evaluating at all
- `CANDLE_TIMEFRAME_SECONDS` - candle size, 60 = 1 minute
- `BROWSER_HEADLESS` - run the worker's browser visibly or headless (default: headless)

The signal model (`strategy/signal_engine.py`) is intentionally simple: a
structure break (price closing beyond a recent swing high/low) confirmed
by a strong-bodied candle in that direction. Treat early signals as a way
to sanity-check the mechanism before judging the strategy itself.

---

## Important notes

- No official Pocket Option API exists. This tool works by observing a
  real browser's own connection, authenticated with your own saved login
  session.
- Win/loss tracking reflects Pocket Option's real settlement rule
  (compare entry to exit price in the predicted direction; ties lose) but
  does not include dollar amounts, since this tool doesn't know your
  stake size and doesn't place trades - it shows pip movement and the
  real live payout % instead.
- This is a signal tool, not an auto-trader. It does not place trades.
- Trading involves real financial risk. Test thoroughly on a demo account
  before ever pointing this at a live account.
- Nothing in this folder reads from or writes to your other projects. It's
  fully isolated by design.

---

## Not yet built (planned follow-up)

- Multi-user shared Telegram throttle (one signal per X minutes across
  everyone using the tool) - needs a shared backend decision (e.g.
  Supabase) before building.
