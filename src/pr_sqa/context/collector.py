"""Parallelized deterministic context collector (call graph, file history, docs, telemetry, static checks)."""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_sqa.config import ContextConfig
from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.context.diff_parser import collect_git_diff
from pr_sqa.context.static_checks import assess_pr_risk, run_static_checks
from pr_sqa.models import CallGraphImpact, ContextBundle, FileDiff


def collect_context(
    repo_root: Path,
    base_ref: str,
    head_ref: str,
    cfg: ContextConfig,
) -> ContextBundle:
    """Gather deterministic context around a PR diff using parallel workers."""
    diff = collect_git_diff(
        repo_root,
        base_ref=base_ref,
        head_ref=head_ref,
        ignore_paths=cfg.ignore_paths,
    )

    def _get_call_graph() -> CallGraphImpact:
        if not cfg.include_call_graph:
            return CallGraphImpact()
        index = CallGraphIndex()
        index.index_repository(repo_root, use_cache=cfg.call_graph_cache)
        return index.analyze_impact(
            changed_files=[f.path for f in diff.files],
            max_depth=cfg.call_graph_max_depth,
        )

    def _get_static() -> list:
        if not cfg.enable_static_checks:
            return []
        return run_static_checks(repo_root, diff)

    with ThreadPoolExecutor(max_workers=4) as pool:
        cg_future = pool.submit(_get_call_graph)
        commits_future = pool.submit(_read_recent_commits, repo_root, cfg.git_history_commits)
        file_hist_future = pool.submit(_read_file_histories, repo_root, diff.files)
        docs_future = pool.submit(_read_ranked_doc_snippets, repo_root, cfg.docs_paths, diff.files)
        telemetry_future = pool.submit(_run_telemetry_hooks, repo_root, cfg.telemetry_hooks)
        static_future = pool.submit(_get_static)

        call_graph = cg_future.result()
        recent_commits = commits_future.result()
        file_history = file_hist_future.result()
        doc_snippets = docs_future.result()
        telemetry_summary = telemetry_future.result()
        static_findings = static_future.result()

    risk = assess_pr_risk(diff, call_graph, static_findings)

    return ContextBundle(
        diff=diff,
        call_graph=call_graph,
        recent_commits=recent_commits,
        file_history=file_history,
        doc_snippets=doc_snippets,
        telemetry_summary=telemetry_summary,
        static_findings=static_findings,
        risk=risk,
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


def _read_file_histories(
    repo_root: Path,
    files: list[FileDiff],
    max_files: int = 8,
    per_file_commits: int = 4,
) -> dict[str, list[str]]:
    """Collect commit history scoped specifically to the files touched by the PR."""
    histories: dict[str, list[str]] = {}
    for fdiff in files[:max_files]:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", f"-n{per_file_commits}", "--oneline", "--", fdiff.path],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            histories[fdiff.path] = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return histories


def _read_ranked_doc_snippets(
    repo_root: Path,
    docs_paths: list[str],
    changed_files: list[FileDiff],
    max_chars: int = 1800,
) -> dict[str, str]:
    """Read docs and sort them by keyword relevance to modified file stems."""
    keywords = {
        part.lower()
        for f in changed_files
        for part in Path(f.path).stem.replace("-", "_").split("_")
        if len(part) >= 3
    }

    candidates: list[tuple[int, str, str]] = []
    for entry in docs_paths:
        target = repo_root / entry
        files_to_read: list[Path] = []
        if target.is_file():
            files_to_read.append(target)
        elif target.is_dir():
            files_to_read.extend(sorted(target.rglob("*.md")))

        for md_file in files_to_read:
            rel = md_file.relative_to(repo_root).as_posix()
            text = md_file.read_text(encoding="utf-8", errors="ignore")[:max_chars]
            lower_all = (rel + "\n" + text).lower()
            score = sum(1 for kw in keywords if kw in lower_all)
            candidates.append((score, rel, text))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    return {rel: text for _, rel, text in candidates[:8]}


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
