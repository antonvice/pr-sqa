"""Command-line entry point for pr-sqa."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from pr_sqa.config import load_config
from pr_sqa.pipeline.orchestrator import run_pipeline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pr-sqa",
        description="Deterministic-first PR SQA pipeline (open-source CodeRabbit alternative).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the full PR SQA pipeline on a git diff range.")
    run_p.add_argument("--repo", default=".", help="Path to git repository root.")
    run_p.add_argument("--base", default="HEAD~1", help="Base git ref.")
    run_p.add_argument("--head", default="HEAD", help="Head git ref.")
    run_p.add_argument("--config", default=None, help="Optional path to pr-sqa.toml.")
    run_p.add_argument("--post-comment", action="store_true", help="Post report to GitHub PR.")

    doc_p = sub.add_parser("doctor", help="Check git, python, docker, and config readiness.")
    doc_p.add_argument("--repo", default=".", help="Path to git repository root.")

    args = parser.parse_args(argv)

    if args.command == "doctor":
        return _cmd_doctor(Path(args.repo).resolve())

    if args.command == "run":
        repo_root = Path(args.repo).resolve()
        cfg_path = Path(args.config).resolve() if args.config else None
        cfg = load_config(repo_root, cfg_path)
        report = run_pipeline(
            repo_root=repo_root,
            base_ref=args.base,
            head_ref=args.head,
            config=cfg,
            post_comment=args.post_comment,
        )
        print(report.markdown)
        return 0 if report.verdict == "PASS" else 1

    return 2


def _cmd_doctor(repo_root: Path) -> int:
    cfg = load_config(repo_root)
    checks = {
        "git": shutil.which("git") is not None,
        "python3": shutil.which("python3") is not None,
        "docker": shutil.which("docker") is not None,
        "config_file": (repo_root / "pr-sqa.toml").exists(),
    }
    for name, ok in checks.items():
        status = "OK" if ok else "MISSING"
        print(f"[{status}] {name}")
    print(f"Configured LLM provider: {cfg.llm.provider} ({cfg.llm.model})")
    print(f"Configured runner mode: {cfg.runner.mode}")
    return 0 if checks["git"] and checks["python3"] else 1


if __name__ == "__main__":
    sys.exit(main())
