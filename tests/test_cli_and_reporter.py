import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from pr_sqa.cli import main
from pr_sqa.config import RunnerConfig, ReviewConfig
from pr_sqa.models import (
    AnalysisResult,
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    DiffCoverage,
    FileDiff,
    Finding,
    GeneratedArtifact,
    RiskAssessment,
    SuiteRunResult,
    VerificationResult,
)
from pr_sqa.pipeline.reporter import REPORT_MARKER, build_report, build_sarif
from pr_sqa.pipeline.runner import _compare_and_update_baselines
from pr_sqa.pipeline.test_synth import repair_synthesized_tests


class _RepairLLM:
    def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
        return {
            "content": (
                "import unittest\n\n"
                "class TestFixed(unittest.TestCase):\n"
                "    def test_fixed(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            )
        }


class TestCLIAndReporter(unittest.TestCase):
    def test_init_detects_pytest_and_updates_gitignore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text('[project]\nname = "demo"\n[tool.pytest]\n', encoding="utf-8")

            rc = main(["init", "--repo", str(repo)])
            self.assertEqual(rc, 0)

            cfg_path = repo / "pr-sqa.toml"
            wf_path = repo / ".github/workflows/pr-sqa.yml"
            gi_path = repo / ".gitignore"

            self.assertTrue(cfg_path.exists())
            self.assertTrue(wf_path.exists())
            self.assertIn(".pr-sqa/", gi_path.read_text(encoding="utf-8"))

            parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["runner"]["unit_test_cmd"], "pytest")
            self.assertEqual(parsed["runner"]["docker_network"], "none")

    def test_init_detects_node_and_respects_no_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "package.json").write_text(json.dumps({"name": "web-app"}), encoding="utf-8")

            rc = main(["init", "--repo", str(repo), "--no-ci"])
            self.assertEqual(rc, 0)
            self.assertFalse((repo / ".github/workflows/pr-sqa.yml").exists())
            parsed = tomllib.loads((repo / "pr-sqa.toml").read_text(encoding="utf-8"))
            self.assertEqual(parsed["runner"]["unit_test_cmd"], "npm test")

    def test_report_sarif_coverage_and_advisory_pass(self) -> None:
        ctx = ContextBundle(
            diff=DiffBundle(
                base_ref="main",
                head_ref="feat",
                files=[FileDiff(path="app.py", status="modified", added_lines=5, removed_lines=2)],
            ),
            call_graph=CallGraphImpact(impacted_files=["app.py"]),
            risk=RiskAssessment(level="MEDIUM", score=30, reasons=["Moderate blast radius"]),
        )
        advisory = AnalysisResult(
            valid=True,
            summary="Looks solid.",
            findings=[
                Finding(
                    category="optimization",
                    severity="advisory",
                    file_path="app.py",
                    line=12,
                    summary="Use set lookup",
                    explanation="O(n) list scan in loop.",
                    suggestion="Convert items to set once.",
                )
            ],
        )
        passing_verif = VerificationResult(
            mode="docker",
            suites=[SuiteRunResult(name="unit-tests", command="pytest", passed=True, exit_code=0, duration_seconds=0.4)],
            benchmarks=[
                SuiteRunResult(
                    name="bench",
                    command="python3 b.py",
                    passed=True,
                    exit_code=0,
                    duration_seconds=0.1,
                    regression_note="-5.0% vs 0.105s baseline",
                )
            ],
            coverage=DiffCoverage(covered_lines=4, total_executable_lines=5, coverage_pct=80.0, uncovered_by_file={"app.py": [15]}),
        )
        pass_report = build_report(ctx, advisory, [], passing_verif, ReviewConfig())
        self.assertEqual(pass_report.verdict, "PASS")
        self.assertTrue(pass_report.markdown.startswith(REPORT_MARKER))
        self.assertIn("MEDIUM (30/100)", pass_report.markdown)
        self.assertIn("4/5` executable added lines (`80.0%`)", pass_report.markdown)
        self.assertIn("### Benchmarks", pass_report.markdown)
        self.assertIn("-5.0% vs 0.105s baseline", pass_report.markdown)

        sarif = build_sarif(advisory)
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertEqual(len(sarif["runs"][0]["results"]), 1)

        failing_verif = VerificationResult(
            mode="local",
            suites=[
                SuiteRunResult(
                    name="unit-tests",
                    command="pytest",
                    passed=False,
                    exit_code=1,
                    duration_seconds=0.3,
                    stderr="AssertionError: expected 2 got 3",
                )
            ],
        )
        fail_report = build_report(ctx, advisory, [], failing_verif, ReviewConfig())
        self.assertEqual(fail_report.verdict, "CHANGES_REQUESTED")
        self.assertIn("### Failure Details", fail_report.markdown)
        self.assertIn("AssertionError: expected 2 got 3", fail_report.markdown)

    def test_benchmark_baseline_detects_regression_and_test_repair_fixes_import_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = RunnerConfig(benchmark_regression_pct=25.0)
            first = [SuiteRunResult(name="bench (b.py)", command="python3 b.py", passed=True, exit_code=0, duration_seconds=0.100)]
            _compare_and_update_baselines(root, cfg, first)
            self.assertEqual(first[0].regression_note, "Baseline recorded")

            second = [SuiteRunResult(name="bench (b.py)", command="python3 b.py", passed=True, exit_code=0, duration_seconds=0.200)]
            _compare_and_update_baselines(root, cfg, second)
            self.assertIn("REGRESSION", second[0].regression_note)

            test_path = root / ".pr-sqa/generated_tests/test_broken.py"
            test_path.parent.mkdir(parents=True, exist_ok=True)
            broken_code = "from nonexistent import nope\n"
            test_path.write_text(broken_code, encoding="utf-8")
            art = GeneratedArtifact(
                path=".pr-sqa/generated_tests/test_broken.py",
                kind="unit_test",
                persistence="ephemeral",
                content=broken_code,
                rationale="smoke",
            )
            failed = SuiteRunResult(
                name="synthesized",
                command="unittest",
                passed=False,
                exit_code=1,
                duration_seconds=0.01,
                stderr="ModuleNotFoundError: No module named 'nonexistent'",
            )
            repaired = repair_synthesized_tests(root, [art], failed, _RepairLLM())
            self.assertTrue(repaired)
            self.assertIn("TestFixed", test_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
