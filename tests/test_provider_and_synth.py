import tempfile
import unittest
from pathlib import Path

from pr_sqa.config import LLMConfig, TestsConfig
from pr_sqa.llm.provider import (
    AnthropicLLMProvider,
    MockLLMProvider,
    OpenAICompatLLMProvider,
    build_llm_provider,
    extract_json_object,
)
from pr_sqa.models import CallGraphImpact, ContextBundle, DiffBundle, FileDiff
from pr_sqa.pipeline.test_synth import synthesize_tests


class _BrokenAndValidSynthLLM:
    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "tests": [
                {
                    "filename": "../evil_name.py",
                    "kind": "unit_test",
                    "rationale": "Valid test with sanitized name",
                    "content": "import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, 1)\n",
                },
                {
                    "filename": "broken.py",
                    "kind": "unit_test",
                    "rationale": "Should be skipped due to syntax error",
                    "content": "def broken(:\n    pass",
                },
            ],
            "benchmarks": [
                {
                    "filename": "latency.py",
                    "kind": "benchmark",
                    "rationale": "Latency micro-benchmark",
                    "content": "print('ok')\n",
                }
            ],
        }


class TestProviderAndSynth(unittest.TestCase):
    def test_extract_json_object_handles_fences_and_prose(self) -> None:
        self.assertEqual(extract_json_object('{"a": 1}'), {"a": 1})
        self.assertEqual(extract_json_object('```json\n{"a": 2}\n```'), {"a": 2})
        self.assertEqual(extract_json_object('Here is the result:\n{"a": 3}\nDone.'), {"a": 3})

    def test_build_llm_provider_variants(self) -> None:
        self.assertIsInstance(build_llm_provider(LLMConfig(provider="mock")).primary, MockLLMProvider)
        self.assertIsInstance(build_llm_provider(LLMConfig(provider="ollama")).primary, OpenAICompatLLMProvider)
        self.assertIsInstance(build_llm_provider(LLMConfig(provider="anthropic")).primary, AnthropicLLMProvider)
        with self.assertRaises(ValueError):
            build_llm_provider(LLMConfig(provider="unknown_xyz"))

    def test_synthesize_tests_validates_syntax_sanitizes_and_creates_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = ContextBundle(
                diff=DiffBundle(
                    base_ref="HEAD~1",
                    head_ref="HEAD",
                    files=[FileDiff(path="app.py", status="modified", added_lines=100, removed_lines=0)],
                ),
                call_graph=CallGraphImpact(),
            )
            cfg = TestsConfig(persistence_mode="auto", complexity_threshold_lines=80)
            artifacts = synthesize_tests(root, ctx, _BrokenAndValidSynthLLM(), cfg)

            self.assertEqual(len(artifacts), 2)
            self.assertEqual(artifacts[0].path, "tests/generated/test_evil_name.py")
            self.assertEqual(artifacts[0].persistence, "permanent")
            self.assertEqual(artifacts[1].path, "tests/generated/bench_latency.py")
            self.assertTrue((root / "tests/generated/__init__.py").exists())


if __name__ == "__main__":
    unittest.main()
