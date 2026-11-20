#!/usr/bin/env python3
"""
currency_client.py — exercise the COBOL CurrencyService (mtype 1900).

Amounts are integer MINOR UNITS (pence, cents, yen, fils); the currency code
carries the scale. Calc does add/sub/mul-by-scalar with a rounding mode;
Allocate splits an amount into N shares with no minor unit lost.

    python3 umm-cobol/clients/currency_client.py [host] [port]
"""
import sys, pathlib, queue
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from umm.agent import UMMAgent
from umm.core.tlv import decode_all
from umm.types.builtin import IntType, FloatType, StringType

_int, _flt, _str = IntType(), FloatType(), StringType()

CUR_MTYPE = 1900
ST_CALC_REQ, ST_CALC_RESP = 101, 102
ST_ALLOC_REQ, ST_ALLOC_RESP = 103, 104
OP_ADD, OP_SUB, OP_MUL = 0, 1, 2
MODE_HALF_UP, MODE_BANKERS, MODE_TRUNC = 0, 1, 2
OP_NAME = {OP_ADD: "add", OP_SUB: "sub", OP_MUL: "mul"}
MODE_NAME = {0: "half-up", 1: "bankers", 2: "trunc"}


def main() -> int:
    host = sys.argv[1] if len(sys.argv) > 1 else "localhost"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 5300

    calc_q: "queue.Queue[dict]" = queue.Queue()
    alloc_q: "queue.Queue[dict]" = queue.Queue()

    def on_calc(msg) -> None:
        r = {"result": 0, "ccy": "", "text": "", "status": 0, "packed": b""}
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == _int.TYPE_ID:
                if tlv.meta == 0:   r["result"] = _int.unpack(tlv.value)
                elif tlv.meta == 2: r["status"] = _int.unpack(tlv.value)
            elif tlv.type_id == 8:
                s = tlv.value.split(b"\x00", 1)[0].decode("utf-8", "replace")
                if tlv.meta == 1: r["text"] = s
                else:             r["ccy"] = s
            elif tlv.type_id == 1:
                r["packed"] = tlv.value
        calc_q.put(r)

    def on_alloc(msg) -> None:
        r = {"shares": [], "ccy": "", "status": 0}
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == _int.TYPE_ID:
                if tlv.meta == 0:   r["shares"].append(_int.unpack(tlv.value))
                elif tlv.meta == 2: r["status"] = _int.unpack(tlv.value)
            elif tlv.type_id == 8:
                r["ccy"] = tlv.value.split(b"\x00", 1)[0].decode("utf-8", "replace")
        alloc_q.put(r)

    agent = UMMAgent(host=host, port=port, process_name="CurrencyClient")
    if not agent.connect():
        print("client: could not connect to router", file=sys.stderr)
        return 1
    agent.register(CUR_MTYPE, ST_CALC_RESP, on_calc, channel=1)
    agent.register(CUR_MTYPE, ST_ALLOC_RESP, on_alloc, channel=1)

    def calc(op, a, b, ccy, mode=MODE_HALF_UP, factor=1.0):
        agent.send(CUR_MTYPE, ST_CALC_REQ, tlvs=[
            _int.make_tlv(op), _int.make_tlv(a), _int.make_tlv(b),
            _int.make_tlv(mode), _flt.make_tlv(factor), _str.make_tlv(ccy),
        ], channel=1)
        return calc_q.get(timeout=5.0)

    def allocate(amount, n, ccy):
        agent.send(CUR_MTYPE, ST_ALLOC_REQ, tlvs=[
            _int.make_tlv(amount), _int.make_tlv(n), _str.make_tlv(ccy),
        ], channel=1)
        return alloc_q.get(timeout=5.0)

    print(f"{'operation':<34}{'result':>10}   packed BCD")
    print("-" * 72)
    rows = [
        ("add 1234 + 5678 GBP",      lambda: calc(OP_ADD, 1234, 5678, "GBP")),
        ("sub 5000 - 1234 GBP",      lambda: calc(OP_SUB, 5000, 1234, "GBP")),
        ("add 500 + 250 JPY",        lambda: calc(OP_ADD, 500, 250, "JPY")),
        ("add 1500 + 250 KWD",       lambda: calc(OP_ADD, 1500, 250, "KWD")),
        ("mul 10000 x1.075 GBP",     lambda: calc(OP_MUL, 10000, 0, "GBP", factor=1.075)),
        ("mul 5 x0.5 GBP half-up",   lambda: calc(OP_MUL, 5, 0, "GBP", MODE_HALF_UP, 0.5)),
        ("mul 5 x0.5 GBP bankers",   lambda: calc(OP_MUL, 5, 0, "GBP", MODE_BANKERS, 0.5)),
        ("mul 5 x0.5 GBP trunc",     lambda: calc(OP_MUL, 5, 0, "GBP", MODE_TRUNC, 0.5)),
    ]
    for label, fn in rows:
        try:
            r = fn()
        except queue.Empty:
            print(f"{label:<34}   (no reply — is CurrencyService running?)")
            continue
        val = f"{r['text']} {r['ccy']}"
        print(f"{label:<34}{val:>10}   {r['packed'].hex().upper()}")

    print()
    print("allocate (shares must sum exactly to the amount):")
    for amount, n, ccy in [(10000, 3, "GBP"), (10, 3, "GBP"), (100, 4, "GBP")]:
        try:
            r = allocate(amount, n, ccy)
        except queue.Empty:
            print("  (no reply)")
            continue
        shares = r["shares"]
        print(f"  {amount} {ccy} / {n}  ->  {shares}   sum={sum(shares)}"
              f"   {'OK' if sum(shares) == amount else 'MISMATCH!'}")

    agent.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
