"""Command-line entry point for pr-sqa."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from pr_sqa import __version__
from pr_sqa.config import load_config
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.pipeline.orchestrator import run_pipeline
from pr_sqa.pipeline.responder import handle_pr_reply
from pr_sqa.templates import (
    CUSTOMER_WORKFLOW_YML,
    DEFAULT_CONFIG_TOML,
    GITLAB_CI_YML,
    PRE_PUSH_HOOK,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-sqa",
        description="Deterministic-first PR SQA pipeline (open-source CodeRabbit alternative).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="Install pr-sqa config and CI workflow into a repository.")
    init_p.add_argument("--repo", default=".", help="Target git repository root.")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing config/workflow files.")
    init_p.add_argument("--no-ci", action="store_true", help="Alias for --ci none.")
    init_p.add_argument(
        "--ci",
        choices=["github", "gitlab", "both", "none"],
        default="github",
        help="CI workflow template to install.",
    )
    init_p.add_argument(
        "--with-hook",
        action="store_true",
        help="Install a local .git/hooks/pre-push hook running ephemeral PR SQA checks.",
    )

    run_p = sub.add_parser("run", help="Run the full PR SQA pipeline on a git diff range.")
    run_p.add_argument("--repo", default=".", help="Path to git repository root.")
    run_p.add_argument("--base", default="HEAD~1", help="Base git ref.")
    run_p.add_argument("--head", default="HEAD", help="Head git ref (or WORKING for uncommitted diff).")
    run_p.add_argument("--config", default=None, help="Optional path to pr-sqa.toml.")
    run_p.add_argument("--provider", default=None, help="Override configured LLM provider.")
    run_p.add_argument("--model", default=None, help="Override configured LLM model.")
    run_p.add_argument("--mode", choices=["local", "docker"], default=None, help="Override runner mode.")
    run_p.add_argument("--ephemeral", action="store_true", help="Force synthesized tests into ephemeral dir.")
    run_p.add_argument("--fail-fast", action="store_true", help="Abort remaining suites on first failure.")
    run_p.add_argument("--parallel-suites", action="store_true", help="Run test suites concurrently.")
    run_p.add_argument("--format", choices=["markdown", "json", "sarif"], default="markdown", help="Output format.")
    run_p.add_argument("--output", default=None, help="Optional file path to write report.")
    run_p.add_argument("--post-comment", action="store_true", help="Post/update report on GitHub PR.")

    reply_p = sub.add_parser("reply", help="Respond to an @pr-sqa lead/developer PR comment.")
    reply_p.add_argument("--repo", default=".", help="Path to git repository root.")
    reply_p.add_argument("--base", default="HEAD~1", help="Base git ref.")
    reply_p.add_argument("--head", default="HEAD", help="Head git ref.")
    reply_p.add_argument("--comment", default=None, help="Comment body mentioning @pr-sqa.")
    reply_p.add_argument("--comment-file", default=None, help="File containing comment body.")
    reply_p.add_argument("--config", default=None, help="Optional path to pr-sqa.toml.")
    reply_p.add_argument("--post-comment", action="store_true", help="Post reply to GitHub PR.")

    doc_p = sub.add_parser("doctor", help="Check git, python, docker, config, and optional LLM readiness.")
    doc_p.add_argument("--repo", default=".", help="Path to git repository root.")
    doc_p.add_argument("--check-llm", action="store_true", help="Verify live LLM connectivity.")

    clean_p = sub.add_parser("clean", help="Remove ephemeral PR SQA tests and temporary probes.")
    clean_p.add_argument("--repo", default=".", help="Path to git repository root.")
    clean_p.add_argument("--all", action="store_true", help="Also remove call-graph caches and baselines.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "init":
        ci_choice = "none" if args.no_ci else args.ci
        return _cmd_init(Path(args.repo).resolve(), force=args.force, ci_provider=ci_choice, with_hook=args.with_hook)
    if args.command == "doctor":
        return _cmd_doctor(Path(args.repo).resolve(), check_llm=args.check_llm)
    if args.command == "clean":
        return _cmd_clean(Path(args.repo).resolve(), remove_all=args.all)
    if args.command == "reply":
        return _cmd_reply(args)
    if args.command == "run":
        return _cmd_run(args)
    return 2


def _cmd_clean(repo_root: Path, remove_all: bool = False) -> int:
    sqa_dir = repo_root / ".pr-sqa"
    if not sqa_dir.exists():
        print("Nothing to clean.")
        return 0
    if remove_all:
        shutil.rmtree(sqa_dir, ignore_errors=True)
        print(f"Removed {sqa_dir}")
        return 0

    for rel in ("generated_tests", "cov_probe.py", "coverage_hits.json"):
        target = sqa_dir / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            print(f"Removed {target}")
        elif target.is_file():
            target.unlink(missing_ok=True)
            print(f"Removed {target}")
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    cfg_path = Path(args.config).resolve() if args.config else None
    cfg = load_config(repo_root, cfg_path)
    body = args.comment or (Path(args.comment_file).read_text(encoding="utf-8") if args.comment_file else "")
    if not body:
        print("Error: provide --comment or --comment-file", file=sys.stderr)
        return 2
    reply_md = handle_pr_reply(
        repo_root=repo_root,
        comment_body=body,
        base_ref=args.base,
        head_ref=args.head,
        config=cfg,
        post_comment=args.post_comment,
    )
    print(reply_md)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    cfg_path = Path(args.config).resolve() if args.config else None
    cfg = load_config(repo_root, cfg_path)
    if args.provider:
        cfg.llm.provider = args.provider
    if args.model:
        cfg.llm.model = args.model
    if args.mode:
        cfg.runner.mode = args.mode
    if args.ephemeral:
        cfg.tests.persistence_mode = "ephemeral"
    if args.fail_fast:
        cfg.runner.fail_fast = True
    if args.parallel_suites:
        cfg.runner.parallel_suites = True

    report = run_pipeline(
        repo_root=repo_root,
        base_ref=args.base,
        head_ref=args.head,
        config=cfg,
        post_comment=args.post_comment,
    )
    if args.format == "json":
        rendered = json.dumps(dataclasses.asdict(report), indent=2)
    elif args.format == "sarif":
        rendered = json.dumps(report.sarif, indent=2)
    else:
        rendered = report.markdown

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0 if report.verdict == "PASS" else 1


def _detect_stack(repo_root: Path) -> tuple[str, str]:
    """Best-effort detection of test command and container base image."""
    pyproject = repo_root / "pyproject.toml"
    if (repo_root / "pytest.ini").exists() or (
        pyproject.exists() and "pytest" in pyproject.read_text(encoding="utf-8", errors="ignore")
    ):
        return "pytest", "python:3.12-slim"
    if (repo_root / "package.json").exists():
        return "npm test", "node:22-slim"
    if (repo_root / "go.mod").exists():
        return "go test ./...", "golang:1.23"
    if (repo_root / "Cargo.toml").exists():
        return "cargo test", "rust:1.83-slim"
    return "python3 -m unittest discover -s tests", "pr-sqa-runner:latest"


def _cmd_init(repo_root: Path, force: bool, ci_provider: str, with_hook: bool) -> int:
    repo_root.mkdir(parents=True, exist_ok=True)
    test_cmd, docker_image = _detect_stack(repo_root)

    cfg_file = repo_root / "pr-sqa.toml"
    if not cfg_file.exists() or force:
        cfg_file.write_text(
            DEFAULT_CONFIG_TOML.format(
                docker_image=docker_image,
                unit_test_cmd=test_cmd,
                integration_test_cmd=test_cmd,
            ),
            encoding="utf-8",
        )
        print(f"Created {cfg_file}")
    else:
        print(f"Skipped {cfg_file} (already exists; pass --force to overwrite)")

    if ci_provider in {"github", "both"}:
        wf_file = repo_root / ".github" / "workflows" / "pr-sqa.yml"
        if not wf_file.exists() or force:
            wf_file.parent.mkdir(parents=True, exist_ok=True)
            wf_file.write_text(CUSTOMER_WORKFLOW_YML, encoding="utf-8")
            print(f"Created {wf_file}")
        else:
            print(f"Skipped {wf_file} (already exists; pass --force to overwrite)")

    if ci_provider in {"gitlab", "both"}:
        gl_file = repo_root / ".gitlab-ci.yml"
        if not gl_file.exists() or force:
            gl_file.write_text(GITLAB_CI_YML, encoding="utf-8")
            print(f"Created {gl_file}")
        else:
            print(f"Skipped {gl_file} (already exists; pass --force to overwrite)")

    if with_hook:
        hooks_dir = repo_root / ".git" / "hooks"
        if hooks_dir.is_dir():
            hook_file = hooks_dir / "pre-push"
            if not hook_file.exists() or force:
                hook_file.write_text(PRE_PUSH_HOOK, encoding="utf-8")
                hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
                print(f"Installed {hook_file}")

    gitignore = repo_root / ".gitignore"
    existing_gi = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if ".pr-sqa/" not in existing_gi:
        prefix = "" if (not existing_gi or existing_gi.endswith("\n")) else "\n"
        gitignore.write_text(existing_gi + prefix + ".pr-sqa/\n", encoding="utf-8")
        print(f"Updated {gitignore} with .pr-sqa/")

    return 0


def _cmd_doctor(repo_root: Path, check_llm: bool = False) -> int:
    cfg = load_config(repo_root)
    docker_bin = shutil.which("docker")
    docker_daemon_ok = False
    if docker_bin:
        proc = subprocess.run(["docker", "info"], capture_output=True, text=True, check=False)
        docker_daemon_ok = proc.returncode == 0

    checks = {
        "git": shutil.which("git") is not None,
        "python3": shutil.which("python3") is not None,
        "docker_cli": docker_bin is not None,
        "docker_daemon": docker_daemon_ok,
        "config_file": (repo_root / "pr-sqa.toml").exists(),
        "github_token": bool(os.getenv("GITHUB_TOKEN")),
    }
    for name, ok in checks.items():
        status = "OK" if ok else "MISSING"
        print(f"[{status}] {name}")
    print(f"Configured LLM provider: {cfg.llm.provider} ({cfg.llm.model})")
    print(f"Configured runner mode: {cfg.runner.mode} (network={cfg.runner.docker_network})")

    if check_llm:
        try:
            provider = build_llm_provider(cfg.llm)
            provider.complete_json("Reply with JSON {\"ok\": true}", "{}")
            print("[OK] llm_connectivity")
        except Exception as exc:
            print(f"[FAIL] llm_connectivity: {exc}")
            return 1

    core_ok = checks["git"] and checks["python3"]
    if cfg.runner.mode == "docker" and not checks["docker_daemon"]:
        return 1
    return 0 if core_ok else 1


if __name__ == "__main__":
    sys.exit(main())
