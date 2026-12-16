"""Thread-safe rotating proxy pool for ``requests``, with failure backoff and health checks."""

from __future__ import annotations

import functools
import random
import threading
import time
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import requests

__version__ = "0.3.0"
__all__ = [
    "DEFAULT_CHECK_URL",
    "NoProxyAvailable",
    "Proxy",
    "ProxySwitcher",
    "check_proxies",
    "parse_proxies",
]

DEFAULT_CHECK_URL = "https://api.ipify.org"
MAX_COOLDOWN = 600.0  # ponytail: fixed backoff ceiling, make it a parameter if someone needs it
SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
RETRYABLE = (requests.ConnectionError, requests.Timeout)  # ProxyError/SSLError subclass these


class NoProxyAvailable(RuntimeError):
    """Every proxy in the pool is cooling down after failures."""


@dataclass(eq=False)
class Proxy:
    """A proxy URL plus its health state. Use :meth:`parse` to build one from user input."""

    url: str
    failures: int = 0
    available_at: float = 0.0  # time.monotonic() after which it may be used again

    @classmethod
    def parse(cls, raw: str) -> Proxy:
        """Accept ``host:port``, ``user:pass@host:port`` or ``scheme://[user:pass@]host:port``."""
        raw = raw.strip()
        url = raw if "://" in raw else f"http://{raw}"
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = None
        if parts.scheme.lower() not in SCHEMES or not parts.hostname or port is None:
            raise ValueError(f"invalid proxy {raw!r}: expected [scheme://][user:pass@]host:port")
        return cls(url)

    @property
    def mapping(self) -> dict[str, str]:
        """The ``proxies=`` argument for ``requests``. HTTPS traffic is tunnelled via CONNECT."""
        return {"http": self.url, "https": self.url}

    def __str__(self) -> str:
        password = urlsplit(self.url).password
        return self.url.replace(f":{password}@", ":***@", 1) if password else self.url

    def __repr__(self) -> str:
        return f"Proxy({str(self)!r}, failures={self.failures})"


def _coerce(proxies: Iterable[str | Proxy]) -> list[Proxy]:
    return [p if isinstance(p, Proxy) else Proxy.parse(p) for p in proxies]


def parse_proxies(text: str) -> list[Proxy]:
    """Parse proxies separated by newlines, commas or spaces. ``#`` starts a comment."""
    tokens = (t for line in text.splitlines() for t in line.split("#", 1)[0].replace(",", " ").split())
    return _coerce(tokens)


def check_proxies(
    proxies: Iterable[str | Proxy],
    url: str = DEFAULT_CHECK_URL,
    timeout: float = 10.0,
    workers: int = 32,
    on_result: Callable[[Proxy, float | None], None] | None = None,
) -> list[tuple[Proxy, float | None]]:
    """Probe proxies concurrently. Returns ``(proxy, latency_seconds or None if dead)`` in input order.

    ``on_result(proxy, latency)`` is called in the calling thread as each probe finishes.
    """
    pool = _coerce(proxies)

    def probe(proxy: Proxy) -> float | None:
        start = time.perf_counter()
        try:
            with requests.get(url, proxies=proxy.mapping, timeout=timeout, stream=True) as resp:
                resp.raise_for_status()
        except requests.RequestException:
            return None
        return time.perf_counter() - start

    with ThreadPoolExecutor(max(1, min(workers, len(pool)))) as executor:
        futures = {executor.submit(probe, p): p for p in pool}
        if on_result:
            for future in as_completed(futures):
                on_result(futures[future], future.result())
        return [(p, f.result()) for f, p in futures.items()]


def _alive(results: Iterable[tuple[Proxy, float | None]]) -> list[tuple[Proxy, float]]:
    """Live ``(proxy, latency)`` pairs from :func:`check_proxies`, fastest first."""
    return sorted((r for r in results if r[1] is not None), key=lambda r: r[1])  # type: ignore[misc]


class ProxySwitcher:
    """Rotate requests over a pool of proxies.

    Failed proxies are benched with exponential backoff (``cooldown``, doubled per consecutive
    failure, capped at ``MAX_COOLDOWN``) and come back automatically. Safe to share across threads.
    """

    def __init__(
        self,
        proxies: Iterable[str | Proxy],
        *,
        strategy: str = "round_robin",
        cooldown: float = 30.0,
        timeout: float = 10.0,
    ) -> None:
        self.proxies = list({p.url: p for p in _coerce(proxies)}.values())  # dedupe, keep order
        if not self.proxies:
            raise ValueError("proxy list is empty")
        if strategy not in ("round_robin", "random"):
            raise ValueError(f"unknown strategy {strategy!r}: use 'round_robin' or 'random'")
        self.strategy = strategy
        self.cooldown = cooldown
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cursor = 0
        self._local = threading.local()

    @classmethod
    def from_file(cls, path: str | Path, **kwargs) -> ProxySwitcher:
        """Load proxies from a text file (see :func:`parse_proxies` for the format)."""
        return cls(parse_proxies(Path(path).read_text()), **kwargs)

    def __len__(self) -> int:
        return len(self.proxies)

    def __repr__(self) -> str:
        return f"ProxySwitcher({len(self.available)}/{len(self)} available, strategy={self.strategy!r})"

    @property
    def available(self) -> list[Proxy]:
        """Proxies not currently cooling down."""
        now = time.monotonic()
        return [p for p in self.proxies if p.available_at <= now]

    def next(self) -> Proxy:
        """Pick the next healthy proxy. Raises :class:`NoProxyAvailable` if all are benched."""
        now = time.monotonic()
        with self._lock:
            n = len(self.proxies)
            if self.strategy == "random":
                ready = self.available
                if ready:
                    return random.choice(ready)
            else:
                for i in range(n):
                    proxy = self.proxies[(self._cursor + i) % n]
                    if proxy.available_at <= now:
                        self._cursor = (self._cursor + i + 1) % n
                        return proxy
            wait = min(p.available_at for p in self.proxies) - now
        raise NoProxyAvailable(f"all {n} proxies are cooling down; next is ready in {wait:.1f}s")

    def mark_failed(self, proxy: Proxy) -> None:
        with self._lock:
            proxy.failures += 1
            backoff = self.cooldown * 2 ** min(proxy.failures - 1, 16)
            proxy.available_at = time.monotonic() + min(backoff, MAX_COOLDOWN)

    def mark_ok(self, proxy: Proxy) -> None:
        if not proxy.failures:  # lock-free fast path: healthy proxies are the common case
            return
        with self._lock:
            proxy.failures = 0
            proxy.available_at = 0.0

    def check(self, url: str = DEFAULT_CHECK_URL, workers: int = 32) -> list[Proxy]:
        """Probe the whole pool now: bench dead proxies, return live ones fastest first."""
        results = check_proxies(self.proxies, url=url, timeout=self.timeout, workers=workers)
        for proxy, latency in results:
            (self.mark_failed if latency is None else self.mark_ok)(proxy)
        return [p for p, _ in _alive(results)]

    def _session(self) -> requests.Session:
        # One Session per thread: connection pooling without sharing a Session across threads.
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
        return session

    def request(
        self,
        method: str,
        url: str,
        *,
        retries: int = 3,
        retry_statuses: Collection[int] = (407, 429),
        **kwargs,
    ) -> requests.Response:
        """Send a request through the pool, switching proxy on failure.

        Connection errors, timeouts and ``retry_statuses`` bench the proxy and retry on the next
        one, up to ``retries`` extra attempts. On the last attempt the error is raised (or the
        response returned). Note: a read timeout on a non-idempotent request (POST) is retried too.
        Other ``kwargs`` go to :meth:`requests.Session.request`.
        """
        kwargs.setdefault("timeout", self.timeout)
        session = self._session()
        for attempt in range(retries + 1):
            proxy = self.next()
            try:
                resp = session.request(method, url, proxies=proxy.mapping, **kwargs)
            except RETRYABLE:
                self.mark_failed(proxy)
                if attempt == retries:
                    raise
                continue
            if resp.status_code not in retry_statuses:
                self.mark_ok(proxy)
                return resp
            self.mark_failed(proxy)
            if attempt < retries:
                resp.close()
        return resp

    get = functools.partialmethod(request, "GET")
    post = functools.partialmethod(request, "POST")
