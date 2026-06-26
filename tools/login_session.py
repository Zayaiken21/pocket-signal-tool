"""
tools/login_session.py

Login flow entry point. Can be run directly from a terminal, OR launched
as a subprocess by the Streamlit "Connect to Pocket Option" button - both
paths run the exact same logic.

This runs as its own separate Python process - kept that way even after
finding the real root cause of an earlier connection bug (see below)
because it's still the cleanest way for a long-running, blocking,
GUI-opening operation to coexist with Streamlit's own execution model
without needing thread/session_state polling tricks for the Playwright
part itself.

History note: an earlier version of this codebase included a "fix" that
explicitly forced asyncio onto WindowsSelectorEventLoopPolicy before
launching Playwright, based on a real but DIFFERENT documented Windows
issue (Jupyter/IPython kernels sometimes force the Selector policy,
which breaks subprocess creation, and forcing Proactor is the fix THERE).
That fix was wrong for this codebase: Windows' actual default since
Python 3.8 is already WindowsProactorEventLoopPolicy, which DOES support
subprocesses - confirmed directly against the user's own environment.
The "fix" was forcing the wrong policy (Selector) onto a thread that
already had the correct one (Proactor) by default, which is what caused
the NotImplementedError, not anything about threads vs. processes. That
code has been removed; nothing in this file or core/browser_client.py
touches the event loop policy anymore.

Usage:
    python tools/login_session.py

What happens:
    1. A visible Chromium window opens to Pocket Option's login page.
    2. You log in normally - email/password, 2FA, captcha, whatever your
       account needs. Use whichever account - demo or live - you want
       this tool to watch.
    3. The script automatically detects once you've reached the trading
       screen (no need to press Enter or confirm anything manually) and
       saves your session.

Exit code 0 = success, session saved. Exit code 1 = login wasn't
completed (window closed early, or timed out after 5 minutes).

After this, run the main tool normally:
    streamlit run ui/app.py

Re-run this whenever the main tool reports your session has expired -
this is normal maintenance, the same way browser sessions naturally
expire, not a sign anything is broken.
"""

import sys
from pathlib import Path

# Force stdout/stderr to UTF-8 BEFORE any printing happens. Windows'
# default console encoding (cp1252 in many setups, especially when stdout
# is being piped/captured by another process - exactly what happens when
# the Streamlit "Connect" button launches this script as a subprocess)
# has no representation for emoji or many other Unicode characters, and
# print() crashes with UnicodeEncodeError the moment it hits one. This
# reconfigures the stream encoding rather than removing the emoji, so
# output stays readable both in a normal terminal and when piped.
# reconfigure() is available on TextIOWrapper since Python 3.7; guarded
# with hasattr in case stdout has been replaced with something that
# doesn't support it (defensive, shouldn't normally trigger).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import settings
from core.browser_client import run_login_flow


def main():
    print("=" * 70)
    print("Pocket Option Signal Tool - login setup")
    print("=" * 70)
    print()
    print("A Chromium window will open to Pocket Option's login page.")
    print("Log in exactly as you normally would - email/password, 2FA,")
    print("captcha, etc. Use whichever account (demo or live) you want")
    print("this tool to watch.")
    print()
    print("This will detect automatically once you've reached the")
    print("trading screen - no need to press Enter or confirm anything.")
    print()

    # flush=True on every print matters here: when this script is launched
    # as a subprocess (e.g. by the Streamlit "Connect" button) and its
    # stdout is being read line-by-line by the parent process for live
    # progress, unflushed output can sit in a buffer and never reach the
    # parent until the process exits - which would make "live" progress
    # show up all at once at the end instead of as it happens.
    def _progress(msg: str):
        print(msg, flush=True)

    success = run_login_flow(on_progress=_progress)

    print()
    if success:
        print("✅ Session saved to:", settings.BROWSER_PROFILE_DIR, flush=True)
        print()
        print("You can now run the main tool:")
        print("    streamlit run ui/app.py")
        sys.exit(0)
    else:
        print("❌ Login wasn't completed (window closed early, or timed out).", flush=True)
        print("Run this script again to retry.")
        sys.exit(1)


if __name__ == "__main__":
    main()
