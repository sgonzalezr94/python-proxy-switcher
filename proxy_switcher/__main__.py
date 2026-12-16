"""``proxy-switcher``: check a proxy list concurrently and print the working ones, fastest first."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import DEFAULT_CHECK_URL, __version__, _alive, check_proxies, parse_proxies


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="proxy-switcher",
        description="Check proxies concurrently. Working proxies go to stdout (fastest first), "
        "latencies and a summary to stderr.",
    )
    parser.add_argument("file", help="proxy list, one per line ('-' reads stdin)")
    parser.add_argument("--url", default=DEFAULT_CHECK_URL, help="URL to fetch through each proxy")
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds per proxy (default 10)")
    parser.add_argument("--workers", type=int, default=32, help="concurrent checks (default 32)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        proxies = parse_proxies(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    results = check_proxies(proxies, url=args.url, timeout=args.timeout, workers=args.workers)
    alive = _alive(results)
    for proxy, latency in alive:
        print(proxy.url, flush=True)
        print(f"{latency * 1000:7.0f} ms  {proxy}", file=sys.stderr)
    print(f"{len(alive)}/{len(results)} proxies working", file=sys.stderr)
    return 0 if alive else 1


if __name__ == "__main__":
    sys.exit(main())
