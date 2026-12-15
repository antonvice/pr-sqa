"""Command-line entry point for pr-sqa."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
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

LLM_PRESETS: dict[str, tuple[str, str, str, str]] = {
    "unsloth-qwen": (
        "ollama",
        "hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M",
        "http://localhost:11434/v1",
        "Run: ollama run hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M",
    ),
    "unsloth-qwen3": (
        "ollama",
        "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M",
        "http://localhost:11434/v1",
        "Run: ollama run hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M",
    ),
    "lmstudio-qwen": (
        "lmstudio",
        "unsloth/qwen2.5-coder-7b-instruct",
        "http://localhost:1234/v1",
        "Load the Unsloth Qwen model in LM Studio and start the local server on port 1234.",
    ),
    "openai": (
        "openai_compat",
        "gpt-4o-mini",
        "https://api.openai.com/v1",
        "Set: export PR_SQA_LLM_API_KEY=sk-...",
    ),
    "anthropic": (
        "anthropic",
        "claude-sonnet-4-20250514",
        "https://api.anthropic.com/v1",
        "Set: export PR_SQA_LLM_API_KEY=sk-ant-...",
    ),
    "mock": (
        "mock",
        "offline-mock",
        "http://localhost:11434/v1",
        "Offline mock mode enabled (no LLM server or API key needed).",
    ),
}


def _add_common_run_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", default=".", help="Path to git repository root.")
    p.add_argument("--config", default=None, help="Optional path to pr-sqa.toml.")
    p.add_argument("--mock", action="store_true", help="Use offline mock LLM (no local server/API needed).")
    p.add_argument("--provider", default=None, help="Override configured LLM provider.")
    p.add_argument("--model", default=None, help="Override configured LLM model.")
    p.add_argument("--mode", choices=["local", "docker"], default=None, help="Override runner mode.")
    p.add_argument("--fail-fast", action="store_true", help="Abort remaining suites on first failure.")
    p.add_argument("--parallel-suites", action="store_true", help="Run test suites concurrently.")
    p.add_argument(
        "--apply-test-edits",
        action="store_true",
        help="Apply validated AI test updates directly to existing test files.",
    )
    p.add_argument("--format", choices=["markdown", "json", "sarif"], default="markdown", help="Output format.")
    p.add_argument("--output", default=None, help="Optional file path to write report.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-sqa",
        description="Deterministic-first PR SQA pipeline (open-source CodeRabbit alternative).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    check_p = sub.add_parser("check", help="Auto-detect your changes and run PR SQA (dead-simple default).")
    _add_common_run_flags(check_p)
    check_p.add_argument("--base", default=None, help="Optional base git ref (auto-detected if omitted).")
    check_p.add_argument("--head", default=None, help="Optional head git ref (auto-detected if omitted).")

    run_p = sub.add_parser("run", help="Run the full PR SQA pipeline on a git diff range.")
    _add_common_run_flags(run_p)
    run_p.add_argument("--base", default="HEAD~1", help="Base git ref.")
    run_p.add_argument("--head", default="HEAD", help="Head git ref (or WORKING for uncommitted diff).")
    run_p.add_argument("--ephemeral", action="store_true", help="Force synthesized tests into ephemeral dir.")
    run_p.add_argument("--post-comment", action="store_true", help="Post/update report on GitHub PR.")

    use_p = sub.add_parser("use", help="Switch LLM preset in pr-sqa.toml (e.g. unsloth-qwen, openai, anthropic, mock).")
    use_p.add_argument("preset", choices=sorted(LLM_PRESETS.keys()), help="LLM preset name.")
    use_p.add_argument("--repo", default=".", help="Target repository root.")
    use_p.add_argument("--model", default=None, help="Optional custom model name override.")
    use_p.add_argument("--base-url", default=None, help="Optional custom base URL override.")

    init_p = sub.add_parser("init", help="Install pr-sqa config and CI workflow into a repository.")
    init_p.add_argument("--repo", default=".", help="Target git repository root.")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing config/workflow files.")
    init_p.add_argument("--no-ci", action="store_true", help="Alias for --ci none.")
    init_p.add_argument("--ci", choices=["github", "gitlab", "both", "none"], default="github", help="CI workflow template.")
    init_p.add_argument("--with-hook", action="store_true", help="Install local .git/hooks/pre-push hook.")

    reply_p = sub.add_parser("reply", help="Ask a question or command (@pr-sqa) about current changes.")
    reply_p.add_argument("text", nargs="?", default=None, help="Comment or question (shortcut for --comment).")
    reply_p.add_argument("--repo", default=".", help="Path to git repository root.")
    reply_p.add_argument("--base", default=None, help="Base git ref (auto-detected if omitted).")
    reply_p.add_argument("--head", default=None, help="Head git ref (auto-detected if omitted).")
    reply_p.add_argument("--comment", default=None, help="Comment body mentioning @pr-sqa.")
    reply_p.add_argument("--comment-file", default=None, help="File containing comment body.")
    reply_p.add_argument("--config", default=None, help="Optional path to pr-sqa.toml.")
    reply_p.add_argument("--mock", action="store_true", help="Use offline mock LLM.")
    reply_p.add_argument("--post-comment", action="store_true", help="Post reply to GitHub PR.")

    doc_p = sub.add_parser("doctor", help="Check git, python, docker, config, and optional LLM readiness.")
    doc_p.add_argument("--repo", default=".", help="Path to git repository root.")
    doc_p.add_argument("--check-llm", action="store_true", help="Verify live LLM connectivity.")

    clean_p = sub.add_parser("clean", help="Remove ephemeral PR SQA tests and temporary probes.")
    clean_p.add_argument("--repo", default=".", help="Path to git repository root.")
    clean_p.add_argument("--all", action="store_true", help="Also remove call-graph caches and baselines.")
    return parser


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if not effective_argv:
        effective_argv = ["check"]

    args = _build_parser().parse_args(effective_argv)
    if args.command == "init":
        ci_choice = "none" if args.no_ci else args.ci
        return _cmd_init(Path(args.repo).resolve(), force=args.force, ci_provider=ci_choice, with_hook=args.with_hook)
    if args.command == "use":
        return _cmd_use(Path(args.repo).resolve(), args.preset, model=args.model, base_url=args.base_url)
    if args.command == "doctor":
        return _cmd_doctor(Path(args.repo).resolve(), check_llm=args.check_llm)
    if args.command == "clean":
        return _cmd_clean(Path(args.repo).resolve(), remove_all=args.all)
    if args.command == "reply":
        return _cmd_reply(args)
    if args.command in {"run", "check"}:
        return _cmd_run(args, is_check=(args.command == "check"))
    return 2


def _auto_detect_refs(repo_root: Path) -> tuple[str, str]:
    """Choose the smartest git diff range for local developer ergonomics."""
    dirty = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if dirty.returncode == 0 and dirty.stdout.strip():
        return "HEAD", "WORKING"

    branch_proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if branch and branch not in {"main", "master", "HEAD"}:
        for candidate in ("origin/main", "main", "origin/master", "master"):
            check = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", candidate],
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode == 0:
                return candidate, "HEAD"

    return "HEAD~1", "HEAD"


def _cmd_use(repo_root: Path, preset: str, model: str | None, base_url: str | None) -> int:
    provider, default_model, default_url, tip = LLM_PRESETS[preset]
    chosen_model = model or default_model
    chosen_url = base_url or default_url

    cfg_path = repo_root / "pr-sqa.toml"
    if not cfg_path.exists():
        _cmd_init(repo_root, force=False, ci_provider="none", with_hook=False)

    text = cfg_path.read_text(encoding="utf-8")
    text = _replace_toml_key(text, "provider", provider)
    text = _replace_toml_key(text, "model", chosen_model)
    text = _replace_toml_key(text, "base_url", chosen_url)
    cfg_path.write_text(text, encoding="utf-8")

    print(f"Switched {cfg_path.name} -> preset '{preset}' ({provider}: {chosen_model} @ {chosen_url})")
    print(f"Next: {tip}")
    return 0


def _replace_toml_key(content: str, key: str, value: str) -> str:
    pattern = re.compile(rf'^({re.escape(key)}\s*=\s*)"[^"]*"', re.MULTILINE)
    if pattern.search(content):
        return pattern.sub(rf'\1"{value}"', content, count=1)
    return content


def _cmd_reply(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    cfg_path = Path(args.config).resolve() if args.config else None
    cfg = load_config(repo_root, cfg_path)
    if args.mock:
        cfg.llm.provider = "mock"

    body = args.comment or args.text or (
        Path(args.comment_file).read_text(encoding="utf-8") if args.comment_file else ""
    )
    if not body:
        print("Error: provide a question or --comment / --comment-file", file=sys.stderr)
        return 2

    auto_base, auto_head = _auto_detect_refs(repo_root)
    base_ref = args.base or auto_base
    head_ref = args.head or auto_head

    try:
        reply_md = handle_pr_reply(
            repo_root=repo_root,
            comment_body=body,
            base_ref=base_ref,
            head_ref=head_ref,
            config=cfg,
            post_comment=args.post_comment,
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(reply_md)
    return 0


def _cmd_run(args: argparse.Namespace, is_check: bool = False) -> int:
    repo_root = Path(args.repo).resolve()
    cfg_path = Path(args.config).resolve() if args.config else None
    cfg = load_config(repo_root, cfg_path)
    if args.mock:
        cfg.llm.provider = "mock"
    if args.provider:
        cfg.llm.provider = args.provider
    if args.model:
        cfg.llm.model = args.model
    if args.mode:
        cfg.runner.mode = args.mode
    if is_check or getattr(args, "ephemeral", False):
        cfg.tests.persistence_mode = "ephemeral"
    if args.fail_fast:
        cfg.runner.fail_fast = True
    if args.parallel_suites:
        cfg.runner.parallel_suites = True
    if args.apply_test_edits:
        cfg.tests.apply_test_edits = True

    if is_check and (args.base is None or args.head is None):
        auto_base, auto_head = _auto_detect_refs(repo_root)
        base_ref = args.base or auto_base
        head_ref = args.head or auto_head
        print(f"[pr-sqa] Checking diff {base_ref}..{head_ref} with {cfg.llm.provider} ({cfg.llm.model})", file=sys.stderr)
    else:
        base_ref = args.base or "HEAD~1"
        head_ref = args.head or "HEAD"

    try:
        report = run_pipeline(
            repo_root=repo_root,
            base_ref=base_ref,
            head_ref=head_ref,
            config=cfg,
            post_comment=getattr(args, "post_comment", False),
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    rendered = _format_output(report, args.format)
    default_out = (repo_root / ".pr-sqa" / "last_report.md") if is_check else None
    out_target = Path(args.output) if args.output else default_out
    if out_target is not None:
        out_target.parent.mkdir(parents=True, exist_ok=True)
        out_target.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    return 0 if report.verdict == "PASS" else 1


def _format_output(report, fmt: str) -> str:
    if fmt == "json":
        return json.dumps(dataclasses.asdict(report), indent=2)
    if fmt == "sarif":
        return json.dumps(report.sarif, indent=2)
    return report.markdown


def _cmd_clean(repo_root: Path, remove_all: bool = False) -> int:
    sqa_dir = repo_root / ".pr-sqa"
    if not sqa_dir.exists():
        print("Nothing to clean.")
        return 0
    if remove_all:
        shutil.rmtree(sqa_dir, ignore_errors=True)
        print(f"Removed {sqa_dir}")
        return 0

    for rel in ("generated_tests", "proposed_edits", "cov_probe.py", "coverage_hits.json", "last_report.md"):
        target = sqa_dir / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            print(f"Removed {target}")
        elif target.is_file():
            target.unlink(missing_ok=True)
            print(f"Removed {target}")
    return 0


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
    print(f"Configured LLM provider: {cfg.llm.provider} ({cfg.llm.model} @ {cfg.llm.base_url})")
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
