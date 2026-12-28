# VORI for Python

Take crypto payments on your Python site with [VORI](https://vorihq.com). The coins go straight to your own wallet: VORI never holds your keys or your money. This package creates payments, looks them up and checks webhooks. It can't move money.

Python 3.9 or newer. No other packages.

## Install

```bash
pip install https://github.com/Vori-hq/vori-python/archive/refs/tags/v0.1.0.zip
```

Install it only from this repository. VORI isn't on PyPI yet, so a package called `vori` there isn't ours.

## Create a payment

Get a test key in your VORI wallet first: open your shop in the **Merchants** tab, then **Merchant settings**, **API keys** and **New test key**. Keep keys on your server, never in a web page or in git.

```python
import os
from vori import Vori

vori = Vori(os.environ["GATEWAY_API_KEY"])

payment = vori.create_payment(
    price="25.00", currency="USD",       # the customer picks the coin
    reference="order-1042",              # your order number, no personal details
    idempotency_key="order-1042",
)
print(payment["id"], payment["checkout_url"])
```

Save the payment's `id` with your order before you send the customer to `checkout_url`.

The idempotency key stops a double click from creating two payments: the same key returns the same payment for 24 hours, even if it has expired. Use a new key when the customer starts again, such as `order-1042-2`. If you leave it out, a retry inside the package is still safe, but calling `create_payment` again makes a second payment.

To set the coin and amount yourself, send `chain`, `asset` and `amount` in place of `price` and `currency`:

```python
vori.create_payment(chain="TRX", asset="USDT", amount="12.50", reference="order-1042")
```

These are the coins you can send. A live key takes real coins only, and a test key takes test coins only.

| Network | `chain` | `asset` |
|---|---|---|
| Bitcoin | `BTC` | `BTC` |
| Litecoin | `LTC` | `LTC` |
| Dogecoin | `DOGE` | `DOGE` |
| Ethereum | `ETH` | `ETH`, `USDT`, `USDC` |
| BNB Smart Chain | `BSC` | `BNB`, `USDT`, `USDC` |
| Tron | `TRX` | `TRX`, `USDT` |
| Solana | `SOL` | `SOL`, `USDT`, `USDC` |
| Test: Ethereum Sepolia | `SEPOLIA` | `ETH`, `USDT`, `USDC` |
| Test: Tron Nile | `NILE` | `TRX`, `USDT` |
| Test: Solana devnet | `SOLDEV` | `SOL`, `USDC` |

Your shop can take the coins its wallet is set up for. VORI refuses the others with a message that says why. In code, the same list is `vori.ASSETS`, from `import vori`.

Prices and amounts are always strings, because numbers with decimals can lose digits. `Decimal` works too.

## Handle the webhook

VORI calls your server when a payment changes. Set the address and copy the signing secret in **Merchant settings**, then **Webhooks**.

```python
import os
from flask import Flask, request
from vori import WebhookError, parse_webhook

app = Flask(__name__)

@app.post("/hooks/vori")
def vori_webhook():
    try:
        # The raw body: request.get_json() would change it, and the signature wouldn't match.
        event = parse_webhook(request.get_data(), request.headers.get("Gateway-Signature"), os.environ["GATEWAY_WEBHOOK_SECRET"])
    except WebhookError:
        return "", 400
    payment = event["payment"]
    if event["event"] == "payment.confirmed" and not payment["test"]:
        # Find the order you saved payment["id"] with. Check that payment["price"] and payment["currency"]
        # match it, then mark it as paid once.
        ...
    return "", 200
```

- Deliver only on `payment.confirmed`, never because the customer came back to your shop.
- The same message can arrive twice. Mark the order as paid only if it isn't yet, in one database transaction.
- VORI writes prices with two decimals: `"25"` comes back as `"25.00"`.
- Anyone with the checkout link can mark a *test* payment as paid, so your real shop must ignore payments where `test` is true.

## Other requests

```python
vori.get_payment("pay_...")
vori.list_payments(status="confirmed", limit=20)
csv_text = vori.export_payments("2026-12-01", "2026-12-31", status="confirmed")
vori.payment_stats("2026-12-01", "2026-12-31", tz="Africa/Lagos")
```

The API lists the newest 100 payments at most. For older ones, use the export: its text starts with the column names, and cells that could run as a formula in a spreadsheet start with an apostrophe.

`payment_stats` needs a live key. A test key gets `ForbiddenError`.

## Read a payment

You get the payment exactly as VORI sends it. [See every field](https://docs.vorihq.com/api-reference/payments#the-payment-object).

- While the customer picks a coin, `status` is `choosing`, `chain`, `asset`, `address` and `amount` are `None`, and fields such as `amount_received` are missing. Read those with `payment.get("amount_received")`.
- If `chain` is set but `address` is `None`, VORI blocked the address as a safety measure. Don't take that payment: create a new one with a new idempotency key.
- VORI can add new fields, statuses and events. Ignore any you don't know.

## Errors

| Error | When |
|---|---|
| `InvalidRequestError` | `400` or `422`: a value isn't allowed. The message says which. |
| `AuthenticationError` | `401`: the key is wrong or was replaced |
| `ForbiddenError` | `403`: this key can't do this, or the merchant is suspended |
| `NotFoundError` | `404`: it doesn't exist, or this key can't see it |
| `ConflictError` | `409`: the idempotency key was used for a different payment, or a test payment is past this step |
| `RateLimitError` | `429`: too many requests, or too many open payments |
| `ServerError` | `5xx`: VORI is busy or has a problem |
| `NetworkError` | No answer. The payment may or may not exist. |
| `WebhookError` | The signature is wrong or too old. Answer `400`. |

All of them are a `VoriError`. Answers from VORI are also an `ApiError`, with `status`, `message` and `retry_after` (seconds, or `None`). After a failed `create_payment`, `error.idempotency_key` holds the key that was used: send it again to get the same payment, not a second one.

A mistake in your code, such as a float as a price, raises `TypeError` or `ValueError` before anything is sent.

By default a request waits 15 seconds for the network, and is repeated up to 2 times after no answer, a `5xx`, or a `429` that asks for 10 seconds or less. Creating a payment repeats with the same idempotency key, so it can't create two. Change this with `Vori(key, timeout=30, retries=0)`.

## Test it

A test key uses test coins that are worth nothing. You can move a test payment along yourself:

```python
vori.simulate_payment(payment["id"], "confirm")  # or "pay", or "expire"; the payment needs a coin first
```

Your webhook then gets a real, signed message. [See the go-live checklist](https://docs.vorihq.com/guides/sandbox#go-live).

To run this package's own tests: `python -m unittest discover -s tests`

## Licence

MIT. See [LICENSE](LICENSE).
