"""Collects call graph, docs, git history, and optional telemetry into ContextBundle."""

from __future__ import annotations

import subprocess
from pathlib import Path

from pr_sqa.config import ContextConfig
from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.context.diff_parser import collect_git_diff
from pr_sqa.models import CallGraphImpact, ContextBundle


def collect_context(
    repo_root: Path,
    base_ref: str,
    head_ref: str,
    cfg: ContextConfig,
) -> ContextBundle:
    """Gather deterministic context around a PR diff."""
    diff = collect_git_diff(repo_root, base_ref=base_ref, head_ref=head_ref)

    if cfg.include_call_graph:
        index = CallGraphIndex()
        index.index_repository(repo_root)
        call_graph = index.analyze_impact(
            changed_files=[f.path for f in diff.files],
            max_depth=cfg.call_graph_max_depth,
        )
    else:
        call_graph = CallGraphImpact()

    recent_commits = _read_recent_commits(repo_root, cfg.git_history_commits)
    doc_snippets = _read_doc_snippets(repo_root, cfg.docs_paths)
    telemetry_summary = _run_telemetry_hooks(repo_root, cfg.telemetry_hooks)

    return ContextBundle(
        diff=diff,
        call_graph=call_graph,
        recent_commits=recent_commits,
        doc_snippets=doc_snippets,
        telemetry_summary=telemetry_summary,
    )


def _read_recent_commits(repo_root: Path, limit: int) -> list[str]:
    if limit <= 0:
        return []
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "log", f"-n{limit}", "--oneline"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _read_doc_snippets(repo_root: Path, docs_paths: list[str], max_chars: int = 2000) -> dict[str, str]:
    snippets: dict[str, str] = {}
    for entry in docs_paths:
        target = repo_root / entry
        if target.is_file():
            snippets[entry] = target.read_text(encoding="utf-8", errors="ignore")[:max_chars]
        elif target.is_dir():
            for md_file in sorted(target.rglob("*.md")):
                rel = md_file.relative_to(repo_root).as_posix()
                snippets[rel] = md_file.read_text(encoding="utf-8", errors="ignore")[:max_chars]
    return snippets


def _run_telemetry_hooks(repo_root: Path, hooks: list[str]) -> dict[str, str]:
    """Execute user-configured deterministic telemetry fetch commands."""
    results: dict[str, str] = {}
    for cmd in hooks:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            shell=True,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        results[cmd] = (proc.stdout or proc.stderr).strip()[:2000]
    return results
