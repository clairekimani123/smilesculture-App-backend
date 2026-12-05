# backend/mpesa/daraja.py
import base64
import logging
from datetime import datetime

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

TOKEN_SAFETY_MARGIN = 60  # refresh a minute before Safaricom says it expires


def _base_url() -> str:
    return (
        "https://sandbox.safaricom.co.ke"
        if settings.MPESA_ENV == "sandbox"
        else "https://api.safaricom.co.ke"
    )


def get_access_token(force_refresh: bool = False) -> str:
    """Return a cached OAuth token; only call Safaricom when we don't have one."""
    cache_key = f"daraja-token:{settings.MPESA_ENV}"

    if not force_refresh:
        token = cache.get(cache_key)
        if token:
            return token

    r = requests.get(
        f"{_base_url()}/oauth/v1/generate",
        params={"grant_type": "client_credentials"},
        auth=(settings.MPESA_CONSUMER_KEY, settings.MPESA_CONSUMER_SECRET),
        timeout=10,
    )
    r.raise_for_status()
    data = r.json()

    token = data["access_token"]
    ttl = max(int(data.get("expires_in", 3599)) - TOKEN_SAFETY_MARGIN, 60)
    cache.set(cache_key, token, ttl)
    return token


def _password():
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    raw = f"{settings.MPESA_SHORTCODE}{settings.MPESA_PASSKEY}{ts}".encode()
    return base64.b64encode(raw).decode(), ts


def _post(path: str, payload: dict, timeout: int = 15) -> dict:
    """
    POST to Daraja with the cached token.
    - 401 (stale token): refresh once and retry.
    - 500 with an errorCode body (e.g. 500.001.1001 "being processed"): return
      the body so callers can read Safaricom's actual reason.
    """
    for attempt in (1, 2):
        headers = {
            "Authorization": f"Bearer {get_access_token(force_refresh=(attempt == 2))}"
        }
        r = requests.post(
            f"{_base_url()}{path}", json=payload, headers=headers, timeout=timeout
        )

        if r.status_code == 401 and attempt == 1:
            continue

        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code == 500 and "errorCode" in body:
                return body
            r.raise_for_status()

        return r.json()


def stk_push(phone: str, amount: int, account_ref: str, description: str) -> dict:
    """Initiate STK push. Returns Daraja's response dict (contains CheckoutRequestID)."""
    password, ts = _password()
    payload = {
        "BusinessShortCode": settings.MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": ts,
        "TransactionType": "CustomerPayBillOnline",   # CustomerBuyGoodsOnline for Till numbers
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": settings.MPESA_SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": settings.MPESA_CALLBACK_URL,
        "AccountReference": account_ref,
        "TransactionDesc": description,
    }
    return _post("/mpesa/stkpush/v1/processrequest", payload)


def query_status(checkout_request_id: str) -> dict:
    """Fallback: ask Daraja what happened to a push when the callback is late."""
    password, ts = _password()
    payload = {
        "BusinessShortCode": settings.MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": ts,
        "CheckoutRequestID": checkout_request_id,
    }
    return _post("/mpesa/stkpushquery/v1/query", payload)