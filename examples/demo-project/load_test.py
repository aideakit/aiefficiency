"""DEMO DATA. Stands in for a heavy load test: `python load_test.py <name> <seconds>` keeps one core busy that long."""

import sys
import time


def main():
    name, seconds = sys.argv[1], float(sys.argv[2])
    started = time.perf_counter()
    while time.perf_counter() - started < seconds:
        sum(i * i for i in range(10_000))
    print(f"load test '{name}' finished after {time.perf_counter() - started:.0f} s, no errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
