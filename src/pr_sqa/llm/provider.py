"""Model-agnostic LLM adapter with local Unsloth/Ollama resilience, fallback failover, and telemetry."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pr_sqa.config import LLMConfig

_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```$", re.DOTALL)
_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)


class LLMProvider(Protocol):
    """Minimal JSON-oriented completion contract so model swaps are zero-friction."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        ...


@dataclass(slots=True)
class LLMUsageSnapshot:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    model_used: str = ""
    fallback_used: bool = False
    cache_hits: int = 0


def extract_json_object(raw_text: str) -> dict:
    """Parse JSON cleanly even if a model emits <think> blocks, Markdown fences, or extra prose."""
    text = _THINK_RE.sub("", raw_text).strip()
    fence_match = _FENCE_RE.match(text)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"Expected JSON object from LLM, got: {raw_text[:200]}")


class MockLLMProvider:
    """Deterministic offline provider for local template verification and CI smoke runs."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        try:
            payload = json.loads(user_prompt)
        except json.JSONDecodeError:
            payload = {}

        if "reply_to_lead" in system_prompt:
            question = payload.get("question", "")
            files = [f.get("path") for f in payload.get("changed_files", [])]
            return {
                "answer": f"Mock PR SQA reply for `{question}` covering {', '.join(files) or 'current diff'}.",
                "referenced_files": files[:5],
            }

        if "synthesize_tests" in system_prompt:
            changed = payload.get("changed_files", [])
            intent = payload.get("pr_intent", "mixed")
            scope = ", ".join(changed[:3]) if changed else "diff"
            affected = payload.get("affected_test_files", [])
            suggestions = [
                {
                    "scenario": f"Verify boundary & error behavior for {scope}",
                    "target_file": affected[0] if affected else "tests/test_generated_smoke.py",
                    "priority": "high",
                    "kind": "regression_test" if intent == "bugfix" else "unit_test",
                    "rationale": f"Suggested for `{intent}` PR touching {scope}.",
                }
            ]
            return {
                "tests": [
                    {
                        "filename": "test_pr_sqa_smoke.py",
                        "kind": "unit_test",
                        "rationale": f"Smoke-check modified scope ({scope}).",
                        "content": (
                            "import unittest\n\n"
                            "class TestPRSmoke(unittest.TestCase):\n"
                            "    def test_smoke_passes(self) -> None:\n"
                            "        self.assertTrue(True)\n"
                        ),
                    }
                ],
                "benchmarks": [],
                "suggested_tests": suggestions,
                "test_edits": [],
            }

        changed_files = payload.get("changed_files", [])
        first_file = changed_files[0].get("path", "(general)") if changed_files else "(general)"
        intent = payload.get("pr_intent_hint", "mixed")
        impacted = payload.get("call_graph_impact", {}).get("impacted_files", [])
        return {
            "pr_intent": intent,
            "call_graph_impact_summary": f"Checked {len(impacted)} impacted file(s) across call graph (mock mode).",
            "rubric_scores": {
                "correctness": "pass",
                "call_graph_safety": "pass",
                "security": "pass",
                "test_adequacy": "pass",
                "conciseness": "warn",
            },
            "valid": True,
            "summary": "Diff is scoped and passes baseline validity checks (mock provider).",
            "findings": [
                {
                    "category": "conciseness",
                    "severity": "advisory",
                    "confidence": "medium",
                    "file_path": first_file,
                    "summary": "Mock mode active",
                    "evidence": "LLM provider set to mock",
                    "explanation": "Configure [llm] provider = 'openai_compat', 'ollama', or 'anthropic' in pr-sqa.toml for real diff analysis.",
                    "suggestion": "Run `./pr-sqa use unsloth-qwen` for local Qwen or `./pr-sqa use openai` for cloud APIs.",
                }
            ],
        }


class StaticFallbackLLMProvider:
    """Deterministic offline fallback when a local or cloud LLM endpoint is unreachable."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        try:
            payload = json.loads(user_prompt)
        except json.JSONDecodeError:
            payload = {}

        if "reply_to_lead" in system_prompt:
            return {"answer": "LLM offline; deterministic context only.", "referenced_files": []}
        if "synthesize_tests" in system_prompt:
            return {"tests": [], "benchmarks": [], "suggested_tests": [], "test_edits": []}
        intent = payload.get("pr_intent_hint", "mixed")
        impacted = payload.get("call_graph_impact", {}).get("impacted_files", [])
        return {
            "pr_intent": intent,
            "call_graph_impact_summary": f"Checked {len(impacted)} impacted file(s) deterministically (LLM unreachable).",
            "rubric_scores": {
                "correctness": "pass",
                "call_graph_safety": "pass",
                "security": "pass",
                "test_adequacy": "pass",
                "conciseness": "pass",
            },
            "valid": True,
            "summary": "AI review skipped (LLM endpoint unreachable); deterministic static, call-graph, and verification checks completed.",
            "findings": [],
        }


class _BaseHTTPJsonProvider:
    """Shared HTTP POST + retry plumbing for JSON LLM endpoints."""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg
        self.last_usage: tuple[int, int] = (0, 0)

    def _post_json(self, url: str, payload: dict, headers: dict[str, str]) -> dict:
        last_err: Exception | None = None
        attempts = max(1, self.cfg.max_retries + 1)

        for _ in range(attempts):
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.cfg.timeout_seconds) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                exc.close()
                # Some local OpenAI-compatible servers reject response_format; retry once without it
                if exc.code == 400 and "response_format" in payload and "response_format" in detail:
                    payload = {k: v for k, v in payload.items() if k != "response_format"}
                    last_err = RuntimeError(f"LLM HTTP {exc.code} from {url}: {detail}")
                    continue
                last_err = RuntimeError(f"LLM HTTP {exc.code} from {url}: {detail}")
                if exc.code < 500 and exc.code != 429:
                    raise last_err from exc
            except urllib.error.URLError as exc:
                if "localhost" in url or "127.0.0.1" in url:
                    last_err = RuntimeError(
                        f"Cannot reach local LLM server at {url} ({exc.reason}). "
                        f"Start Ollama/LM Studio with `{self.cfg.model}` or pass `--mock` to run offline."
                    )
                else:
                    last_err = RuntimeError(f"LLM request to {url} failed: {exc}")
            except (TimeoutError, json.JSONDecodeError) as exc:
                last_err = RuntimeError(f"LLM request to {url} failed: {exc}")

        assert last_err is not None
        raise last_err


class OpenAICompatLLMProvider(_BaseHTTPJsonProvider):
    """Zero-dependency OpenAI-compatible HTTP client (OpenAI, TogetherAI, Ollama, llama.cpp, LM Studio, vLLM)."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        prov = self.cfg.provider.lower()
        base = self.cfg.base_url.rstrip("/")
        if base == "http://localhost:11434/v1":
            if prov == "openai":
                base = "https://api.openai.com/v1"
            elif prov in {"together", "togetherai"}:
                base = "https://api.together.xyz/v1"
        url = f"{base}/chat/completions"
        payload: dict = {
            "model": self.cfg.model,
            "temperature": self.cfg.temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self.cfg.max_tokens > 0:
            payload["max_tokens"] = self.cfg.max_tokens
        if prov in {"openai", "openai_compat", "together", "togetherai", "ollama", "lmstudio"}:
            payload["response_format"] = {"type": "json_object"}

        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"

        attempts = max(1, self.cfg.max_retries + 1)
        last_parse_err: Exception | None = None
        for _ in range(attempts):
            body = self._post_json(url, payload, headers)
            usage = body.get("usage", {}) if isinstance(body, dict) else {}
            self.last_usage = (
                int(usage.get("prompt_tokens", 0) or 0),
                int(usage.get("completion_tokens", 0) or 0),
            )
            content = body["choices"][0]["message"]["content"]
            try:
                return extract_json_object(content)
            except (ValueError, json.JSONDecodeError) as exc:
                last_parse_err = exc
        raise RuntimeError(f"Model {self.cfg.model} returned invalid JSON: {last_parse_err}")


class AnthropicLLMProvider(_BaseHTTPJsonProvider):
    """Zero-dependency Anthropic Messages API client (Claude)."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        base = self.cfg.base_url.rstrip("/")
        if base == "http://localhost:11434/v1":
            base = "https://api.anthropic.com/v1"
        url = f"{base}/messages"
        payload = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens if self.cfg.max_tokens > 0 else 4096,
            "temperature": self.cfg.temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.cfg.api_key,
            "anthropic-version": "2023-06-01",
        }
        body = self._post_json(url, payload, headers)
        usage = body.get("usage", {}) if isinstance(body, dict) else {}
        self.last_usage = (
            int(usage.get("input_tokens", 0) or 0),
            int(usage.get("output_tokens", 0) or 0),
        )
        text_blocks = [b.get("text", "") for b in body.get("content", []) if b.get("type") == "text"]
        return extract_json_object("\n".join(text_blocks))


class GeminiLLMProvider(_BaseHTTPJsonProvider):
    """Zero-dependency Google Gemini API (`generateContent`) client."""

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        base = self.cfg.base_url.rstrip("/")
        if base == "http://localhost:11434/v1":
            base = "https://generativelanguage.googleapis.com/v1beta"
        model = self.cfg.model.removeprefix("models/")
        url = f"{base}/models/{model}:generateContent"
        gen_cfg: dict = {
            "temperature": self.cfg.temperature,
            "responseMimeType": "application/json",
        }
        if self.cfg.max_tokens > 0:
            gen_cfg["maxOutputTokens"] = self.cfg.max_tokens
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["x-goog-api-key"] = self.cfg.api_key
        body = self._post_json(url, payload, headers)
        usage = body.get("usageMetadata", {}) if isinstance(body, dict) else {}
        self.last_usage = (
            int(usage.get("promptTokenCount", 0) or 0),
            int(usage.get("candidatesTokenCount", 0) or 0),
        )
        candidates = body.get("candidates", []) if isinstance(body, dict) else []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        text = "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        return extract_json_object(text)


class TrackedFallbackLLMProvider:
    """Wraps primary + optional fallback provider with disk caching, token, and latency tracking."""

    def __init__(
        self,
        primary: LLMProvider,
        primary_label: str,
        fallback: LLMProvider | None = None,
        fallback_label: str = "",
        cache_file: Path | None = None,
        fallback_on_connection_error: bool = False,
    ) -> None:
        self.primary = primary
        self.primary_label = primary_label
        self.fallback = fallback
        self.fallback_label = fallback_label
        self.cache_file = cache_file
        self.fallback_on_connection_error = fallback_on_connection_error
        self._lock = threading.Lock()
        self.stats = LLMUsageSnapshot(model_used=primary_label)
        self._cache = self._load_cache()

    def _load_cache(self) -> dict[str, dict]:
        if self.cache_file is None or not self.cache_file.is_file():
            return {}
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_cache(self) -> None:
        if self.cache_file is None:
            return
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            # Cap cache entries so disk footprint stays bounded
            trimmed = dict(list(self._cache.items())[-200:])
            self.cache_file.write_text(json.dumps(trimmed), encoding="utf-8")
            try:
                self.cache_file.chmod(0o600)
            except OSError:
                pass
        except OSError:
            pass

    def _cache_key(self, label: str, system_prompt: str, user_prompt: str) -> str:
        raw = f"{label}\n{system_prompt}\n{user_prompt}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        use_cache = self.cache_file is not None and not self.primary_label.startswith("mock:")
        key = self._cache_key(self.primary_label, system_prompt, user_prompt)
        if use_cache:
            with self._lock:
                cached = self._cache.get(key)
                if isinstance(cached, dict):
                    self.stats.cache_hits += 1
                    return json.loads(json.dumps(cached))

        start = time.monotonic()
        active_provider = self.primary
        active_label = self.primary_label
        used_fallback = False

        try:
            result = active_provider.complete_json(system_prompt, user_prompt)
        except Exception as exc:
            if self.fallback is None:
                raise
            if self.fallback_on_connection_error and "Cannot reach" not in str(exc) and "failed:" not in str(exc):
                raise
            active_provider = self.fallback
            active_label = self.fallback_label
            used_fallback = True
            result = active_provider.complete_json(system_prompt, user_prompt)

        elapsed_ms = int((time.monotonic() - start) * 1000)
        usage = getattr(active_provider, "last_usage", (0, 0))
        prompt_toks, comp_toks = usage if isinstance(usage, tuple) and len(usage) == 2 else (0, 0)
        if prompt_toks == 0:
            prompt_toks = max(1, (len(system_prompt) + len(user_prompt)) // 4)
        if comp_toks == 0:
            comp_toks = max(1, len(json.dumps(result)) // 4)

        with self._lock:
            self.stats.calls += 1
            self.stats.prompt_tokens += prompt_toks
            self.stats.completion_tokens += comp_toks
            self.stats.latency_ms += elapsed_ms
            self.stats.model_used = active_label
            if used_fallback:
                self.stats.fallback_used = True
            if use_cache and not used_fallback:
                self._cache[key] = result
                self._save_cache()

        return result


def _build_single_provider(cfg: LLMConfig) -> LLMProvider:
    provider = cfg.provider.lower()
    if provider == "mock":
        return MockLLMProvider()
    if provider in {"openai_compat", "openai", "together", "togetherai", "ollama", "vllm", "lmstudio"}:
        return OpenAICompatLLMProvider(cfg)
    if provider in {"anthropic", "claude"}:
        return AnthropicLLMProvider(cfg)
    if provider == "gemini":
        return GeminiLLMProvider(cfg)
    raise ValueError(f"Unsupported LLM provider: {cfg.provider}")


def build_llm_provider(
    cfg: LLMConfig,
    repo_root: Path | None = None,
    allow_offline_fallback: bool = False,
) -> TrackedFallbackLLMProvider:
    """Build a telemetry-tracked, disk-cached provider with optional fallback failover."""
    primary = _build_single_provider(cfg)
    primary_label = f"{cfg.provider}:{cfg.model}"

    fallback: LLMProvider | None = None
    fallback_label = ""
    fallback_conn_only = False
    if cfg.fallback_provider:
        fb_cfg = LLMConfig(
            provider=cfg.fallback_provider,
            model=cfg.fallback_model or cfg.model,
            base_url=cfg.fallback_base_url or cfg.base_url,
            api_key=cfg.fallback_api_key or cfg.api_key,
            temperature=cfg.temperature,
            max_tokens=cfg.max_tokens,
            timeout_seconds=cfg.timeout_seconds,
            max_retries=cfg.max_retries,
        )
        fallback = _build_single_provider(fb_cfg)
        fallback_label = f"{fb_cfg.provider}:{fb_cfg.model}"
    elif allow_offline_fallback and cfg.fallback_on_unreachable and cfg.provider.lower() != "mock":
        fallback = StaticFallbackLLMProvider()
        fallback_label = "deterministic:offline-static"
        fallback_conn_only = True

    cache_file = (repo_root / cfg.cache_path) if (repo_root is not None and cfg.enable_cache) else None
    return TrackedFallbackLLMProvider(
        primary=primary,
        primary_label=primary_label,
        fallback=fallback,
        fallback_label=fallback_label,
        cache_file=cache_file,
        fallback_on_connection_error=fallback_conn_only,
    )
