"""
tools/check_ssid.py

Standalone helper - does NOT connect to anything or scrape your browser
automatically. It just validates that the SSID string you paste in looks
correctly formed before you put it in your .env file, so you catch typos
or copy/paste mistakes before running the real tool.

Usage:
    python tools/check_ssid.py
    (then paste your SSID string when prompted)

See README.md "Getting your SSID" for how to obtain this string from your
own logged-in browser session.
"""

import json
import re
import sys


def check_ssid(raw: str) -> None:
    raw = raw.strip()

    if not raw:
        print("❌ Empty input.")
        return

    if not raw.startswith("42"):
        print("❌ This doesn't look like a Socket.IO auth frame.")
        print('   Expected it to start with: 42["auth",{...}]')
        return

    match = re.match(r"^42(\[.*\])$", raw)
    if not match:
        print("❌ Couldn't find a JSON array after the '42' prefix.")
        return

    try:
        parsed = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        print(f"❌ JSON parse error: {exc}")
        return

    if not isinstance(parsed, list) or len(parsed) < 2:
        print("❌ Expected a 2-element array: [\"auth\", {...}]")
        return

    event_name, body = parsed[0], parsed[1]

    if event_name != "auth":
        print(f"⚠️  Event name is '{event_name}', expected 'auth'. This may still work, double check.")

    if not isinstance(body, dict):
        print("❌ Auth payload is not an object.")
        return

    required_keys = ["session", "isDemo", "uid"]
    missing = [k for k in required_keys if k not in body]
    if missing:
        print(f"⚠️  Missing expected fields: {missing}. This may still work, but double check.")

    print("✅ This looks like a well-formed SSID auth frame.")
    print(f"   isDemo = {body.get('isDemo')}  ({'DEMO account' if body.get('isDemo') else 'LIVE account'})")
    print(f"   uid    = {body.get('uid')}")
    print()
    print("Paste this exact string as the value of PO_SSID in your .env file.")


if __name__ == "__main__":
    print("Paste your full SSID string below, then press Enter:\n")
    ssid_input = sys.stdin.readline()
    check_ssid(ssid_input)
