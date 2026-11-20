#!/usr/bin/env python3
"""
decimal_announcer.py — a capability side-car for the COBOL DecimalService.

The COBOL DecimalService (umm-cobol) is a deliberately minimal UMM agent: it
subscribes to (1000,1) requests and replies on (1000,2), but it does not speak
the capability protocol.  So when the GUI broadcasts its "who is out there?"
capability query, the COBOL service stays silent and never appears in the
capabilities panel — even though it is running and answering requests.

This side-car fills that gap without touching the COBOL.  It is an ordinary
Python UMM agent whose only job is to answer capability queries on the
DecimalService's behalf: it connects to the router, registers a capability
descriptor for mtype 1000, and then idles.  From that point the GUI (and
`python3 -m umm.capability --mtype 1000`) sees DecimalService like any native
capability-aware agent, while the real arithmetic is still done in COBOL.

Run a router (and, if you want live requests, the COBOL service) first, then:

    python3 umm-cobol/clients/decimal_announcer.py [host] [port]

--------------------------------------------------------------------------------
Reusing this for your own service
--------------------------------------------------------------------------------
This file is a template.  To advertise a DIFFERENT service, change only the
CAPABILITY block below — its `what`/`mtype` and the SubtypeSpec list describing
your subtypes and their TLV fields.  Everything under "boilerplate" is generic.

A side-car is the easy path whenever a service is written in a language with no
UMM capability binding — COBOL, C, a shell script, anything.  The service does
the work; a few lines of Python describe it to the bus.  The one rule: the
announcer must be running for the service to appear, so start it alongside the
service (umm_ctl can manage it just like any other agent).
"""
import sys

# Make the project root importable however this is launched (see decimal_client.py).
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from umm.agent import UMMAgent
from umm.capability import (
    make_capability, register_capability_handler, SubtypeSpec, TLVSpec,
)
from umm.types.builtin import FloatType, IntType, StringType

# TLV type ids, read from the live types so the descriptor cannot drift out of
# step with the wire format the service and client actually use.
FLOAT = FloatType().TYPE_ID      # 6
INT   = IntType().TYPE_ID        # 2
STR   = StringType().TYPE_ID     # 8
RAW   = 1                        # packed COMP-3 / BCD bytes, carried as raw

DEC_MTYPE               = 1800
ST_REQUEST, ST_RESPONSE = 101, 102
ST_CONVERT_REQ, ST_CONVERT_RESP = 103, 104

# ============================ describe the service ============================
# This is the ONLY part you change to advertise a different service.  The
# standard reserved subtypes (GetCapability, GetVersion, SetDebug) are added to
# every response automatically — do not list them here.
CAPABILITY = make_capability(
    what        = "DecimalService",
    instance    = "cobol-decimal",
    mtype       = DEC_MTYPE,
    description = "Fixed-point decimal arithmetic in COBOL (add/sub/mul/div) "
                  "returning COMP-3 packed-decimal results.",
    author      = "Realtime Software",
    version     = "1.0",
    notes       = "Work is done by the COBOL DecimalService (umm-cobol); this "
                  "descriptor is published on its behalf by a Python side-car.",
    subtypes    = [
        SubtypeSpec(
            subtype          = ST_REQUEST,
            name             = "DecimalRequest",
            direction        = "in",
            description      = "Compute  a OP b  at the requested decimal scale.",
            response_subtype = ST_RESPONSE,
            input_tlvs       = [
                TLVSpec(FLOAT, "OperandA", "First operand (a)."),
                TLVSpec(FLOAT, "OperandB", "Second operand (b)."),
                TLVSpec(INT,   "Op",       "0=add, 1=sub, 2=mul, 3=div."),
                TLVSpec(INT,   "Scale",    "Fractional digits wanted in the result."),
            ],
        ),
        SubtypeSpec(
            subtype     = ST_RESPONSE,
            name        = "DecimalResponse",
            direction   = "out",
            responds_to = ST_REQUEST,
            description = "Result of the computation.",
            output_tlvs = [
                TLVSpec(STR, "Text",   "Edited result string from the COBOL PICTURE."),
                TLVSpec(INT, "Scale",  "Fractional-digit count (TLV meta = 1)."),
                TLVSpec(INT, "Status", "0 = ok, non-zero = error (TLV meta = 2)."),
                TLVSpec(RAW, "Packed", "Raw COMP-3 / BCD bytes of the result."),
            ],
        ),
        SubtypeSpec(
            subtype          = ST_CONVERT_REQ,
            name             = "DecimalToBcdRequest",
            direction        = "in",
            description      = "Convert one number to fixed-point decimal + BCD.",
            response_subtype = ST_CONVERT_RESP,
            input_tlvs       = [
                TLVSpec(FLOAT, "Value", "Number to convert, as a Float.", required=False),
                TLVSpec(INT,   "Value", "Number to convert, as an Int (send Float or Int).", required=False),
                TLVSpec(INT,   "Scale", "Fractional digits to pack; send with floats (default 0)."),
            ],
        ),
        SubtypeSpec(
            subtype     = ST_CONVERT_RESP,
            name        = "DecimalToBcdResponse",
            direction   = "out",
            responds_to = ST_CONVERT_REQ,
            description = "The number as signed decimal text and as packed BCD.",
            output_tlvs = [
                TLVSpec(STR, "Decimal", "Signed decimal text, e.g. \"-12.34\" (TLV meta = 0)."),
                TLVSpec(STR, "BcdHex",  "Packed COMP-3 bytes as uppercase hex (TLV meta = 1)."),
                TLVSpec(INT, "Status",  "0 = ok, non-zero = error (TLV meta = 2)."),
                TLVSpec(RAW, "Packed",  "Raw COMP-3 / BCD bytes (TLV meta = 3)."),
            ],
        ),
    ],
)
# =============================================================================

# ------------------------------- boilerplate ---------------------------------
def announce(cap, host="localhost", port=5300, process_name=None):
    """Connect a side-car agent that answers capability queries for *cap*.

    Blocks until the router closes the connection or Ctrl-C. Returns an exit code.
    """
    name  = process_name or f"{cap.what}-announcer"
    agent = UMMAgent(host=host, port=port, process_name=name, agent_mtype=cap.mtype)
    if not agent.connect():
        print(f"announcer: could not connect to router {host}:{port}", file=sys.stderr)
        return 1
    # Must be called after connect(). The handler answers both targeted and
    # broadcast capability queries; responses go out on the META channel.
    register_capability_handler(agent, cap)
    print(f"announcer: advertising {cap.summary()}  — Ctrl-C to stop")
    try:
        agent.run()
    finally:
        agent.disconnect()
    return 0


if __name__ == "__main__":
    import argparse
    from umm.cli import standard_parser, parse_standard, apply_permanent
    ap = standard_parser('Announce the decimal service capability', default_type=CAPABILITY.mtype,
                         default_name=f'{CAPABILITY.what}-announcer')
    ap.add_argument("host_pos", nargs="?", default=None)
    ap.add_argument("port_pos", nargs="?", type=int, default=None)
    a = parse_standard(ap)
    # "...announcer.py HOST PORT" still works; --type moves the advertised mtype
    from dataclasses import replace
    host = a.host_pos or a.host
    port = a.port_pos or a.port
    sys.exit(announce(replace(CAPABILITY, mtype=a.type), host, port,
                      process_name=a.name))
