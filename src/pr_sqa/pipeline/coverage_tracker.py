"""Zero-dependency PR diff-line execution coverage (Python stdlib trace, Go coverprofile, JS/TS LCOV)."""

from __future__ import annotations

import ast
import json
import os
import re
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

_GO_COVER_RE = re.compile(r"^(.+?):(\d+)\.\d+,(\d+)\.\d+\s+\d+\s+(\d+)$")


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


def parse_lcov_hits(lcov_text: str, repo_root: Path) -> dict[str, list[int]]:
    """Parse LCOV coverage output (from Jest/Vitest/c8/Node) into repo-relative line hits."""
    hits: dict[str, set[int]] = {}
    current_rel = ""
    for raw in lcov_text.splitlines():
        if raw.startswith("SF:"):
            sf = raw[3:].strip()
            p = Path(sf)
            try:
                current_rel = p.resolve().relative_to(repo_root.resolve()).as_posix() if p.is_absolute() else p.as_posix()
            except ValueError:
                current_rel = p.as_posix()
        elif raw.startswith("DA:") and current_rel:
            parts = raw[3:].split(",")
            if len(parts) >= 2 and int(parts[1]) > 0:
                hits.setdefault(current_rel, set()).add(int(parts[0]))
        elif raw == "end_of_record":
            current_rel = ""
    return {k: sorted(v) for k, v in hits.items()}


def parse_go_coverprofile_hits(cover_text: str) -> dict[str, list[int]]:
    """Parse Go `-coverprofile` output into covered line numbers keyed by file suffix/path."""
    hits: dict[str, set[int]] = {}
    for raw in cover_text.splitlines():
        m = _GO_COVER_RE.match(raw.strip())
        if not m or int(m.group(4)) <= 0:
            continue
        pkg_file, start_ln, end_ln = m.group(1), int(m.group(2)), int(m.group(3))
        bucket = hits.setdefault(pkg_file, set())
        bucket.update(range(start_ln, end_ln + 1))
    return {k: sorted(v) for k, v in hits.items()}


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
        if not hit_lines:
            # Support Go module-prefixed paths in coverprofile
            for k, lines in hits_raw.items():
                if k.endswith(f"/{rel_path}") or k == rel_path:
                    hit_lines.update(lines)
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


def _measure_non_python_coverage(repo_root: Path, diff: DiffBundle, cfg: RunnerConfig) -> DiffCoverage | None:
    lcov = repo_root / "coverage" / "lcov.info"
    if lcov.is_file():
        targets = {
            f.path: set(f.added_line_numbers)
            for f in diff.files
            if f.status != "deleted" and f.path.endswith((".js", ".jsx", ".ts", ".tsx")) and f.added_line_numbers
        }
        if targets:
            return _compute_diff_coverage(targets, parse_lcov_hits(lcov.read_text(encoding="utf-8", errors="ignore"), repo_root))

    if "go test" in cfg.unit_test_cmd and shutil.which("go"):
        targets = {
            f.path: set(f.added_line_numbers)
            for f in diff.files
            if f.status != "deleted" and f.path.endswith(".go") and not f.path.endswith("_test.go") and f.added_line_numbers
        }
        if not targets:
            return None
        cover_out = repo_root / ".pr-sqa" / "go.cover"
        cover_out.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["go", "test", f"-coverprofile={cover_out}", "./..."],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=min(cfg.timeout_seconds, 120),
            check=False,
        )
        if proc.returncode == 0 and cover_out.is_file():
            return _compute_diff_coverage(targets, parse_go_coverprofile_hits(cover_out.read_text(encoding="utf-8")))
    return None


def measure_diff_line_coverage(
    repo_root: Path,
    diff: DiffBundle,
    cfg: RunnerConfig,
) -> DiffCoverage | None:
    """Measure executed vs missed added lines for Python, Go, or JS/TS LCOV suites."""
    if not cfg.measure_diff_coverage:
        return None

    probe_mode = "pytest" if "pytest" in cfg.unit_test_cmd else ("unittest" if "unittest" in cfg.unit_test_cmd else "")
    if not probe_mode:
        return _measure_non_python_coverage(repo_root, diff, cfg)

    targets = _executable_added_lines(repo_root, diff)
    if not targets:
        return _measure_non_python_coverage(repo_root, diff, cfg)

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
