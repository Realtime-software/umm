#!/usr/bin/env python3
"""
currency_announcer.py — capability side-car for the COBOL CurrencyService.

The COBOL CurrencyService does request/reply only and can't speak the
capability protocol, so this tiny Python agent advertises it on the bus. The
descriptor lives in currency_capability.py (shared with the Python
CurrencyService, which advertises itself and needs no side-car). See
capability-sidecar.md for the pattern.

    python3 examples/currency/currency_announcer.py [--router H] [--port P]
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))   # for umm
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))       # for currency_capability

from umm.agent import UMMAgent
from umm.capability import register_capability_handler
from currency_capability import build_capability

CAPABILITY = build_capability("cobol-currency")


def announce(cap, host="localhost", port=5300, process_name=None):
    name = process_name or f"{cap.what}-announcer"
    agent = UMMAgent(host=host, port=port, process_name=name, agent_mtype=cap.mtype)
    if not agent.connect():
        print(f"announcer: could not connect to router {host}:{port}", file=sys.stderr)
        return 1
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
    ap = standard_parser('Announce the currency service capability', default_type=CAPABILITY.mtype,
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
