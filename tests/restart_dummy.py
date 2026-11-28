"""A stand-in agent for tests/test_restart.py: prints a line, then sleeps
(or, with --exit-now, exits cleanly at once).  It takes and ignores the
options runumm gives every agent."""
import sys
import time

print("dummy agent running", flush=True)
if '--exit-now' in sys.argv:
    sys.exit(0)
time.sleep(120)
