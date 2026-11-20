#!/usr/bin/env python3
"""
currency_service.py — the CurrencyService, in Python.

A twin of the COBOL CurrencyService (umm-cobol): same mtype (1900), same
subtypes, same wire contract — so currency_client.py drives either one
without changing a line. That is the point of the pair: UMM does not care
what language an agent is written in.

Exactness comes from base-10 fixed point (Python's decimal.Decimal here,
COBOL's packed decimal there), not from either language. Amounts are integer
MINOR UNITS; the ISO-4217 code carries the scale. The reply even includes the
same packed COMP-3 (BCD) bytes the COBOL emits, so the two are byte-identical
on the wire.

    python3 examples/currency/currency_service.py [--router H] [--port P] [--name N]

Do NOT run this at the same time as the COBOL CurrencyService — both answer on
mtype 1900, so the client would get two replies to every request.
"""
import sys
import pathlib
from decimal import Decimal, ROUND_HALF_UP, ROUND_HALF_EVEN, ROUND_DOWN

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))   # for umm
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))       # for currency_capability

from umm.agent import UMMAgent
from umm.capability import register_capability_handler
from umm.core.tlv import decode_all
from umm.types.builtin import IntType, FloatType, StringType
from currency_capability import build_capability

_int, _flt, _str = IntType(), FloatType(), StringType()

CUR_MTYPE = 1900
ST_CALC_REQ, ST_CALC_RESP = 101, 102
ST_ALLOC_REQ, ST_ALLOC_RESP = 103, 104
CHAN_APP = 1
OP_ADD, OP_SUB, OP_MUL = 0, 1, 2

# rounding-mode code -> Decimal rounding (matches the COBOL ROUNDED MODEs)
MODES = {0: ROUND_HALF_UP,     # NEAREST-AWAY-FROM-ZERO
         1: ROUND_HALF_EVEN,   # NEAREST-EVEN (banker's)
         2: ROUND_DOWN}        # TRUNCATION (toward zero)

# ISO-4217 minor-unit exponent; default 2
SCALE = {"JPY": 0, "KWD": 3, "BHD": 3, "GBP": 2, "USD": 2, "EUR": 2}


def scale_for(ccy: str) -> int:
    return SCALE.get(ccy[:3].upper(), 2)


def comp3(value: int, ndigits: int = 15) -> bytes:
    """Pack an integer as COBOL COMP-3 (packed BCD): ndigits digit nibbles
    then a sign nibble (C=+, D=-), two nibbles per byte. Matches the COBOL
    service's PIC S9(15)-class packed field exactly."""
    s = str(abs(value)).rjust(ndigits, "0")[-ndigits:]
    nib = s + ("D" if value < 0 else "C")
    if len(nib) % 2:
        nib = "0" + nib
    return bytes(int(nib[i:i + 2], 16) for i in range(0, len(nib), 2))


def format_amount(minor: int, scale: int) -> str:
    """Minor units -> signed decimal string with the currency's scale."""
    return f"{Decimal(minor).scaleb(-scale):.{scale}f}"


class CurrencyService:
    def __init__(self, host: str, port: int, name: str,
                 agent_type: int = CUR_MTYPE) -> None:
        self._client = UMMAgent(host=host, port=port, process_name=name,
                                agent_mtype=agent_type or CUR_MTYPE)

    def run(self) -> int:
        if not self._client.connect():
            print("CurrencyService: could not connect to router", file=sys.stderr)
            return 1
        self._client.register(CUR_MTYPE, ST_CALC_REQ, self._on_calc, channel=CHAN_APP)
        self._client.register(CUR_MTYPE, ST_ALLOC_REQ, self._on_alloc, channel=CHAN_APP)
        # Native agent — advertise our own capability (no side-car needed,
        # unlike the COBOL twin which relies on currency_announcer.py).
        register_capability_handler(self._client, build_capability("currency-py"))
        print("CurrencyService (Python): connected, awaiting requests "
              "on (1900,101) and (1900,103); capability advertised")
        try:
            self._client.run()
        finally:
            self._client.disconnect()
        return 0

    # replies run inside the agent's event-loop thread, so schedule the send
    # on the loop rather than calling the blocking send() (which would deadlock)
    def _reply(self, subtype: int, tlvs: list) -> None:
        loop = self._client._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(
                lambda: loop.create_task(
                    self._client._async_send(CUR_MTYPE, subtype, tlvs, CHAN_APP)))

    @staticmethod
    def _args(msg):
        """Positional decode: Ints in order, first Float, first String —
        the same shape the COBOL shim's generic accessors present."""
        ints, flt, ccy = [], None, ""
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == _int.TYPE_ID:
                ints.append(_int.unpack(tlv.value))
            elif tlv.type_id == _flt.TYPE_ID and flt is None:
                flt = _flt.unpack(tlv.value)
            elif tlv.type_id == 8 and not ccy:
                ccy = tlv.value.split(b"\x00", 1)[0].decode("utf-8", "replace")
        return ints, flt, ccy

    def _on_calc(self, msg) -> None:
        ints, factor, ccy = self._args(msg)
        op   = ints[0] if len(ints) > 0 else -1
        a    = ints[1] if len(ints) > 1 else 0
        b    = ints[2] if len(ints) > 2 else 0
        mode = ints[3] if len(ints) > 3 else 0
        factor = 1.0 if factor is None else factor
        scale = scale_for(ccy)
        status = 0

        if op == OP_ADD:
            result = a + b
        elif op == OP_SUB:
            result = a - b
        elif op == OP_MUL:
            q = (Decimal(a) * Decimal(str(factor))).quantize(
                Decimal(1), rounding=MODES.get(mode, ROUND_HALF_UP))
            result = int(q)
        else:
            result, status = 0, 3

        if status == 0:
            text = format_amount(result, scale)
            packed = comp3(result)
        else:
            text, packed, result = "ERROR: unknown op", b"", 0

        tlvs = [
            _int.make_tlv(result, meta=0),
            _str.make_tlv(ccy, meta=0),
            _str.make_tlv(text, meta=1),
            _int.make_tlv(status, meta=2),
        ]
        if packed:
            tlvs.append(_make_raw(packed, meta=3))
        print(f"  calc: op={op} A={a} B={b} ccy={ccy}  ->  {text}")
        self._reply(ST_CALC_RESP, tlvs)

    def _on_alloc(self, msg) -> None:
        ints, _factor, ccy = self._args(msg)
        amount = ints[0] if len(ints) > 0 else 0
        n      = ints[1] if len(ints) > 1 else 0
        tlvs, status = [], 0
        if n <= 0:
            status = 3
        else:
            base, rem = divmod(amount, n)   # largest-remainder, no unit lost
            for i in range(n):
                share = base + 1 if i < rem else base
                tlvs.append(_int.make_tlv(share, meta=0))
        tlvs.append(_str.make_tlv(ccy, meta=0))
        tlvs.append(_int.make_tlv(status, meta=2))
        print(f"  alloc: {amount} / {n} {ccy}")
        self._reply(ST_ALLOC_RESP, tlvs)


def _make_raw(data: bytes, meta: int = 0):
    """Build a Raw (type_id 1) TLV. Uses the builtin RawType if present,
    else constructs the TLV directly."""
    try:
        from umm.types.builtin import RawType
        return RawType().make_tlv(data, meta=meta)
    except Exception:
        from umm.core.tlv import TLV
        return TLV(type_id=1, match=0, meta=meta, value=data)


def _main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="UMM CurrencyService (Python)")
    ap.add_argument("host_pos", nargs="?", default=None)
    ap.add_argument("port_pos", nargs="?", type=int, default=None)
    ap.add_argument("--router", dest="host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--name", default="CurrencyService")
    ap.add_argument("--type", type=int, default=CUR_MTYPE, dest="agent_type")
    ap.add_argument("--debug", action="store_true")
    a, _ = ap.parse_known_args()
    host = a.host or a.host_pos or "localhost"
    port = a.port or a.port_pos or 5300
    return CurrencyService(host, port, a.name, a.agent_type).run()


if __name__ == "__main__":
    sys.exit(_main())
