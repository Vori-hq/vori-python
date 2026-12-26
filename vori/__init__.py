"""VORI payments for Python servers: create and look up crypto payments, and check webhooks.

Standard library only. Docs: https://docs.vorihq.com
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, List, Optional, TypedDict, Union
from urllib.parse import urlencode, urlsplit

__version__ = "0.1.0"
__all__ = ["Vori", "verify_webhook", "parse_webhook", "ASSETS", "Payment", "Event", "VoriError", "NetworkError", "ApiError",
           "InvalidRequestError", "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError", "RateLimitError",
           "ServerError", "WebhookError"]

MAX_WAIT = 10  # seconds: a longer Retry-After is raised as RateLimitError instead of holding up your server


class VoriError(Exception):
    """Everything this package raises for a failed request or webhook."""
    idempotency_key: Optional[str] = None  # set by create_payment: use it again to repeat the same payment safely


class NetworkError(VoriError):
    """No complete answer. After create_payment, the payment may or may not exist."""


class ApiError(VoriError):
    """VORI answered with an error."""
    def __init__(self, status: int, message: str, retry_after: Optional[int] = None):
        super().__init__(f"{message} (HTTP {status})")
        self.status, self.message, self.retry_after = status, message, retry_after


class InvalidRequestError(ApiError):
    """400 or 422: a value isn't allowed."""


class AuthenticationError(ApiError):
    """401: the API key is wrong or was replaced."""


class ForbiddenError(ApiError):
    """403: this key can't do this, or the merchant is suspended."""


class NotFoundError(ApiError):
    """404: it doesn't exist, or this key can't see it."""


class ConflictError(ApiError):
    """409: for example, the idempotency key was used for a different payment."""


class RateLimitError(ApiError):
    """429: too many requests (see retry_after), or too many open payments (retry_after is None)."""


class ServerError(ApiError):
    """5xx: VORI is busy or has a problem."""


class WebhookError(VoriError):
    """The signature is wrong or too old, or the body isn't a VORI event. Answer 400 and do nothing."""


ERRORS = {400: InvalidRequestError, 401: AuthenticationError, 403: ForbiddenError, 404: NotFoundError, 409: ConflictError,
          422: InvalidRequestError, 429: RateLimitError}


class Transaction(TypedDict):
    hash: str
    url: str


class Payment(TypedDict, total=False):
    """A payment as VORI sends it. While its status is "choosing", the coin fields are None or missing: use .get()."""
    id: str
    status: str  # choosing, pending, confirming, confirmed or expired
    checkout_url: str
    chain: Optional[str]
    asset: Optional[str]
    address: Optional[str]  # None although chain is set: VORI blocked the address. Create a new payment.
    address_url: Optional[str]
    amount: Optional[str]
    amount_received: str
    amount_confirmed: str
    amount_over: str
    amount_short: str
    confirmations_required: int
    token_contract: Optional[str]
    transactions: List[Transaction]
    price: Optional[str]
    currency: Optional[str]
    rate: Optional[str]
    accept: List[str]  # only while choosing
    usd_value: Optional[str]
    reference: Optional[str]
    return_url: Optional[str]
    created_at: str
    expires_at: str
    confirmed_at: Optional[str]
    merchant_id: str
    merchant_name: Optional[str]
    test: bool


class Event(TypedDict):
    event: str
    payment: Payment


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect would send the API key to another address


class Vori:
    """A client for one merchant. Keep the API key on your server.

    timeout: seconds to wait for the network. retries: how often a failed request is repeated (0: never).
    """

    def __init__(self, api_key: str, *, base_url: str = "https://vorihq.com", timeout: float = 15, retries: int = 2):
        # The messages never contain the key.
        if not isinstance(api_key, str) or not re.fullmatch(r"gw_[A-Za-z0-9_-]+", api_key):
            raise ValueError('api_key must be a VORI API key: it starts with "gw_" and has no spaces')
        parts = urlsplit(base_url)
        local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
        if not parts.hostname or parts.username is not None or parts.query or parts.fragment or not (parts.scheme == "https" or local):
            raise ValueError("base_url must start with https:// (http:// only for localhost)")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._retries = retries
        self._opener = urllib.request.build_opener(_NoRedirect)

    def create_payment(self, *, price: Union[str, Decimal, None] = None, currency: Optional[str] = None,
                       accept: Optional[List[str]] = None, chain: Optional[str] = None, asset: Optional[str] = None,
                       amount: Union[str, Decimal, None] = None, reference: Optional[str] = None,
                       return_url: Optional[str] = None, idempotency_key: Optional[str] = None) -> Payment:
        """Create a payment: price + currency (the customer picks the coin), or chain + asset + amount.

        The same idempotency_key returns the same payment for 24 hours. Without one, a random key makes this
        call's own retries safe, but calling create_payment again makes a second payment."""
        body = {"price": _amount("price", price), "currency": currency, "accept": accept, "chain": chain, "asset": asset,
                "amount": _amount("amount", amount), "reference": reference, "return_url": return_url}
        key = str(uuid.uuid4()) if idempotency_key is None else idempotency_key
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]([ -~]{0,98}[!-~])?", key):
            raise ValueError("idempotency_key must be 1 to 100 plain characters (letters, digits, punctuation)")
        try:
            return self._json("POST", "/payments", {k: v for k, v in body.items() if v is not None}, key)
        except VoriError as e:
            e.idempotency_key = key
            raise

    def get_payment(self, payment_id: str) -> Payment:
        return self._json("GET", f"/payments/{_id(payment_id)}")

    def list_payments(self, *, status: Optional[str] = None, limit: int = 50) -> List[Payment]:
        """The newest payments first, 100 at most. For older ones use export_payments."""
        return self._json("GET", "/payments" + _query(status=status, limit=limit))["payments"]

    def export_payments(self, since: Union[str, date], until: Union[str, date], *, status: Optional[str] = None) -> str:
        """Payments created between two dates (UTC, both included) as CSV text, oldest first."""
        return self._request("GET", "/payments/export" + _query(since=since, until=until, status=status)).decode("utf-8-sig")

    def payment_stats(self, since: Union[str, date], until: Union[str, date], *, tz: str = "UTC") -> dict:
        """Confirmed live payments between two dates in US dollars. Needs a live key."""
        return self._json("GET", "/payments/stats" + _query(since=since, until=until, tz=tz))

    def simulate_payment(self, payment_id: str, action: str) -> dict:
        """Test payments only: "pay", "confirm" or "expire". Returns what the checkout page shows. Never retried."""
        return self._json("POST", f"/pay/{_id(payment_id)}/simulate", {"action": action})

    def _json(self, *args) -> Any:
        try:
            data = json.loads(self._request(*args))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise NetworkError("the answer wasn't from the VORI API: check base_url")
        return data

    def _request(self, method: str, path: str, body: Optional[dict] = None, idempotency_key: Optional[str] = None) -> bytes:
        headers = {"User-Agent": f"vori-python/{__version__}", "Accept": "application/json"}
        if path.startswith("/payments"):  # /pay/... is public and gets no key
            headers["Authorization"] = f"Bearer {self._api_key}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = None if body is None else json.dumps(body).encode()
        # A POST without an idempotency key could do its work twice, so it's never repeated.
        retries = self._retries if method == "GET" or idempotency_key else 0
        for attempt in range(retries + 1):
            wait: Optional[float] = 0.5 * 2 ** attempt
            request = urllib.request.Request(self._base_url + path, data=data, headers=headers, method=method)
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as e:
                error: VoriError = _api_error(e)
                if e.code == 429 or error.retry_after:
                    wait = error.retry_after  # None (too many open payments): waiting a moment won't help
                elif e.code < 500:
                    wait = None
            except (OSError, http.client.HTTPException) as e:
                error = NetworkError(f"no answer from VORI: {getattr(e, 'reason', None) or e or type(e).__name__}")
            if attempt == retries or wait is None or wait > MAX_WAIT:
                raise error from None
            time.sleep(wait)
        raise AssertionError("unreachable")


def _api_error(e: urllib.error.HTTPError) -> ApiError:
    try:
        detail = json.loads(e.read())["detail"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        detail = None  # a proxy's error page, for example
    message = f"VORI answered with status {e.code}"
    if isinstance(detail, dict) and isinstance(detail.get("error"), str):
        message = detail["error"]
    elif isinstance(detail, list):  # 422: one entry per field
        message = "; ".join(f"{d['loc'][-1]}: {d['msg']}" for d in detail if isinstance(d, dict) and d.get("loc") and "msg" in d) or message
    after = e.headers.get("Retry-After") or ""
    kind = ERRORS.get(e.code, ServerError if e.code >= 500 else ApiError)
    return kind(e.code, message, int(after) if re.fullmatch(r"[0-9]{1,6}", after) else None)


def _amount(name: str, value: Any) -> Optional[str]:
    if isinstance(value, Decimal):
        return format(value, "f")
    if value is not None and not isinstance(value, str):
        raise TypeError(f'{name} must be a string like "25.00" or a Decimal, not {type(value).__name__}: floats lose digits')
    return value


def _id(payment_id: str) -> str:
    if not isinstance(payment_id, str) or not re.fullmatch(r"pay_[A-Za-z0-9_-]+", payment_id):
        raise ValueError('payment_id must be a VORI payment ID: it starts with "pay_"')
    return payment_id


def _query(**params: Any) -> str:
    return "?" + urlencode({k: str(v) for k, v in params.items() if v is not None})


def verify_webhook(raw_body: Union[bytes, str], signature: Optional[str], secret: str, tolerance: int = 300) -> bool:
    """True if the Gateway-Signature header is valid and at most `tolerance` seconds old.

    raw_body: the request body exactly as it arrived, not parsed JSON turned back into text."""
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        raise ValueError('secret must be your webhook signing secret: it starts with "whsec_"')
    if isinstance(raw_body, str):
        raw_body = raw_body.encode()
    if not isinstance(raw_body, (bytes, bytearray)):
        raise TypeError("raw_body must be the request body as bytes, not parsed JSON")
    fields = dict(part.strip().split("=", 1) for part in (signature or "").split(",") if "=" in part)
    timestamp = fields.get("t", "")
    if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(time.time() - int(timestamp)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), fields.get("v1", "").encode("utf-8", "replace"))


def parse_webhook(raw_body: Union[bytes, str], signature: Optional[str], secret: str, tolerance: int = 300) -> Event:
    """Check the signature, then return {"event": "payment.confirmed", "payment": {...}}. Raises WebhookError if it's not genuine."""
    if not verify_webhook(raw_body, signature, secret, tolerance):
        raise WebhookError("the webhook signature is wrong or too old")
    try:
        event = json.loads(raw_body)
    except ValueError:
        event = None
    if not isinstance(event, dict) or not isinstance(event.get("event"), str) or not isinstance(event.get("payment"), dict):
        raise WebhookError("the webhook body isn't a VORI event")
    return event  # type: ignore[return-value]


def _coin(chain, asset, decimals, confirmations, contract=None, test=False):
    return {"chain": chain, "asset": asset, "decimals": decimals, "confirmations": confirmations, "contract": contract, "test": test}


# Every coin VORI supports. What one merchant can take depends on their wallet; VORI refuses the rest with a clear message.
ASSETS = [
    _coin("BTC", "BTC", 8, 2),
    _coin("LTC", "LTC", 8, 6),
    _coin("DOGE", "DOGE", 8, 6),
    _coin("ETH", "ETH", 18, 12),
    _coin("ETH", "USDT", 6, 12, "0xdAC17F958D2ee523a2206206994597C13D831ec7"),
    _coin("ETH", "USDC", 6, 12, "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"),
    _coin("BSC", "BNB", 18, 15),
    _coin("BSC", "USDT", 18, 15, "0x55d398326f99059fF775485246999027B3197955"),
    _coin("BSC", "USDC", 18, 15, "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d"),
    _coin("TRX", "TRX", 6, 20),
    _coin("TRX", "USDT", 6, 20, "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"),
    _coin("SOL", "SOL", 9, 1),
    _coin("SOL", "USDT", 6, 1, "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"),
    _coin("SOL", "USDC", 6, 1, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),
    _coin("SEPOLIA", "ETH", 18, 3, None, True),
    _coin("SEPOLIA", "USDT", 6, 3, "0xaA8E23Fb1079EA71e0a56F48a2aA51851D8433D0", True),
    _coin("SEPOLIA", "USDC", 6, 3, "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", True),
    _coin("NILE", "TRX", 6, 20, None, True),
    _coin("NILE", "USDT", 6, 20, "TXYZopYRdj2D9XRtbG411XZZ3kM5VkAeBf", True),
    _coin("SOLDEV", "SOL", 9, 1, None, True),
    _coin("SOLDEV", "USDC", 6, 1, "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU", True),
]
