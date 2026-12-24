"""
LLM provider chain and extraction provenance.

Found in Step C/D: when Groq hit its daily cap (HTTP 429), extraction silently
switched to a rule-based fallback and the record did not say so.
"""

import os
import unittest
import pytest

import src.medical_extractor as mx
from src.llm_client import LLMClient, LLMProviderChain, build_llm_chain

TRANSCRIPT = "Doctor: Take paracetamol 650 mg three times a day after food for five days."
GOOD = {"medications": [{"name": "Paracetamol", "strength": "650 mg", "frequency": "three times a day",
                         "duration": "5 days",
                         "source_text": "Take paracetamol 650 mg three times a day after food for five days."}],
        "tests": [], "instructions": [], "follow_up": {"time": None, "instructions": None},
        "warnings": [], "symptoms_mentioned": [], "uncertain_items": [], "requires_doctor_review": True}


def _client(provider, behaviour):
    c = LLMClient(provider=provider, model=f"{provider}-model", api_key="test-key")
    c.generate_json = behaviour
    return c


def _fail(**kw):
    raise RuntimeError("API Error (HTTP 429, daily quota)")


def test_chain_falls_back_and_reports_provider():
    chain = LLMProviderChain([_client("groq", _fail), _client("cloudflare", lambda **kw: {"ok": 1})])
    data, meta = chain.generate_json_with_meta("sys", "user")
    assert data == {"ok": 1}
    assert meta["provider"] == "cloudflare" and meta["model"] == "cloudflare-model"
    assert meta["failed_providers"][0]["provider"] == "groq"


def test_chain_raises_when_all_fail():
    chain = LLMProviderChain([_client("groq", _fail), _client("cloudflare", _fail)])
    with pytest.raises(RuntimeError, match="All LLM providers failed"):
        chain.generate_json("sys", "user")


CF = {"CLOUDFLARE_ACCOUNT_ID": "acct123", "CLOUDFLARE_API_TOKEN": "cf-test"}


def test_build_chain_is_groq_then_cloudflare(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "primary")
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", "nv")  # no longer part of the chain
    assert [c.provider for c in build_llm_chain().clients] == ["groq"]
    for k, v in CF.items():
        monkeypatch.setenv(k, v)
    chain = build_llm_chain()
    assert [c.provider for c in chain.clients] == ["groq", "cloudflare"]
    assert chain.clients[1].base_url == (
        "https://api.cloudflare.com/client/v4/accounts/acct123/ai/v1/chat/completions")


def test_cloudflare_needs_both_settings(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "primary")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct123")
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    assert [c.provider for c in build_llm_chain().clients] == ["groq"]


def test_extraction_records_llm_provenance(monkeypatch):
    chain = LLMProviderChain([_client("groq", _fail), _client("cloudflare", lambda **kw: GOOD)])
    monkeypatch.setattr(mx, "_LLM_CLIENT", chain)
    rec = mx.extract_medical_record(TRANSCRIPT)["medical_information"]
    assert rec["extraction_provenance"]["method"] == "llm"
    assert rec["extraction_provenance"]["provider"] == "cloudflare"


def test_extraction_labels_rule_based_fallback(monkeypatch):
    chain = LLMProviderChain([_client("groq", _fail), _client("cloudflare", _fail)])
    monkeypatch.setattr(mx, "_LLM_CLIENT", chain)
    rec = mx.extract_medical_record(TRANSCRIPT)["medical_information"]
    assert rec["extraction_provenance"]["method"] == "rule_based_fallback"
    assert rec["requires_doctor_review"] is True
    assert "rule-based fallback" in rec["uncertain_items"][0]


class CloudflareSettingsTests(unittest.TestCase):
    def _chain(self, env):
        from unittest.mock import patch
        base = {"LLM_API_KEY": "gq-test", "LLM_PROVIDER": "groq", **CF}
        with patch.dict(os.environ, {**base, **env}, clear=False):
            return build_llm_chain().clients

    def test_defaults(self):
        from src.llm_client import (DEFAULT_CLOUDFLARE_MODEL, DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS,
                                    DEFAULT_PRIMARY_TIMEOUT_SECONDS)
        groq, cf = self._chain({"CLOUDFLARE_MODEL": "", "CLOUDFLARE_TIMEOUT_SECONDS": "",
                                "CLOUDFLARE_THINKING": "", "LLM_TIMEOUT_SECONDS": ""})
        self.assertEqual(groq.timeout, DEFAULT_PRIMARY_TIMEOUT_SECONDS)
        self.assertEqual((cf.model, cf.timeout), (DEFAULT_CLOUDFLARE_MODEL, DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS))
        # Thinking off by default: with it on, Qwen gave no answer within 120 s.
        self.assertEqual(cf.extra_payload, {"chat_template_kwargs": {"enable_thinking": False}})

    def test_settings_from_env(self):
        groq, cf = self._chain({"CLOUDFLARE_MODEL": "@cf/other/model", "CLOUDFLARE_TIMEOUT_SECONDS": "45",
                                "CLOUDFLARE_THINKING": "on", "LLM_TIMEOUT_SECONDS": "15"})
        self.assertEqual((groq.timeout, cf.model, cf.timeout), (15.0, "@cf/other/model", 45.0))
        self.assertEqual(cf.extra_payload, {"chat_template_kwargs": {"enable_thinking": True}})

    def test_cloudflare_request_has_json_mode_and_thinking_off(self):
        from unittest.mock import MagicMock, patch
        cf = self._chain({"CLOUDFLARE_THINKING": ""})[1]
        ok = MagicMock(status_code=200)
        ok.json.return_value = {"choices": [{"message": {"content": '{"ok": 1}'}}]}
        with patch("httpx.Client.post", return_value=ok) as post:
            self.assertEqual(cf.generate_json("s", "u"), {"ok": 1})
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], "@cf/qwen/qwen3.8-27b")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer cf-test")

    def test_daily_allocation_429_fails_fast(self):
        from unittest.mock import MagicMock, patch
        cf = self._chain({})[1]
        used_up = MagicMock(status_code=429, headers={})
        used_up.text = '{"errors":[{"code":4006,"message":"you have used up your daily free allocation of 10,000 neurons"}]}'
        with patch("httpx.Client.post", return_value=used_up) as post, patch("time.sleep") as sleep:
            with self.assertRaises(RuntimeError):
                cf.generate_json("s", "u", max_retries=3)
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    def test_timeout_is_not_retried(self):
        import httpx
        from unittest.mock import patch
        c = LLMClient(provider="cloudflare", model="m", api_key="k", base_url="https://x.invalid", timeout=1)
        with patch("httpx.Client.post", side_effect=httpx.ReadTimeout("slow")) as post:
            with self.assertRaises(RuntimeError):
                c.generate_json("s", "u", max_retries=3)
        self.assertEqual(post.call_count, 1)


def test_default_chain_budget_covers_both_layers():
    from src.llm_client import (DEFAULT_CHAIN_BUDGET_SECONDS, DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS,
                                DEFAULT_PRIMARY_TIMEOUT_SECONDS)
    assert DEFAULT_CHAIN_BUDGET_SECONDS >= DEFAULT_PRIMARY_TIMEOUT_SECONDS + DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS
