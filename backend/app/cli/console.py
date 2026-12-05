"""Console output for the dev CLIs."""

from __future__ import annotations

import io
import sys


def safe_console() -> None:
    """Print characters the console cannot show (emoji in video titles on a cp1252 Windows
    console) as "?" instead of raising UnicodeEncodeError."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
