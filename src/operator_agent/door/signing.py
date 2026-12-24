"""Standard Webhooks signatures, as Sim Hours signs requests to an HTTPS endpoint.

The signature is an HMAC-SHA256 over ``<id>.<timestamp>.<body>`` with the
endpoint's ``whsec_`` secret. A request is refused when the signature does not
match or its timestamp is more than five minutes from now, which stops both a
forged call and an old call being played back.

Acting twice on one ``webhook-id`` is prevented one level up: every tool that
changes anything answers a repeat from its saved first answer.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

SECRET_PREFIX = "whsec_"
TOLERANCE_S = 5 * 60
MAX_BODY_BYTES = 1024 * 1024


class BadSignature(Exception):
    """Why a request was refused. The text is safe to send back."""


def _key(secret: str) -> bytes:
    try:
        return base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("the webhook secret is not valid base64 after whsec_") from error


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    signed = f"{message_id}.{timestamp}.".encode() + body
    digest = hmac.new(_key(secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def verify(
    secret: str,
    headers: dict[str, str],
    body: bytes,
    *,
    now: Callable[[], float] = time.time,
) -> None:
    message_id = headers.get("webhook-id")
    stamp = headers.get("webhook-timestamp")
    given = headers.get("webhook-signature")
    if not message_id or not stamp or not given:
        raise BadSignature("missing webhook-id, webhook-timestamp or webhook-signature")
    try:
        timestamp = int(stamp)
    except ValueError as error:
        raise BadSignature("webhook-timestamp is not a number") from error
    if abs(now() - timestamp) > TOLERANCE_S:
        raise BadSignature("webhook-timestamp is more than five minutes off")

    expected = sign(secret, message_id, timestamp, body)
    # The header may carry several signatures (during a secret change).
    if not any(hmac.compare_digest(expected, candidate) for candidate in given.split()):
        raise BadSignature("the signature does not match")


class SignatureGate:
    """ASGI middleware: reads the whole body, checks its signature, and only
    then lets the request through with the body replayed."""

    def __init__(self, app: ASGIApp, *, secret: str, now: Callable[[], float] = time.time) -> None:
        _key(secret)  # a malformed secret stops the start, not the first request
        self._app = app
        self._secret = secret
        self._now = now

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        body = b""
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY_BYTES:
                await _refuse(send, 413, "the request is too large")
                return

        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope["headers"]
        }
        try:
            verify(self._secret, headers, body, now=self._now)
        except BadSignature as error:
            await _refuse(send, 401, str(error))
            return

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self._app(scope, replay, send)


async def _refuse(send: Send, status: int, reason: str) -> None:
    body = json.dumps({"error": reason}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
