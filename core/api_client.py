"""
core/api_client.py

Replaces core/browser_client.py as the data source. Uses the
pocketoptionapi_async library (an actively maintained, dedicated Pocket
Option client) instead of our own hand-rolled WebSocket protocol or
browser-observation approach - both of which we spent a long time trying
to get right ourselves with limited success. This library already solves
connection reliability and candle parsing against Pocket Option's real
protocol, so we use it directly rather than continuing to reverse-engineer
the same things.

Honesty about risk: this library has at least one documented compatibility
issue in its own dependency chain (a websockets-library version mismatch
causing a TypeError on connect, per its own GitHub issue history). If
this client fails to connect, that is the first thing to check -
specifically by running `pip show websockets` and comparing against what
pocketoptionapi_async expects, or trying a pinned older websockets version.

Auth: still uses the SAME raw SSID auth string format we already know how
to obtain - the library's connect() call takes that string directly as
its first argument.

This client does NOT use Playwright, browser automation, or any of the
stealth/headless machinery in browser_client.py - that entire file and
approach is no longer in the active data path. It's kept in the repo for
reference/history, not deleted, but core/worker.py no longer imports it.

Public interface mirrors what core/worker.py already expects from the
old browser_client.PocketOptionBrowserClient, so the rest of the app
(candle_builder, signal_engine, outcome_tracker, telegram, ui) needed
NO changes:
    - on_tick(symbol, price, timestamp) callback
    - on_status(status_message) callback
    - on_pairs_discovered(pairs_list) callback
    - is_connected property
    - is_demo property
    - get_payout_percent(symbol) method
    - start() / stop()
"""

import asyncio
import logging
import threading
import time
from typing import Callable, Optional

from pocketoptionapi_async import AsyncPocketOptionClient

from config import settings

logger = logging.getLogger("api_client")

# How often to poll for fresh candle data per pair. The library's
# documented interface is request/response (get_candles), not a push
# subscription, so "live" updates here means polling on a short interval
# rather than a true server-push stream. This is still fast enough to
# feel live for 60s candles - well under the candle's own timeframe.
POLL_INTERVAL_SECONDS = 2.0


_concurrency_patch_applied = False


def _patch_websockets_connect_globally():
    """
    Monkey-patch fix for a real bug in pocketoptionapi_async: its internal
    background receive loop (websocket_client.py's receive_messages) and
    its periodic ping sender (client.py's _ping_loop, sending '42["ps"]'
    every 20s) both touch the same underlying websockets connection object
    independently. The `websockets` library hard-enforces that only one
    coroutine may call recv() on a connection at a time - see
    python-websockets/websockets#903 and #1002 for the same error in other
    projects - and something in this combination trips that guard
    consistently, ~10-20 seconds into every connection, which is exactly
    what we observed: every region connects and authenticates successfully,
    receives one real updateAssets payload, then dies with "cannot call
    recv while another coroutine is already waiting" right after a
    ping/pong exchange, and the whole connection cycle restarts.

    Rather than edit pocketoptionapi_async's own source (which would be
    overwritten on every reinstall/upgrade), we patch `websockets.connect`
    itself, globally, ONCE, before pocketoptionapi_async ever calls it.
    Every connection object it creates from then on is wrapped with a
    shared asyncio.Lock around .recv() and .send() from the moment it's
    constructed - there's no window where an unpatched call could slip
    through, unlike patching the object after the fact (which would race
    against the library's own background receive loop starting up).
    """
    global _concurrency_patch_applied
    if _concurrency_patch_applied:
        return

    import websockets

    original_connect = websockets.connect

    def patched_connect(*args, **kwargs):
        connect_coro_factory = original_connect(*args, **kwargs)

        class _LockedConnectWrapper:
            """
            websockets.connect() returns an object usable both as an
            awaitable (ws = await websockets.connect(...)) and as an async
            context manager (async with websockets.connect(...) as ws).
            pocketoptionapi_async uses it as a plain awaitable (see
            websocket_client.py: ws = await websockets.connect(...)), so
            we only need __await__ here - but implementing both keeps this
            wrapper correct if that ever changes.
            """

            def __await__(self):
                async def _do():
                    ws = await connect_coro_factory
                    _wrap_recv_send_with_lock(ws)
                    return ws

                return _do().__await__()

            async def __aenter__(self):
                ws = await connect_coro_factory.__aenter__()
                _wrap_recv_send_with_lock(ws)
                return ws

            async def __aexit__(self, *exc_info):
                return await connect_coro_factory.__aexit__(*exc_info)

        return _LockedConnectWrapper()

    websockets.connect = patched_connect
    _concurrency_patch_applied = True
    logger.info("Applied global recv/send concurrency lock patch to websockets.connect.")


def _wrap_recv_send_with_lock(ws):
    if getattr(ws, "_recv_send_lock_patched", False):
        return

    lock = asyncio.Lock()
    original_recv = ws.recv
    original_send = ws.send

    async def locked_recv(*args, **kwargs):
        async with lock:
            return await original_recv(*args, **kwargs)

    async def locked_send(*args, **kwargs):
        async with lock:
            return await original_send(*args, **kwargs)

    ws.recv = locked_recv
    ws.send = locked_send
    ws._recv_send_lock_patched = True


class PocketOptionAPIClient:
    """
    Wraps AsyncPocketOptionClient (which is asyncio-native) behind the
    same synchronous, callback-driven, start()/stop() interface the rest
    of this app already expects - running the actual asyncio event loop
    on its own dedicated background thread.
    """

    def __init__(
        self,
        on_tick: Callable[[str, float, float], None],
        on_status: Optional[Callable[[str], None]] = None,
        on_pairs_discovered: Optional[Callable[[list], None]] = None,
        ssid_provider: Optional[Callable[[], Optional[str]]] = None,
    ):
        """
        ssid_provider: a zero-arg callable returning the freshest known
        SSID string, or None if one isn't available yet. When provided
        (e.g. core/ssid_sniffer.py's get_latest_ssid), this is called
        every time we need to (re)connect - so a live, continuously
        -refreshed browser session feeds this client automatically with
        no .env file and no manual copy-pasting, ever. Falls back to the
        static settings.PO_SSID if no provider is given, for backward
        compatibility / standalone testing (see tools/test_api_library.py).
        """
        self.on_tick = on_tick
        self.on_status = on_status or (lambda msg: None)
        self.on_pairs_discovered = on_pairs_discovered or (lambda pairs: None)
        self._ssid_provider = ssid_provider

        self._running = False
        self._connected = False
        self._is_demo: Optional[bool] = None
        self._thread: Optional[threading.Thread] = None
        self._payouts: dict = {}
        self._discovered_pairs: set = set()
        self._client: Optional[AsyncPocketOptionClient] = None

    def start(self):
        if self._ssid_provider is None and not settings.PO_SSID:
            raise RuntimeError(
                "No SSID source configured. Either pass ssid_provider= "
                "(e.g. core.ssid_sniffer's get_latest_ssid), or set PO_SSID "
                "in your .env file."
            )
        self._running = True
        self._thread = threading.Thread(target=self._run_async_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_demo(self) -> Optional[bool]:
        return self._is_demo

    def get_payout_percent(self, symbol: str) -> Optional[float]:
        return self._payouts.get(symbol)

    # ------------------------------------------------------------------
    # Async event loop (runs entirely on its own dedicated thread)
    # ------------------------------------------------------------------

    def _get_ssid(self) -> Optional[str]:
        if self._ssid_provider is not None:
            return self._ssid_provider()
        return settings.PO_SSID or None

    def _run_async_loop(self):
        asyncio.run(self._async_main())

    async def _async_main(self):
        while self._running:
            ssid = self._get_ssid()
            if not ssid:
                logger.info("No SSID available yet (waiting on browser session) - retrying shortly.")
                self.on_status("waiting_for_session")
                await asyncio.sleep(2.0)
                continue

            try:
                await self._connect_and_poll(ssid)
            except Exception as exc:
                logger.warning(f"API client error ({type(exc).__name__}): {exc}")
                self._connected = False
                self.on_status("disconnected")

            if not self._running:
                break
            await asyncio.sleep(settings.BROWSER_RECONNECT_DELAY)

    async def _connect_and_poll(self, ssid: str):
        self.on_status("connecting")
        # is_demo is parsed out of the SSID string itself by the library
        # (it's part of the auth payload), so we don't need to pass it
        # separately - but we infer it from the raw string ourselves too,
        # purely for our own is_demo property/UI label, since the library
        # doesn't expose an attribute for "which mode did the SSID say."
        self._is_demo = '"isDemo":1' in ssid or '"isDemo": 1' in ssid

        self._client = AsyncPocketOptionClient(ssid, is_demo=self._is_demo, enable_logging=False)
        _patch_websockets_connect_globally()
        await self._client.connect()

        self._connected = True
        self.on_status("connected")
        logger.info(f"Connected via pocketoptionapi_async. is_demo={self._is_demo}")

        last_seen_close: dict = {}

        while self._running:
            for symbol in settings.FALLBACK_PAIRS:
                if not self._running:
                    break
                try:
                    candles = await self._client.get_candles(asset=symbol, timeframe=settings.CANDLE_TIMEFRAME_SECONDS)
                except Exception as exc:
                    logger.debug(f"get_candles failed for {symbol}: {exc}")
                    continue

                if not candles:
                    continue

                self._note_pair_seen(symbol)
                latest = candles[-1]

                # Only emit a tick if this candle's close actually changed
                # since we last saw it - avoids spamming on_tick with
                # identical repeated values between polls.
                if last_seen_close.get(symbol) != latest.close:
                    last_seen_close[symbol] = latest.close
                    self.on_tick(symbol, float(latest.close), float(latest.timestamp))

            await asyncio.sleep(POLL_INTERVAL_SECONDS)

        await self._client.disconnect()

    def _note_pair_seen(self, symbol: str):
        if symbol in self._discovered_pairs:
            return
        self._discovered_pairs.add(symbol)
        self.on_pairs_discovered(sorted(self._discovered_pairs))
