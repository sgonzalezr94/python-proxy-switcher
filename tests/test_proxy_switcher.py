import io
import json
import socket
import threading
import unittest
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests

from proxy_switcher import NoProxyAvailable, Proxy, ProxySwitcher, check_proxies, parse_proxies
from proxy_switcher.__main__ import main


class FakeProxy(BaseHTTPRequestHandler):
    """Answers every proxied plain-HTTP request itself; '/429' in the URL returns 429."""

    def do_GET(self):
        status = 429 if self.path.endswith("/429") else 200
        body = self.server.server_address[1].to_bytes(2, "big")  # which proxy answered
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def dead_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProxySwitcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProxy)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.good = f"127.0.0.1:{cls.server.server_address[1]}"
        cls.dead = f"127.0.0.1:{dead_port()}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_parse(self):
        proxies = parse_proxies("# list\n1.2.3.4:80, socks5://u:p@h:1080\n  h2:3128 # trailing\n")
        self.assertEqual(
            [p.url for p in proxies],
            ["http://1.2.3.4:80", "socks5://u:p@h:1080", "http://h2:3128"],
        )
        self.assertEqual(str(proxies[1]), "socks5://u:***@h:1080")
        for bad in ["1.2.3.4", "ftp://h:21", "h:99999", "h:port", "://:80"]:
            with self.assertRaises(ValueError, msg=bad):
                Proxy.parse(bad)
        with self.assertRaises(ValueError):
            ProxySwitcher([])

    def test_round_robin_skips_benched_and_backs_off(self):
        switcher = ProxySwitcher(["a:1", "b:2", "c:3", "a:1"], cooldown=100)
        self.assertEqual(len(switcher), 3)
        a, b, c = switcher.proxies
        self.assertEqual([switcher.next() for _ in range(4)], [a, b, c, a])
        switcher.mark_failed(b)
        self.assertEqual([switcher.next() for _ in range(3)], [c, a, c])
        first = b.available_at
        switcher.mark_failed(b)
        self.assertGreater(b.available_at - first, 90)  # doubled
        switcher.mark_failed(a)
        switcher.mark_failed(c)
        with self.assertRaises(NoProxyAvailable):
            switcher.next()
        switcher.mark_ok(b)
        self.assertIs(switcher.next(), b)

    def test_thread_safe_even_rotation(self):
        switcher = ProxySwitcher([f"h{i}:1" for i in range(4)])
        counts = Counter()
        lock = threading.Lock()

        def worker():
            picked = Counter(switcher.next().url for _ in range(1000))
            with lock:
                counts.update(picked)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(set(counts.values()), {2000})

    def test_request_rotates_past_dead_proxy(self):
        switcher = ProxySwitcher([self.dead, self.good], timeout=2)
        resp = switcher.get("http://example.test/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(int.from_bytes(resp.content, "big"), self.server.server_address[1])
        dead, good = switcher.proxies
        self.assertEqual((dead.failures, good.failures), (1, 0))
        self.assertEqual(switcher.available, [good])

    def test_request_raises_after_retries(self):
        switcher = ProxySwitcher([self.dead], cooldown=0, timeout=2)
        with self.assertRaises(requests.ConnectionError):
            switcher.get("http://example.test/", retries=2)
        self.assertEqual(switcher.proxies[0].failures, 3)

    def test_retry_status_benches_proxy_and_returns_last_response(self):
        switcher = ProxySwitcher([self.good], cooldown=0, timeout=2)
        resp = switcher.get("http://example.test/429", retries=1)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(switcher.proxies[0].failures, 2)

    def test_check(self):
        results = check_proxies([self.dead, self.good], url="http://example.test/", timeout=2)
        self.assertIsNone(results[0][1])
        self.assertIsInstance(results[1][1], float)

        switcher = ProxySwitcher([self.dead, self.good], timeout=2)
        self.assertEqual([p.url for p in switcher.check(url="http://example.test/")], [f"http://{self.good}"])
        self.assertEqual(len(switcher.available), 1)

    def test_cli(self):
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(f"{self.dead}\n{self.good}\n")
        with mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            code = main(["-", "--url", "http://example.test/", "--timeout", "2"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), f"http://{self.good}\n")
        self.assertIn("1/2 proxies working", err.getvalue())
        self.assertNotIn("checked", err.getvalue())  # no progress when stderr is not a TTY

    def test_cli_json_and_progress(self):
        out, err = io.StringIO(), io.StringIO()
        err.isatty = lambda: True
        stdin = io.StringIO(f"{self.dead}\n{self.good}\n")
        with mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            code = main(["-", "--url", "http://example.test/", "--timeout", "2", "--json"])
        self.assertEqual(code, 0)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["proxy"] for r in rows], [f"http://{self.good}", f"http://{self.dead}"])
        self.assertIsInstance(rows[0]["latency_ms"], int)
        self.assertIsNone(rows[1]["latency_ms"])
        self.assertIn("checked 2/2, 1 working", err.getvalue())


if __name__ == "__main__":
    unittest.main()
