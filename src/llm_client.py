"""
PostVisit AI - Milestone 2: Pluggable LLM Client
Responsible for communicating with LLM inference APIs (Gemini, OpenAI, Hugging Face, Groq).
Never hardcodes API keys or logs sensitive credentials.
Supports model switching via environment variables.
"""

import os
import re
import json
import time
import logging
from typing import Dict, Any, Optional, List
from pathlib import Path
import httpx
from dotenv import load_dotenv

from api.config import DEFAULT_LLM_MODEL

logger = logging.getLogger(__name__)

# Ensure environment variables are loaded from project root .env
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=ENV_PATH)

PROVIDER_URLS = {
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "openai": "https://api.openai.com/v1/chat/completions",
    "nvidia": "https://integrate.api.nvidia.com/v1/chat/completions",
    # Cloudflare Workers AI, OpenAI-compatible endpoint; {account_id} is CLOUDFLARE_ACCOUNT_ID.
    "cloudflare": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions",
}
# meta/llama-3.3-70b-instruct was retired on NVIDIA's API (HTTP 410, Dec 2026).
# NVIDIA is no longer in the default chain (too slow: 50-77 s per extraction), but the
# client can still call it for experiments.
DEFAULT_NVIDIA_MODEL = "qwen/qwen4-35b-a3b"
DEFAULT_NVIDIA_TIMEOUT_SECONDS = 120.0

# Two LLM layers: Groq (primary), then Cloudflare Workers AI (fallback), then the
# extractor's rule-based backup. Measured on the Step C Tamil transcript (2026-12-24):
# Groq 2-6 s; Cloudflare @cf/qwen/qwen3.8-27b 13.9 s with thinking off (thinking on:
# no answer within 120 s), all 3 medications correct, ~286 Neurons per extraction
# (free tier: 10,000 Neurons a day, about 35 extractions).
DEFAULT_PRIMARY_TIMEOUT_SECONDS = 20.0
DEFAULT_CLOUDFLARE_MODEL = "@cf/qwen/qwen3.8-27b"
DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS = 30.0

# Phrases in a 429 body that mean the quota is gone for the day (Groq: "per day";
# Cloudflare Workers AI free tier: daily Neuron allocation). Retrying cannot succeed,
# so the chain moves on at once.
_DAILY_QUOTA_MARKERS = ("per day", "daily", "allocation")


class LLMClient:
    """
    Provider-agnostic LLM interface for structured clinical information extraction.
    Configured via environment variables:
      LLM_PROVIDER: 'gemini', 'openai', 'huggingface', 'groq', 'custom'
      LLM_MODEL: model identifier (e.g., 'gemini-3.5-flash-lite', 'gpt-4o-mini', 'Qwen/Qwen2.5-7B-Instruct')
      LLM_API_KEY: secret API key
      LLM_BASE_URL: optional custom base URL
    """

    def __init__(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        extra_payload: Optional[Dict[str, Any]] = None,
    ):
        default_provider = "groq" if (os.getenv("GROQ_API_KEY") or os.getenv("LLM_PROVIDER") == "groq") else "gemini"
        self.provider = (provider or os.getenv("LLM_PROVIDER", default_provider)).lower()
        self.model = model or os.getenv("LLM_MODEL", DEFAULT_LLM_MODEL if self.provider == "groq" else "gemini-3.5-flash-lite")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "") or os.getenv("GROQ_API_KEY", "")
        self.base_url = base_url or os.getenv("LLM_BASE_URL", "")
        # Per-provider request timeout (overrides the call's default) and extra
        # request fields, e.g. NVIDIA's chat_template_kwargs.
        self.timeout = timeout
        self.extra_payload = extra_payload or {}

        # Fallback candidate models for high-traffic spikes
        self.fallback_models = [
            "gemma-4-26b-a4b-it",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
            "gemini-flash-lite-latest",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-flash-latest"
        ]

        if not self.api_key:
            raise ValueError(
                "LLM API Key is missing! Set LLM_API_KEY in .env file or environment variables. "
                "See .env.example for details."
            )

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        max_retries: int = 3,
        timeout: float = 30.0,
        timeout_cap: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Executes an inference request to the configured LLM provider and returns parsed JSON.
        Guarantees retry on transient network errors or rate spikes.
        timeout_cap: the provider chain's remaining time budget; the request timeout never exceeds it.
        """
        if self.timeout:
            timeout = self.timeout
        if timeout_cap is not None:
            timeout = max(1.0, min(timeout, timeout_cap))
        if self.provider == "gemini":
            return self._generate_gemini_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_retries=max_retries,
                timeout=timeout
            )
        elif self.provider in ["openai", "groq", "nvidia", "cloudflare", "custom"]:
            return self._generate_openai_compatible_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_retries=max_retries,
                timeout=timeout
            )
        elif self.provider == "huggingface":
            return self._generate_huggingface_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_retries=max_retries,
                timeout=timeout
            )
        else:
            raise ValueError(f"Unsupported LLM_PROVIDER: '{self.provider}'. Supported: gemini, openai, groq, huggingface, custom.")

    def _generate_gemini_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_retries: int,
        timeout: float
    ) -> Dict[str, Any]:
        """
        Calls Google Gemini Generative Language API with native application/json enforcement.
        """
        models_to_try = [self.model]

        last_error = None
        for current_model in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{current_model}:generateContent?key={self.api_key}"
            
            combined_prompt = f"{system_prompt}\n\n{user_prompt}"
            payload = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": combined_prompt}]
                    }
                ],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": temperature
                }
            }

            for attempt in range(1, max_retries + 1):
                try:
                    with httpx.Client(timeout=timeout) as client:
                        response = client.post(url, json=payload)

                    if response.status_code == 200:
                        data = response.json()
                        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
                        return self._parse_json_text(raw_text)

                    # If model is unavailable (503) or rate-limited (429), retry with backoff
                    if response.status_code in [429, 503, 500]:
                        last_error = f"{current_model} returned HTTP {response.status_code}: {response.text[:150]}"
                        time.sleep(1.5 * attempt)
                        continue

                    # If model not found (404), switch to next model immediately
                    if response.status_code == 404:
                        last_error = f"{current_model} returned 404 Not Found"
                        break

                    # Other HTTP error
                    last_error = f"Gemini API Error ({current_model} HTTP {response.status_code}): {response.text[:200]}"
                    break

                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    last_error = f"Network exception on {current_model}: {str(e)}"
                    time.sleep(1.5 * attempt)
                    continue
                except Exception as e:
                    last_error = f"Unexpected error during generation on {current_model}: {str(e)}"
                    break

        raise RuntimeError(f"Failed to generate structured JSON from Gemini API: {last_error}")

    def _generate_openai_compatible_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_retries: int,
        timeout: float
    ) -> Dict[str, Any]:
        """
        Calls OpenAI-compatible endpoints (OpenAI, Groq, OpenRouter, Together AI).
        """
        base_url = self.base_url
        if not base_url:
            base_url = PROVIDER_URLS.get(self.provider, PROVIDER_URLS["openai"])

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
        }
        # NVIDIA's hosted models do not all accept response_format; the prompt asks
        # for JSON and _parse_json_text strips any wrapping.
        if self.provider != "nvidia":
            payload["response_format"] = {"type": "json_object"}
        payload.update(self.extra_payload)

        last_error = None
        for attempt in range(1, max_retries + 1):
            try:
                with httpx.Client(timeout=timeout) as client:
                    response = client.post(base_url, headers=headers, json=payload)

                if response.status_code == 200:
                    data = response.json()
                    raw_text = data["choices"][0]["message"].get("content")
                    if not raw_text:
                        # Seen on NVIDIA: a reasoning model returned no answer text.
                        last_error = "Empty response: the model returned no answer text"
                        break
                    return self._parse_json_text(raw_text)

                if response.status_code == 429 and any(m in response.text.lower() for m in _DAILY_QUOTA_MARKERS):
                    # Daily quota exhausted (Groq) or daily free allocation used up
                    # (Cloudflare): retrying cannot succeed today. Fail fast so the
                    # provider chain moves on to the next provider.
                    last_error = f"API Error (HTTP 429, daily quota): {response.text[:200]}"
                    break

                if response.status_code in [429, 503, 500]:
                    last_error = f"API Error (HTTP {response.status_code}): {response.text[:200]}"
                    sleep_duration = 1.0 * (2 ** (attempt - 1))
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            sleep_duration = min(float(retry_after), 10.0)
                        except (ValueError, TypeError) as exc:
                            logger.debug("Ignoring invalid Retry-After header '%s': %s", retry_after, exc)
                    time.sleep(sleep_duration)
                    continue


                last_error = f"API Error (HTTP {response.status_code}): {response.text[:200]}"
                break

            except httpx.TimeoutException as e:
                # A request that ran past the full timeout will not finish sooner on
                # retry: move on to the next provider instead of stalling the visit.
                last_error = f"Timed out after {timeout:.0f}s: {str(e)}"
                break
            except httpx.NetworkError as e:
                last_error = f"Network exception: {str(e)}"
                time.sleep(1.0 * attempt)
            except Exception as e:
                last_error = str(e)
                break

        raise RuntimeError(f"Failed to generate structured JSON from OpenAI-compatible API: {last_error}")

    def _generate_huggingface_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_retries: int,
        timeout: float
    ) -> Dict[str, Any]:
        """
        Calls Hugging Face Inference API / Serverless Endpoint using huggingface_hub.
        """
        try:
            from huggingface_hub import InferenceClient
        except ImportError:
            raise ImportError("huggingface_hub is required for Hugging Face provider. Run: pip install huggingface-hub")

        client = InferenceClient(api_key=self.api_key)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]

        last_error = None
        for attempt in range(1, max_retries + 1):
            try:
                response = client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=temperature,
                    response_format={"type": "json_object"}
                )
                raw_text = response.choices[0].message.content
                return self._parse_json_text(raw_text)
            except Exception as e:
                last_error = str(e)
                time.sleep(1.0 * attempt)

        raise RuntimeError(f"Failed to generate structured JSON from Hugging Face API: {last_error}")

    def _parse_json_text(self, text: str) -> Dict[str, Any]:
        """
        Safely parses JSON string, stripping markdown code blocks if present.
        """
        cleaned = text.strip()
        # Remove markdown code blocks if present (```json ... ``` or ``` ...)
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
        if match:
            cleaned = match.group(1).strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as e:
            # Fallback: find first { and last }
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end != -1 and end > start:
                try:
                    return json.loads(cleaned[start:end+1])
                except json.JSONDecodeError as exc:
                    logger.debug("JSON extraction between braces failed: %s", exc)
            raise ValueError(f"LLM returned malformed JSON: {e}\nRaw output:\n{text[:300]}")


# Time budget for one call through the whole provider chain, and the least time worth
# giving a provider (docs/reliability.md, section 3.5). 20 s Groq + 30 s Cloudflare + margin.
DEFAULT_CHAIN_BUDGET_SECONDS = 55.0
MIN_PROVIDER_SECONDS = 5.0


def chain_budget_seconds() -> float:
    try:
        return float(os.getenv("LLM_CHAIN_BUDGET_SECONDS") or DEFAULT_CHAIN_BUDGET_SECONDS)
    except ValueError:
        return DEFAULT_CHAIN_BUDGET_SECONDS


class LLMProviderChain:
    """
    Ordered list of LLM providers: the first that answers wins.

    Built from the environment by build_llm_chain(): the primary provider from
    LLM_PROVIDER / LLM_MODEL / LLM_API_KEY (Groq by default), then Cloudflare
    Workers AI when CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are both set.

    generate_json_with_meta() returns the parsed JSON plus which provider and
    model produced it, so callers can record provenance. Nothing is stored on
    the chain between calls, so one chain can serve several worker threads.
    """

    def __init__(self, clients: List[LLMClient]):
        if not clients:
            raise ValueError("LLMProviderChain needs at least one configured provider.")
        self.clients = clients

    # Same interface as LLMClient, for callers that do not need provenance.
    @property
    def provider(self) -> str:
        return self.clients[0].provider

    @property
    def model(self) -> str:
        return self.clients[0].model

    def generate_json(self, system_prompt: str, user_prompt: str, **kwargs) -> Dict[str, Any]:
        return self.generate_json_with_meta(system_prompt, user_prompt, **kwargs)[0]

    def generate_json_with_meta(self, system_prompt: str, user_prompt: str, budget_seconds: Optional[float] = None,
                                **kwargs):
        """First provider that answers wins (docs/reliability.md, section 3.5).

        - A provider whose circuit breaker is open is skipped at once (it failed 5 times in 60 s).
        - The whole chain has a time budget (LLM_CHAIN_BUDGET_SECONDS, default 90): each provider's
          timeout is cut to what is left, so when every provider hangs the caller reaches its
          rule-based fallback within the budget instead of after 30 s + 120 s.
        """
        from src.llm_breaker import breaker_for
        budget = chain_budget_seconds() if budget_seconds is None else budget_seconds
        deadline = time.monotonic() + budget
        errors = []
        for client in self.clients:
            name = f"{client.provider}/{client.model}"
            breaker = breaker_for(name)
            remaining = deadline - time.monotonic()
            if remaining < MIN_PROVIDER_SECONDS:
                errors.append({"provider": client.provider, "model": client.model,
                               "error": f"skipped: chain time budget of {budget:.0f}s used up"})
                continue
            if not breaker.allow():
                errors.append({"provider": client.provider, "model": client.model,
                               "error": "skipped: circuit open after repeated failures"})
                continue
            try:
                data = client.generate_json(system_prompt=system_prompt, user_prompt=user_prompt,
                                            timeout_cap=remaining, **kwargs)
                breaker.record_success()
                meta = {"provider": client.provider, "model": client.model, "failed_providers": errors}
                if errors:
                    logger.warning("LLM answered by fallback provider %s after: %s", name, errors)
                return data, meta
            except Exception as exc:
                breaker.record_failure()
                errors.append({"provider": client.provider, "model": client.model, "error": str(exc)[:300]})
                logger.warning("LLM provider %s failed: %s", name, str(exc)[:300])
        raise RuntimeError(f"All LLM providers failed: {errors}")


def _env_seconds(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def build_llm_chain() -> LLMProviderChain:
    """
    Two LLM layers: the primary provider from the environment (Groq by default,
    timeout LLM_TIMEOUT_SECONDS, default 20 s), then Cloudflare Workers AI when
    CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN are both set (timeout
    CLOUDFLARE_TIMEOUT_SECONDS, default 30 s). When both fail, the extractor's
    rule-based backup runs and labels the record.
    """
    clients: List[LLMClient] = []
    try:
        clients.append(LLMClient(timeout=_env_seconds("LLM_TIMEOUT_SECONDS", DEFAULT_PRIMARY_TIMEOUT_SECONDS)))
    except ValueError as exc:
        logger.warning("Primary LLM provider not configured: %s", exc)

    cf_account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
    cf_token = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()
    if cf_account and cf_token:
        # Qwen on Workers AI "thinks" by default and then did not answer within 120 s;
        # with thinking off it answered in 13.9 s. CLOUDFLARE_THINKING=on turns it back on.
        thinking_on = os.getenv("CLOUDFLARE_THINKING", "").strip().lower() in ("on", "true", "1", "yes")
        clients.append(LLMClient(
            provider="cloudflare",
            model=os.getenv("CLOUDFLARE_MODEL") or DEFAULT_CLOUDFLARE_MODEL,
            api_key=cf_token,
            base_url=PROVIDER_URLS["cloudflare"].format(account_id=cf_account),
            timeout=_env_seconds("CLOUDFLARE_TIMEOUT_SECONDS", DEFAULT_CLOUDFLARE_TIMEOUT_SECONDS),
            extra_payload={"chat_template_kwargs": {"enable_thinking": thinking_on}},
        ))
    elif cf_account or cf_token:
        logger.warning("Cloudflare fallback disabled: set both CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.")
    return LLMProviderChain(clients)
