"""JWT verification for Supabase-issued access tokens.

The backend NEVER trusts a client-supplied user id. Every protected route
depends on `get_current_user`, which verifies the token's signature and
reads the user id out of the verified claims — that id is what gets
written to `scans.user_id`, so a forged request can't write or read
another user's history (RLS is the second, independent layer of defense
on top of this).

Newer Supabase projects sign tokens asymmetrically (ES256/RS256) and
publish verification keys via JWKS; older projects use a single shared
HS256 secret. We support both — but the algorithm used to verify is NEVER
taken from the token's own (attacker-controlled) header. For the JWKS path
we use the `alg` from the matched JWK itself (server-controlled key
metadata, looked up by `kid`), and the legacy path is only reachable when
there's no `kid` at all, with a configured, non-empty secret required —
otherwise we fail closed. This closes the classic JWT "algorithm
confusion" attack (forge alg=HS256, sign with an empty/guessed secret).

PyJWT, not python-jose: python-jose has an unpatched algorithm-confusion
advisory (GHSA-3qf3-8w2g-rqmx) and accepted tokens with no `aud` claim even
when an audience was required. PyJWT requires `aud`, `exp` and `sub` below.
"""

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError, PyJWK, PyJWKError

from app.core.config import get_settings
from app.core.jwks import get_key_for_kid

bearer_scheme = HTTPBearer(auto_error=False)


_REQUIRED_CLAIMS = {"require": ["exp", "aud", "sub"]}

# Supabase mints the token on its clock and we check it on ours. PyJWT refuses
# an `iat` even one second in the future, so without slack a fresh token can
# be a 401 straight after sign-in. The same slack applies to `exp` and `nbf`.
_CLOCK_SKEW_SECONDS = 30


def _decode(token: str) -> dict:
    unverified_header = jwt.get_unverified_header(token)
    kid = unverified_header.get("kid")

    if kid:
        jwk = get_key_for_kid(kid)
        if jwk is None:
            raise InvalidTokenError(f"No matching JWKS key for kid={kid}")
        # Algorithm comes from the matched JWK's own metadata, never from
        # the token's header — the token cannot pick its own verification algorithm.
        jwk_alg = jwk.get("alg")
        if jwk_alg not in {"ES256", "RS256"}:
            raise InvalidTokenError(f"Unsupported or missing JWK algorithm: {jwk_alg}")
        key = PyJWK(jwk, algorithm=jwk_alg).key
        return jwt.decode(
            token,
            key,
            algorithms=[jwk_alg],
            audience="authenticated",
            options=_REQUIRED_CLAIMS,
            leeway=_CLOCK_SKEW_SECONDS,
        )

    settings = get_settings()
    if not settings.supabase_jwt_secret:
        # No kid (not a JWKS-signed token) and no legacy secret configured —
        # fail closed rather than verifying against an empty/absent key.
        raise InvalidTokenError(
            "No JWKS kid on token and no legacy JWT secret configured"
        )

    return jwt.decode(
        token,
        settings.supabase_jwt_secret,
        algorithms=["HS256"],
        audience="authenticated",
        options=_REQUIRED_CLAIMS,
        leeway=_CLOCK_SKEW_SECONDS,
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> str:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
        )

    try:
        payload = _decode(credentials.credentials)
    except (InvalidTokenError, PyJWKError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject claim",
        )
    return user_id
