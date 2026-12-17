"""Sign-in tokens: EdDSA (Ed25519) JWTs, a JWKS endpoint for the public key, and the
classic JWT attacks the API has to refuse."""
import base64
import hashlib
import hmac
import json
import os
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from integration_support import call_api, sign_in

REFUSED = (401, {"detail": "Invalid or expired token"})


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def forge(header, claims, sign):
    """A JWT built by hand, so the test controls every byte (libraries refuse to make these)."""
    signing_input = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(claims).encode())}"
    return f"{signing_input}.{b64(sign(signing_input.encode()))}"


def claims_for(customer, seconds=600):
    return {"sub": str(customer.customer_id), "name": "Integration Tester", "exp": int(time.time()) + seconds}


@pytest.fixture(scope="module")
def jwk():
    status, body = call_api("GET", "/.well-known/jwks.json")
    assert status == 200
    [key] = body["keys"]
    return key


@pytest.fixture
def customer(bank):
    return bank.open_account(1_000)


@pytest.fixture
def token(customer):
    status, body = sign_in(customer.email)
    assert status == 200
    return body["token"]


def test_jwks_publishes_the_ed25519_key_that_signs_tokens(jwk, customer, token):
    assert {k: jwk[k] for k in ("kty", "crv", "alg", "use")} == {
        "kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig"}
    assert jwt.get_unverified_header(token) == {"alg": "EdDSA", "kid": jwk["kid"], "typ": "JWT"}
    # any other service can check a token offline with nothing but the published key
    claims = jwt.decode(token, jwt.PyJWK(jwk).key, algorithms=["EdDSA"])
    assert claims["sub"] == str(customer.customer_id)


def test_a_signed_token_reaches_the_account(customer, token):
    status, body = call_api("GET", "/accounts", token=token)
    assert status == 200
    assert [a["account_id"] for a in body] == [customer.account_id]


def test_an_unsigned_token_is_refused(customer):
    unsigned = forge({"alg": "none", "typ": "JWT"}, claims_for(customer), lambda _: b"")
    assert call_api("GET", "/accounts", token=unsigned) == REFUSED


def test_an_hs256_token_keyed_with_the_public_key_is_refused(jwk, customer):
    """Algorithm confusion: a server that let the token pick its algorithm would check
    this HMAC with the public key as the secret, and anyone can compute that."""
    raw = base64.urlsafe_b64decode(jwk["x"] + "==")
    pem = Ed25519PublicKey.from_public_bytes(raw).public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    for secret in (raw, pem, jwk["x"].encode()):
        forged = forge({"alg": "HS256", "typ": "JWT", "kid": jwk["kid"]}, claims_for(customer),
                       lambda m, s=secret: hmac.new(s, m, hashlib.sha256).digest())
        assert call_api("GET", "/accounts", token=forged) == REFUSED


def test_a_token_signed_by_another_ed25519_key_is_refused(jwk, customer):
    forged = jwt.encode(claims_for(customer), Ed25519PrivateKey.generate(), algorithm="EdDSA",
                        headers={"kid": jwk["kid"]})
    assert call_api("GET", "/accounts", token=forged) == REFUSED


def test_a_token_with_edited_claims_is_refused(bank, token):
    victim = bank.open_account(50_000)
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["sub"] = str(victim.customer_id)

    edited = ".".join([header, b64(json.dumps(claims).encode()), signature])

    assert call_api("GET", "/accounts", token=edited) == REFUSED


def test_an_expired_token_is_refused(jwk, customer):
    path = os.getenv("JWT_PRIVATE_KEY_FILE")
    if not path:
        pytest.skip("set JWT_PRIVATE_KEY_FILE to the API's signing key to run this test")
    with open(path, "rb") as f:
        api_key = serialization.load_pem_private_key(f.read(), password=None)

    def token_expiring_in(seconds):
        return jwt.encode(claims_for(customer, seconds), api_key, algorithm="EdDSA", headers={"kid": jwk["kid"]})

    assert call_api("GET", "/accounts", token=token_expiring_in(600))[0] == 200  # the key is the API's
    assert call_api("GET", "/accounts", token=token_expiring_in(-60)) == REFUSED
