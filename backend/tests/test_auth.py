"""`get_current_user` verifies Supabase access tokens, and nothing else does.

Every protected route depends on it, and the user id it returns is what gets
written to `scans.user_id`. These tests pin the guarantees in auth.py's module
docstring, so they hold across a JWT library change:

- a JWKS-signed token (ES256 or RS256) is checked with the algorithm of the
  matched key, never the one the token's header names;
- a token with no `kid` is only checked against a configured HS256 secret, and
  refused when none is configured;
- every forged, expired, wrong-audience or subject-less token is a 401.

Tokens are minted here with throwaway keys; nothing reaches Supabase.
"""

import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.core import auth

USER = "6f1f2c2e-1111-4a4a-8b8b-000000000001"
SECRET = "legacy-hs256-secret-for-tests-only-0123456789"

EC_KEY = ec.generate_private_key(ec.SECP256R1())
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private_key, alg: str, kid: str) -> dict:
    to_jwk = ECAlgorithm.to_jwk if alg == "ES256" else RSAAlgorithm.to_jwk
    jwk = to_jwk(private_key.public_key(), as_dict=True)
    return {**jwk, "kid": kid, "alg": alg, "use": "sig"}


JWKS = {
    "ec-1": _jwk(EC_KEY, "ES256", "ec-1"),
    "rsa-1": _jwk(RSA_KEY, "RS256", "rsa-1"),
}


def _claims(**over) -> dict:
    now = int(time.time())
    return {"sub": USER, "aud": "authenticated", "iat": now, "exp": now + 600, **over}


def _token(key, alg: str, kid: str | None = None, **claims) -> str:
    headers = {"kid": kid} if kid else None
    return jwt.encode(_claims(**claims), key, algorithm=alg, headers=headers)


def _user(token: str) -> str:
    return auth.get_current_user(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    )


def _refused(token: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _user(token)
    assert exc.value.status_code == 401


@pytest.fixture(autouse=True)
def fake_keys(monkeypatch):
    monkeypatch.setattr(auth, "get_key_for_kid", lambda kid: JWKS.get(kid))
    monkeypatch.setattr(
        auth, "get_settings", lambda: SimpleNamespace(supabase_jwt_secret=SECRET)
    )


def _no_legacy_secret(monkeypatch):
    monkeypatch.setattr(
        auth, "get_settings", lambda: SimpleNamespace(supabase_jwt_secret="")
    )


# --- tokens that must be accepted -------------------------------------------


@pytest.mark.parametrize(
    ("key", "alg", "kid"), [(EC_KEY, "ES256", "ec-1"), (RSA_KEY, "RS256", "rsa-1")]
)
def test_jwks_signed_token_returns_its_subject(key, alg, kid):
    assert _user(_token(key, alg, kid)) == USER


def test_legacy_hs256_token_without_kid_returns_its_subject():
    assert _user(_token(SECRET, "HS256")) == USER


CLOCK_SKEW_CASES = [
    (EC_KEY, "ES256", "ec-1"),
    (SECRET, "HS256", None),
]


@pytest.mark.parametrize(("key", "alg", "kid"), CLOCK_SKEW_CASES)
def test_small_clock_skew_is_tolerated(key, alg, kid):
    """Supabase's clock may run a few seconds ahead of ours (iat in our future),
    or a token may expire while the request is in flight."""
    now = int(time.time())
    assert _user(_token(key, alg, kid, iat=now + 10)) == USER
    assert _user(_token(key, alg, kid, iat=now - 600, exp=now - 10)) == USER


@pytest.mark.parametrize(("key", "alg", "kid"), CLOCK_SKEW_CASES)
@pytest.mark.parametrize(
    "claims",
    [
        {"iat": int(time.time()) + 120},
        {"nbf": int(time.time()) + 120},
        {"exp": int(time.time()) - 45},
    ],
    ids=["iat-far-future", "nbf-far-future", "expired-past-leeway"],
)
def test_clock_skew_beyond_the_leeway_is_refused(key, alg, kid, claims):
    _refused(_token(key, alg, kid, **claims))


# --- tokens that must be refused --------------------------------------------


def test_missing_bearer_token_is_401():
    with pytest.raises(HTTPException) as exc:
        auth.get_current_user(None)
    assert exc.value.status_code == 401


@pytest.mark.parametrize(
    "garbage", ["", "not-a-jwt", "a.b.c", "eyJhbGciOiJIUzI1NiJ9..sig"]
)
def test_malformed_token_is_401_not_500(garbage):
    _refused(garbage)


def test_unknown_kid_is_refused():
    _refused(_token(EC_KEY, "ES256", "no-such-kid"))


def test_token_signed_by_another_key_is_refused():
    other = ec.generate_private_key(ec.SECP256R1())
    _refused(_token(other, "ES256", "ec-1"))


@pytest.mark.parametrize("jwk_alg", [None, "HS256", "none", "ES512"])
def test_jwk_with_missing_or_unsupported_alg_is_refused(monkeypatch, jwk_alg):
    jwk = {k: v for k, v in JWKS["ec-1"].items() if k != "alg"}
    if jwk_alg is not None:
        jwk["alg"] = jwk_alg
    monkeypatch.setattr(auth, "get_key_for_kid", lambda kid: jwk)
    _refused(_token(EC_KEY, "ES256", "ec-1"))


def _forge_hs256(secret: bytes, header: dict) -> str:
    """Sign by hand: PyJWT itself refuses a PEM key as an HMAC secret."""

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    signing_input = (
        f"{b64(json.dumps(header).encode())}.{b64(json.dumps(_claims()).encode())}"
    )
    sig = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(sig)}"


@pytest.mark.parametrize(
    "encoding",
    [serialization.Encoding.PEM, serialization.Encoding.DER],
    ids=["pem", "der"],
)
@pytest.mark.parametrize("kid", ["ec-1", None], ids=["with-kid", "no-kid"])
def test_algorithm_confusion_with_the_public_key_as_hmac_secret_is_refused(
    monkeypatch, encoding, kid
):
    """The classic forgery: alg=HS256, signed with the server's public key as the
    secret. The DER form is GHSA-3qf3-8w2g-rqmx, which python-jose never fixed.
    With no kid it would reach the legacy path, so that case runs with no legacy
    secret configured and must still fail closed."""
    if kid is None:
        _no_legacy_secret(monkeypatch)
    secret = EC_KEY.public_key().public_bytes(
        encoding, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "typ": "JWT", **({"kid": kid} if kid else {})}
    _refused(_forge_hs256(secret, header))


def test_alg_none_token_is_refused():
    _refused(jwt.encode(_claims(), None, algorithm="none"))
    _refused(jwt.encode(_claims(), None, algorithm="none", headers={"kid": "ec-1"}))


def test_kid_token_cannot_fall_back_to_the_legacy_secret():
    """A token with a kid is only ever checked against JWKS, even if it was signed
    with the real legacy secret."""
    _refused(_token(SECRET, "HS256", "ec-1"))


def test_no_kid_and_no_legacy_secret_fails_closed(monkeypatch):
    _no_legacy_secret(monkeypatch)
    _refused(_token(SECRET, "HS256"))


def test_legacy_token_with_the_wrong_secret_is_refused():
    _refused(_token("a-different-secret-of-a-similar-length-0000", "HS256"))


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": int(time.time()) - 60},
        {"aud": "anon"},
        {"aud": None},
        {"sub": ""},
        {"sub": None},
    ],
    ids=["expired", "wrong-audience", "no-audience", "empty-subject", "no-subject"],
)
@pytest.mark.parametrize(
    ("key", "alg", "kid"), [(EC_KEY, "ES256", "ec-1"), (SECRET, "HS256", None)]
)
def test_bad_claims_are_refused(key, alg, kid, claims):
    payload = {k: v for k, v in _claims(**claims).items() if v is not None}
    headers = {"kid": kid} if kid else None
    _refused(jwt.encode(payload, key, algorithm=alg, headers=headers))
