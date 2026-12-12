import subprocess
import tempfile
import unittest
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.context.collector import _read_co_change_coupling
from pr_sqa.context.diff_parser import parse_unified_diff
from pr_sqa.context.static_checks import assess_pr_risk, run_static_checks
from pr_sqa.models import CallGraphImpact, FileDiff
from pr_sqa.pipeline.coverage_tracker import measure_diff_line_coverage


class TestStaticAndCoverage(unittest.TestCase):
    def test_static_scanner_catches_secrets_sinks_and_ast_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "auth_service.py"
            app.write_text(
                "import os\nimport subprocess\nimport unused_mod\n\n"
                "def login(user, items=[]):\n"
                "    if user:\n"
                "        if items:\n"
                "            for i in items:\n"
                "                while i:\n"
                "                    if i > 0:\n"
                "                        break\n"
                "    breakpoint()\n"
                "    os.system(user)\n"
                "    return subprocess.run(user, shell=True)\n",
                encoding="utf-8",
            )
            raw_diff = (
                "diff --git a/auth_service.py b/auth_service.py\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/auth_service.py\n"
                "@@ -0,0 +1,14 @@\n"
                "+import os\n"
                "+import subprocess\n"
                "+import unused_mod\n"
                "+AWS_KEY = 'AKIA1234567890ABCDEF'\n"
                "+def login(user, items=[]):\n"
                "+    if user:\n"
                "+        if items:\n"
                "+            for i in items:\n"
                "+                while i:\n"
                "+                    if i > 0:\n"
                "+                        break\n"
                "+    breakpoint()\n"
                "+    os.system(user)\n"
                "+    return subprocess.run(user, shell=True)\n"
            )
            diff = parse_unified_diff(raw_diff)
            findings = run_static_checks(root, diff)
            rules = {f.rule_id for f in findings}

            self.assertIn("SEC-AWS-KEY", rules)
            self.assertIn("SEC-SHELL-TRUE", rules)
            self.assertIn("SEC-OS-SYSTEM", rules)
            self.assertIn("PY-DEBUG-LEFTOVER", rules)
            self.assertIn("PY-MUTABLE-DEFAULT", rules)
            self.assertIn("PY-UNUSED-IMPORT", rules)
            self.assertIn("PY-DEEP-NESTING", rules)

            risk = assess_pr_risk(diff, CallGraphImpact(impacted_files=["auth_service.py"]), findings)
            self.assertEqual(risk.level, "HIGH")
            self.assertGreaterEqual(risk.score, 50)

    def test_diff_line_coverage_measures_executed_and_missed_added_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text(
                "def branch(flag):\n"
                "    if flag:\n"
                "        return 'yes'\n"
                "    return 'no'\n",
                encoding="utf-8",
            )
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_calc.py").write_text(
                "import unittest\n"
                "from calc import branch\n\n"
                "class TestCalc(unittest.TestCase):\n"
                "    def test_true(self):\n"
                "        self.assertEqual(branch(True), 'yes')\n",
                encoding="utf-8",
            )
            raw_diff = (
                "diff --git a/calc.py b/calc.py\n"
                "--- a/calc.py\n"
                "+++ b/calc.py\n"
                "@@ -1,1 +1,4 @@\n"
                " def branch(flag):\n"
                "+    if flag:\n"
                "+        return 'yes'\n"
                "+    return 'no'\n"
            )
            diff = parse_unified_diff(raw_diff)
            cov = measure_diff_line_coverage(root, diff, RunnerConfig(mode="local", measure_diff_coverage=True))

            self.assertIsNotNone(cov)
            assert cov is not None
            self.assertEqual(cov.total_executable_lines, 3)
            self.assertEqual(cov.covered_lines, 2)
            self.assertEqual(cov.uncovered_by_file.get("calc.py"), [4])

    def test_co_change_coupling_detects_companion_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)

            for i in range(3):
                (repo / "models.py").write_text(f"VERSION = {i}\n", encoding="utf-8")
                (repo / "schema.sql").write_text(f"-- v{i}\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-m", f"bump {i}"], cwd=repo, check=True, capture_output=True)

            coupled = _read_co_change_coupling(
                repo,
                [FileDiff(path="models.py", status="modified", added_lines=1, removed_lines=1)],
            )
            self.assertEqual(coupled.get("schema.sql"), 1.0)


if __name__ == "__main__":
    unittest.main()
