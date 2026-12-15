import subprocess
import tempfile
import unittest
from pathlib import Path

from pr_sqa.config import PRSqaConfig
from pr_sqa.pipeline.orchestrator import run_pipeline


class TestOrchestrator(unittest.TestCase):
    def test_end_to_end_pipeline_on_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)

            tests_dir = repo / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_app.py").write_text(
                "import unittest\n\nclass TestApp(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Second commit to produce a PR diff
            (repo / "app.py").write_text(
                "def greet(name='world'):\n    return f'hi {name}'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "feat: personalize greeting"], cwd=repo, check=True, capture_output=True)

            cfg = PRSqaConfig()
            report = run_pipeline(repo_root=repo, base_ref="HEAD~1", head_ref="HEAD", config=cfg)

            self.assertEqual(report.verdict, "PASS")
            self.assertTrue(report.verification.all_passed)
            self.assertEqual(len(report.generated_artifacts), 1)
            self.assertEqual(report.generated_artifacts[0].persistence, "ephemeral")
            self.assertIn("pr-sqa (OpenCodeRabbit) — **PASS**", report.markdown)


if __name__ == "__main__":
    unittest.main()
