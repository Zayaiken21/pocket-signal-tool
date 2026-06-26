"""
tools/test_api_library.py

STANDALONE TEST - not part of the app. Run this by itself to verify
pocketoptionapi_async can actually connect and fetch real candle data
using your SSID, BEFORE trusting it as the app's data source.

Usage:
    python tools/test_api_library.py
Paste your SSID when prompted (same string used everywhere else in this
project - the full 42["auth",...] line from DevTools).
"""

import asyncio
import sys


async def main():
    try:
        from pocketoptionapi_async import AsyncPocketOptionClient
    except ImportError:
        print("❌ pocketoptionapi_async is not installed.")
        print("   Run: pip install pocketoptionapi-async")
        sys.exit(1)

    # Apply the concurrency-lock patch for the "cannot call recv while
    # another coroutine is already waiting" race condition BEFORE
    # constructing the client - see core/api_client.py for the full
    # explanation. This import path adds the project root so this script
    # can find core/api_client.py when run directly as
    # `python tools/test_api_library.py`.
    from pathlib import Path
    project_root = Path(__file__).resolve().parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from core.api_client import _patch_websockets_connect_globally
    _patch_websockets_connect_globally()
    print("Applied recv/send concurrency patch.\n")

    print("Paste your SSID (the full 42[\"auth\",...] line), then press Enter:")
    ssid = input().strip()

    if not ssid:
        print("❌ Nothing was entered. The paste may not have worked - try right-click")
        print("   paste instead of Ctrl+V if you're in PowerShell, or paste into a")
        print("   plain text editor first to confirm the line looks right, then copy")
        print("   from there.")
        sys.exit(1)

    if not ssid.startswith("42"):
        print(f"❌ This doesn't start with '42'. It starts with: {ssid[:50]!r}")
        print("   Make sure you copied the RAW single-line frame from DevTools'")
        print("   Messages panel (starts with 42[\"auth\",...]), not the pretty-printed")
        print("   multi-line JSON view some browsers show as an alternate display -")
        print("   that version is missing the 42 prefix and has real line breaks in it.")
        sys.exit(1)

    if "\n" in ssid:
        print("❌ This contains a line break partway through - it needs to be one")
        print("   single continuous line. Check where you copied it from.")
        sys.exit(1)

    is_demo = '"isDemo":1' in ssid or '"isDemo": 1' in ssid
    print(f"Detected is_demo={is_demo} from SSID string.")

    client = AsyncPocketOptionClient(ssid, is_demo=is_demo, enable_logging=True)

    print("\nAttempting connect()...")
    try:
        await client.connect()
        print("✅ connect() succeeded.")
    except Exception as exc:
        print(f"❌ connect() failed: {type(exc).__name__}: {exc}")
        sys.exit(1)

    print("\nAttempting get_balance()...")
    try:
        balance = await client.get_balance()
        print(f"✅ get_balance() succeeded: {balance.balance} {balance.currency} (is_demo={balance.is_demo})")
    except Exception as exc:
        print(f"❌ get_balance() failed: {type(exc).__name__}: {exc}")

    print("\nAttempting get_candles('EURUSD_otc', 60)...")
    try:
        candles = await client.get_candles(asset="EURUSD_otc", timeframe=60)
        print(f"✅ get_candles() succeeded: got {len(candles)} candles.")
        if candles:
            c = candles[-1]
            print(f"   Latest candle: open={c.open} high={c.high} low={c.low} close={c.close} timestamp={c.timestamp}")
    except Exception as exc:
        print(f"❌ get_candles() failed: {type(exc).__name__}: {exc}")

    await client.disconnect()
    print("\nDone.")


if __name__ == "__main__":
    asyncio.run(main())
