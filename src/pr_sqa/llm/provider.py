"""Model-agnostic LLM adapter supporting local (Ollama/vLLM), OpenAI-compatible APIs, and offline mock."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Protocol

from pr_sqa.config import LLMConfig


class LLMProvider(Protocol):
    """Minimal JSON-oriented completion contract so model swaps are zero-friction."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        ...


class MockLLMProvider:
    """Deterministic offline provider for local template verification and CI smoke runs."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        if "synthesize_tests" in system_prompt:
            return {
                "tests": [
                    {
                        "filename": "test_pr_sqa_smoke.py",
                        "kind": "unit_test",
                        "rationale": "Smoke-check modified symbols detected in diff.",
                        "content": (
                            "import unittest\n\n"
                            "class TestPRSmoke(unittest.TestCase):\n"
                            "    def test_smoke_passes(self) -> None:\n"
                            "        self.assertTrue(True)\n"
                        ),
                    }
                ],
                "benchmarks": [],
            }

        return {
            "valid": True,
            "summary": "Diff is scoped and passes baseline validity checks (mock provider).",
            "findings": [
                {
                    "category": "conciseness",
                    "severity": "advisory",
                    "file_path": "(general)",
                    "summary": "Mock mode active",
                    "explanation": "Configure [llm] provider = 'openai_compat' or 'ollama' in pr-sqa.toml for real diff analysis.",
                    "suggestion": "Run with a local Ollama model or API key when ready.",
                }
            ],
        }


class OpenAICompatLLMProvider:
    """Zero-dependency OpenAI-compatible HTTP client (works with OpenAI, Ollama /v1, vLLM)."""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        url = f"{self.cfg.base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": self.cfg.model,
            "temperature": self.cfg.temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"LLM request to {url} failed: {exc}") from exc

        content = body["choices"][0]["message"]["content"]
        return json.loads(content)


def build_llm_provider(cfg: LLMConfig) -> LLMProvider:
    """Factory that isolates model/provider selection from pipeline code."""
    provider = cfg.provider.lower()
    if provider == "mock":
        return MockLLMProvider()
    if provider in {"openai_compat", "openai", "ollama", "vllm"}:
        return OpenAICompatLLMProvider(cfg)
    raise ValueError(f"Unsupported LLM provider: {cfg.provider}")
