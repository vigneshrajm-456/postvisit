"""
scripts/seed_demo.py against a fake Supabase client (nothing real is touched).

What must hold, because the script writes to a real project:
- roles go in app_metadata (the only place the API trusts), never only user_metadata;
- a re-run updates the existing accounts instead of creating duplicates;
- the patient profile's patient_id is the patient's auth user id (what the API reads);
- passwords from DEMO_*_PASSWORD are used and never printed; generated ones are printed once;
- the private bucket is created only when missing;
- it refuses to run without the Supabase settings.
"""

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_seed():
    spec = importlib.util.spec_from_file_location("seed_demo", ROOT / "scripts" / "seed_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeSupabase:
    def __init__(self, existing_users=(), buckets=("postvisit-media",)):
        self.users = {u["email"]: dict(u) for u in existing_users}
        self.buckets = list(buckets)
        self.created, self.updated, self.upserts, self.new_buckets = [], [], [], []
        outer = self

        class Admin:
            def list_users(self, page=1, per_page=200):
                if page > 1:
                    return []
                return [SimpleNamespace(id=u["id"], email=u["email"]) for u in outer.users.values()]

            def create_user(self, attrs):
                uid = f"uid-{len(outer.users) + 1}"
                outer.users[attrs["email"]] = {"id": uid, **attrs}
                outer.created.append(attrs)
                return SimpleNamespace(user=SimpleNamespace(id=uid))

            def update_user_by_id(self, uid, attrs):
                outer.updated.append((uid, attrs))

        class Storage:
            def list_buckets(self):
                return [SimpleNamespace(name=b) for b in outer.buckets]

            def create_bucket(self, name, options=None):
                outer.new_buckets.append((name, options))

        class Table:
            def __init__(self, name):
                self.name = name

            def upsert(self, row, on_conflict=None):
                outer.upserts.append((self.name, row, on_conflict))
                return SimpleNamespace(execute=lambda: None)

        self.auth = SimpleNamespace(admin=Admin())
        self.storage = Storage()
        self.table = Table


@pytest.fixture
def run_seed(monkeypatch, capsys):
    def run(fake, env=None, args=("--doctor-email", "dr@example.test", "--patient-email", "pt@example.test")):
        monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-key-for-tests")
        monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "postvisit-media")
        monkeypatch.delenv("DEMO_DOCTOR_PASSWORD", raising=False)
        monkeypatch.delenv("DEMO_PATIENT_PASSWORD", raising=False)
        for k, v in (env or {}).items():
            monkeypatch.setenv(k, v)
        fake_module = types.ModuleType("supabase")
        fake_module.create_client = lambda url, key: fake
        monkeypatch.setitem(sys.modules, "supabase", fake_module)
        mod = _load_seed()
        monkeypatch.setattr(sys, "argv", ["seed_demo.py", *args])
        mod.main()
        return capsys.readouterr().out
    return run


def test_creates_both_accounts_with_role_in_app_metadata(run_seed):
    fake = FakeSupabase()
    run_seed(fake)
    by_email = {a["email"]: a for a in fake.created}
    assert by_email["dr@example.test"]["app_metadata"] == {"role": "doctor"}
    assert by_email["pt@example.test"]["app_metadata"] == {"role": "patient"}
    assert all(a["email_confirm"] is True for a in fake.created)
    assert "role" not in by_email["dr@example.test"]["user_metadata"]


def test_patient_profile_uses_the_auth_user_id(run_seed):
    fake = FakeSupabase()
    out = run_seed(fake)
    patient_id = fake.users["pt@example.test"]["id"]
    table, row, conflict = fake.upserts[0]
    assert (table, conflict) == ("patient_profiles", "patient_id")
    assert row["patient_id"] == patient_id
    assert f"patient_id = {patient_id}" in out


def test_rerun_updates_instead_of_duplicating(run_seed):
    fake = FakeSupabase(existing_users=[{"id": "dr-1", "email": "dr@example.test"},
                                        {"id": "pt-1", "email": "pt@example.test"}])
    run_seed(fake)
    assert fake.created == []
    assert {uid for uid, _ in fake.updated} == {"dr-1", "pt-1"}
    assert fake.upserts[0][1]["patient_id"] == "pt-1"


def test_passwords_from_env_are_used_and_never_printed(run_seed):
    fake = FakeSupabase()
    out = run_seed(fake, env={"DEMO_DOCTOR_PASSWORD": "Doc-Secret-123!", "DEMO_PATIENT_PASSWORD": "Pat-Secret-456!"})
    by_email = {a["email"]: a for a in fake.created}
    assert by_email["dr@example.test"]["password"] == "Doc-Secret-123!"
    assert by_email["pt@example.test"]["password"] == "Pat-Secret-456!"
    assert "Doc-Secret-123!" not in out and "Pat-Secret-456!" not in out
    assert "Generated passwords" not in out


def test_generated_passwords_are_strong_distinct_and_printed_once(run_seed):
    fake = FakeSupabase()
    out = run_seed(fake)
    pw = {a["email"]: a["password"] for a in fake.created}
    assert pw["dr@example.test"] != pw["pt@example.test"]
    assert all(len(p) >= 16 for p in pw.values())
    assert out.count(pw["dr@example.test"]) == 1 and out.count(pw["pt@example.test"]) == 1


def test_bucket_created_private_only_when_missing(run_seed):
    fake = FakeSupabase(buckets=())
    run_seed(fake)
    assert fake.new_buckets == [("postvisit-media", {"public": False})]
    fake2 = FakeSupabase(buckets=("postvisit-media",))
    run_seed(fake2)
    assert fake2.new_buckets == []


def test_refuses_without_supabase_settings(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "")
    mod = _load_seed()
    monkeypatch.setattr(sys, "argv", ["seed_demo.py", "--doctor-email", "a@x.test", "--patient-email", "b@x.test"])
    with pytest.raises(SystemExit, match="SUPABASE_URL"):
        mod.main()
