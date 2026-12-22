"""Parallelized deterministic context collector (call graph, co-change coupling, docs, telemetry, static)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_sqa.config import ContextConfig
from pr_sqa.context.call_graph import CallGraphIndex
from pr_sqa.context.contract_check import run_contract_checks
from pr_sqa.context.dependency_audit import run_dependency_audit
from pr_sqa.context.diff_parser import collect_git_diff
from pr_sqa.context.static_checks import assess_pr_risk, run_static_checks
from pr_sqa.models import CallGraphImpact, ContextBundle, FileDiff

_DEPENDENCY_FILES = {
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "requirements-dev.txt",
    "package.json",
    "go.mod",
    "cargo.toml",
    "dockerfile",
}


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
            repo_root=repo_root,
        )

    def _get_static() -> list:
        res = run_static_checks(repo_root, diff) if cfg.enable_static_checks else []
        res.extend(run_contract_checks(repo_root, base_ref, head_ref, diff))
        if cfg.enable_dependency_audit and dependency_changes:
            try:
                res.extend(run_dependency_audit(repo_root, dependency_changes))
            except Exception:
                pass
        return res

    dependency_changes = [
        f.path
        for f in diff.files
        if Path(f.path).name.lower() in _DEPENDENCY_FILES
        or Path(f.path).name.lower().startswith("dockerfile")
    ]

    with ThreadPoolExecutor(max_workers=5) as pool:
        cg_future = pool.submit(_get_call_graph)
        commits_future = pool.submit(_read_recent_commits, repo_root, cfg.git_history_commits)
        file_hist_future = pool.submit(_read_file_histories, repo_root, diff.files)
        co_change_future = pool.submit(_read_co_change_coupling, repo_root, diff.files)
        docs_future = pool.submit(_read_ranked_doc_snippets, repo_root, cfg.docs_paths, diff.files)
        telemetry_future = pool.submit(_run_telemetry_hooks, repo_root, cfg.telemetry_hooks)
        static_future = pool.submit(_get_static)
        learnings_future = pool.submit(_read_learnings, repo_root, cfg.learnings_path)

        call_graph = cg_future.result()
        recent_commits = commits_future.result()
        file_history = file_hist_future.result()
        co_changed_files = co_change_future.result()
        doc_snippets = docs_future.result()
        telemetry_summary = telemetry_future.result()
        static_findings = static_future.result()
        learnings = learnings_future.result()

    risk = assess_pr_risk(diff, call_graph, static_findings, dependency_changes=dependency_changes)
    pr_intent = infer_pr_intent(diff, recent_commits)
    ticket_summary = resolve_linked_ticket(repo_root, recent_commits, cfg.ticket_text)

    return ContextBundle(
        diff=diff,
        call_graph=call_graph,
        recent_commits=recent_commits,
        file_history=file_history,
        co_changed_files=co_changed_files,
        dependency_changes=dependency_changes,
        doc_snippets=doc_snippets,
        telemetry_summary=telemetry_summary,
        static_findings=static_findings,
        risk=risk,
        pr_intent=pr_intent,
        learnings=learnings,
        ticket_summary=ticket_summary,
    )


_ISSUE_HASH_RE = re.compile(r"#(\d+)")
_BRANCH_ISSUE_RE = re.compile(r"(?:^|[/\-_])(\d{1,6})(?:[\-_]|$)")


def resolve_linked_ticket(repo_root: Path, recent_commits: list[str], explicit_ticket: str = "") -> str:
    """Resolve acceptance criteria from explicit ticket text or linked `#123` GitHub issues."""
    if explicit_ticket and explicit_ticket.strip().lower() != "auto":
        return explicit_ticket.strip()

    issue_nums: list[str] = []
    sources = list(recent_commits[:5])
    if os.getenv("PR_BODY"):
        sources.append(os.getenv("PR_BODY", ""))
    for src in sources:
        for num in _ISSUE_HASH_RE.findall(src):
            if num not in issue_nums:
                issue_nums.append(num)

    branch_proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if branch_proc.returncode == 0:
        for num in _BRANCH_ISSUE_RE.findall(branch_proc.stdout.strip()):
            if num not in issue_nums:
                issue_nums.append(num)

    if not issue_nums:
        return ""

    token = os.getenv("GITHUB_TOKEN", "")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if not (token and repo):
        return f"Linked issue references: {', '.join('#' + n for n in issue_nums[:3])}"

    fetched: list[str] = []
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    for num in issue_nums[:2]:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues/{num}", headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            title = str(data.get("title", "")).strip()
            body = str(data.get("body", "") or "").strip()[:700]
            if title:
                fetched.append(f"Issue #{num}: {title}\n{body}".strip())
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            continue
    return "\n\n".join(fetched) if fetched else f"Linked issue references: {', '.join('#' + n for n in issue_nums[:3])}"


def _read_learnings(repo_root: Path, learnings_path: str) -> list[str]:
    items: list[str] = []
    for rel in (learnings_path, ".pr-sqa/learnings.md"):
        target = repo_root / rel
        if not target.is_file():
            continue
        for raw in target.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("- ", "* ")):
                line = line[2:].strip()
            if line and line not in items:
                items.append(line)
    return items[:25]


def infer_pr_intent(diff: DiffBundle, recent_commits: list[str]) -> str:
    """Deterministically infer whether the PR is a feature, bugfix, refactor, or mixed."""
    if not diff.files:
        return "mixed"
    has_added_files = any(f.status == "added" for f in diff.files)
    added = sum(f.added_lines for f in diff.files)
    removed = sum(f.removed_lines for f in diff.files)
    head_msg = recent_commits[0].lower() if recent_commits else ""

    if any(tok in head_msg for tok in ("fix", "bug", "hotfix", "patch", "regression")):
        return "bugfix"
    if has_added_files or (added >= 20 and added > removed * 2):
        return "feature"
    if removed > 0 and abs(added - removed) <= max(10, int(added * 0.35)):
        return "refactor"
    return "mixed"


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


def _read_co_change_coupling(
    repo_root: Path,
    files: list[FileDiff],
    history_commits: int = 25,
) -> dict[str, float]:
    """Find files that historically change alongside the modified files (missed companion edits)."""
    changed_paths = [f.path for f in files[:10]]
    if not changed_paths:
        return {}
    changed_set = set(changed_paths)

    sha_proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "log",
            f"-n{history_commits}",
            "--pretty=format:%H",
            "--",
            *changed_paths,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    shas = [line.strip() for line in sha_proc.stdout.splitlines() if line.strip()]
    if sha_proc.returncode != 0 or len(shas) < 2:
        return {}

    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "log",
            "--no-walk",
            "--name-only",
            "--pretty=format:__PR_SQA_COMMIT__",
            *shas,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {}

    commits: list[set[str]] = []
    current: set[str] = set()
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if stripped == "__PR_SQA_COMMIT__":
            if current:
                commits.append(current)
                current = set()
        elif stripped:
            current.add(stripped)
    if current:
        commits.append(current)

    if len(commits) < 2:
        return {}

    co_counts: Counter[str] = Counter()
    for commit_files in commits:
        for path in commit_files:
            if path not in changed_set:
                co_counts[path] += 1

    total = len(commits)
    coupled: dict[str, float] = {}
    for path, count in co_counts.most_common(10):
        ratio = round(count / total, 2)
        if count >= 2 and ratio >= 0.4:
            coupled[path] = ratio
    return coupled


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
