"""Pre-push hook execution, saved-artifact viewer, and verified patch applicator."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from pr_sqa.config import load_config
from pr_sqa.pipeline.orchestrator import run_pipeline

_ZERO_SHA = "0" * 40


def _merge_base(repo_root: Path, target_sha: str) -> str | None:
    for branch in ("origin/main", "main", "origin/master", "master"):
        mb = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", branch, target_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            return mb.stdout.strip()
    return None


def resolve_pre_push_range(repo_root: Path, stdin_lines: list[str]) -> tuple[str, str] | None:
    """Resolve (base_ref, head_ref) from git's pre-push stdin lines."""
    for raw in stdin_lines:
        parts = raw.strip().split()
        if len(parts) < 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts[:4]
        if local_sha == _ZERO_SHA:
            continue
        if remote_sha != _ZERO_SHA:
            if remote_sha == local_sha:
                return None
            return remote_sha, local_sha

        mb = _merge_base(repo_root, local_sha)
        if mb and mb != local_sha:
            return mb, local_sha
        return f"{local_sha}~1", local_sha

    return None


def maybe_prompt_apply_edits(repo_root: Path, report, interactive: bool = False) -> None:
    if not interactive or not sys.stdin.isatty():
        return
    verified_edits = [e for e in getattr(report, "proposed_test_edits", []) if e.verified is not False]
    if not verified_edits:
        return
    try:
        answer = input(f"[pr-sqa] Apply {len(verified_edits)} verified test patch(es) now? [y/N]: ").strip().lower()
    except EOFError:
        return
    if answer in {"y", "yes"}:
        _rc, applied = apply_proposed_edits(repo_root, include_unverified=False)
        for path in applied:
            print(f"[pr-sqa] Applied patch: {path}")


def run_pre_push_hook(
    repo_root: Path,
    stdin_text: str,
    force_mock: bool = False,
    interactive: bool = False,
) -> int:
    """Execute PR SQA on commits being pushed and print summary + artifact locations."""
    diff_range = resolve_pre_push_range(repo_root, stdin_text.splitlines())
    if diff_range is None:
        print("[pr-sqa] No new commits to verify in this push.")
        return 0

    base_ref, head_ref = diff_range
    cfg = load_config(repo_root)
    if force_mock:
        cfg.llm.provider = "mock"
    cfg.tests.persistence_mode = "ephemeral"

    print(f"[pr-sqa] Pre-push verifying {base_ref[:8]}..{head_ref[:8]} using {cfg.llm.provider} ({cfg.llm.model})")
    try:
        report = run_pipeline(
            repo_root=repo_root,
            base_ref=base_ref,
            head_ref=head_ref,
            config=cfg,
            post_comment=False,
        )
    except RuntimeError as exc:
        print(f"[pr-sqa] Error: {exc}")
        print("[pr-sqa] Tip: start your local LLM server, run with PR_SQA_LLM_PROVIDER=mock git push, or bypass with git push --no-verify.")
        return 1

    print(report.markdown)
    _print_created_summary(repo_root)
    maybe_prompt_apply_edits(repo_root, report, interactive=interactive)
    if report.verdict == "PASS":
        return 0
    print("[pr-sqa] Push blocked due to CHANGES_REQUESTED (use `git push --no-verify` to bypass).")
    return 1


def _print_created_summary(repo_root: Path) -> None:
    gen_dir = repo_root / ".pr-sqa" / "generated_tests"
    edit_dir = repo_root / ".pr-sqa" / "proposed_edits"
    gen_files = sorted(p.relative_to(repo_root).as_posix() for p in gen_dir.glob("*") if p.is_file()) if gen_dir.is_dir() else []
    edit_files = sorted(p.relative_to(repo_root).as_posix() for p in edit_dir.glob("*") if p.is_file()) if edit_dir.is_dir() else []

    if gen_files:
        print("\n[pr-sqa] Created tests/benchmarks:")
        for p in gen_files:
            print(f"  - {p}")
    if edit_files:
        print("\n[pr-sqa] Proposed patches for existing tests:")
        for p in edit_files:
            print(f"  - {p}")

    print("\n[pr-sqa] Inspect anytime: `pr-sqa view --tests --edits` (or `./pr-sqa view --tests --edits`)")


def render_last_view(
    repo_root: Path,
    show_tests: bool = False,
    show_edits: bool = False,
    as_json: bool = False,
) -> tuple[int, str]:
    """Render the last saved PR SQA report, synthesized tests, and proposed test edits."""
    sqa_dir = repo_root / ".pr-sqa"
    report_json = sqa_dir / "last_report.json"
    report_md = sqa_dir / "last_report.md"

    if as_json:
        if not report_json.is_file():
            return 1, "No saved JSON report found in .pr-sqa/last_report.json. Run `pr-sqa check` or `git push` first."
        return 0, report_json.read_text(encoding="utf-8")

    if not report_md.is_file():
        return 1, "No saved report found in .pr-sqa/last_report.md. Run `pr-sqa check` or `git push` first."

    parts = [report_md.read_text(encoding="utf-8").rstrip()]

    gen_dir = sqa_dir / "generated_tests"
    if gen_dir.is_dir():
        gen_files = sorted(p for p in gen_dir.iterdir() if p.is_file())
        if gen_files:
            parts.append("\n---\n### Generated Test Files (`.pr-sqa/generated_tests`)")
            for fpath in gen_files:
                parts.append(f"- `{fpath.relative_to(repo_root).as_posix()}`")
                if show_tests:
                    parts.append(f"\n```python\n{fpath.read_text(encoding='utf-8').rstrip()}\n```")

    edit_dir = sqa_dir / "proposed_edits"
    if edit_dir.is_dir():
        edit_files = sorted(p for p in edit_dir.iterdir() if p.is_file())
        if edit_files:
            parts.append("\n---\n### Proposed Patched Test Previews (`.pr-sqa/proposed_edits`)")
            for fpath in edit_files:
                parts.append(f"- `{fpath.relative_to(repo_root).as_posix()}`")
                if show_edits:
                    parts.append(f"\n```python\n{fpath.read_text(encoding='utf-8').rstrip()}\n```")
            parts.append("\nRun `pr-sqa apply-edits` (or `./pr-sqa apply-edits`) to apply verified edits.")

    return 0, "\n".join(parts)


def apply_proposed_edits(repo_root: Path, include_unverified: bool = False) -> tuple[int, list[str]]:
    """Apply saved proposed test edits from the last PR SQA run into the repository."""
    report_json = repo_root / ".pr-sqa" / "last_report.json"
    if not report_json.is_file():
        return 1, ["No .pr-sqa/last_report.json found. Run `pr-sqa check` first."]

    data = json.loads(report_json.read_text(encoding="utf-8"))
    edits = data.get("proposed_test_edits", [])
    if not edits:
        return 0, ["No proposed test edits in the last report."]

    applied: list[str] = []
    for edit in edits:
        verified = edit.get("verified")
        if verified is False:
            continue
        if verified is None and not include_unverified:
            continue
        preview_rel = edit.get("patched_preview_path", "")
        target_rel = edit.get("target_file", "")
        if not preview_rel or not target_rel:
            continue
        preview_path = (repo_root / preview_rel).resolve()
        target_path = (repo_root / target_rel).resolve()
        try:
            target_path.relative_to(repo_root.resolve())
        except ValueError:
            continue
        if not preview_path.is_file():
            continue
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(preview_path, target_path)
        applied.append(target_rel)

    return 0, applied
