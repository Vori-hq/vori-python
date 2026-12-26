"""Against a fake server on this computer: python -m unittest discover -s tests"""
import contextlib
import hashlib
import hmac
import json
import sys
import threading
import time
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vori  # noqa: E402

KEY = "gw_test_SECRETKEY"
SECRET = "whsec_SECRETSECRET"
CHOOSING = {"id": "pay_a", "status": "choosing", "chain": None, "asset": None, "address": None, "amount": None, "price": "25.00"}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, dict(self.headers), json.loads(body) if body else None))
        status, headers, answer = self.server.answers.pop(0)
        if status == "drop":
            return
        if status == "slow":
            time.sleep(0.6)
            return
        data = answer.encode() if isinstance(answer, str) else json.dumps(answer).encode()
        with contextlib.suppress(OSError):
            self.send_response(status)
            for name, value in {**headers, "Content-Length": len(data)}.items():
                self.send_header(name, str(value))
            self.end_headers()
            self.wfile.write(data)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class Requests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.seen, self.server.answers = [], []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patch = mock.patch("vori.time.sleep")
        self.sleep = patch.start()
        self.addCleanup(patch.stop)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.vori = vori.Vori(KEY, base_url=self.url)

    def answers(self, *answers):
        self.server.answers = [(a + ({}, {}))[:3] for a in answers]

    def keys(self):
        return [headers.get("Idempotency-Key") for _, _, headers, _ in self.server.seen]

    def waits(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def error(self, kind, call=None):
        with self.assertRaises(kind) as caught:
            (call or (lambda: self.vori.get_payment("pay_a")))()
        self.assertNotIn(KEY, repr(caught.exception) + str(caught.exception))
        return caught.exception

    def create(self, **kwargs):
        return self.vori.create_payment(price="25.00", currency="USD", **kwargs)

    def test_create_sends_only_what_was_given(self):
        self.answers((201, {}, CHOOSING))
        payment = self.vori.create_payment(price=Decimal("25.00"), currency="USD", reference="Zoë 1", idempotency_key="order-1")
        self.assertEqual(payment, CHOOSING)  # coin fields are None or missing while choosing
        method, path, headers, body = self.server.seen[0]
        self.assertEqual((method, path, body), ("POST", "/payments", {"price": "25.00", "currency": "USD", "reference": "Zoë 1"}))
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(headers["Idempotency-Key"], "order-1")
        self.assertEqual(headers["User-Agent"], f"vori-python/{vori.__version__}")

    def test_retries_repeat_the_same_key(self):
        self.answers((503, {"Retry-After": 5}, {"detail": {"error": "busy"}}), ("drop",), (200, {}, CHOOSING))
        self.create()
        self.assertEqual(len(set(self.keys())), 1)
        self.assertTrue(self.keys()[0])
        self.assertEqual(self.waits(), [5, 1.0])
        self.answers((201, {}, CHOOSING))
        self.create()
        self.assertNotEqual(self.keys()[0], self.keys()[-1])  # a new call is a new payment

    def test_no_answer(self):
        self.answers(("drop",), ("drop",), ("drop",))
        e = self.error(vori.NetworkError, self.create)
        self.assertEqual(self.keys(), [e.idempotency_key] * 3)

    def test_timeout(self):
        self.answers(("slow",))
        client = vori.Vori(KEY, base_url=self.url, timeout=0.2, retries=0)
        self.error(vori.NetworkError, lambda: client.get_payment("pay_a"))

    def test_rate_limit(self):
        limited = {"detail": {"error": "too many requests"}}
        self.answers((429, {"Retry-After": 3}, limited), (200, {}, CHOOSING))
        self.vori.get_payment("pay_a")
        self.assertEqual(self.waits(), [3])
        self.answers((429, {"Retry-After": 60}, limited))  # too long to hold up a server
        self.assertEqual(self.error(vori.RateLimitError).retry_after, 60)
        self.answers((429, {}, {"detail": {"error": "100 open test payments"}}))  # waiting won't help
        self.assertIsNone(self.error(vori.RateLimitError).retry_after)
        self.assertEqual(self.waits(), [3])

    def test_simulate_is_public_and_never_repeated(self):
        self.answers((503,))
        self.error(vori.ServerError, lambda: self.vori.simulate_payment("pay_a", "confirm"))
        method, path, headers, body = self.server.seen[0]
        self.assertEqual((method, path, body), ("POST", "/pay/pay_a/simulate", {"action": "confirm"}))
        self.assertNotIn("Authorization", headers)
        self.assertEqual(len(self.server.seen), 1)

    def test_redirects_are_not_followed(self):
        self.answers((302, {"Location": self.url + "/elsewhere"}))
        self.assertEqual(self.error(vori.ApiError).status, 302)
        self.assertEqual(len(self.server.seen), 1)

    def test_errors(self):
        for status, kind in vori.ERRORS.items():
            self.answers((status, {}, {"detail": {"error": "why"}}))
            e = self.error(kind)
            self.assertEqual((e.status, e.message), (status, "why"))
        self.answers((422, {}, {"detail": [{"loc": ["body", "price"], "msg": "Input should be a valid string"}]}))
        self.assertIn("price: Input should be", str(self.error(vori.InvalidRequestError)))
        self.answers(*[(502, {}, "<html>Bad gateway</html>")] * 3)
        self.assertEqual(self.error(vori.ServerError).status, 502)
        for body in ("<html>", "[]", "null"):  # base_url points at some other website
            self.answers((200, {}, body))
            self.error(vori.NetworkError)

    def test_lists_and_export(self):
        self.answers((200, {}, {"payments": [CHOOSING]}), (200, {}, "\ufeffcreated_at,id\r\n"), (200, {}, {"unit": "day"}))
        self.assertEqual(self.vori.list_payments(status="choosing", limit=5), [CHOOSING])
        self.assertEqual(self.vori.export_payments("2026-12-01", "2026-12-31"), "created_at,id\r\n")
        self.vori.payment_stats("2026-12-01", "2026-12-31", tz="Africa/Lagos")
        self.assertEqual([path for _, path, _, _ in self.server.seen], [
            "/payments?status=choosing&limit=5", "/payments/export?since=2026-12-01&until=2026-12-31",
            "/payments/stats?since=2026-12-01&until=2026-12-31&tz=Africa%2FLagos"])

    def test_bad_input_sends_nothing(self):
        for value in (25.0, 25, True):
            with self.assertRaises(TypeError):
                self.vori.create_payment(price=value, currency="USD")
        for key in ("", "x" * 101, "a\r\nX: 1", "a\n", "é"):
            with self.assertRaises(ValueError):
                self.create(idempotency_key=key)
        for payment_id in ("", "../accounts/me", "pay_a/../b", "pay_a\n", None):
            with self.assertRaises(ValueError):
                self.vori.get_payment(payment_id)
        for key in ("", None, "gws_session", "gw_a\r\nX: 1", "gw_a\n"):
            with self.assertRaises(ValueError):
                vori.Vori(key)
        for url in ("http://vorihq.com", "vorihq.com", "https://u:p@vorihq.com", "ftp://localhost", "http://localhost.evil.com", ""):
            with self.assertRaises(ValueError):
                vori.Vori(KEY, base_url=url)
        self.assertEqual(self.server.seen, [])
        self.assertNotIn(KEY, repr(self.vori))


class Webhooks(unittest.TestCase):
    body = json.dumps({"event": "payment.confirmed", "payment": {"id": "pay_a", "merchant_name": "Zoë"}}, ensure_ascii=False).encode()

    def sign(self, body=None, secret=SECRET, age=0):
        t = str(int(time.time()) - age)
        return f"t={t},v1=" + hmac.new(secret.encode(), t.encode() + b"." + (body or self.body), hashlib.sha256).hexdigest()

    def test_genuine(self):
        for body in (self.body, self.body.decode()):
            self.assertEqual(vori.parse_webhook(body, self.sign(), SECRET)["payment"]["merchant_name"], "Zoë")
        self.assertTrue(vori.verify_webhook(self.body, self.sign(age=290), SECRET))
        self.assertTrue(vori.verify_webhook(self.body, self.sign(age=900), SECRET, tolerance=1000))

    def test_refused(self):
        good = self.sign()
        bad = [(self.body + b" ", good), (self.body, self.sign(secret="whsec_other")), (self.body, self.sign(age=400)),
               (self.body, self.sign(age=-400)), (self.body, good.upper()), (self.body, good[:-1])]
        bad += [(self.body, h) for h in (None, "", "garbage", "t=1", "v1=a", "t=x,v1=y", "t=" + "9" * 5000 + ",v1=a",
                                         good.split(",")[0] + ",v1=é", good.split(",")[0])]
        for body, header in bad:
            self.assertFalse(vori.verify_webhook(body, header, SECRET), header)
            with self.assertRaises(vori.WebhookError):
                vori.parse_webhook(body, header, SECRET)
        for body in (b"not json", b"[]", b'{"event":"x"}', b'{"event":1,"payment":{}}'):  # signed, but no event
            with self.assertRaises(vori.WebhookError):
                vori.parse_webhook(body, self.sign(body), SECRET)

    def test_wrong_use(self):
        for secret in ("", None, "secret"):  # an unset setting must never mean "accept anything"
            with self.assertRaises(ValueError):
                vori.verify_webhook(self.body, self.sign(secret=secret or ""), secret)
        with self.assertRaises(TypeError):
            vori.verify_webhook(json.loads(self.body), self.sign(), SECRET)


if __name__ == "__main__":
    unittest.main()
