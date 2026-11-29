"""Stands in for an agent CLI: reads stdin, then replays a recorded JSON-lines stream. Optional delay per line."""
import sys
import time

sys.stdin.read()
delay = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0
for line in open(sys.argv[1], encoding="utf-8"):
    sys.stdout.write(line)
    sys.stdout.flush()
    time.sleep(delay)
