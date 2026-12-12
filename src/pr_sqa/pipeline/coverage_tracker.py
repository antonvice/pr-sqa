"""Zero-dependency PR diff-line execution coverage using Python stdlib `trace` (local & Docker)."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.models import DiffBundle, DiffCoverage

_PROBE_SCRIPT = """
import io, json, sys, trace, unittest
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
out = Path(sys.argv[2])
mode = sys.argv[3]

if str(repo) not in sys.path:
    sys.path.insert(0, str(repo))
src_dir = repo / "src"
if src_dir.is_dir() and str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

tracer = trace.Trace(count=True, trace=False, ignoredirs=[sys.prefix, sys.exec_prefix])
if mode == "pytest":
    import pytest
    tracer.runfunc(pytest.main, ["-q"])
else:
    tests_dir = repo / "tests"
    top_dir = str(repo) if (tests_dir / "__init__.py").exists() else str(tests_dir)
    suite = unittest.defaultTestLoader.discover(start_dir=str(tests_dir), top_level_dir=top_dir)
    runner = unittest.TextTestRunner(verbosity=0, stream=io.StringIO())
    tracer.runfunc(runner.run, suite)

results = tracer.results()
hits = {}
for (filename, lineno), count in results.counts.items():
    if count <= 0:
        continue
    try:
        rel = Path(filename).resolve().relative_to(repo).as_posix()
    except ValueError:
        continue
    hits.setdefault(rel, set()).add(lineno)

out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({k: sorted(v) for k, v in hits.items()}), encoding="utf-8")
"""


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
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                exec_lines.update(stmt.lineno for stmt in _iter_body_statements(node.body))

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


def _build_probe_command(
    repo_root: Path,
    cfg: RunnerConfig,
    probe_file: Path,
    out_file: Path,
    probe_mode: str,
) -> tuple[list[str], dict[str, str] | None] | None:
    if cfg.mode == "docker":
        if shutil.which("docker") is None:
            return None
        cmd = [
            "docker",
            "run",
            "--rm",
            f"--network={cfg.docker_network}",
            f"--cpus={cfg.cpu_limit}",
            f"--memory={cfg.memory_limit}",
            "-e",
            "HOME=/tmp",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-v",
            f"{repo_root}:/workspace",
            "-w",
            "/workspace",
        ]
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
        cmd.extend([cfg.docker_image, "python3", ".pr-sqa/cov_probe.py", "/workspace", "/workspace/.pr-sqa/coverage_hits.json", probe_mode])
        return cmd, None

    env = os.environ.copy()
    src_dir = repo_root / "src"
    if src_dir.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return [sys.executable, str(probe_file), str(repo_root), str(out_file), probe_mode], env


def _compute_diff_coverage(targets: dict[str, set[int]], hits_raw: dict) -> DiffCoverage:
    total_exec = 0
    covered = 0
    uncovered_by_file: dict[str, list[int]] = {}

    for rel_path, expected_lines in sorted(targets.items()):
        hit_lines = set(hits_raw.get(rel_path, []))
        total_exec += len(expected_lines)
        covered += len(expected_lines & hit_lines)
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


def measure_diff_line_coverage(
    repo_root: Path,
    diff: DiffBundle,
    cfg: RunnerConfig,
) -> DiffCoverage | None:
    """Measure how many added executable Python lines in the PR are executed by tests."""
    if not cfg.measure_diff_coverage:
        return None

    probe_mode = "pytest" if "pytest" in cfg.unit_test_cmd else ("unittest" if "unittest" in cfg.unit_test_cmd else "")
    if not probe_mode:
        return None

    targets = _executable_added_lines(repo_root, diff)
    if not targets:
        return None

    probe_file = repo_root / ".pr-sqa" / "cov_probe.py"
    out_file = repo_root / ".pr-sqa" / "coverage_hits.json"
    probe_file.parent.mkdir(parents=True, exist_ok=True)
    probe_file.write_text(_PROBE_SCRIPT.lstrip(), encoding="utf-8")

    built = _build_probe_command(repo_root, cfg, probe_file, out_file, probe_mode)
    if built is None:
        return None
    cmd, env = built

    proc = subprocess.run(
        cmd,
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

    return _compute_diff_coverage(targets, hits_raw)
