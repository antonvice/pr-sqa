"""Deterministic git diff parser."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from pr_sqa.models import DiffBundle, FileDiff

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_SYMBOL_RE = re.compile(r"^@@ .*? @@\s*(.+)$")


def parse_unified_diff(raw_diff: str, base_ref: str = "HEAD~1", head_ref: str = "HEAD") -> DiffBundle:
    """Parse a unified git diff string into structured FileDiff entries."""
    files: list[FileDiff] = []
    current: FileDiff | None = None
    current_hunk: list[str] = []

    def _flush_hunk() -> None:
        nonlocal current_hunk
        if current is not None and current_hunk:
            current.hunks.append("\n".join(current_hunk))
            current_hunk = []

    for line in raw_diff.splitlines():
        header_match = _DIFF_HEADER_RE.match(line)
        if header_match:
            _flush_hunk()
            if current is not None:
                files.append(current)
            path = header_match.group(2)
            current = FileDiff(path=path, status="modified", added_lines=0, removed_lines=0)
            continue

        if current is None:
            continue

        if line.startswith("new file mode"):
            current.status = "added"
        elif line.startswith("deleted file mode"):
            current.status = "deleted"
        elif line.startswith("rename to "):
            current.status = "renamed"
        elif line.startswith("@@ "):
            _flush_hunk()
            current_hunk.append(line)
            sym_match = _HUNK_SYMBOL_RE.match(line)
            if sym_match:
                symbol_ctx = sym_match.group(1).strip()
                if symbol_ctx and symbol_ctx not in current.changed_symbols:
                    current.changed_symbols.append(symbol_ctx)
        elif current_hunk:
            current_hunk.append(line)
            if line.startswith("+") and not line.startswith("+++"):
                current.added_lines += 1
            elif line.startswith("-") and not line.startswith("---"):
                current.removed_lines += 1

    _flush_hunk()
    if current is not None:
        files.append(current)

    return DiffBundle(base_ref=base_ref, head_ref=head_ref, files=files, raw_diff=raw_diff)


def collect_git_diff(repo_root: Path, base_ref: str, head_ref: str) -> DiffBundle:
    """Run git diff deterministically and parse the output."""
    cmd = ["git", "-C", str(repo_root), "diff", "--unified=3", f"{base_ref}..{head_ref}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        # Fallback for repos with uncommitted changes or single commit
        fallback = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "--unified=3", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        raw = fallback.stdout if fallback.returncode == 0 else ""
    else:
        raw = proc.stdout
    return parse_unified_diff(raw, base_ref=base_ref, head_ref=head_ref)
