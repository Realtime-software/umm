#!/usr/bin/env python3
"""
decimal_client.py  —  a Python UMM agent that calls the COBOL
DecimalService and decodes its reply, including the raw packed-decimal
(COMP-3 / BCD) bytes the COBOL program produced.

This is the cross-language money shot: a Python agent and a COBOL agent
exchanging typed messages over the UMM router, and Python unpacking
genuine COBOL packed decimal.

Run a router and the COBOL service first, then:
    python3 decimal_client.py
"""
import queue
import sys
from decimal import Decimal

# Make the project root importable however this script is launched. Run by path
# (python3 umm-cobol/clients/decimal_client.py) Python puts only this file's
# directory on sys.path, not the project root where umm/ lives, so the umm
# imports below would fail with ModuleNotFoundError. parents[2] climbs
# clients/ -> umm-cobol/ -> UMMProject/. (A proper `pip install [-e] .` makes
# this unnecessary, but it keeps the demo runnable straight from the source.)
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from umm.agent import UMMAgent
from umm.core.tlv import decode_all
from umm.types.builtin import FloatType, IntType

DEC_MTYPE = 1800
ST_REQUEST = 101
ST_RESPONSE = 102
ST_CONVERT_REQ, ST_CONVERT_RESP = 103, 104
OP_ADD, OP_SUB, OP_MUL, OP_DIV = 0, 1, 2, 3
OP_SYM = {OP_ADD: "+", OP_SUB: "-", OP_MUL: "*", OP_DIV: "/"}

_float = FloatType()
_int = IntType()


def unpack_comp3(data: bytes, scale: int) -> Decimal:
    """Decode a COBOL COMP-3 packed-decimal field to an exact Decimal.

    Layout: two digits per byte (high nibble first); the final nibble is
    the sign (0xD/0xB negative, else positive).
    """
    nibbles = []
    for byte in data:
        nibbles.append(byte >> 4)
        nibbles.append(byte & 0x0F)
    sign = nibbles[-1]
    digits = nibbles[:-1]
    num = 0
    for d in digits:
        num = num * 10 + d
    val = Decimal(num).scaleb(-scale) if scale else Decimal(num)
    if sign in (0x0B, 0x0D):
        val = -val
    return val


def main() -> int:
    host = sys.argv[1] if len(sys.argv) > 1 else "localhost"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 5300

    replies: "queue.Queue[dict]" = queue.Queue()

    def on_response(msg) -> None:
        r = {"text": "", "scale": 0, "status": 0, "packed": b""}
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == _float.TYPE_ID:
                pass
            elif tlv.type_id == 8:                       # String
                r["text"] = tlv.value.split(b"\x00", 1)[0].decode(
                    "utf-8", "replace")
            elif tlv.type_id == _int.TYPE_ID:            # Int (scale/status)
                v = _int.unpack(tlv.value)
                if tlv.meta == 1:
                    r["scale"] = v
                elif tlv.meta == 2:
                    r["status"] = v
            elif tlv.type_id == 1:                       # Raw = packed BCD
                r["packed"] = tlv.value
        replies.put(r)

    agent = UMMAgent(host=host, port=port, process_name="DecimalClient")
    if not agent.connect():
        print("client: could not connect to router", file=sys.stderr)
        return 1
    agent.register(DEC_MTYPE, ST_RESPONSE, on_response, channel=1)

    # (a, b, op, scale)
    cases = [
        (0.1,   0.2,    OP_ADD, 2),
        (100.10, 200.20, OP_ADD, 2),
        (5.0,   3.5,    OP_MUL, 2),
        (10.0,  3.0,    OP_DIV, 4),
        (-50.5, 0.25,   OP_ADD, 2),
        (1.0,   0.0,    OP_DIV, 2),
    ]

    print(f"{'request':>22}   {'COBOL text':>12}   "
          f"{'packed (BCD)':<18}  {'Python-decoded':>14}   naive float")
    print("-" * 92)

    for a, b, op, scale in cases:
        agent.send(DEC_MTYPE, ST_REQUEST, tlvs=[
            _float.make_tlv(a), _float.make_tlv(b),
            _int.make_tlv(op), _int.make_tlv(scale),
        ], channel=1)
        try:
            r = replies.get(timeout=5.0)
        except queue.Empty:
            print("  (no reply — is the COBOL service running?)")
            continue

        req = f"{a:g} {OP_SYM[op]} {b:g}"
        if r["status"] != 0:
            print(f"{req:>22}   {r['text']:>12}")
            continue

        packed_hex = r["packed"].hex()
        decoded = unpack_comp3(r["packed"], r["scale"])
        naive = {OP_ADD: a + b, OP_SUB: a - b,
                 OP_MUL: a * b, OP_DIV: (a / b if b else float('nan'))}[op]
        print(f"{req:>22}   {r['text']:>12}   {packed_hex:<18}  "
              f"{str(decoded):>14}   {naive!r}")

    # ---- convert call: number -> decimal string + packed BCD (1800,103->104) --
    conv_replies: "queue.Queue[dict]" = queue.Queue()

    def on_convert(msg) -> None:
        r = {"dec": "", "hex": "", "status": 0, "packed": b""}
        for tlv in decode_all(msg.tdata.value):
            if tlv.type_id == 8:                       # String
                s = tlv.value.split(b"\x00", 1)[0].decode("utf-8", "replace")
                if tlv.meta == 1:
                    r["hex"] = s                       # meta 1 = BCD as hex
                else:
                    r["dec"] = s                       # meta 0 = decimal text
            elif tlv.type_id == _int.TYPE_ID and tlv.meta == 2:
                r["status"] = _int.unpack(tlv.value)   # meta 2 = status
            elif tlv.type_id == 1:                     # Raw = packed BCD bytes
                r["packed"] = tlv.value
        conv_replies.put(r)

    agent.register(DEC_MTYPE, ST_CONVERT_RESP, on_convert, channel=1)

    print()
    print(f"{'convert input':>16} {'scale':>5}   {'decimal':>12}   BCD (hex)")
    print("-" * 60)
    # (value, is_float, scale) — send a scale alongside floats
    conv_cases = [
        (205,     False, 0),
        (-205,    False, 0),
        (12.34,   True,  2),
        (-12.34,  True,  2),
        (3.14159, True,  4),
    ]
    for value, is_float, scale in conv_cases:
        num_tlv = _float.make_tlv(value) if is_float else _int.make_tlv(int(value))
        agent.send(DEC_MTYPE, ST_CONVERT_REQ,
                   tlvs=[num_tlv, _int.make_tlv(scale)], channel=1)
        try:
            r = conv_replies.get(timeout=5.0)
        except queue.Empty:
            print("  (no reply — is the COBOL service running?)")
            continue
        if r["status"] != 0:
            print(f"{value!r:>16} {scale:>5}   {r['dec']}")
            continue
        print(f"{value!r:>16} {scale:>5}   {r['dec']:>12}   {r['hex']}")

    agent.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
