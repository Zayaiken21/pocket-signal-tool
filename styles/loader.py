"""
styles/loader.py

Tiny utility to load styles/theme.css and inject it into the Streamlit app
via st.markdown. Keeping this as its own one-function module means
ui/app.py doesn't need to know anything about file paths or how the CSS
gets in - it just calls inject_theme().
"""

from pathlib import Path

import streamlit as st

THEME_CSS_PATH = Path(__file__).resolve().parent / "theme.css"


def inject_theme():
    """Reads styles/theme.css and injects it as a <style> block."""
    css = THEME_CSS_PATH.read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)
