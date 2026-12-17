from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import tomllib
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from pr_sqa.cli import main
from pr_sqa.config import LLMConfig, ReviewConfig, TestsConfig
from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.context.diff_parser import parse_unified_diff
from pr_sqa.context.static_checks import run_static_checks
from pr_sqa.llm.provider import (
    AnthropicLLMProvider,
    OpenAICompatLLMProvider,
    build_llm_provider,
)
from pr_sqa.models import (
    AnalysisResult,
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    FileDiff,
    Finding,
    PRReport,
    VerificationResult,
)
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.reporter import (
    REPORT_MARKER,
    publish_github_comment,
    publish_github_inline_comments,
    write_github_step_summary,
)
from pr_sqa.pipeline.test_synth import synthesize_tests


class _StubSynthLLM:
    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "tests": [
                {
                    "filename": "test_dup.py",
                    "kind": "unit_test",
                    "rationale": "empty stub should be skipped",
                    "content": "x = 1\n",
                },
                {
                    "filename": "test_dup.py",
                    "kind": "unit_test",
                    "rationale": "first real test",
                    "content": "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): pass\n",
                },
                {
                    "filename": "test_dup.py",
                    "kind": "unit_test",
                    "rationale": "second real test with same name",
                    "content": "import unittest\nclass B(unittest.TestCase):\n    def test_b(self): pass\n",
                },
            ],
            "benchmarks": [],
        }


class _FakeHTTPResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._data = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestHTTPFallbackAndSuppressions(unittest.TestCase):
    def test_http_providers_retry_and_fallback_chain(self) -> None:
        attempts = {"oai": 0}

        def _fake_urlopen(req, timeout=60):
            url = req.full_url
            if "/dead/" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b'{"error":"model deprecated"}'))
            if url.endswith("/chat/completions"):
                attempts["oai"] += 1
                if attempts["oai"] == 1:
                    raise urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO(b'{"error":"transient"}'))
                return _FakeHTTPResponse(
                    200,
                    {
                        "choices": [{"message": {"content": '{"valid": true, "summary": "OK via OpenAI", "findings": []}'}}],
                        "usage": {"prompt_tokens": 111, "completion_tokens": 22},
                    },
                )
            if url.endswith("/messages"):
                return _FakeHTTPResponse(
                    200,
                    {
                        "content": [{"type": "text", "text": '{"valid": true, "summary": "OK via Anthropic", "findings": []}'}],
                        "usage": {"input_tokens": 75, "output_tokens": 15},
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            oai_cfg = LLMConfig(provider="openai_compat", model="gpt-4o-mini", base_url="https://api.example/v1", max_retries=1)
            oai = OpenAICompatLLMProvider(oai_cfg)
            res = oai.complete_json("sys", "{}")
            self.assertEqual(res["summary"], "OK via OpenAI")
            self.assertEqual(oai.last_usage, (111, 22))
            self.assertEqual(attempts["oai"], 2)

            ant_cfg = LLMConfig(provider="anthropic", model="claude-3-5-sonnet", base_url="https://api.example/v1", api_key="k")
            ant = AnthropicLLMProvider(ant_cfg)
            ant_res = ant.complete_json("sys", "{}")
            self.assertEqual(ant_res["summary"], "OK via Anthropic")
            self.assertEqual(ant.last_usage, (75, 15))

            fb_cfg = LLMConfig(
                provider="openai_compat",
                model="deprecated-model",
                base_url="https://api.example/dead/v1",
                max_retries=0,
                fallback_provider="mock",
                fallback_model="local-mock",
            )
            tracked = build_llm_provider(fb_cfg)
            fb_res = tracked.complete_json("sys", '{"changed_files": []}')
            self.assertTrue(fb_res["valid"])
            self.assertTrue(tracked.stats.fallback_used)
            self.assertEqual(tracked.stats.model_used, "mock:local-mock")

    def test_inline_ignore_and_review_ignore_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text(
                "import os  # pr-sqa: ignore[PY-UNUSED-IMPORT]\n"
                "def risky():\n"
                "    # pr-sqa: ignore\n"
                "    os.system('echo hi')\n",
                encoding="utf-8",
            )
            raw_diff = (
                "diff --git a/mod.py b/mod.py\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/mod.py\n"
                "@@ -0,0 +1,4 @@\n"
                "+import os  # pr-sqa: ignore[PY-UNUSED-IMPORT]\n"
                "+def risky():\n"
                "+    # pr-sqa: ignore\n"
                "+    os.system('echo hi')\n"
            )
            diff = parse_unified_diff(raw_diff)
            self.assertEqual(run_static_checks(root, diff), [])

            ctx = ContextBundle(
                diff=diff,
                call_graph=CallGraphImpact(),
                static_findings=[
                    Finding(
                        category="conciseness",
                        severity="advisory",
                        file_path="mod.py",
                        summary="long",
                        explanation="long",
                        source="static",
                        rule_id="PY-LONG-FUNCTION",
                    )
                ],
            )
            analysis = analyze_pr(
                ctx,
                build_llm_provider(LLMConfig(provider="mock")),
                ReviewConfig(ignore_rules=["PY-LONG-FUNCTION", "CONCISENESS"], custom_instructions="Keep it minimal"),
            )
            self.assertEqual(analysis.findings, [])

    def test_call_graph_ignores_noisy_builtins_without_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("class Store:\n    def get(self, k):\n        return k\n", encoding="utf-8")
            (root / "b.py").write_text("def lookup(d):\n    return d.get('x')\n", encoding="utf-8")

            cg = CallGraphIndex()
            cg.index_repository(root, use_cache=False)
            impact = cg.analyze_impact(["a.py"], max_depth=2)
            self.assertEqual(impact.impacted_files, ["a.py"])

    def test_test_synth_skips_non_test_stub_and_deduplicates_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = ContextBundle(
                diff=DiffBundle(
                    base_ref="a",
                    head_ref="b",
                    files=[FileDiff(path="app.py", status="modified", added_lines=3, removed_lines=0)],
                ),
                call_graph=CallGraphImpact(),
            )
            arts = synthesize_tests(root, ctx, _StubSynthLLM(), TestsConfig())
            self.assertEqual([a.path for a in arts], [".pr-sqa/generated_tests/test_dup.py", ".pr-sqa/generated_tests/test_dup_2.py"])

    def test_github_comment_upsert_inline_and_step_summary(self) -> None:
        calls: list[tuple[str, str]] = []

        def _fake_urlopen(req, timeout=20):
            calls.append((req.get_method(), req.full_url))
            if req.get_method() == "GET":
                return _FakeHTTPResponse(200, [{"id": 99, "body": f"{REPORT_MARKER}\nold"}])
            return _FakeHTTPResponse(201, {"id": 100})

        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            env = {
                "GITHUB_TOKEN": "tok",
                "GITHUB_REPOSITORY": "org/repo",
                "PR_NUMBER": "42",
                "GITHUB_STEP_SUMMARY": str(summary_file),
            }
            with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                self.assertTrue(publish_github_comment(f"{REPORT_MARKER}\nupdated", upsert=True))
                report = PRReport(
                    verdict="PASS",
                    markdown="ok",
                    analysis=AnalysisResult(
                        valid=True,
                        summary="ok",
                        findings=[
                            Finding(
                                category="optimization",
                                severity="advisory",
                                file_path="app.py",
                                line=10,
                                summary="tip",
                                explanation="detail",
                                suggestion="try this",
                            )
                        ],
                    ),
                    generated_artifacts=[],
                    verification=VerificationResult(mode="local"),
                )
                diff = DiffBundle(
                    base_ref="a",
                    head_ref="b",
                    files=[FileDiff(path="app.py", status="modified", added_lines=1, removed_lines=0, added_line_numbers=[10])],
                )
                self.assertTrue(publish_github_inline_comments(report, diff))
                self.assertTrue(write_github_step_summary("summary-entry"))

            self.assertIn(("PATCH", "https://api.github.com/repos/org/repo/issues/comments/99"), calls)
            self.assertIn(("POST", "https://api.github.com/repos/org/repo/pulls/42/reviews"), calls)
            self.assertIn("summary-entry", summary_file.read_text(encoding="utf-8"))

    def test_cli_clean_and_format_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".pr-sqa" / "generated_tests").mkdir(parents=True)
            (root / ".pr-sqa" / "generated_tests" / "test_x.py").write_text("", encoding="utf-8")
            (root / ".pr-sqa" / "cache").mkdir(parents=True)
            (root / ".pr-sqa" / "cache" / "cg.json").write_text("{}", encoding="utf-8")

            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main(["clean", "--repo", str(root)]), 0)
            self.assertFalse((root / ".pr-sqa" / "generated_tests").exists())
            self.assertTrue((root / ".pr-sqa" / "cache").exists())

            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main(["clean", "--repo", str(root), "--all"]), 0)
            self.assertFalse((root / ".pr-sqa").exists())

    def test_cli_use_preset_and_check_auto_detect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
            (repo / "tests").mkdir()
            (repo / "tests" / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (repo / "app.py").write_text("def x():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main(["use", "unsloth-qwen", "--repo", str(repo)]), 0)
            parsed = tomllib.loads((repo / "pr-sqa.toml").read_text(encoding="utf-8"))
            self.assertEqual(parsed["llm"]["provider"], "ollama")
            self.assertIn("unsloth/Qwen", parsed["llm"]["model"])

            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main(["use", "openai", "--repo", str(repo)]), 0)
            parsed = tomllib.loads((repo / "pr-sqa.toml").read_text(encoding="utf-8"))
            self.assertEqual(parsed["llm"]["provider"], "openai_compat")

            # Dirty working tree should auto-run check against WORKING and save .pr-sqa/last_report.md
            (repo / "app.py").write_text("def x():\n    return 2\n", encoding="utf-8")
            with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                rc = main(["check", "--repo", str(repo), "--mock"])
            self.assertEqual(rc, 0)
            self.assertTrue((repo / ".pr-sqa" / "last_report.md").exists())

    def test_local_llm_response_format_fallback_and_connection_hint(self) -> None:
        seen_payloads: list[dict] = []

        def _fake_urlopen(req, timeout=60):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            if "response_format" in payload:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":"response_format is not supported"}'),
                )
            return _FakeHTTPResponse(
                200,
                {"choices": [{"message": {"content": '{"valid": true, "summary": "Retried cleanly", "findings": []}'}}]},
            )

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            cfg = LLMConfig(provider="ollama", model="unsloth-qwen", base_url="http://localhost:11434/v1", max_retries=1)
            provider = OpenAICompatLLMProvider(cfg)
            res = provider.complete_json("sys", "{}")
            self.assertEqual(res["summary"], "Retried cleanly")
            self.assertEqual(len(seen_payloads), 2)
            self.assertNotIn("response_format", seen_payloads[1])

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
            cfg = LLMConfig(provider="ollama", model="hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M", max_retries=0)
            with self.assertRaises(RuntimeError) as ctx_err:
                OpenAICompatLLMProvider(cfg).complete_json("sys", "{}")
            self.assertIn("--mock", str(ctx_err.exception))


if __name__ == "__main__":
    unittest.main()
