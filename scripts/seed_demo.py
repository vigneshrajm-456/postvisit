"""
Step E: create the demo accounts and base data in a NEW Supabase project.

Run once after applying supabase/migrations/001-007 (see docs/deploy.md):

    python scripts/seed_demo.py --doctor-email doctor@example.com --patient-email patient@example.com

What it does (safe to re-run):
  1. Creates or updates two Supabase Auth users. The role goes in app_metadata,
     which only the service-role key can write; the backend trusts nothing else.
  2. Creates the private media bucket (SUPABASE_STORAGE_BUCKET) if missing.
  3. Upserts a patient_profiles row for the demo patient. Its patient_id is the
     patient's auth user id, because that is what the backend reads from the token.

Passwords: taken from DEMO_DOCTOR_PASSWORD / DEMO_PATIENT_PASSWORD, or generated
and printed once. They are never written to a file.

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in .env. The demo patient is fictional:
never use a real patient's name or details here.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")


def _need(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        sys.exit(f"{name} is not set. Put it in .env (see docs/deploy.md).")
    return val


def _find_user(client, email: str):
    page = 1
    while True:
        users = client.auth.admin.list_users(page=page, per_page=200)
        if not users:
            return None
        for u in users:
            if (u.email or "").lower() == email.lower():
                return u
        if len(users) < 200:
            return None
        page += 1


def upsert_user(client, email: str, password: str, role: str, name: str):
    attrs = {
        "email": email,
        "password": password,
        "email_confirm": True,
        "app_metadata": {"role": role},
        "user_metadata": {"name": name},
    }
    existing = _find_user(client, email)
    if existing:
        client.auth.admin.update_user_by_id(existing.id, attrs)
        print(f"  updated {role:7} {email}  id={existing.id}")
        return existing.id
    res = client.auth.admin.create_user(attrs)
    print(f"  created {role:7} {email}  id={res.user.id}")
    return res.user.id


def ensure_bucket(client, bucket: str):
    names = {b.name for b in client.storage.list_buckets()}
    if bucket in names:
        print(f"  bucket '{bucket}' exists")
        return
    client.storage.create_bucket(bucket, options={"public": False})
    print(f"  created private bucket '{bucket}'")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--doctor-email", required=True)
    ap.add_argument("--patient-email", required=True)
    ap.add_argument("--doctor-name", default="Dr. Demo Physician")
    ap.add_argument("--patient-name", default="Demo Patient")
    args = ap.parse_args()

    url, key = _need("SUPABASE_URL"), _need("SUPABASE_SERVICE_ROLE_KEY")
    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "postvisit-media")

    from supabase import create_client

    client = create_client(url, key)

    generated = {}
    doc_pw = os.getenv("DEMO_DOCTOR_PASSWORD") or generated.setdefault("doctor", secrets.token_urlsafe(14))
    pat_pw = os.getenv("DEMO_PATIENT_PASSWORD") or generated.setdefault("patient", secrets.token_urlsafe(14))

    print("Auth users:")
    upsert_user(client, args.doctor_email, doc_pw, "doctor", args.doctor_name)
    patient_id = upsert_user(client, args.patient_email, pat_pw, "patient", args.patient_name)

    print("Storage:")
    ensure_bucket(client, bucket)

    print("Patient profile:")
    client.table("patient_profiles").upsert(
        {
            "patient_id": patient_id,
            "name": args.patient_name,
            "age": 45,
            "gender": "Female",
            "allergies": [],
            "chronic_conditions": ["Type 2 diabetes (demo)"],
        },
        on_conflict="patient_id",
    ).execute()
    print(f"  upserted patient_profiles row patient_id={patient_id}")

    print("\nDone. Next: upload a synthetic recording as the doctor with this patient ID:")
    print(f"  patient_id = {patient_id}")
    if generated:
        print("\nGenerated passwords (shown once, not saved anywhere; store them in a password manager):")
        for who, pw in generated.items():
            print(f"  {who}: {pw}")


if __name__ == "__main__":
    main()
