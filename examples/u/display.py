#!/usr/bin/env python3
"""
examples/u/display.py
=====================
Display - shows text, for the language prototype's Hello World.

mtype = 6020

Receives:
    101  Show   any values - printed on one line, with nothing sent back

Run it in a terminal of its own to see what programs show.

    python3 examples/u/display.py
    Send: Display,Show Char "Hello world"
"""

from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))   # opbase, beside it

from opbase import serve, text_of


def show(fields):
    print(' '.join(text_of(t) for t in fields), flush=True)
    return None


if __name__ == '__main__':
    serve('Display', 6020, {101: ('Show', show)}, 'Display: shows text')
