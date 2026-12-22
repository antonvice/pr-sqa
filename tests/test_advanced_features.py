import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pr_sqa.cli import main as cli_main
from pr_sqa.config import LLMConfig, PRSqaConfig, RunnerConfig, ReviewConfig, TestsConfig, load_config
from pr_sqa.context.collector import _read_learnings, resolve_linked_ticket
from pr_sqa.context.contract_check import check_openapi_diff, check_proto_diff
from pr_sqa.context.dependency_audit import parse_npm_audit_json, parse_pip_audit_json
from pr_sqa.llm.provider import (
    AnthropicLLMProvider,
    GeminiLLMProvider,
    OpenAICompatLLMProvider,
    TrackedFallbackLLMProvider,
    build_llm_provider,
    extract_json_object,
)
from pr_sqa.models import (
    AnalysisResult,
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    FileDiff,
    Finding,
    PathSuiteRule,
    VerificationResult,
)
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.coverage_tracker import (
    _compute_diff_coverage,
    parse_go_coverprofile_hits,
    parse_lcov_hits,
)
from pr_sqa.pipeline.evals import format_eval_markdown, run_eval_suite
from pr_sqa.pipeline.orchestrator import _is_local_llm
from pr_sqa.pipeline.reporter import (
    REPORT_MARKER,
    build_mermaid_call_graph,
    build_report,
    publish_azure_devops_comment,
    publish_bitbucket_comment,
    publish_gitea_comment,
    publish_github_check_run,
    publish_github_inline_comments,
    publish_gitlab_comment,
)
from pr_sqa.pipeline.responder import handle_pr_reply
from pr_sqa.pipeline.runner import _local_env, run_verification
from pr_sqa.pipeline.test_synth import _extract_ast_signature_cards, plan_and_synthesize_tests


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
        self.assertEqual(report.total, 10)
        self.assertGreaterEqual(report.passed, 5)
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

    def test_cloud_providers_gemini_openai_togetherai_claude_and_env_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"GEMINI_API_KEY": "g-key", "PR_SQA_LLM_PROVIDER": "gemini"}, clear=False):
                cfg_g = load_config(root)
                self.assertEqual(cfg_g.llm.api_key, "g-key")
                self.assertIn("generativelanguage.googleapis.com", cfg_g.llm.base_url)
            with patch.dict(os.environ, {"TOGETHER_API_KEY": "t-key", "PR_SQA_LLM_PROVIDER": "togetherai"}, clear=False):
                cfg_t = load_config(root)
                self.assertEqual(cfg_t.llm.api_key, "t-key")
                self.assertIn("api.together.xyz", cfg_t.llm.base_url)
            with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "a-key", "PR_SQA_LLM_PROVIDER": "claude"}, clear=False):
                cfg_c = load_config(root)
                self.assertEqual(cfg_c.llm.api_key, "a-key")
                self.assertIn("api.anthropic.com", cfg_c.llm.base_url)

        seen: list[str] = []

        def _fake_url(req, timeout=60):
            url = req.full_url
            seen.append(url)
            if ":generateContent" in url:
                body = {"candidates": [{"content": {"parts": [{"text": '{"valid": true}'}]}}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}
            elif "/messages" in url:
                body = {"content": [{"type": "text", "text": '{"valid": true}'}], "usage": {"input_tokens": 7, "output_tokens": 2}}
            else:
                body = {"choices": [{"message": {"content": '{"valid": true}'}}], "usage": {"prompt_tokens": 4, "completion_tokens": 1}}

            class _Resp:
                def read(self) -> bytes:
                    return json.dumps(body).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return None

            return _Resp()

        with patch("urllib.request.urlopen", side_effect=_fake_url):
            self.assertEqual(GeminiLLMProvider(LLMConfig(provider="gemini", model="gemini-2.5-flash", api_key="gk")).complete_json("s", "u"), {"valid": True})
            self.assertEqual(OpenAICompatLLMProvider(LLMConfig(provider="togetherai", model="Qwen/Qwen2.5-Coder-32B-Instruct", api_key="tk")).complete_json("s", "u"), {"valid": True})
            self.assertEqual(AnthropicLLMProvider(LLMConfig(provider="claude", model="claude-sonnet-4-20250514", api_key="ak")).complete_json("s", "u"), {"valid": True})

        self.assertTrue(any(":generateContent" in u for u in seen))
        self.assertTrue(any("api.together.xyz" in u for u in seen))
        self.assertTrue(any("api.anthropic.com" in u for u in seen))

    def test_offline_static_fallback_and_auth_error_propagation(self) -> None:
        import urllib.error

        cfg = LLMConfig(provider="ollama", model="qwen", fallback_on_unreachable=True, max_retries=0)
        provider = build_llm_provider(cfg, allow_offline_fallback=True)
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")):
            res = provider.complete_json("sys", '{"changed_files": []}')
        self.assertTrue(res["valid"])
        self.assertTrue(provider.stats.fallback_used)
        self.assertEqual(provider.stats.model_used, "deterministic:offline-static")

        err_401 = urllib.error.HTTPError("https://api.openai.com/v1/chat/completions", 401, "Unauthorized", {}, None)
        strict_prov = build_llm_provider(LLMConfig(provider="openai", model="gpt-4o-mini", fallback_on_unreachable=True, max_retries=0), allow_offline_fallback=True)
        with patch("urllib.request.urlopen", side_effect=err_401):
            with self.assertRaises(RuntimeError):
                strict_prov.complete_json("sys", "{}")

    def test_ast_signature_cards_and_skip_synth_if_tested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cfg.py").write_text("class Item:\n    count: int = 1\ndef build(x: int) -> int:\n    return x\n", encoding="utf-8")
            (root / "test_cfg.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n", encoding="utf-8")
            ctx = ContextBundle(
                diff=DiffBundle("a", "b", files=[FileDiff("cfg.py", "modified", 2, 0), FileDiff("test_cfg.py", "modified", 2, 0)]),
                call_graph=CallGraphImpact(),
            )
            cards = _extract_ast_signature_cards(root, ctx)
            self.assertIn("cfg.py", cards)
            self.assertTrue(any("class Item(fields=['count']" in s for s in cards["cfg.py"]))
            outcome = plan_and_synthesize_tests(
                root,
                ctx=ctx,
                llm=build_llm_provider(LLMConfig(provider="mock")),
                cfg=TestsConfig(skip_synth_if_tested=True),
            )
            self.assertEqual(outcome.artifacts, [])

    def test_monorepo_path_suites_ticket_scope_and_gitea_bitbucket_publishers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RunnerConfig(
                mode="local",
                unit_test_cmd="python3 -c 'print(1)'",
                integration_test_cmd="python3 -c 'print(1)'",
                measure_diff_coverage=False,
                path_suites=[PathSuiteRule(pattern="frontend/**", command="python3 -c 'print(2)'", name="fe")],
            )
            diff = DiffBundle("a", "b", files=[FileDiff("frontend/app.ts", "modified", 1, 0)])
            res = run_verification(root, cfg, artifacts=[], diff=diff)
            self.assertTrue(any(s.name == "path-suite (fe)" and s.passed for s in res.suites))

        captured: list[str] = []

        class _CapLLM:
            def complete_json(self, s, u):
                captured.append(u)
                return {"valid": True, "summary": "ok", "findings": []}

        ctx = ContextBundle(
            diff=DiffBundle("a", "b", files=[FileDiff("app.py", "modified", 1, 0)]),
            call_graph=CallGraphImpact(),
            ticket_summary="PROJ-1: Add retry backoff",
        )
        analyze_pr(ctx, _CapLLM(), ReviewConfig())
        self.assertIn("PROJ-1: Add retry backoff", captured[0])

        seen_urls: list[str] = []

        class _OkResp:
            status = 201

            def read(self) -> bytes:
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

        def _fake_pub(req, timeout=30):
            seen_urls.append(req.full_url)
            return _OkResp()

        env = {
            "GITEA_TOKEN": "gt",
            "GITEA_REPOSITORY": "org/repo",
            "PR_NUMBER": "4",
            "BITBUCKET_TOKEN": "bt",
            "BITBUCKET_WORKSPACE": "ws",
            "BITBUCKET_REPO_SLUG": "slug",
            "BITBUCKET_PR_ID": "7",
        }
        with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=_fake_pub):
            self.assertTrue(publish_gitea_comment("report"))
            self.assertTrue(publish_bitbucket_comment("report"))
        self.assertTrue(any("gitea.com" in u for u in seen_urls))
        self.assertTrue(any("api.bitbucket.org" in u for u in seen_urls))

    def test_cli_presets_cloud_and_unsloth_llama(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for preset in ("gemini", "togetherai", "claude", "unsloth-llama"):
                self.assertEqual(cli_main(["use", preset, "--repo", str(root)]), 0)
            toml_text = (root / "pr-sqa.toml").read_text(encoding="utf-8")
            self.assertIn("18080", toml_text)

    def test_contract_checker_proto_and_openapi_breaking_changes(self) -> None:
        base_proto = "message User {\n  string id = 1;\n  string name = 2;\n}\nservice Users { rpc Get(User) returns (User); }\n"
        head_proto = "message User {\n  string id = 1;\n  string full_name = 2;\n}\nservice Users {}\n"
        proto_findings = check_proto_diff("api/users.proto", base_proto, head_proto)
        rules = {f.rule_id for f in proto_findings}
        self.assertIn("CONTRACT-PROTO-BREAKING", rules)
        self.assertEqual(len(proto_findings), 2)

        base_spec = json.dumps({"paths": {"/v1/users": {"get": {}, "delete": {}}}})
        head_spec = json.dumps({"paths": {"/v1/users": {"get": {}}}})
        oa_findings = check_openapi_diff("openapi.json", base_spec, head_spec)
        self.assertEqual(oa_findings[0].rule_id, "CONTRACT-OPENAPI-BREAKING")
        self.assertEqual(oa_findings[0].severity, "blocking")

        yaml_base = "openapi: 3.0.0\npaths:\n  /items:\n    get:\n      summary: list\n"
        yaml_head = "openapi: 3.0.0\npaths:\n  /items:\n    get:\n      summary: list\n    post:\n      summary: create\n"
        additive = check_openapi_diff("openapi.yaml", yaml_base, yaml_head)
        self.assertEqual(additive[0].rule_id, "CONTRACT-API-CHANGED")
        self.assertEqual(additive[0].severity, "advisory")

    def test_auto_issue_fetch_and_azure_devops_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "feat/42-retry-logic"], cwd=root, check=True, capture_output=True)

            class _Resp:
                status = 200

                def read(self) -> bytes:
                    return json.dumps({"title": "Add exponential backoff", "body": "Retry 3 times."}).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return None

            seen: list[str] = []

            def _fake_urlopen(req, timeout=30):
                seen.append(req.full_url)
                return _Resp()

            env = {
                "GITHUB_TOKEN": "gh-tok",
                "GITHUB_REPOSITORY": "antonvice/pr-sqa",
                "AZURE_DEVOPS_TOKEN": "az-tok",
                "SYSTEM_COLLECTIONURI": "https://dev.azure.com/org",
                "SYSTEM_TEAMPROJECT": "proj",
                "BUILD_REPOSITORY_NAME": "repo",
                "SYSTEM_PULLREQUEST_PULLREQUESTID": "9",
            }
            with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                ticket = resolve_linked_ticket(root, ["abc123 fix: backoff (#42)"], "auto")
                self.assertTrue(publish_azure_devops_comment("## report"))

            self.assertIn("Issue #42: Add exponential backoff", ticket)
            self.assertIn("Retry 3 times.", ticket)
            self.assertTrue(any("/issues/42" in u for u in seen))
            self.assertTrue(any("dev.azure.com/org/proj/_apis/git/repositories/repo/pullRequests/9/threads" in u for u in seen))


if __name__ == "__main__":
    unittest.main()
