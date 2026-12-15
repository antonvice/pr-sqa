import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pr_sqa.cli import main
from pr_sqa.config import load_config, save_env_key
from pr_sqa.hooks import (
    apply_proposed_edits,
    render_last_view,
    resolve_pre_push_range,
    run_pre_push_hook,
)


class TestSetupHooksAndView(unittest.TestCase):
    def _init_repo(self, repo: Path) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
        (repo / "tests").mkdir()
        (repo / "tests" / "test_app.py").write_text(
            "import unittest\nfrom app import add\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
            encoding="utf-8",
        )
        (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    def test_dotenv_loading_and_setup_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._init_repo(repo)

            clean_env = {k: v for k, v in os.environ.items() if k != "PR_SQA_LLM_API_KEY"}
            with patch.dict(os.environ, clean_env, clear=True):
                with patch("sys.stdout", new=io.StringIO()):
                    rc = main(
                        ["setup", "--repo", str(repo), "--preset", "openai", "--api-key", "sk-secret-123"]
                    )
                self.assertEqual(rc, 0)
                self.assertTrue((repo / ".git/hooks/pre-push").exists())
                self.assertTrue((repo / ".github/workflows/pr-sqa.yml").exists())
                self.assertTrue((repo / ".pr-sqa/env").exists())

                cfg = load_config(repo)
                self.assertEqual(cfg.llm.provider, "openai_compat")
                self.assertEqual(cfg.llm.api_key, "sk-secret-123")

            # Explicit OS env takes precedence over .pr-sqa/env
            save_env_key(repo, "PR_SQA_LLM_API_KEY", "sk-from-file")
            with patch.dict(os.environ, {"PR_SQA_LLM_API_KEY": "sk-explicit"}, clear=False):
                self.assertEqual(load_config(repo).llm.api_key, "sk-explicit")

    def test_pre_push_range_resolution_hook_run_and_view(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._init_repo(repo)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat/div"], check=True, capture_output=True)
            (repo / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "feat: add mul"], check=True, capture_output=True)
            head_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            # Existing remote branch range
            self.assertEqual(
                resolve_pre_push_range(repo, [f"refs/heads/feat/div {head_sha} refs/heads/feat/div {base_sha}"]),
                (base_sha, head_sha),
            )
            # New branch (remote_sha = 0000...) resolves merge-base against main
            self.assertEqual(
                resolve_pre_push_range(repo, [f"refs/heads/feat/div {head_sha} refs/heads/feat/div {'0' * 40}"]),
                (base_sha, head_sha),
            )
            # Branch delete is skipped
            self.assertIsNone(
                resolve_pre_push_range(repo, [f"(delete) {'0' * 40} refs/heads/feat/div {head_sha}"])
            )

            stdin_data = f"refs/heads/feat/div {head_sha} refs/heads/feat/div {base_sha}\n"
            with patch("sys.stdout", new=io.StringIO()):
                rc = run_pre_push_hook(repo, stdin_data, force_mock=True)
            self.assertEqual(rc, 0)
            self.assertTrue((repo / ".pr-sqa/last_report.md").exists())
            self.assertTrue((repo / ".pr-sqa/last_report.json").exists())

            v_rc, v_text = render_last_view(repo, show_tests=True, show_edits=True)
            self.assertEqual(v_rc, 0)
            self.assertIn("Generated Test Files", v_text)
            self.assertIn("TestPRSmoke", v_text)

    def test_apply_proposed_edits_from_saved_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._init_repo(repo)
            preview = repo / ".pr-sqa/proposed_edits/test_app.py"
            preview.parent.mkdir(parents=True, exist_ok=True)
            preview.write_text("# patched test\n", encoding="utf-8")

            report_json = repo / ".pr-sqa/last_report.json"
            report_json.write_text(
                json.dumps(
                    {
                        "proposed_test_edits": [
                            {
                                "target_file": "tests/test_app.py",
                                "verified": True,
                                "patched_preview_path": ".pr-sqa/proposed_edits/test_app.py",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            rc, applied = apply_proposed_edits(repo)
            self.assertEqual(rc, 0)
            self.assertEqual(applied, ["tests/test_app.py"])
            self.assertEqual((repo / "tests/test_app.py").read_text(encoding="utf-8"), "# patched test\n")


if __name__ == "__main__":
    unittest.main()
