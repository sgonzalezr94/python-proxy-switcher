# Python Proxy Switcher

[![CI](https://github.com/sgonzalezr94/python-proxy-switcher/actions/workflows/ci.yml/badge.svg)](https://github.com/sgonzalezr94/python-proxy-switcher/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/proxy-switcher?label=pypi)](https://pypi.org/project/proxy-switcher/)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
[![License](https://img.shields.io/badge/license-Apache%202.0-green)](https://github.com/sgonzalezr94/python-proxy-switcher/blob/main/LICENSE)

**Rotate requests over a pool of proxies. Dead proxies are benched and retried automatically.**

A small, dependency-light library (just `requests`) plus a fast concurrent proxy checker CLI.
Built for scrapers, crawlers, API clients and anything that needs to spread traffic over many IPs
without babysitting a flaky proxy list.

![proxy-switcher CLI checking a proxy list](https://raw.githubusercontent.com/sgonzalezr94/python-proxy-switcher/main/.github/media/demo.gif)

```bash
pip install proxy-switcher
```

```python
from proxy_switcher import ProxySwitcher

switcher = ProxySwitcher.from_file("proxies.txt")
resp = switcher.get("https://api.ipify.org")  # next healthy proxy; on failure, retries on another
print(resp.text)
```

## Features

- **Automatic failover**: connection errors, timeouts and `407`/`429` responses switch to the next proxy and retry.
- **Self-healing pool**: failed proxies cool down with exponential backoff (30s → 60s → … capped at 10 min) and rejoin on their own. One success clears the failure count.
- **Thread-safe**: share one switcher across threads. Each thread gets its own pooled `requests.Session`.
- **No global state**: proxies are passed per request. Nothing touches `os.environ`.
- **HTTP, HTTPS, SOCKS4/5**, with `user:pass@` auth. Passwords are masked in logs and `repr`.
- **Round-robin or random** rotation.
- **Concurrent health checker**: test hundreds of proxies in seconds, from Python or the CLI.
- Fully typed (`py.typed`), tested on Python 3.10–3.14.

## Why not just `random.choice(proxies)`?

That works until a proxy dies. Then every request that lands on it fails, and you end up writing
retry loops, a "dead proxy" set, and a timer to give it another chance, with a lock once threads
show up. This is that code, tested. Scrapy users have middlewares for this; `proxy-switcher` is
for everything else built on `requests` (or any client, see [Bring your own HTTP client](#library)).

## Install

```bash
uv add proxy-switcher                # or: pip install proxy-switcher
uv add "proxy-switcher[socks]"       # with SOCKS support
```

Latest `main`: `uv add "git+https://github.com/sgonzalezr94/python-proxy-switcher"`

## Proxy list format

One proxy per line (commas and spaces also work). `#` starts a comment. A missing scheme means `http://`.

```text
# proxies.txt
190.53.46.11:38525
http://24.172.82.94:53281
http://user:secret@10.0.0.5:3128
socks5h://user:secret@10.0.0.6:1080   # socks5h = DNS resolved by the proxy
```

## Usage

### Library

```python
from proxy_switcher import NoProxyAvailable, ProxySwitcher

switcher = ProxySwitcher(
    ["190.53.46.11:38525", "socks5://10.0.0.6:1080"],
    strategy="round_robin",  # or "random"
    cooldown=30.0,  # base bench time after a failure, in seconds
    timeout=10.0,  # default per-request timeout
)

# Optional warm-up: probe everything concurrently, bench the dead ones.
live = switcher.check()
print(f"{len(live)}/{len(switcher)} proxies alive, fastest: {live[0] if live else None}")

try:
    resp = switcher.get("https://example.com", headers={"User-Agent": "my-bot"}, retries=3)
    resp = switcher.post("https://example.com/api", json={"q": 1})
    resp = switcher.request("PUT", "https://example.com/x", retry_statuses={403, 407, 429, 503})
except NoProxyAvailable:
    ...  # every proxy is cooling down
```

Any extra keyword argument goes straight to `requests.Session.request` (`headers`, `json`, `params`, `cookies`, ...).

**Bring your own HTTP client.** Use the pool for rotation and health tracking only:

```python
proxy = switcher.next()
try:
    r = httpx.get(url, proxy=proxy.url)
    switcher.mark_ok(proxy)
except httpx.TransportError:
    switcher.mark_failed(proxy)
```

**Async (httpx):** `next()`, `mark_ok()` and `mark_failed()` only hold a lock for a moment, so they are safe to call from async code.

```python
import asyncio
import httpx


async def fetch(url: str) -> httpx.Response:
    proxy = switcher.next()
    try:
        # httpx binds the proxy to the client, so one client per proxy
        async with httpx.AsyncClient(proxy=proxy.url, timeout=10) as client:
            resp = await client.get(url)
    except httpx.TransportError:
        switcher.mark_failed(proxy)
        raise
    switcher.mark_ok(proxy)
    return resp


async def main():
    return await asyncio.gather(*(fetch(u) for u in urls), return_exceptions=True)


responses = asyncio.run(main())
```

**Many threads at once:**

```python
from concurrent.futures import ThreadPoolExecutor

with ThreadPoolExecutor(16) as pool:
    pages = list(pool.map(lambda u: switcher.get(u).text, urls))
```

### CLI: check a proxy list

```console
$ proxy-switcher proxies.txt > working.txt
    212 ms  http://24.172.82.94:53281
    480 ms  http://user:***@10.0.0.5:3128
2/4 proxies working
```

No install needed with [uv](https://docs.astral.sh/uv/): `uvx proxy-switcher proxies.txt`.

Working proxies go to **stdout**, fastest first, so you can pipe them into a file or another tool.
Latencies, the summary and a live `checked N/M` progress line (terminal only) go to **stderr**.
Exits `1` if nothing works.

`--json` prints one object per line, working proxies first (fastest first), then dead ones:

```console
$ proxy-switcher proxies.txt --json 2>/dev/null | jq -r 'select(.latency_ms < 500) | .proxy'
```

```json
{"proxy": "http://24.172.82.94:53281", "latency_ms": 212}
{"proxy": "http://190.53.46.11:38525", "latency_ms": null}
```

```text
proxy-switcher FILE [--url URL] [--timeout SECONDS] [--workers N] [--json]
  FILE        proxy list, '-' reads stdin
  --url       URL fetched through each proxy (default https://api.ipify.org)
  --timeout   seconds per proxy (default 10)
  --workers   concurrent checks (default 32)
  --json      one JSON object per proxy on stdout, dead ones included (latency_ms: null)
```

## API

| | |
|---|---|
| `ProxySwitcher(proxies, *, strategy, cooldown, timeout)` | Pool from strings or `Proxy` objects. Duplicates are dropped. |
| `ProxySwitcher.from_file(path, **kw)` | Load a proxy list file. |
| `.request(method, url, *, retries=3, retry_statuses=(407, 429), **kw)` | Send through the pool with failover. `.get()` / `.post()` are shortcuts. |
| `.next()` | Next healthy `Proxy`. Raises `NoProxyAvailable` if all are benched. |
| `.mark_ok(proxy)` / `.mark_failed(proxy)` | Report results when using your own client. |
| `.check(url=..., workers=32)` | Probe the whole pool, bench dead proxies, return live ones fastest first. |
| `.available` | Proxies not currently cooling down. |
| `check_proxies(proxies, url, timeout, workers, on_result=None)` | `[(Proxy, latency or None), ...]` in input order. `on_result(proxy, latency)` fires as each check finishes. |
| `parse_proxies(text)` / `Proxy.parse(str)` | Parse and validate. Raise `ValueError` on bad input. |
| `Proxy.url`, `.mapping`, `.failures` | Raw URL, `requests`-style `proxies=` dict, consecutive failures. |

## Good to know

- HTTPS requests go through the proxy with `CONNECT`, so an `http://` proxy URL is right for HTTPS targets too.
- Retries also apply to read timeouts. For non-idempotent requests (e.g. a `POST` that creates something), pass `retries=0` or make the endpoint idempotent.
- Free public proxies die often. Run `proxy-switcher` on the list first, or call `switcher.check()` at startup.

## Development

```bash
git clone https://github.com/sgonzalezr94/python-proxy-switcher && cd python-proxy-switcher
uv sync                                           # .venv with the package + dev tools
uv run python -m unittest discover -s tests -v    # local fake proxy, no network needed
uv run ruff check . && uv run ruff format --check .
```

The project uses [uv](https://docs.astral.sh/uv/). `uv.lock` pins the dev tools so local and CI results match.

Issues and pull requests are welcome.

<details>
<summary><b>Upgrading from 0.1</b></summary>

`set_proxy()` / `reset()` used to set `HTTP_PROXY`/`HTTPS_PROXY` environment variables. That is
process-global and not thread-safe, and it gave `HTTPS_PROXY` the wrong scheme. Replace:

```python
# 0.1
switcher.set_proxy()
requests.get(url)

# 0.2
switcher.get(url)
```

`PROXY_LIST` / `PORT_LIST` become a single list of `host:port` entries. The `numpy` and `python-dotenv` dependencies are gone.

</details>

## License

[Apache 2.0](https://github.com/sgonzalezr94/python-proxy-switcher/blob/main/LICENSE)
