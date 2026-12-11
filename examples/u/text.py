#!/usr/bin/env python3
"""
examples/u/text.py
==================
Text - the language prototype's & operator.

mtype = 6010

Receives:
    101  Join   any values [, Char[want]]  -> 102 Char, the values as text,
                                              one after another

    python3 examples/u/text.py
    Send: Text,Join Char "Total: " Int 15
"""

from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))   # opbase, beside it

from opbase import Refused, make, serve, split_want, text_of


def join(fields):
    rest, want = split_want(fields)
    if want not in (None, '', 'Char'):
        raise Refused(f'Join makes text, not {want}')
    return [make('Char', ''.join(text_of(t) for t in rest))]


if __name__ == '__main__':
    serve('Text', 6010, {101: ('Join', join)}, 'Text: joins values as text')
