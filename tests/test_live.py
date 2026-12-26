"""Against a running VORI API. Skipped unless VORI_TEST_URL and the keys are set (the VORI repository's sdks/test_all.py does that)."""
import json
import os
import sys
import unittest
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vori  # noqa: E402

URL = os.getenv("VORI_TEST_URL")


@unittest.skipUnless(URL, "VORI_TEST_URL is not set")
class Live(unittest.TestCase):
    def setUp(self):
        self.vori = vori.Vori(os.environ["VORI_TEST_KEY"], base_url=URL)
        self.live = vori.Vori(os.environ["VORI_TEST_LIVE_KEY"], base_url=URL, retries=0)
        now = datetime.now(timezone.utc).date()
        self.days = (now - timedelta(days=1), now + timedelta(days=1))

    def shop(self, path, payment):
        with urllib.request.urlopen(f"{os.environ['VORI_TEST_SHOP']}/{path}?id={payment['id']}", timeout=30) as r:
            return json.load(r)

    def fixed(self, **more):
        return self.vori.create_payment(chain="SEPOLIA", asset="USDC", amount="12.50", **more)

    def test_price_order(self):
        key = f"order-{uuid.uuid4()}"
        payment = self.vori.create_payment(price="25", currency="USD", reference="order-1042", return_url="https://shop.example/1042", idempotency_key=key)
        self.assertEqual((payment["status"], payment["price"], payment["address"], payment["test"]), ("choosing", "25.00", None, True))
        self.assertIn("SEPOLIA/USDC", payment["accept"])
        self.assertEqual(payment["checkout_url"], f"{URL}/pay/{payment['id']}")
        again = self.vori.create_payment(price="25", currency="USD", reference="order-1042", return_url="https://shop.example/1042", idempotency_key=key)
        self.assertEqual(again, payment)
        with self.assertRaises(vori.ConflictError):
            self.vori.create_payment(price="26", currency="USD", idempotency_key=key)
        self.assertEqual(self.vori.get_payment(payment["id"]), payment)
        self.assertIn(payment, self.vori.list_payments(status="choosing"))

    def test_paid_with_webhook(self):
        payment = self.fixed(reference="=order Zoë")
        self.assertEqual((payment["status"], payment["amount"], payment["amount_received"]), ("pending", "12.5", "0"))
        self.assertTrue(payment["address"].startswith("0x"))
        self.assertEqual(self.vori.simulate_payment(payment["id"], "confirm")["status"], "confirmed")
        sent = self.shop("webhook", payment)
        event = vori.parse_webhook(sent["body"], sent["signature"], os.environ["VORI_TEST_WEBHOOK_SECRET"])
        self.assertEqual(event, {"event": "payment.confirmed", "payment": self.vori.get_payment(payment["id"])})
        self.assertFalse(vori.verify_webhook(sent["body"].replace("12.5", "99.5"), sent["signature"], os.environ["VORI_TEST_WEBHOOK_SECRET"]))
        csv = self.vori.export_payments(*self.days, status="confirmed")
        self.assertTrue(csv.startswith("created_at,confirmed_at,id,"))
        self.assertIn(f"{payment['id']},'=order Zoë,confirmed", csv)
        with self.assertRaises(vori.ConflictError):
            self.vori.simulate_payment(payment["id"], "pay")

    def test_blocked_address(self):
        payment = self.fixed()
        self.shop("tamper", payment)
        payment = self.vori.get_payment(payment["id"])
        self.assertEqual((payment["chain"], payment["address"], payment["address_url"]), ("SEPOLIA", None, None))

    def test_errors(self):
        for kind, call in (
                (vori.AuthenticationError, vori.Vori("gw_wrong", base_url=URL).list_payments),
                (vori.ForbiddenError, lambda: self.vori.payment_stats(*self.days)),
                (vori.NotFoundError, lambda: self.vori.get_payment("pay_missing")),
                (vori.InvalidRequestError, lambda: self.vori.create_payment(chain="BTC", asset="BTC", amount="1")),
                (vori.InvalidRequestError, lambda: self.vori.create_payment(price="25.001", currency="USD")),
                (vori.InvalidRequestError, lambda: self.vori.list_payments(limit="many"))):
            with self.assertRaises(kind):
                call()

    def test_stats_until_the_rate_limit(self):
        stats = self.live.payment_stats(*self.days, tz="Africa/Lagos")
        self.assertEqual((stats["unit"], stats["total_usd"], len(stats["buckets"])), ("day", "0.00", 3))
        with self.assertRaises(vori.RateLimitError) as caught:
            for _ in range(130):  # two windows' worth, in case one ends meanwhile
                self.live.payment_stats(*self.days)
        self.assertTrue(1 <= caught.exception.retry_after <= 60)


if __name__ == "__main__":
    unittest.main()
