"""The signature check an HTTPS endpoint puts in front of the door."""

from __future__ import annotations

import base64

import pytest

from operator_agent.door.signing import BadSignature, SignatureGate, sign, verify

SECRET = "whsec_" + base64.b64encode(b"a test key, never a real one....").decode()
NOW = 1_800_000_000
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'


def headers(*, body: bytes = BODY, at: int = NOW, secret: str = SECRET) -> dict[str, str]:
    return {
        "webhook-id": "msg_1",
        "webhook-timestamp": str(at),
        "webhook-signature": sign(secret, "msg_1", at, body),
    }


def check(given: dict[str, str], body: bytes = BODY) -> None:
    verify(SECRET, given, body, now=lambda: NOW)


def test_a_signed_request_passes() -> None:
    check(headers())


def test_the_published_standard_webhooks_example_verifies() -> None:
    # The worked example from the Standard Webhooks specification.
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    body = b'{"test": 2432232314}'
    signature = sign(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, body)
    assert signature == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_a_changed_body_is_refused() -> None:
    with pytest.raises(BadSignature, match="does not match"):
        check(headers(), BODY.replace(b"tools/list", b"tools/call"))


def test_a_signature_from_another_secret_is_refused() -> None:
    other = "whsec_" + base64.b64encode(b"someone else's key..............").decode()
    with pytest.raises(BadSignature, match="does not match"):
        check(headers(secret=other))


@pytest.mark.parametrize("offset", [-301, 301])
def test_a_request_more_than_five_minutes_off_is_refused(offset: int) -> None:
    with pytest.raises(BadSignature, match="five minutes"):
        check(headers(at=NOW + offset))


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_a_missing_header_is_refused(missing: str) -> None:
    given = headers()
    del given[missing]
    with pytest.raises(BadSignature, match="missing"):
        check(given)


def test_one_good_signature_among_several_is_enough() -> None:
    given = headers()
    given["webhook-signature"] = "v1,AAAA " + given["webhook-signature"]
    check(given)


def test_a_malformed_secret_stops_the_start() -> None:
    async def app(scope, receive, send):  # noqa: ANN001, ANN202
        raise AssertionError("never reached")

    with pytest.raises(ValueError, match="not valid base64"):
        SignatureGate(app, secret="whsec_not base64!")
