"""Zero-dependency PR diff-line execution coverage using Python stdlib `trace`."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.models import DiffBundle, DiffCoverage


def _executable_added_lines(repo_root: Path, diff: DiffBundle) -> dict[str, set[int]]:
    """Return executable Python statement lines inside function/method bodies touched by the diff."""
    targets: dict[str, set[int]] = {}
    for fdiff in diff.files:
        if fdiff.status == "deleted" or not fdiff.path.endswith(".py"):
            continue
        if Path(fdiff.path).name.startswith("test_") or "/tests/" in f"/{fdiff.path}":
            continue
        if not fdiff.added_line_numbers:
            continue

        file_path = repo_root / fdiff.path
        if not file_path.is_file():
            continue
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=fdiff.path)
        except (SyntaxError, UnicodeDecodeError):
            continue

        exec_lines: set[int] = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for stmt in _iter_body_statements(node.body):
                exec_lines.add(stmt.lineno)

        added_exec = set(fdiff.added_line_numbers) & exec_lines
        if added_exec:
            targets[fdiff.path] = added_exec
    return targets


def _iter_body_statements(body: list[ast.stmt]):
    """Yield executable statements inside a function body, excluding docstrings and nested headers."""
    for stmt in body:
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield stmt
        for child_field in ("body", "orelse", "finalbody"):
            nested = getattr(stmt, child_field, None)
            if isinstance(nested, list):
                yield from _iter_body_statements(nested)
        if isinstance(stmt, ast.Try):
            for handler in stmt.handlers:
                yield from _iter_body_statements(handler.body)


def measure_diff_line_coverage(
    repo_root: Path,
    diff: DiffBundle,
    cfg: RunnerConfig,
) -> DiffCoverage | None:
    """Measure how many added executable Python lines in the PR are executed by tests."""
    if not cfg.measure_diff_coverage or cfg.mode != "local":
        return None
    if "unittest" not in cfg.unit_test_cmd:
        return None

    targets = _executable_added_lines(repo_root, diff)
    if not targets:
        return None

    out_file = repo_root / ".pr-sqa" / "coverage_hits.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)

    probe_script = (
        "import io, json, sys, trace, unittest\n"
        "from pathlib import Path\n"
        "repo = Path(sys.argv[1]).resolve()\n"
        "out = Path(sys.argv[2])\n"
        "if str(repo) not in sys.path:\n"
        "    sys.path.insert(0, str(repo))\n"
        "tests_dir = repo / 'tests'\n"
        "top_dir = str(repo) if (tests_dir / '__init__.py').exists() else str(tests_dir)\n"
        "tracer = trace.Trace(count=True, trace=False, ignoredirs=[sys.prefix, sys.exec_prefix])\n"
        "suite = unittest.defaultTestLoader.discover(start_dir=str(tests_dir), top_level_dir=top_dir)\n"
        "runner = unittest.TextTestRunner(verbosity=0, stream=io.StringIO())\n"
        "tracer.runfunc(runner.run, suite)\n"
        "results = tracer.results()\n"
        "hits = {}\n"
        "for (filename, lineno), count in results.counts.items():\n"
        "    if count <= 0:\n"
        "        continue\n"
        "    try:\n"
        "        rel = Path(filename).resolve().relative_to(repo).as_posix()\n"
        "    except ValueError:\n"
        "        continue\n"
        "    hits.setdefault(rel, set()).add(lineno)\n"
        "out.write_text(json.dumps({k: sorted(v) for k, v in hits.items()}), encoding='utf-8')\n"
    )

    env = os.environ.copy()
    src_dir = repo_root / "src"
    if src_dir.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)

    proc = subprocess.run(
        [sys.executable, "-c", probe_script, str(repo_root), str(out_file)],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=min(cfg.timeout_seconds, 120),
        check=False,
    )
    if proc.returncode != 0 or not out_file.exists():
        return None

    try:
        hits_raw = json.loads(out_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None

    total_exec = 0
    covered = 0
    uncovered_by_file: dict[str, list[int]] = {}

    for rel_path, expected_lines in sorted(targets.items()):
        hit_lines = set(hits_raw.get(rel_path, []))
        total_exec += len(expected_lines)
        covered_here = expected_lines & hit_lines
        covered += len(covered_here)
        missed = sorted(expected_lines - hit_lines)
        if missed:
            uncovered_by_file[rel_path] = missed

    pct = round((covered / total_exec) * 100.0, 1) if total_exec > 0 else 100.0
    return DiffCoverage(
        covered_lines=covered,
        total_executable_lines=total_exec,
        coverage_pct=pct,
        uncovered_by_file=uncovered_by_file,
    )
