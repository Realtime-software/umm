#!/usr/bin/env python3
"""
examples/u/arith.py
===================
Arith - what the language prototype's operators mean for numbers.

mtype = 6000

Receives (each answered at its subtype + 1, or with Failed, 100):
    101  Add        two numbers [, Char[want]]
    103  Subtract   two numbers [, Char[want]]
    105  Multiply   two numbers [, Char[want]]
    107  Divide     two numbers [, Char[want]]
    109  NotEqual        two values           -> Bool
    111  Equal           two values           -> Bool
    113  Less            two numbers or texts -> Bool
    115  Greater         two numbers or texts -> Bool
    117  LessOrEqual     two numbers or texts -> Bool
    119  GreaterOrEqual  two numbers or texts -> Bool
    121  Convert    a value, Char[want]  -> the value as that type

The receiver decides the types.  Int and Int give an Int (a Long past 32
bits), and anything with a Float gives a Float; Divide gives an Int only
when it comes out whole.  Char[want] names the type the caller wants back
(Int, Long, Float, Char, Bool): the result is converted to it, or refused
when it cannot be, such as 7.5 as an Int.

    python3 examples/u/arith.py
    Send: Arith,Add Int 2 Float 3.5 Char[want] "Float"
"""

from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))   # opbase, beside it

from opbase import (NUMBERS, Refused, make, serve, split_want, text_of,
                    value_of, whole)


def number(t, what: str):
    tname, v = value_of(t)
    if tname not in NUMBERS:
        raise Refused(f'{what} takes numbers, not {tname} {text_of(t)}'
                      + (': use & to join text' if tname == 'Char' and what == 'Add' else ''))
    return v


def two(fields, what: str):
    rest, want = split_want(fields)
    if len(rest) != 2:
        raise Refused(f'{what} takes two values, not {len(rest)}')
    return rest[0], rest[1], want


def natural(v):
    """A result as its natural type: whole numbers stay whole."""
    if isinstance(v, bool):
        return make('Bool', v)
    if isinstance(v, int):
        return whole(v)
    return make('Float', float(v))


def convert(t, want):
    """The value *t* as the type *want* (None: as it is)."""
    tname, v = value_of(t)
    if not want or want == tname:
        return t
    if want in ('Int', 'Long'):
        if tname == 'Float':
            if not float(v).is_integer():
                raise Refused(f'{text_of(t)} is not a whole number: ask for a Float')
            v = int(v)
        elif tname == 'Char':
            try:
                v = int(str(v).strip())
            except ValueError:
                raise Refused(f'"{v}" is not a whole number')
        elif tname not in ('Int', 'Long'):
            raise Refused(f'a {tname} cannot be a {want}')
        out = whole(v)
        if want == 'Int' and value_of(out)[0] != 'Int':
            raise Refused(f'{v} is too big for an Int: ask for a Long')
        return out if want == 'Int' else make('Long', v)
    if want == 'Float':
        if tname in NUMBERS:
            return make('Float', float(v))
        if tname == 'Char':
            try:
                return make('Float', float(str(v).strip()))
            except ValueError:
                raise Refused(f'"{v}" is not a number')
        raise Refused(f'a {tname} cannot be a Float')
    if want == 'Char':
        return make('Char', text_of(t))
    if want == 'Bool':
        if tname == 'Char' and str(v).lower() in ('true', 'false'):
            return make('Bool', str(v).lower() == 'true')
        raise Refused(f'a {tname} cannot be a Bool')
    raise Refused(f'Arith does not make {want} values')


def arithmetic(what, op):
    def fn(fields):
        a, b, want = two(fields, what)
        x, y = number(a, what), number(b, what)
        if what == 'Divide':
            if y == 0:
                raise Refused('dividing by zero')
            if isinstance(x, int) and isinstance(y, int) and x % y == 0:
                result = x // y
            else:
                result = x / y
        else:
            result = op(x, y)
        return [convert(natural(result), want)]
    return fn


def compare(what, op):
    def fn(fields):
        a, b, want = two(fields, what)
        (ta, x), (tb, y) = value_of(a), value_of(b)
        both_numbers = ta in NUMBERS and tb in NUMBERS
        if what in ('Equal', 'NotEqual'):
            same = (x == y) if (both_numbers or ta == tb) else False
            result = same if what == 'Equal' else not same
        elif both_numbers or (ta == tb == 'Char'):
            result = op(x, y)
        else:
            raise Refused(f'{what} compares two numbers or two texts, not {ta} and {tb}')
        return [convert(make('Bool', bool(result)), want)]
    return fn


def convert_request(fields):
    rest, want = split_want(fields)
    if len(rest) != 1 or not want:
        raise Refused('Convert takes one value and Char[want]')
    return [convert(rest[0], want)]


HANDLERS = {
    101: ('Add',      arithmetic('Add',      lambda x, y: x + y)),
    103: ('Subtract', arithmetic('Subtract', lambda x, y: x - y)),
    105: ('Multiply', arithmetic('Multiply', lambda x, y: x * y)),
    107: ('Divide',   arithmetic('Divide',   None)),
    109: ('NotEqual', compare('NotEqual', None)),
    111: ('Equal',    compare('Equal',   None)),
    113: ('Less',     compare('Less',    lambda x, y: x < y)),
    115: ('Greater',  compare('Greater', lambda x, y: x > y)),
    117: ('LessOrEqual',    compare('LessOrEqual',    lambda x, y: x <= y)),
    119: ('GreaterOrEqual', compare('GreaterOrEqual', lambda x, y: x >= y)),
    121: ('Convert',  convert_request),
}

if __name__ == '__main__':
    serve('Arith', 6000, HANDLERS, 'Arith: what operators mean for numbers')
