import tempfile
import unittest
from pathlib import Path

from pr_sqa.config import ReviewConfig, TestsConfig
from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.context.collector import infer_pr_intent
from pr_sqa.context.diff_parser import parse_unified_diff
from pr_sqa.llm.tools import RepoToolchain, run_json_tool_loop
from pr_sqa.models import (
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    FileDiff,
    VerificationResult,
)
from pr_sqa.pipeline.analyzer import analyze_pr
from pr_sqa.pipeline.reporter import build_report
from pr_sqa.pipeline.test_synth import plan_and_synthesize_tests


class _MultiStepToolLLM:
    def __init__(self) -> None:
        self.calls = 0

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        self.calls += 1
        if self.calls == 1:
            return {
                "action": "tool",
                "tool": "get_symbol_definition",
                "args": {"symbol": "finalize_order"},
            }
        return {
            "action": "final",
            "result": {
                "pr_intent": "bugfix",
                "call_graph_impact_summary": "Checked finalize_order in checkout.py; contract remains compatible.",
                "rubric_scores": {
                    "correctness": "pass",
                    "call_graph_safety": "pass",
                    "security": "pass",
                    "test_adequacy": "warn",
                    "conciseness": "pass",
                },
                "valid": True,
                "summary": "Tax bugfix verified against downstream caller.",
                "findings": [
                    {
                        "category": "necessity",
                        "severity": "advisory",
                        "confidence": "high",
                        "file_path": "core.py",
                        "line": 2,
                        "summary": "Add zero-amount regression assertion",
                        "evidence": "finalize_order passes amount directly",
                        "explanation": "Negative or zero amounts rely on calculate_tax guard.",
                        "suggestion": "Keep regression test in tests/test_core.py.",
                    }
                ],
            },
        }


class _BugfixTestPlannerLLM:
    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "tests": [
                {
                    "filename": "test_feature_edge.py",
                    "kind": "unit_test",
                    "rationale": "Verify edge-case behavior for tax clamp.",
                    "content": (
                        "import unittest\n"
                        "from core import calculate_tax\n\n"
                        "class TestTaxEdge(unittest.TestCase):\n"
                        "    def test_negative_clamped(self):\n"
                        "        self.assertEqual(calculate_tax(-5), 0.0)\n"
                    ),
                }
            ],
            "benchmarks": [],
            "suggested_tests": [
                {
                    "scenario": "Test finalize_order with zero and negative totals",
                    "target_file": "tests/test_core.py",
                    "priority": "high",
                    "kind": "regression_test",
                    "rationale": "checkout.finalize_order calls calculate_tax directly.",
                }
            ],
            "test_edits": [
                {
                    "target_file": "tests/test_core.py",
                    "mode": "append_to_file",
                    "search": "",
                    "replacement": (
                        "class TestTaxRegression(unittest.TestCase):\n"
                        "    def test_negative_returns_zero(self):\n"
                        "        self.assertEqual(calculate_tax(-10), 0.0)"
                    ),
                    "rationale": "Add regression test for negative-amount bugfix to existing test suite.",
                }
            ],
        }


class TestToolsRubricAndEdits(unittest.TestCase):
    def _build_sample_repo(self, root: Path) -> None:
        (root / "core.py").write_text(
            "def calculate_tax(amount):\n"
            "    if amount < 0:\n"
            "        return 0.0\n"
            "    return amount * 0.2\n",
            encoding="utf-8",
        )
        (root / "checkout.py").write_text(
            "from core import calculate_tax\n\n"
            "def finalize_order(amount):\n"
            "    return amount + calculate_tax(amount)\n",
            encoding="utf-8",
        )
        tests_dir = root / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_core.py").write_text(
            "import unittest\n"
            "from core import calculate_tax\n\n"
            "class TestCore(unittest.TestCase):\n"
            "    def test_positive(self):\n"
            "        self.assertAlmostEqual(calculate_tax(100), 20.0)\n",
            encoding="utf-8",
        )

    def test_toolchain_sandboxing_symbol_lookup_search_and_call_graph_excerpts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_sample_repo(root)

            idx = CallGraphIndex()
            idx.index_repository(root, use_cache=False)
            impact = idx.analyze_impact(["core.py"], max_depth=6, repo_root=root)

            self.assertIn("checkout.py::finalize_order", impact.caller_excerpts)
            self.assertIn("tests/test_core.py", impact.existing_test_excerpts)

            tc = RepoToolchain(root, call_graph=idx)
            self.assertIn("error", tc.read_file_lines("../etc/passwd"))
            sym = tc.get_symbol_definition("finalize_order")
            self.assertIn("calculate_tax", sym["source"])
            cg_info = tc.get_callers_and_tests("core.py")
            self.assertIn("tests/test_core.py", cg_info["affected_test_files"])
            hits = tc.search_repo("finalize_order", ext=".py")
            self.assertEqual(hits["matches"][0]["path"], "checkout.py")

    def test_tool_loop_rubric_analyzer_and_verified_test_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_sample_repo(root)
            idx = CallGraphIndex()
            idx.index_repository(root, use_cache=False)
            impact = idx.analyze_impact(["core.py"], max_depth=6, repo_root=root)

            diff = parse_unified_diff(
                "diff --git a/core.py b/core.py\n"
                "--- a/core.py\n"
                "+++ b/core.py\n"
                "@@ -1,2 +1,4 @@\n"
                " def calculate_tax(amount):\n"
                "+    if amount < 0:\n"
                "+        return 0.0\n"
                "     return amount * 0.2\n"
            )
            intent = infer_pr_intent(diff, ["abc123 fix negative tax calculation"])
            self.assertEqual(intent, "bugfix")

            ctx = ContextBundle(diff=diff, call_graph=impact, pr_intent=intent)
            tc = RepoToolchain(root, call_graph=idx)
            tool_llm = _MultiStepToolLLM()
            analysis = analyze_pr(ctx, tool_llm, ReviewConfig(), toolchain=tc, max_tool_steps=3)

            self.assertEqual(tool_llm.calls, 2)
            self.assertEqual(analysis.rubric_scores["call_graph_safety"], "pass")
            self.assertEqual(analysis.findings[0].evidence, "finalize_order passes amount directly")

            # Preview mode (apply_test_edits=False): shadow verifies without touching tests/test_core.py
            outcome = plan_and_synthesize_tests(
                root,
                ctx=ctx,
                llm=_BugfixTestPlannerLLM(),
                cfg=TestsConfig(apply_test_edits=False, verify_proposed_edits=True),
            )
            self.assertEqual(len(outcome.suggested_tests), 1)
            self.assertEqual(len(outcome.proposed_edits), 1)
            edit = outcome.proposed_edits[0]
            self.assertTrue(edit.verified)
            self.assertFalse(edit.applied)
            self.assertIn("+    def test_negative_returns_zero", edit.unified_diff)
            self.assertNotIn("test_negative_returns_zero", (root / "tests/test_core.py").read_text(encoding="utf-8"))

            report = build_report(
                ctx,
                analysis,
                outcome.artifacts,
                VerificationResult(mode="local"),
                ReviewConfig(),
                suggested_tests=outcome.suggested_tests,
                proposed_test_edits=outcome.proposed_edits,
            )
            self.assertIn("**Review rubric:**", report.markdown)
            self.assertIn("### Suggested Tests", report.markdown)
            self.assertIn("### Proposed Edits to Existing Tests", report.markdown)
            self.assertIn("verified PASS", report.markdown)

            # Direct apply mode (apply_test_edits=True)
            applied_outcome = plan_and_synthesize_tests(
                root,
                ctx=ctx,
                llm=_BugfixTestPlannerLLM(),
                cfg=TestsConfig(apply_test_edits=True, verify_proposed_edits=True),
            )
            self.assertTrue(applied_outcome.proposed_edits[0].applied)
            self.assertIn("test_negative_returns_zero", (root / "tests/test_core.py").read_text(encoding="utf-8"))

    def test_tool_loop_respects_budget_and_forces_final(self) -> None:
        class _AlwaysToolLLM:
            def __init__(self) -> None:
                self.calls = 0

            def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
                self.calls += 1
                if "Tool budget reached" in user_prompt:
                    return {"valid": True, "summary": "Forced final", "findings": []}
                return {"action": "tool", "tool": "search_repo", "args": {"query": "def"}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def hello():\n    pass\n", encoding="utf-8")
            llm = _AlwaysToolLLM()
            res = run_json_tool_loop(llm, "sys", {}, toolchain=RepoToolchain(root), max_steps=2)
            self.assertEqual(llm.calls, 3)
            self.assertEqual(res["summary"], "Forced final")


if __name__ == "__main__":
    unittest.main()
