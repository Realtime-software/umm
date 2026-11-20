#!/usr/bin/env python3
"""
Benchmark the Python and C routers with the C load generator.

    make -C umm-c router bench
    python3 umm-c/bench/run_bench.py                 # both routers, default load
    python3 umm-c/bench/run_bench.py --count 50000 --routers c

For each router and scenario it starts a fresh router on a spare port, the
subscribers, then the publisher, and reports:

  send/s     how fast the publisher could hand messages to the router
  deliver/s  slowest subscriber's receive rate (messages per second)
  p50 / p99  latency from send to receipt, worst subscriber (milliseconds)
  ok         every subscriber received exactly what it should

Everything runs on this machine, so absolute numbers depend on it; compare
routers and changes on the same machine.  Each scenario runs --repeat times
(default 3) and the median of each figure is reported — single runs of the
multi-subscriber scenarios vary a lot with what else the machine is doing.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
UMMC = os.path.dirname(HERE)
ROOT = os.path.dirname(UMMC)
BENCH = os.path.join(UMMC, 'build', 'umm_bench')
C_ROUTER = os.path.join(UMMC, 'build', 'umm_router_bin')

# name, subscribers, payload bytes, content filter (deliver seq > count/2)
SCENARIOS = [
    ('1 sub, 64 B',          1,   64, False),
    ('8 subs, 64 B',         8,   64, False),
    ('1 sub, 4 KB',          1, 4096, False),
    ('8 subs, filtered',     8,   64, True),
]


def free_port() -> int:
    # The Python router also opens port + 1 for plugins; find a free pair.
    while True:
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            p = s.getsockname()[1]
        try:
            with socket.socket() as s2:
                s2.bind(('127.0.0.1', p + 1))
            return p
        except OSError:
            continue


def start_router(kind: str, port: int) -> subprocess.Popen:
    if kind == 'python':
        cmd = [sys.executable, '-m', 'umm.router', '--port', str(port), '--host', '127.0.0.1']
    else:
        cmd = [C_ROUTER, '--port', str(port), '--host', '127.0.0.1']
    p = subprocess.Popen(cmd, cwd=ROOT, env=dict(os.environ, PYTHONPATH=ROOT),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                return p
        except OSError:
            time.sleep(0.05)
    p.kill()
    raise RuntimeError(f'{kind} router did not start')


def run_scenario(kind: str, subs: int, size: int, filtered: bool, count: int) -> dict:
    port = free_port()
    router = start_router(kind, port)
    try:
        threshold = count // 2
        sub_procs = []
        for i in range(subs):
            args = [BENCH, 'sub', '--port', str(port), '--id', str(i)]
            if filtered:
                args += ['--match-gt', str(threshold)]
            sub_procs.append(subprocess.Popen(args, stdout=subprocess.PIPE, text=True))
        for sp in sub_procs:                       # wait for "ready"
            json.loads(sp.stdout.readline())
        time.sleep(0.5)                            # registrations reach the router
        pub = subprocess.run([BENCH, 'pub', '--port', str(port), '--count', str(count),
                              '--size', str(size)],
                             capture_output=True, text=True, timeout=600)
        if pub.returncode != 0:
            raise RuntimeError(f'publisher failed: {pub.stderr.strip()}')
        pub_res = json.loads(pub.stdout.strip().splitlines()[-1])
        results = []
        for sp in sub_procs:
            out, _ = sp.communicate(timeout=600)
            results.append(json.loads(out.strip().splitlines()[-1]))
        expected = count - threshold if filtered else count
        return {
            'send': pub_res['rate'],
            'deliver': min(r['rate'] for r in results),
            'p50': max(r['p50_ms'] for r in results),
            'p99': max(r['p99_ms'] for r in results),
            'ok': all(r['received'] == expected for r in results),
        }
    finally:
        router.terminate()
        try:
            router.wait(5)
        except subprocess.TimeoutExpired:
            router.kill()


def main() -> int:
    ap = argparse.ArgumentParser(description='Benchmark the UMM routers')
    ap.add_argument('--count', type=int, default=20000, help='messages per scenario')
    ap.add_argument('--routers', default='python,c', help='python, c, or both')
    ap.add_argument('--repeat', type=int, default=3, help='runs per scenario; medians reported')
    args = ap.parse_args()

    missing = [p for p in (BENCH, C_ROUTER) if not os.path.isfile(p)]
    if missing:
        print('build first:  make -C umm-c router bench', file=sys.stderr)
        return 1

    kinds = [k.strip() for k in args.routers.split(',') if k.strip()]
    print(f'{args.count} messages per scenario, median of {args.repeat} runs\n')
    print(f"| {'router':6} | {'scenario':18} | {'send/s':>9} | {'deliver/s':>9} | "
          f"{'p50 ms':>8} | {'p99 ms':>8} | ok |")
    print('|' + '---|' * 7)
    for kind in kinds:
        for name, subs, size, filtered in SCENARIOS:
            try:
                runs = [run_scenario(kind, subs, size, filtered, args.count)
                        for _ in range(max(1, args.repeat))]
                r = {k: statistics.median(x[k] for x in runs)
                     for k in ('send', 'deliver', 'p50', 'p99')}
                r['ok'] = all(x['ok'] for x in runs)
                print(f"| {kind:6} | {name:18} | {r['send']:9.0f} | {r['deliver']:9.0f} | "
                      f"{r['p50']:8.2f} | {r['p99']:8.2f} | {'yes' if r['ok'] else 'NO'} |",
                      flush=True)
            except Exception as exc:
                print(f'| {kind:6} | {name:18} | failed: {exc} |', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
