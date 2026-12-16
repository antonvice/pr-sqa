import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pr_sqa.cli import main
from pr_sqa.config import PRSqaConfig, RunnerConfig
from pr_sqa.pipeline.responder import handle_pr_reply
from pr_sqa.pipeline.runner import run_verification


class TestResponderAndRunnerOptions(unittest.TestCase):
    def _make_git_repo(self, repo: Path) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
        tests_dir = repo / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_app.py").write_text(
            "import unittest\n\nclass TestApp(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (repo / "app.py").write_text("def calc(x):\n    return x\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        (repo / "app.py").write_text("def calc(x):\n    return x * 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "feat: double calc"], cwd=repo, check=True, capture_output=True)

    def test_reply_handles_question_rerun_and_add_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PR_SQA_LLM_PROVIDER": "mock"}):
            repo = Path(tmp)
            self._make_git_repo(repo)
            cfg = PRSqaConfig()

            qa = handle_pr_reply(repo, "@pr-sqa explain why calc changed", config=cfg)
            self.assertIn("PR SQA Reply", qa)
            self.assertIn("app.py", qa)

            add_test = handle_pr_reply(repo, "@pr-sqa add-test negative input", config=cfg)
            self.assertIn("Added Test Verification", add_test)
            self.assertIn("**Status:** PASS", add_test)

            rerun = handle_pr_reply(repo, "@pr-sqa rerun", config=cfg)
            self.assertIn("pr-sqa (OpenCodeRabbit) — **PASS**", rerun)

            rc = main(["reply", "--repo", str(repo), "--comment", "@pr-sqa summarize blast radius", "--mock"])
            self.assertEqual(rc, 0)

    def test_init_both_ci_and_pre_push_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".git" / "hooks").mkdir(parents=True)
            (repo / "Cargo.toml").write_text("[package]\nname='demo'\n", encoding="utf-8")

            rc = main(["init", "--repo", str(repo), "--ci", "both", "--with-hook"])
            self.assertEqual(rc, 0)
            self.assertTrue((repo / ".github/workflows/pr-sqa.yml").exists())
            self.assertTrue((repo / ".gitlab-ci.yml").exists())
            hook = repo / ".git/hooks/pre-push"
            self.assertTrue(hook.exists())
            self.assertIn("cargo test", (repo / "pr-sqa.toml").read_text(encoding="utf-8"))

    def test_runner_affected_first_and_fail_fast_skips_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            tests_dir = repo / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_fail.py").write_text(
                "import unittest\n\nclass T(unittest.TestCase):\n    def test_f(self):\n        self.fail('boom')\n",
                encoding="utf-8",
            )
            cfg = RunnerConfig(
                mode="local",
                unit_test_cmd="python3 -m unittest discover -s tests",
                integration_test_cmd="python3 -c 'print(1)'",
                fail_fast=True,
                run_affected_first=True,
            )
            res = run_verification(repo, cfg, artifacts=[], affected_test_files=["tests/test_fail.py"])
            self.assertFalse(res.all_passed)
            self.assertEqual(res.suites[0].name, "affected-tests (fast-path)")
            self.assertEqual(len(res.suites), 1)

    def test_runner_parallel_suites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            cfg = RunnerConfig(
                mode="local",
                unit_test_cmd="python3 -c 'print(1)'",
                integration_test_cmd="python3 -c 'print(2)'",
                parallel_suites=True,
                fail_fast=False,
                run_affected_first=False,
            )
            res = run_verification(repo, cfg, artifacts=[])
            self.assertTrue(res.all_passed)
            self.assertEqual({s.name for s in res.suites}, {"unit-tests", "integration-tests"})


if __name__ == "__main__":
    unittest.main()
