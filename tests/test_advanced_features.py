import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pr_sqa.config import LLMConfig, PRSqaConfig, RunnerConfig, ReviewConfig, TestsConfig, load_config
from pr_sqa.context.collector import _read_learnings
from pr_sqa.context.dependency_audit import parse_npm_audit_json, parse_pip_audit_json
from pr_sqa.llm.provider import (
    OpenAICompatLLMProvider,
    TrackedFallbackLLMProvider,
    extract_json_object,
)
from pr_sqa.pipeline.orchestrator import _is_local_llm
from pr_sqa.pipeline.runner import _local_env, run_verification
from pr_sqa.models import (
    AnalysisResult,
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    FileDiff,
    Finding,
    VerificationResult,
)
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.coverage_tracker import (
    _compute_diff_coverage,
    parse_go_coverprofile_hits,
    parse_lcov_hits,
)
from pr_sqa.pipeline.evals import format_eval_markdown, run_eval_suite
from pr_sqa.pipeline.reporter import (
    REPORT_MARKER,
    build_mermaid_call_graph,
    build_report,
    publish_github_check_run,
    publish_github_inline_comments,
    publish_gitlab_comment,
)
from pr_sqa.pipeline.responder import handle_pr_reply
from pr_sqa.pipeline.runner import run_verification
from pr_sqa.pipeline.test_synth import plan_and_synthesize_tests


class _CountingLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        self.calls += 1
        return {"valid": True, "summary": f"call #{self.calls}", "findings": []}


class _FakeResponse:
    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class TestAdvancedFeatures(unittest.TestCase):
    def test_llm_disk_cache_hits_on_repeat_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / ".pr-sqa/cache/llm_v1.json"
            inner = _CountingLLM()
            tracked = TrackedFallbackLLMProvider(
                primary=inner,
                primary_label="ollama:unsloth-qwen",
                cache_file=cache_file,
            )
            r1 = tracked.complete_json("sys", '{"x":1}')
            r2 = tracked.complete_json("sys", '{"x":1}')
            self.assertEqual(r1["summary"], "call #1")
            self.assertEqual(r2["summary"], "call #1")
            self.assertEqual(inner.calls, 1)
            self.assertEqual(tracked.stats.cache_hits, 1)
            self.assertTrue(cache_file.exists())

    def test_path_rules_and_learnings_remember_and_release_notes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "pr-sqa.toml").write_text(
                '[[review.path_rules]]\n'
                'pattern = "docs/**"\n'
                'strictness = "advisory"\n'
                'instructions = "Be gentle on docs."\n',
                encoding="utf-8",
            )
            (repo / "docs").mkdir()
            (repo / "docs/guide.md").write_text("# v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            (repo / "docs/guide.md").write_text("# v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "docs: update guide"], cwd=repo, check=True, capture_output=True)

            cfg = load_config(repo)
            self.assertEqual(len(cfg.review.path_rules), 1)
            self.assertEqual(cfg.review.path_rules[0].strictness, "advisory")

            # Test `@pr-sqa remember` persists learning and collector loads it
            reply = handle_pr_reply(repo, "@pr-sqa remember Never log user passwords")
            self.assertIn("Saved Team Learning", reply)
            self.assertIn("Never log user passwords", _read_learnings(repo, "pr-sqa-learnings.md"))

            rel_notes = handle_pr_reply(repo, "@pr-sqa release-notes")
            self.assertIn("Release Notes Draft", rel_notes)
            self.assertIn("docs/guide.md", rel_notes)

            # Advisory path rule downgrades blocking AI finding on docs/**
            ctx = ContextBundle(
                diff=DiffBundle("a", "b", files=[FileDiff("docs/guide.md", "modified", 1, 1)]),
                call_graph=CallGraphImpact(),
                learnings=["Never log user passwords"],
            )

            class _StrictMock:
                def complete_json(self, s, u):
                    return {
                        "valid": False,
                        "summary": "err",
                        "findings": [
                            {
                                "category": "validity",
                                "severity": "blocking",
                                "file_path": "docs/guide.md",
                                "summary": "typo",
                                "explanation": "minor",
                            }
                        ],
                    }

            res = analyze_pr(ctx, _StrictMock(), cfg.review, compact_prompts=True)
            self.assertEqual(res.findings[0].severity, "advisory")

    def test_dependency_audit_parsers_and_polyglot_coverage(self) -> None:
        pip_json = json.dumps(
            {
                "dependencies": [
                    {
                        "name": "requests",
                        "version": "2.25.0",
                        "vulns": [{"id": "CVE-2023-32681", "fix_versions": ["2.31.0"], "description": "Leak"}],
                    }
                ]
            }
        )
        pip_findings = parse_pip_audit_json(pip_json, "requirements.txt")
        self.assertEqual(len(pip_findings), 1)
        self.assertEqual(pip_findings[0].rule_id, "DEP-PIP-AUDIT")

        npm_json = json.dumps({"vulnerabilities": {"lodash": {"severity": "high"}}})
        npm_findings = parse_npm_audit_json(npm_json, "package.json")
        self.assertEqual(len(npm_findings), 1)
        self.assertEqual(npm_findings[0].rule_id, "DEP-NPM-AUDIT")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lcov = f"SF:{root}/src/app.ts\nDA:10,1\nDA:11,0\nend_of_record\n"
            hits = parse_lcov_hits(lcov, root)
            cov = _compute_diff_coverage({"src/app.ts": {10, 11}}, hits)
            self.assertEqual(cov.coverage_pct, 50.0)

        go_hits = parse_go_coverprofile_hits("mode: set\ngithub.com/org/repo/pkg.go:12.1,14.2 2 1\n")
        go_cov = _compute_diff_coverage({"pkg.go": {12, 13, 15}}, go_hits)
        self.assertEqual(go_cov.covered_lines, 2)
        self.assertEqual(go_cov.uncovered_by_file["pkg.go"], [15])

    def test_polyglot_test_synthesis_for_typescript(self) -> None:
        class _TSSynthLLM:
            def complete_json(self, s, u):
                return {
                    "tests": [
                        {
                            "filename": "price.ts",
                            "kind": "unit_test",
                            "rationale": "Test TypeScript price function",
                            "content": "import test from 'node:test';\ntest('works', () => {});\n",
                        }
                    ],
                    "benchmarks": [],
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "price.ts").write_text("export const p = () => 1;\n", encoding="utf-8")
            ctx = ContextBundle(
                diff=DiffBundle("a", "b", files=[FileDiff("price.ts", "modified", 1, 0)]),
                call_graph=CallGraphImpact(),
            )
            outcome = plan_and_synthesize_tests(root, ctx, _TSSynthLLM(), TestsConfig())
            self.assertEqual(len(outcome.artifacts), 1)
            self.assertEqual(outcome.artifacts[0].path, ".pr-sqa/generated_tests/price.test.ts")

    def test_mermaid_walkthrough_check_run_gitlab_and_inline_suggestion(self) -> None:
        ctx = ContextBundle(
            diff=DiffBundle("a", "b", files=[FileDiff("core.py", "modified", 2, 1, changed_symbols=["def f():"])]),
            call_graph=CallGraphImpact(
                downstream_callers={"core.py::f": ["api.py::handle"]},
                affected_test_files=["tests/test_core.py"],
            ),
        )
        mermaid = build_mermaid_call_graph(ctx)
        self.assertIn("flowchart LR", mermaid)
        self.assertIn("api.py", mermaid)

        report = build_report(
            ctx,
            AnalysisResult(
                valid=True,
                summary="Good",
                findings=[
                    Finding(
                        category="optimization",
                        severity="advisory",
                        file_path="core.py",
                        line=2,
                        summary="Use set",
                        explanation="Faster",
                        code_suggestion="items = set(items)",
                    )
                ],
            ),
            [],
            VerificationResult(mode="local"),
            ReviewConfig(mermaid_diagram=True, walkthrough_table=True),
        )
        self.assertIn("### Walkthrough", report.markdown)
        self.assertIn("Call-Graph Impact Diagram", report.markdown)

        seen_requests: list[tuple[str, str, dict]] = []

        def _fake_url(req, timeout=30):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            seen_requests.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET":
                return _FakeResponse(200, [{"id": 5, "body": f"{REPORT_MARKER}\nold"}])
            return _FakeResponse(201, {"id": 6})

        diff = DiffBundle("a", "b", files=[FileDiff("core.py", "modified", 1, 0, added_line_numbers=[2])])
        env = {
            "GITHUB_TOKEN": "gh",
            "GITHUB_REPOSITORY": "o/r",
            "PR_NUMBER": "1",
            "GITLAB_TOKEN": "gl",
            "CI_PROJECT_ID": "9",
            "CI_MERGE_REQUEST_IID": "3",
        }
        with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=_fake_url):
            self.assertTrue(publish_github_inline_comments(report, diff))
            self.assertTrue(publish_github_check_run(report, "deadbeef1234"))
            self.assertTrue(publish_gitlab_comment(report.markdown))

        urls = [u for _, u, _ in seen_requests]
        self.assertTrue(any(u.endswith("/check-runs") for u in urls))
        self.assertTrue(any("/merge_requests/3/notes/5" in u for u in urls))
        review_bodies = [b for _, u, b in seen_requests if u.endswith("/reviews")]
        self.assertIn("```suggestion", review_bodies[0]["comments"][0]["body"])

    def test_docker_compose_runner_invokes_up_and_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.test.yml").write_text("services:\n  app:\n    image: python:3.12\n", encoding="utf-8")
            cfg = RunnerConfig(
                mode="docker",
                docker_compose_file="docker-compose.test.yml",
                docker_compose_service="app",
                unit_test_cmd="echo unit",
                integration_test_cmd="echo int",
                measure_diff_coverage=False,
            )
            with (
                patch("shutil.which", return_value="/usr/bin/docker"),
                patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="ok", stderr="")) as mock_run,
            ):
                res = run_verification(root, cfg, artifacts=[])
            self.assertTrue(res.all_passed)
            cmds = [call.args[0] for call in mock_run.call_args_list]
            self.assertTrue(any("compose" in c and "run" in c for c in cmds))
            self.assertTrue(any("compose" in c and "down" in c for c in cmds))

    def test_eval_suite_runs_and_formats_scorecard(self) -> None:
        cfg = PRSqaConfig(llm=LLMConfig(provider="mock", max_tool_steps=0))
        with tempfile.TemporaryDirectory() as tmp:
            report = run_eval_suite(Path(tmp), config=cfg)
        self.assertEqual(report.total, 4)
        self.assertGreaterEqual(report.passed, 2)
        md = format_eval_markdown(report)
        self.assertIn("pr-sqa Eval Benchmark", md)

    def test_local_llm_detection_think_stripping_and_max_tokens(self) -> None:
        raw = '<think>considering {fake: true}</think>\n```json\n{"valid": true, "findings": []}\n```'
        self.assertEqual(extract_json_object(raw), {"valid": True, "findings": []})
        self.assertTrue(_is_local_llm(LLMConfig(provider="ollama", base_url="http://localhost:11434/v1")))
        self.assertTrue(_is_local_llm(LLMConfig(provider="openai_compat", base_url="http://127.0.0.1:18080/v1")))
        self.assertFalse(_is_local_llm(LLMConfig(provider="mock", base_url="http://localhost:11434/v1")))
        self.assertFalse(_is_local_llm(LLMConfig(provider="openai_compat", base_url="https://api.openai.com/v1")))

        sent_bodies: list[dict] = []

        class _Resp:
            def read(self) -> bytes:
                return json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

        def _fake_urlopen(req, timeout=60):
            sent_bodies.append(json.loads(req.data.decode("utf-8")))
            return _Resp()

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            OpenAICompatLLMProvider(LLMConfig(provider="openai_compat", max_tokens=1234)).complete_json("s", "u")
        self.assertEqual(sent_bodies[0]["max_tokens"], 1234)

        with patch.dict(os.environ, {"PR_SQA_LLM_PROVIDER": "openai_compat", "PR_SQA_LLM_API_KEY": "secret"}):
            cleaned_env = _local_env(Path.cwd())
        self.assertNotIn("PR_SQA_LLM_PROVIDER", cleaned_env)
        self.assertNotIn("PR_SQA_LLM_API_KEY", cleaned_env)

    def test_synthesized_test_failure_advisory_unless_strict(self) -> None:
        from pr_sqa.models import SuiteRunResult

        ctx = ContextBundle(diff=DiffBundle("a", "b", files=[FileDiff("x.py", "modified", 1, 0)]), call_graph=CallGraphImpact())
        analysis = AnalysisResult(valid=True, summary="ok")
        verif = VerificationResult(
            mode="local",
            suites=[
                SuiteRunResult(name="unit-tests", command="pytest", passed=True, exit_code=0, duration_seconds=0.1),
                SuiteRunResult(
                    name="synthesized-tests (.pr-sqa/generated_tests)",
                    command="pytest",
                    passed=False,
                    exit_code=1,
                    duration_seconds=0.1,
                    stderr="AttributeError: draft mismatch",
                ),
            ],
        )
        pragmatic = build_report(ctx, analysis, [], verif, ReviewConfig(block_on_synthesized_test_failure=False))
        self.assertEqual(pragmatic.verdict, "PASS")
        strict = build_report(ctx, analysis, [], verif, ReviewConfig(block_on_synthesized_test_failure=True))
        self.assertEqual(strict.verdict, "CHANGES_REQUESTED")


if __name__ == "__main__":
    unittest.main()
