"""
Supabase now signs user tokens with ES256 (asymmetric). The backend verifies them
against the project's public keys (JWKS); HS256 shared-secret tokens still work.
Offline: the JWKS lookup is faked with a locally generated key.
"""

import time

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

import api.auth as auth

URL = "https://example-project.supabase.co"


@pytest.fixture
def es256(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", URL)
    private_key = ec.generate_private_key(ec.SECP256R1())

    class _Key:
        key = private_key.public_key()

    class _Client:
        def get_signing_key_from_jwt(self, token):
            return _Key()

    auth._jwks_client.cache_clear()
    monkeypatch.setattr(auth, "_jwks_client", lambda url: _Client())
    return private_key


def _token(key, alg="ES256", **claims):
    now = int(time.time())
    payload = {"sub": "user-1", "iss": f"{URL}/auth/v1", "iat": now, "exp": now + 600,
               "app_metadata": {"role": "doctor"}, **claims}
    return pyjwt.encode(payload, key, algorithm=alg)


def test_valid_es256_token_is_accepted(es256):
    payload = auth._verify_supabase_token(_token(es256))
    assert payload["sub"] == "user-1"
    assert auth._extract_role_from_payload(payload) == "doctor"


def test_es256_token_from_another_issuer_is_rejected(es256):
    with pytest.raises(HTTPException) as e:
        auth._verify_supabase_token(_token(es256, iss="https://evil.supabase.co/auth/v1"))
    assert e.value.status_code == 401


def test_es256_token_signed_by_another_key_is_rejected(es256):
    other = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(HTTPException) as e:
        auth._verify_supabase_token(_token(other))
    assert e.value.detail["code"] == "INVALID_TOKEN"


def test_expired_es256_token(es256):
    with pytest.raises(HTTPException) as e:
        auth._verify_supabase_token(_token(es256, exp=int(time.time()) - 10))
    assert e.value.detail["code"] == "TOKEN_EXPIRED"


def test_alg_none_is_rejected(es256, monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "x" * 40)
    unsigned = pyjwt.encode({"sub": "attacker", "exp": int(time.time()) + 600}, None, algorithm="none")
    with pytest.raises(HTTPException) as e:
        auth._verify_supabase_token(unsigned)
    assert e.value.status_code == 401


def test_hs256_still_works(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "s" * 40)
    token = pyjwt.encode({"sub": "legacy", "exp": int(time.time()) + 600}, "s" * 40, algorithm="HS256")
    assert auth._verify_supabase_token(token)["sub"] == "legacy"


# --- through the API, in production mode -------------------------------------

def test_es256_tokens_through_the_api(es256, monkeypatch):
    """A Supabase-style ES256 token: doctor gets in, patient is refused, no token is 401."""
    from fastapi.testclient import TestClient
    from api.main import app

    monkeypatch.setenv("APP_ENV", "production")
    client = TestClient(app)
    doctor = _token(es256, sub="dr-es256")
    patient = _token(es256, sub="pt-es256", app_metadata={"role": "patient"})

    assert client.get("/api/v1/doctor/consultations",
                      headers={"Authorization": f"Bearer {doctor}"}).status_code == 200
    assert client.get("/api/v1/doctor/consultations",
                      headers={"Authorization": f"Bearer {patient}"}).status_code == 403
    assert client.get("/api/v1/doctor/consultations").status_code == 401
