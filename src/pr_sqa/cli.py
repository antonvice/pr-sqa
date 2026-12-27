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
import urllib.error
import urllib.request
from pathlib import Path

from pr_sqa import __version__
from pr_sqa.config import (
    _PROVIDER_KEY_ENV_MAP,
    get_global_config_dir,
    load_config,
    save_env_key,
    save_global_env_key,
    save_global_llm_config,
)
from pr_sqa.context.detector import detect_repo_profile
from pr_sqa.context.diff_parser import EMPTY_TREE_SHA, resolve_git_root
from pr_sqa.hooks import apply_proposed_edits, render_last_view, run_pre_push_hook
from pr_sqa.llm.provider import build_llm_provider
from pr_sqa.pipeline.evals import format_eval_markdown, run_eval_suite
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
    "unsloth-llama": (
        "openai_compat",
        "Qwen3.5-4B",
        "http://localhost:18080/v1",
        "Serve your downloaded Unsloth GGUF via ~/.unsloth/llama.cpp/build/bin/llama-server --port 18080",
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
        "Set: export PR_SQA_LLM_API_KEY=sk-... (or OPENAI_API_KEY, or pass --api-key during `pr-sqa setup`)",
    ),
    "gemini": (
        "gemini",
        "gemini-2.5-flash",
        "https://generativelanguage.googleapis.com/v1beta",
        "Set: export PR_SQA_LLM_API_KEY=... (or GEMINI_API_KEY / GOOGLE_API_KEY)",
    ),
    "together": (
        "togetherai",
        "Qwen/Qwen2.5-Coder-32B-Instruct",
        "https://api.together.xyz/v1",
        "Set: export PR_SQA_LLM_API_KEY=... (or TOGETHER_API_KEY)",
    ),
    "togetherai": (
        "togetherai",
        "Qwen/Qwen2.5-Coder-32B-Instruct",
        "https://api.together.xyz/v1",
        "Set: export PR_SQA_LLM_API_KEY=... (or TOGETHER_API_KEY)",
    ),
    "claude": (
        "claude",
        "claude-sonnet-4-20250514",
        "https://api.anthropic.com/v1",
        "Set: export PR_SQA_LLM_API_KEY=sk-ant-... (or ANTHROPIC_API_KEY)",
    ),
    "anthropic": (
        "anthropic",
        "claude-sonnet-4-20250514",
        "https://api.anthropic.com/v1",
        "Set: export PR_SQA_LLM_API_KEY=sk-ant-... (or ANTHROPIC_API_KEY)",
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
    p.add_argument("--apply-test-edits", action="store_true", help="Apply validated AI test updates directly.")
    p.add_argument("--fast", action="store_true", help="Skip temporary test synthesis if tests already changed & skip tool steps.")
    p.add_argument("--ticket", default=None, help="Linked issue/ticket acceptance criteria for PR scope checks.")
    p.add_argument("--ticket-file", default=None, help="Path to file with linked issue/ticket acceptance criteria.")
    p.add_argument("--format", choices=["markdown", "json", "sarif"], default="markdown", help="Output format.")
    p.add_argument("--output", default=None, help="Optional file path to write report.")


def _add_setup_parsers(sub: argparse._SubParsersAction) -> None:
    setup_p = sub.add_parser("setup", help="One-command setup: config, LLM preset/key, pre-push hook, and PR CI.")
    setup_p.add_argument("--repo", default=".", help="Target repository root.")
    setup_p.add_argument("--preset", choices=sorted(LLM_PRESETS.keys()), default="unsloth-qwen", help="LLM preset.")
    setup_p.add_argument("--api-key", default=None, help="Optional API key saved privately in .pr-sqa/env.")
    setup_p.add_argument("--model", default=None, help="Optional custom model name override.")
    setup_p.add_argument("--base-url", default=None, help="Optional custom base URL override.")
    setup_p.add_argument("--ci", choices=["github", "gitlab", "both", "none"], default="github", help="PR CI workflow.")
    setup_p.add_argument("--no-hook", action="store_true", help="Skip installing .git/hooks/pre-push.")
    setup_p.add_argument("--force", action="store_true", help="Overwrite existing config/workflow/hook files.")

    point_p = sub.add_parser(
        "point",
        help="Point global user config (~/.config/pr-sqa) at an LLM server URL or preset so `pr-sqa` works in any git repo.",
    )
    point_p.add_argument("target", help="LLM base URL (e.g. http://localhost:18080/v1) or preset name.")
    point_p.add_argument("--model", default=None, help="Optional model ID override (auto-queried from /v1/models if omitted).")
    point_p.add_argument("--api-key", default=None, help="Optional API key stored privately in ~/.config/pr-sqa/env.")

    use_p = sub.add_parser("use", help="Switch LLM preset in pr-sqa.toml (or globally with --global).")
    use_p.add_argument("preset", choices=sorted(LLM_PRESETS.keys()), help="LLM preset name.")
    use_p.add_argument("--repo", default=".", help="Target repository root.")
    use_p.add_argument("--model", default=None, help="Optional custom model name override.")
    use_p.add_argument("--base-url", default=None, help="Optional custom base URL override.")
    use_p.add_argument("--global", dest="global_cfg", action="store_true", help="Save to global ~/.config/pr-sqa/config.toml instead of repo.")

    init_p = sub.add_parser("init", help="Install pr-sqa config and CI workflow into a repository.")
    init_p.add_argument("--repo", default=".", help="Target git repository root.")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing config/workflow files.")
    init_p.add_argument("--no-ci", action="store_true", help="Alias for --ci none.")
    init_p.add_argument("--ci", choices=["github", "gitlab", "both", "none"], default="github", help="CI workflow.")
    init_p.add_argument("--with-hook", action="store_true", help="Install local .git/hooks/pre-push hook.")

    doc_p = sub.add_parser("doctor", help="Check git, python, docker, config, and optional LLM readiness.")
    doc_p.add_argument("--repo", default=".", help="Path to git repository root.")
    doc_p.add_argument("--check-llm", action="store_true", help="Verify live LLM connectivity.")

    clean_p = sub.add_parser("clean", help="Remove ephemeral PR SQA tests and temporary probes.")
    clean_p.add_argument("--repo", default=".", help="Path to git repository root.")
    clean_p.add_argument("--all", action="store_true", help="Also remove call-graph caches and baselines.")


def _add_execution_parsers(sub: argparse._SubParsersAction) -> None:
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

    view_p = sub.add_parser("view", aliases=["last"], help="View the last report, created tests, and test edits.")
    view_p.add_argument("--repo", default=".", help="Path to git repository root.")
    view_p.add_argument("--tests", action="store_true", help="Print full contents of generated test files.")
    view_p.add_argument("--edits", action="store_true", help="Print full contents of proposed test edits.")
    view_p.add_argument("--json", action="store_true", help="Print raw JSON report.")

    apply_p = sub.add_parser("apply-edits", help="Apply verified proposed edits from last run to existing tests.")
    apply_p.add_argument("--repo", default=".", help="Path to git repository root.")
    apply_p.add_argument("--all", action="store_true", help="Also apply unverified (non-failing) edits.")

    hook_p = sub.add_parser("hook-run", help="Internal pre-push hook runner invoked by .git/hooks/pre-push.")
    hook_p.add_argument("remote_name", nargs="?", default="")
    hook_p.add_argument("remote_url", nargs="?", default="")
    hook_p.add_argument("--repo", default=".", help="Path to git repository root.")
    hook_p.add_argument("--mock", action="store_true", help="Force mock provider.")
    hook_p.add_argument("--interactive", action="store_true", help="Prompt interactively to apply verified test patches.")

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

    eval_p = sub.add_parser("eval", help="Benchmark your configured LLM (e.g. Unsloth Qwen vs API) on seeded PR bugs.")
    eval_p.add_argument("--repo", default=".", help="Path to git repository root.")
    eval_p.add_argument("--mock", action="store_true", help="Run eval using offline mock provider.")
    eval_p.add_argument("--provider", default=None, help="Override configured LLM provider.")
    eval_p.add_argument("--model", default=None, help="Override configured LLM model.")
    eval_p.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format.")


def _add_subparsers(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="command")
    _add_setup_parsers(sub)
    _add_execution_parsers(sub)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-sqa",
        description="Deterministic-first PR SQA pipeline (open-source CodeRabbit alternative).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_subparsers(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv) or ["check"]
    args = _build_parser().parse_args(effective_argv)

    if args.command == "point":
        return _cmd_point(
            args.target,
            model=getattr(args, "model", None),
            api_key=getattr(args, "api_key", None),
        )
    if args.command == "setup":
        return _cmd_setup(args)
    if args.command == "init":
        ci_choice = "none" if args.no_ci else args.ci
        repo_path = resolve_git_root(Path(args.repo)) if args.repo == "." else Path(args.repo).resolve()
        return _cmd_init(repo_path, force=args.force, ci_provider=ci_choice, with_hook=args.with_hook)
    if args.command == "use":
        return _cmd_use(
            resolve_git_root(Path(args.repo)),
            args.preset,
            model=args.model,
            base_url=args.base_url,
            is_global=bool(getattr(args, "global_cfg", False)),
        )
    if args.command in {"view", "last"}:
        rc, text = render_last_view(resolve_git_root(Path(args.repo)), show_tests=args.tests, show_edits=args.edits, as_json=args.json)
        print(text)
        return rc
    if args.command == "apply-edits":
        rc, msgs = apply_proposed_edits(resolve_git_root(Path(args.repo)), include_unverified=args.all)
        for m in msgs:
            print(f"Applied: {m}" if rc == 0 and not m.startswith("No ") else m)
        return rc
    if args.command == "hook-run":
        stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
        return run_pre_push_hook(
            resolve_git_root(Path(args.repo)),
            stdin_text,
            force_mock=args.mock,
            interactive=args.interactive,
        )
    if args.command == "doctor":
        return _cmd_doctor(resolve_git_root(Path(args.repo)), check_llm=args.check_llm)
    if args.command == "clean":
        return _cmd_clean(resolve_git_root(Path(args.repo)), remove_all=args.all)
    if args.command == "eval":
        return _cmd_eval(args)
    if args.command == "reply":
        return _cmd_reply(args)
    if args.command in {"run", "check"}:
        return _cmd_run(args, is_check=(args.command == "check"))
    return 2


def _probe_models_endpoint(base_url: str, api_key: str | None = None) -> tuple[str, list[str]]:
    """Query /v1/models (or Ollama /api/tags) to auto-detect served models and normalize base_url."""
    clean = base_url.rstrip("/")
    candidates = [clean] if clean.endswith("/v1") else [f"{clean}/v1", clean]
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    for cand in candidates:
        req = urllib.request.Request(f"{cand}/models", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue
        raw_items = data.get("data") if isinstance(data, dict) else None
        if isinstance(raw_items, list):
            models = [str(item.get("id", "")).strip() for item in raw_items if isinstance(item, dict) and item.get("id")]
            if models:
                return cand, models

    tags_root = clean.removesuffix("/v1")
    try:
        req = urllib.request.Request(f"{tags_root}/api/tags", headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        raw_models = data.get("models") if isinstance(data, dict) else None
        if isinstance(raw_models, list):
            models = [str(item.get("name", "")).strip() for item in raw_models if isinstance(item, dict) and item.get("name")]
            if models:
                return f"{tags_root}/v1", models
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        pass

    return (clean if clean.endswith("/v1") else f"{clean}/v1"), []


def _cmd_point(target: str, model: str | None = None, api_key: str | None = None) -> int:
    """Configure a global user-wide LLM endpoint or preset so `pr-sqa` works in any git repo."""
    if target.startswith(("http://", "https://")):
        norm_url, detected = _probe_models_endpoint(target, api_key=api_key)
        provider = "ollama" if ":11434" in norm_url else "openai_compat"
        chosen_model = model or (detected[0] if detected else LLM_PRESETS["openai"][1])
        cfg_path = save_global_llm_config(provider, chosen_model, norm_url)
        if api_key:
            save_global_env_key("PR_SQA_LLM_API_KEY", api_key)
        src_note = f"auto-detected from {norm_url}/models" if detected and not model else "configured"
        print(f"Pointed global config ({cfg_path}) -> {provider}: {chosen_model} @ {norm_url} ({src_note})")
        print("Now `cd` into any git repository and run `pr-sqa`!")
        return 0

    if target not in LLM_PRESETS:
        valid = ", ".join(LLM_PRESETS)
        print(f"Error: '{target}' is neither an http(s):// URL nor a preset ({valid})", file=sys.stderr)
        return 2

    provider, default_model, default_url, tip = LLM_PRESETS[target]
    chosen_model = model or default_model
    cfg_path = save_global_llm_config(provider, chosen_model, default_url)
    if api_key:
        env_names = _PROVIDER_KEY_ENV_MAP.get(provider, ("PR_SQA_LLM_API_KEY",))
        save_global_env_key(env_names[0], api_key)
    print(f"Pointed global config ({cfg_path}) -> preset '{target}' ({provider}: {chosen_model} @ {default_url})")
    print(f"Next: {tip if not api_key else 'cd into any git repo and run `pr-sqa`!'}")
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    repo_root = resolve_git_root(Path(args.repo)) if args.repo == "." else Path(args.repo).resolve()
    _cmd_init(repo_root, force=args.force, ci_provider=args.ci, with_hook=not args.no_hook)
    _cmd_use(repo_root, args.preset, model=args.model, base_url=args.base_url)

    if args.api_key:
        env_path = save_env_key(repo_root, "PR_SQA_LLM_API_KEY", args.api_key)
        print(f"Saved PR_SQA_LLM_API_KEY privately to {env_path}")

    print("\nSetup complete! Workflow:")
    print("  1. On `git push`: `.git/hooks/pre-push` verifies pushed commits and saves results to `.pr-sqa/`.")
    print("  2. Inspect created tests & comments anytime: `./pr-sqa view --tests --edits` (or `pr-sqa view`).")
    if args.ci != "none":
        print("  3. Post-push on GitHub PR: `.github/workflows/pr-sqa.yml` runs on PR open/update & posts PR comments.")
        if args.preset in {"openai", "gemini", "together", "togetherai", "claude", "anthropic"}:
            print("     Remember to add `PR_SQA_LLM_API_KEY` (or provider key secret) in GitHub Repo -> Settings -> Secrets.")
    return 0


def _auto_detect_refs(repo_root: Path) -> tuple[str, str]:
    """Choose the smartest git diff range (dirty, untracked, single-commit, or feature branch)."""
    porcelain = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if porcelain.returncode == 0 and porcelain.stdout.strip():
        return "HEAD", "WORKING"

    has_head_parent = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", "HEAD~1"],
        capture_output=True,
        text=True,
        check=False,
    ).returncode == 0
    if not has_head_parent:
        has_head = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).returncode == 0
        if has_head:
            return EMPTY_TREE_SHA, "HEAD"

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


def _cmd_use(
    repo_root: Path,
    preset: str,
    model: str | None,
    base_url: str | None,
    is_global: bool = False,
) -> int:
    provider, default_model, default_url, tip = LLM_PRESETS[preset]
    chosen_model = model or default_model
    chosen_url = base_url or default_url

    if is_global:
        cfg_path = save_global_llm_config(provider, chosen_model, chosen_url)
        print(f"Switched global {cfg_path} -> preset '{preset}' ({provider}: {chosen_model} @ {chosen_url})")
        print(f"Next: {tip}")
        return 0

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
    return pattern.sub(rf'\1"{value}"', content, count=1) if pattern.search(content) else content


def _cmd_eval(args: argparse.Namespace) -> int:
    repo_root = resolve_git_root(Path(args.repo))
    cfg = load_config(repo_root)
    if args.mock:
        cfg.llm.provider = "mock"
    if args.provider:
        cfg.llm.provider = args.provider
    if args.model:
        cfg.llm.model = args.model
    try:
        report = run_eval_suite(repo_root, config=cfg)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(dataclasses.asdict(report), indent=2))
    else:
        print(format_eval_markdown(report))
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    repo_root = resolve_git_root(Path(args.repo))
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
    try:
        reply_md = handle_pr_reply(
            repo_root=repo_root,
            comment_body=body,
            base_ref=args.base or auto_base,
            head_ref=args.head or auto_head,
            config=cfg,
            post_comment=args.post_comment,
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(reply_md)
    return 0


def _cmd_run(args: argparse.Namespace, is_check: bool = False) -> int:
    repo_root = resolve_git_root(Path(args.repo))
    if not (repo_root / ".git").exists():
        print(
            f"Error: '{repo_root}' is not inside a git repository. `cd` into a git repo or pass --repo <path>.",
            file=sys.stderr,
        )
        return 2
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
    if getattr(args, "fast", False):
        cfg.tests.skip_synth_if_tested = True
        cfg.llm.max_tool_steps = 0
    if getattr(args, "ticket", None):
        cfg.context.ticket_text = str(args.ticket)
    elif getattr(args, "ticket_file", None):
        tp = Path(args.ticket_file)
        if tp.is_file():
            cfg.context.ticket_text = tp.read_text(encoding="utf-8", errors="ignore")

    if is_check and (args.base is None or args.head is None):
        auto_base, auto_head = _auto_detect_refs(repo_root)
        base_ref = args.base or auto_base
        head_ref = args.head or auto_head
        suite_note = f" + {len(cfg.runner.path_suites)} sub-suites" if cfg.runner.path_suites else ""
        tests_note = f"{cfg.runner.unit_test_cmd or 'auto-skip'}{suite_note}"
        print(
            f"[pr-sqa] {repo_root.name} ({base_ref}..{head_ref}) | "
            f"llm={cfg.llm.provider}:{cfg.llm.model} | tests={tests_note}",
            file=sys.stderr,
        )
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
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")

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

    for rel in ("generated_tests", "proposed_edits", "cov_probe.py", "coverage_hits.json", "last_report.md", "last_report.json"):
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
    profile = detect_repo_profile(repo_root)
    cmd = profile.unit_test_cmd or profile.default_unit_cmd or "python3 -m unittest discover -s tests"
    return cmd, profile.docker_image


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
            else:
                print(f"Skipped {hook_file} (already exists; pass --force to overwrite)")

    gitignore = repo_root / ".gitignore"
    existing_gi = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if ".pr-sqa/" not in existing_gi:
        prefix = "" if (not existing_gi or existing_gi.endswith("\n")) else "\n"
        gitignore.write_text(existing_gi + prefix + ".pr-sqa/\n", encoding="utf-8")
        print(f"Updated {gitignore} with .pr-sqa/")

    return 0


def _detect_local_unsloth() -> tuple[str | None, list[str]]:
    home = Path.home()
    llama_bin = home / ".unsloth" / "llama.cpp" / "build" / "bin" / "llama-server"
    hub_dir = home / ".cache" / "huggingface" / "hub"
    models: list[str] = []
    if hub_dir.is_dir():
        try:
            models = sorted(
                p.name.removeprefix("models--").replace("--", "/")
                for p in hub_dir.iterdir()
                if p.is_dir() and p.name.startswith("models--unsloth--") and "GGUF" in p.name.upper()
            )
        except OSError:
            models = []
    return (str(llama_bin) if llama_bin.is_file() else None), models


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
        "pre_push_hook": (repo_root / ".git" / "hooks" / "pre-push").exists(),
        "github_token": bool(os.getenv("GITHUB_TOKEN")),
        "llm_api_key": bool(cfg.llm.api_key),
    }
    for name, ok in checks.items():
        status = "OK" if ok else "MISSING"
        print(f"[{status}] {name}")
    global_cfg = get_global_config_dir() / "config.toml"
    profile = detect_repo_profile(repo_root)
    print(f"[INFO] git_root: {repo_root}")
    print(f"[INFO] global_config: {global_cfg} ({'exists' if global_cfg.exists() else 'not set'})")
    print(
        f"[INFO] detected_stack: {profile.stack_name} "
        f"cmd={profile.unit_test_cmd or '(none)'} suites={len(profile.path_suites)}"
    )
    llama_server_path, unsloth_models = _detect_local_unsloth()
    if llama_server_path or unsloth_models:
        print(f"[INFO] unsloth_local: server={'yes' if llama_server_path else 'no'} models={unsloth_models[:5]}")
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
