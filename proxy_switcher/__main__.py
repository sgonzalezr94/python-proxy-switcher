"""``proxy-switcher``: check a proxy list concurrently and print the working ones, fastest first."""

from __future__ import annotations

import argparse
import json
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
    parser.add_argument("--json", action="store_true", help="print one JSON object per proxy, dead ones too")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        proxies = parse_proxies(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    done = working = 0

    def progress(_proxy, latency: float | None) -> None:
        nonlocal done, working
        done += 1
        working += latency is not None
        print(f"\rchecked {done}/{len(proxies)}, {working} working", end="", file=sys.stderr, flush=True)

    tty = sys.stderr.isatty()  # progress only on a terminal, piped stderr stays clean
    results = check_proxies(
        proxies, url=args.url, timeout=args.timeout, workers=args.workers, on_result=progress if tty else None
    )
    if tty:
        print("\r\033[K", end="", file=sys.stderr)
    alive = _alive(results)
    for proxy, latency in alive:
        if args.json:
            print(json.dumps({"proxy": proxy.url, "latency_ms": round(latency * 1000)}), flush=True)
        else:
            print(proxy.url, flush=True)
        print(f"{latency * 1000:7.0f} ms  {proxy}", file=sys.stderr)
    if args.json:
        for proxy, latency in results:
            if latency is None:
                print(json.dumps({"proxy": proxy.url, "latency_ms": None}))
    print(f"{len(alive)}/{len(results)} proxies working", file=sys.stderr)
    return 0 if alive else 1


if __name__ == "__main__":
    sys.exit(main())
