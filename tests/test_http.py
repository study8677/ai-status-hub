"""HTTP integration tests stay on an explicit loopback origin."""

import http.client
import io
import os
import socket
import ssl
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import monitor


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        # BaseHTTPRequestHandler normalizes leading slashes in self.path.
        self.server.requests.append((self.requestline.split()[1], self.headers["Accept"]))
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", self.server.destination)
            self.end_headers()
            return
        if self.path == "/missing":
            self.send_error(404)
            return
        self.send_response(200)
        if self.path == "/truncated":
            self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"12345")


class LoopbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError as exc:
            raise unittest.SkipTest("loopback sockets are disabled") from exc
        cls.addClassCleanup(cls.server.server_close)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        thread = threading.Thread(target=cls.server.serve_forever, args=(0.01,))
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.server.requests = []

    def test_origin_form_preserves_leading_slashes_and_query(self):
        target = "//double/path?x=1&y=%2F"
        monitor.http_get(self.url + target + "#fragment")
        self.assertEqual(self.server.requests, [(target, "*/*")])

    def test_connects_directly_with_invalid_environment_proxies(self):
        proxies = dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"), "http://127.0.0.1:1")
        # Clear inherited no_proxy and lowercase overrides for this request.
        with mock.patch.dict(os.environ, proxies, clear=True):
            self.assertEqual(monitor.http_get(self.url + "/direct"), b"12345")
        self.assertEqual(self.server.requests, [("/direct", "*/*")])

    def test_redirect_preserves_query_and_json_accept_at_size_limit(self):
        self.server.destination = "/feed?q=1#fragment"
        with mock.patch.object(monitor, "MAX_RESPONSE_BYTES", 5):
            self.assertEqual(monitor.http_get(self.url + "/redirect", accept_json=True), b"12345")
        self.assertEqual([r[0] for r in self.server.requests], ["/redirect", "/feed?q=1"])
        self.assertIn("application/json", self.server.requests[-1][1])

    def test_response_limit_and_truncated_body(self):
        with mock.patch.object(monitor, "MAX_RESPONSE_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "max size"):
                monitor.fetch_with_retry(self.url)
        self.assertEqual(len(self.server.requests), 1)
        with self.assertRaises(http.client.IncompleteRead):
            monitor.http_get(self.url + "/truncated")

    def test_redirect_scheme_and_hop_limits(self):
        for target in ("file:///invalid", "ftp://example.invalid/", "data:,x", "", "/redirect"):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "redirect"):
                self.server.destination = target
                monitor.http_get(self.url + "/redirect")
        self.assertEqual(len(self.server.requests), 4 + monitor.MAX_REDIRECTS + 1)

    def test_redirect_cannot_change_loopback_port(self):
        self.server.destination = "http://127.0.0.1:1/other"
        with self.assertRaisesRegex(ValueError, "non-public"):
            monitor.http_get(self.url + "/redirect")
        self.assertEqual(len(self.server.requests), 1)

    def test_http_404_preserved_without_retry(self):
        with mock.patch("monitor.time.sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                monitor.fetch_with_retry(self.url + "/missing")
        self.assertEqual(caught.exception.code, 404)
        self.assertTrue(caught.exception.closed)
        sleep.assert_not_called()
        self.assertEqual(len(self.server.requests), 1)


class FetchTests(unittest.TestCase):
    def test_reject_non_http_and_malformed_urls_before_connect(self):
        with mock.patch("monitor.socket.getaddrinfo") as resolve:
            for url in ("file:///invalid", "data:,test", "ftp://example.org", "https://",
                        "https://a:65536", "https://[invalid", "https://a:b@host",
                        "https://a%2fb", "http://a b", "//host", "http://a\rb", None):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    monitor.http_get(url)
            resolve.assert_not_called()

    def test_resolved_addresses_checked_before_connection(self):
        for addr in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "ff02::1", "0.0.0.0"):
            with (
                self.subTest(addr=addr),
                mock.patch("monitor.socket.getaddrinfo", return_value=[(0, ("8.8.8.8", 80)), (0, (addr, 80))]),
                mock.patch("monitor.socket.create_connection") as connect,
            ):
                with self.assertRaisesRegex(ValueError, "non-public"):
                    monitor.http_get("http://example.org")
                connect.assert_not_called()

    def test_checked_addresses_used_directly_with_fallback(self):
        addresses = [(0, ("8.8.8.8", 443)), (0, ("1.1.1.1", 443))]
        with (
            mock.patch("monitor.socket.getaddrinfo", return_value=addresses) as resolve,
            mock.patch("monitor.socket.create_connection", side_effect=[TimeoutError(), "connected"]) as connect,
        ):
            self.assertEqual(monitor._public_connection(("example.org", 443), 2, None), "connected")
            resolve.assert_called_once_with("example.org", 443, type=socket.SOCK_STREAM)
            self.assertEqual(connect.call_args_list, [mock.call(addr, 2, None) for _, addr in addresses])

    def test_ipv6_literal_preserves_address_and_default_port(self):
        with mock.patch("monitor._public_connection", side_effect=TimeoutError) as connect:
            with self.assertRaises(TimeoutError):
                monitor.http_get("http://[2606:4700:4700::1111]/")
            self.assertEqual(connect.call_args.args[0], ("2606:4700:4700::1111", 80))

    def test_public_redirect_to_loopback_is_blocked_before_connecting(self):
        with (
            mock.patch("monitor.http.client.HTTPConnection.getresponse") as response,
            mock.patch("monitor.socket.getaddrinfo", side_effect=[
                [(0, ("8.8.8.8", 80))], [(0, ("127.0.0.1", 80))]
            ]),
            mock.patch("monitor.socket.create_connection") as connect,
        ):
            redirect = response.return_value.__enter__.return_value
            redirect.status = 302
            redirect.getheader.return_value = "http://127.0.0.1/"
            with self.assertRaisesRegex(ValueError, "non-public"):
                monitor.http_get("http://example.org/")
            connect.assert_called_once_with(("8.8.8.8", 80), 25, None)

    def test_https_downgrade_closes_without_reading_redirect_body(self):
        with mock.patch("monitor.http.client.HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value.__enter__.return_value
            response.status = 307
            response.getheader.return_value = "http://example.org/feed"
            with self.assertRaisesRegex(ValueError, "unsafe redirect"):
                monitor.http_get("https://example.org/")
            response.read.assert_not_called()
            connection.return_value.getresponse.return_value.__exit__.assert_called_once()
            connection.return_value.close.assert_called_once()

    def test_certificate_errors_never_disable_verification(self):
        for url in ("https://service.amazonaws.com", "https://example.org/?ref=amazonaws.com"):
            with self.subTest(url=url), mock.patch("monitor.http.client.HTTPSConnection") as connection:
                connection.return_value.request.side_effect = ssl.SSLCertVerificationError("invalid")
                with self.assertRaises(RuntimeError) as caught:
                    monitor.fetch_with_retry(url)
                self.assertIsInstance(caught.exception.__cause__, ssl.SSLCertVerificationError)
                connection.assert_called_once()
                context = connection.call_args.kwargs["context"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
                connection.return_value.close.assert_called_once()

    def test_retryable_http_errors_close_and_bound_delays(self):
        now = datetime(2026, 6, 19, tzinfo=timezone.utc)
        for code, header, seconds in (
            (408, None, 1), (429, "999", 30), (503, "Fri, 19 Jun 2026 00:00:03 GMT", 3),
            (500, "invalid", 1), (429, " \t5 \t", 5),
        ):
            body = io.BytesIO()
            error = urllib.error.HTTPError("url", code, "busy", {"Retry-After": header}, body)
            with (
                self.subTest(code=code),
                mock.patch("monitor.http_get", side_effect=[error, b"ok"]),
                mock.patch("monitor.random.uniform", return_value=0),
                mock.patch("monitor.utcnow", return_value=now),
                mock.patch("monitor.time.sleep") as sleep,
            ):
                self.assertEqual(monitor.fetch_with_retry("url", retries=2), b"ok")
                self.assertTrue(body.closed)
                sleep.assert_called_once_with(seconds)

    def test_blocked_fetches_fail_without_backoff(self):
        for reason in ("non-public fetch address", "unsafe redirect"):
            error = ValueError(reason)
            with (
                self.subTest(reason=reason),
                mock.patch("monitor.http_get", side_effect=error) as get,
                mock.patch("monitor.time.sleep") as sleep,
            ):
                with self.assertRaises(ValueError) as caught:
                    monitor.fetch_with_retry("https://example.org/", retries=3)
                self.assertIs(caught.exception, error)
                get.assert_called_once()
                sleep.assert_not_called()

    def test_message_less_timeout_has_a_readable_diagnostic(self):
        error = TimeoutError()
        with mock.patch("monitor.http_get", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "TimeoutError") as caught:
                monitor.fetch_with_retry("https://example.org/", retries=1)
        self.assertIs(caught.exception.__cause__, error)

    def test_timeout_retries_forward_options_and_chain_last_failure(self):
        with (
            mock.patch("monitor.socket.getaddrinfo", return_value=[(0, ("8.8.8.8", 80))]),
            mock.patch("monitor.socket.create_connection", side_effect=TimeoutError("slow")) as connect,
            mock.patch("monitor.random.uniform", return_value=0),
            mock.patch("monitor.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, "attempt 3: TimeoutError: slow") as caught:
                monitor.fetch_with_retry("http://example.org", timeout=4, retries=3)
            self.assertIsInstance(caught.exception.__cause__, TimeoutError)
            self.assertEqual(connect.call_args_list, [mock.call(("8.8.8.8", 80), 4, None)] * 3)
            self.assertEqual(sleep.call_args_list, [mock.call(1), mock.call(2)])
