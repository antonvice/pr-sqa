"""Unit tests for global ~/.config/pr-sqa layering, `pr-sqa point`, universal stack detection, and git edge cases."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pr_sqa.cli import main as cli_main
from pr_sqa.config import load_config
from pr_sqa.context.detector import detect_repo_profile
from pr_sqa.context.diff_parser import EMPTY_TREE_SHA, collect_git_diff, resolve_git_root
from pr_sqa.pipeline.runner import _exec_suite, _local_env


def _git_init_user(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)


class TestZeroConfigUniversal(unittest.TestCase):
    def test_point_url_autodetects_model_and_layers_with_repo_config(self) -> None:
        class _ModelsResp:
            def read(self) -> bytes:
                return json.dumps({"data": [{"id": "unsloth/Qwen3.5-Coder-32B"}]}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            global_home = Path(tmp) / "global_home"
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            (repo / "main_test.go").write_text("package main\n", encoding="utf-8")

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("PR_SQA_LLM_")}
            clean_env["PR_SQA_HOME"] = str(global_home)

            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch("urllib.request.urlopen", return_value=_ModelsResp()),
            ):
                rc = cli_main(["point", "http://127.0.0.1:18080", "--api-key", "local-tok"])
                self.assertEqual(rc, 0)

                cfg = load_config(repo)
                self.assertEqual(cfg.llm.provider, "openai_compat")
                self.assertEqual(cfg.llm.model, "unsloth/Qwen3.5-Coder-32B")
                self.assertEqual(cfg.llm.base_url, "http://127.0.0.1:18080/v1")
                self.assertEqual(cfg.llm.api_key, "local-tok")
                # Repo stack was auto-detected even without repo pr-sqa.toml
                self.assertEqual(cfg.runner.unit_test_cmd, "go test ./...")

                # Repo pr-sqa.toml [runner] override must preserve global [llm]
                (repo / "pr-sqa.toml").write_text('[runner]\ntimeout_seconds = 90\n', encoding="utf-8")
                cfg2 = load_config(repo)
                self.assertEqual(cfg2.llm.model, "unsloth/Qwen3.5-Coder-32B")
                self.assertEqual(cfg2.runner.timeout_seconds, 90)
                self.assertEqual(cfg2.runner.unit_test_cmd, "go test ./...")

    def test_point_preset_use_global_and_env_auto_inference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            global_home = Path(tmp) / "ghome"
            repo = Path(tmp) / "repo"
            repo.mkdir()

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("PR_SQA_LLM_")
                and k not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "TOGETHER_API_KEY", "ANTHROPIC_API_KEY"}
            }
            clean_env["PR_SQA_HOME"] = str(global_home)

            with patch.dict(os.environ, clean_env, clear=True):
                # Without any TOML config, bare GEMINI_API_KEY auto-selects Gemini
                with patch.dict(os.environ, {"GEMINI_API_KEY": "gk-auto"}, clear=False):
                    inferred = load_config(repo)
                    self.assertEqual(inferred.llm.provider, "gemini")
                    self.assertEqual(inferred.llm.api_key, "gk-auto")

                self.assertEqual(cli_main(["point", "togetherai", "--api-key", "tk-secret"]), 0)
                cfg = load_config(repo)
                self.assertEqual(cfg.llm.provider, "togetherai")
                self.assertEqual(cfg.llm.api_key, "tk-secret")

                self.assertEqual(cli_main(["use", "claude", "--global", "--repo", str(repo)]), 0)
                self.assertEqual(load_config(repo).llm.provider, "claude")

    def test_universal_detector_polyglot_and_monorepo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Node + pnpm + TypeScript + integration script
            node_repo = base / "node_repo"
            node_repo.mkdir()
            (node_repo / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
            (node_repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (node_repo / "package.json").write_text(
                json.dumps({"scripts": {"test": "vitest run", "test:integration": "playwright test"}}),
                encoding="utf-8",
            )
            node_prof = detect_repo_profile(node_repo)
            self.assertEqual(node_prof.unit_test_cmd, "pnpm test")
            self.assertEqual(node_prof.integration_test_cmd, "pnpm run test:integration")
            self.assertIn("typescript", node_prof.languages)
            self.assertTrue(node_prof.has_tests)

            # 2. Zero-test Python library repo should report has_tests=False and empty command
            py_notest = base / "py_notest"
            py_notest.mkdir()
            (py_notest / "pyproject.toml").write_text('[project]\nname = "lib"\n', encoding="utf-8")
            (py_notest / "mod.py").write_text("x = 1\n", encoding="utf-8")
            py_prof = detect_repo_profile(py_notest)
            self.assertFalse(py_prof.has_tests)
            self.assertEqual(py_prof.unit_test_cmd, "")

            # 3. Monorepo without root manifest auto-builds depth<=2 path_suites
            mono = base / "monorepo"
            (mono / "services" / "auth").mkdir(parents=True)
            (mono / "services" / "auth" / "Cargo.toml").write_text('[package]\nname = "auth"\n', encoding="utf-8")
            (mono / "apps" / "web").mkdir(parents=True)
            (mono / "apps" / "web" / "package.json").write_text(
                json.dumps({"scripts": {"test": "jest"}}),
                encoding="utf-8",
            )
            mono_prof = detect_repo_profile(mono)
            self.assertEqual(mono_prof.stack_name, "monorepo")
            patterns = {s.pattern for s in mono_prof.path_suites}
            self.assertIn("services/auth/**", patterns)
            self.assertIn("apps/web/**", patterns)

    def test_nested_subdir_single_commit_untracked_and_zero_test_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "fresh_repo"
            nested = repo / "pkg" / "deep"
            nested.mkdir(parents=True)
            _git_init_user(repo)

            (repo / "pkg" / "calc.py").write_text("def double(n: int) -> int:\n    return n * 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo, check=True, capture_output=True)

            # Nested subdir resolves back to git root
            self.assertEqual(resolve_git_root(nested), repo.resolve())

            # Single-commit repo with clean tree falls back to empty-tree diff
            single_diff = collect_git_diff(repo, EMPTY_TREE_SHA, "HEAD")
            self.assertEqual([f.path for f in single_diff.files], ["pkg/calc.py"])

            # Now create an untracked file and run `check` FROM THE NESTED SUBDIR with zero config
            (nested / "extra.py").write_text("def triple(n: int) -> int:\n    return n * 3\n", encoding="utf-8")
            working_diff = collect_git_diff(repo, "HEAD", "WORKING")
            self.assertIn("pkg/deep/extra.py", [f.path for f in working_diff.files])

            out_json = Path(tmp) / "out.json"
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("PR_SQA_LLM_")
                and k not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "TOGETHER_API_KEY", "ANTHROPIC_API_KEY"}
            }
            clean_env["PR_SQA_HOME"] = str(Path(tmp) / "empty_global_home")
            with patch.dict(os.environ, clean_env, clear=True):
                rc = cli_main(["check", "--repo", str(nested), "--mock", "--format", "json", "--output", str(out_json)])
            self.assertEqual(rc, 0)
            report = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(report["verdict"], "PASS")
            self.assertEqual(report["verification"]["suites"][0]["command"], "(none detected)")
            self.assertTrue(report["verification"]["suites"][0]["passed"])
            self.assertIn("pkg/deep/extra.py", report["markdown"])

    def test_local_env_venv_injection_empty_suite_and_non_git_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            venv_bin = base / ".venv" / "bin"
            node_bin = base / "node_modules" / ".bin"
            venv_bin.mkdir(parents=True)
            node_bin.mkdir(parents=True)

            env = _local_env(base)
            path_entries = env["PATH"].split(os.pathsep)
            self.assertEqual(path_entries[0], str(venv_bin))
            self.assertEqual(path_entries[1], str(node_bin))
            self.assertIn(str(base), env["PYTHONPATH"].split(os.pathsep))

            from pr_sqa.config import RunnerConfig

            res = _exec_suite(base, RunnerConfig(mode="local"), "unit-tests", "")
            self.assertTrue(res.passed)
            self.assertEqual(res.command, "(none detected)")

            # Non-git directory returns clean exit code 2 without crashing
            self.assertEqual(cli_main(["check", "--repo", str(base), "--mock"]), 2)


if __name__ == "__main__":
    unittest.main()
