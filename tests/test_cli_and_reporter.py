import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from pr_sqa.cli import main
from pr_sqa.config import ReviewConfig
from pr_sqa.models import (
    AnalysisResult,
    CallGraphImpact,
    ContextBundle,
    DiffBundle,
    FileDiff,
    Finding,
    SuiteRunResult,
    VerificationResult,
)
from pr_sqa.pipeline.reporter import REPORT_MARKER, build_report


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

    def test_report_allows_advisory_comments_to_pass_and_renders_failures_and_benchmarks(self) -> None:
        ctx = ContextBundle(
            diff=DiffBundle(
                base_ref="main",
                head_ref="feat",
                files=[FileDiff(path="app.py", status="modified", added_lines=5, removed_lines=2)],
            ),
            call_graph=CallGraphImpact(impacted_files=["app.py"]),
        )
        advisory = AnalysisResult(
            valid=True,
            summary="Looks solid.",
            findings=[
                Finding(
                    category="optimization",
                    severity="advisory",
                    file_path="app.py",
                    summary="Use set lookup",
                    explanation="O(n) list scan in loop.",
                    suggestion="Convert items to set once.",
                )
            ],
        )
        passing_verif = VerificationResult(
            mode="docker",
            suites=[SuiteRunResult(name="unit-tests", command="pytest", passed=True, exit_code=0, duration_seconds=0.4)],
            benchmarks=[SuiteRunResult(name="bench", command="python3 b.py", passed=True, exit_code=0, duration_seconds=0.1)],
        )
        pass_report = build_report(ctx, advisory, [], passing_verif, ReviewConfig())
        self.assertEqual(pass_report.verdict, "PASS")
        self.assertTrue(pass_report.markdown.startswith(REPORT_MARKER))
        self.assertIn("### Benchmarks", pass_report.markdown)
        self.assertIn("### Non-Blocking Suggestions", pass_report.markdown)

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


if __name__ == "__main__":
    unittest.main()
