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
    ap = argparse.ArgumentParser()
    ap.add_argument("host_pos", nargs="?", default=None)
    ap.add_argument("port_pos", nargs="?", type=int, default=None)
    ap.add_argument("--router", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--name", default=None)
    ap.add_argument("--type", type=int, default=None)
    a, _ = ap.parse_known_args()
    host = a.router or a.host_pos or "localhost"
    port = a.port or a.port_pos or 5300
    sys.exit(announce(CAPABILITY, host, port, process_name=a.name))
