"""
Step E security fix: the role comes only from app_metadata (server-set).
user_metadata is editable by the user, so it must never grant a role.
"""

import time

import jwt as pyjwt
from fastapi.testclient import TestClient

from api.auth import _extract_role_from_payload, get_jwt_secret
from api.main import app

client = TestClient(app)


def test_app_metadata_role_is_used():
    assert _extract_role_from_payload({"app_metadata": {"role": "doctor"}}) == "doctor"


def test_user_metadata_role_is_ignored():
    payload = {"app_metadata": {"provider": "email"}, "user_metadata": {"role": "doctor"}}
    assert _extract_role_from_payload(payload) == "patient"


def test_top_level_postgres_role_is_ignored():
    assert _extract_role_from_payload({"role": "authenticated"}) == "patient"


def test_self_promoted_patient_cannot_reach_doctor_routes():
    now = int(time.time())
    token = pyjwt.encode({
        "sub": "PT-SELF-PROMOTED", "aud": "authenticated", "role": "authenticated",
        "app_metadata": {"provider": "email"},
        "user_metadata": {"role": "doctor"},  # what supabase.auth.updateUser() can set
        "iat": now, "exp": now + 600,
    }, get_jwt_secret(), algorithm="HS256")
    resp = client.get("/api/v1/doctor/consultations", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403
