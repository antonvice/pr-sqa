"""Stage 3b: Deterministic containerized (or local) runner with diff coverage and benchmark baselines."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import DiffBundle, GeneratedArtifact, SuiteRunResult, VerificationResult
from pr_sqa.pipeline.coverage_tracker import measure_diff_line_coverage
from pr_sqa.pipeline.test_synth import repair_synthesized_tests


def run_verification(
    repo_root: Path,
    cfg: RunnerConfig,
    artifacts: list[GeneratedArtifact],
    diff: DiffBundle | None = None,
    llm: LLMProvider | None = None,
    repair_broken: bool = False,
) -> VerificationResult:
    """Execute full unit & integration suites, synthesized tests/benchmarks, and diff coverage."""
    suites: list[SuiteRunResult] = []
    benchmarks: list[SuiteRunResult] = []

    unit_res = _exec_suite(repo_root, cfg, "unit-tests", cfg.unit_test_cmd)
    suites.append(unit_res)

    if cfg.integration_test_cmd and cfg.integration_test_cmd != cfg.unit_test_cmd:
        suites.append(_exec_suite(repo_root, cfg, "integration-tests", cfg.integration_test_cmd))

    # Run ephemeral synthesized unit/integration tests stored outside the standard test dir
    ephemeral_test_dirs = {
        str(Path(a.path).parent)
        for a in artifacts
        if a.persistence == "ephemeral" and a.kind in {"unit_test", "integration_test"}
    }
    for rel_dir in sorted(ephemeral_test_dirs):
        cmd = f"python3 -m unittest discover -s {rel_dir}"
        synth_res = _exec_suite(repo_root, cfg, f"synthesized-tests ({rel_dir})", cmd)
        if not synth_res.passed and repair_broken and llm is not None:
            if repair_synthesized_tests(repo_root, artifacts, synth_res, llm):
                synth_res = _exec_suite(repo_root, cfg, f"synthesized-tests ({rel_dir})", cmd)
        suites.append(synth_res)

    for art in artifacts:
        if art.kind == "benchmark":
            bench_res = _exec_suite(repo_root, cfg, f"benchmark ({art.path})", f"python3 {art.path}")
            benchmarks.append(bench_res)

    if benchmarks:
        _compare_and_update_baselines(repo_root, cfg, benchmarks)

    coverage = None
    if diff is not None and unit_res.passed:
        coverage = measure_diff_line_coverage(repo_root, diff, cfg)

    mode = "docker" if cfg.mode == "docker" else "local"
    return VerificationResult(mode=mode, suites=suites, benchmarks=benchmarks, coverage=coverage)


def _compare_and_update_baselines(
    repo_root: Path,
    cfg: RunnerConfig,
    benchmarks: list[SuiteRunResult],
) -> None:
    baseline_file = repo_root / cfg.benchmark_baseline_path
    baselines: dict[str, float] = {}
    if baseline_file.exists():
        try:
            loaded = json.loads(baseline_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                baselines = {str(k): float(v) for k, v in loaded.items()}
        except (OSError, ValueError, json.JSONDecodeError):
            baselines = {}

    updated = False
    for bench in benchmarks:
        if not bench.passed:
            continue
        prev = baselines.get(bench.name)
        if prev is None or prev <= 0:
            baselines[bench.name] = bench.duration_seconds
            bench.regression_note = "Baseline recorded"
            updated = True
            continue

        delta_pct = ((bench.duration_seconds - prev) / prev) * 100.0
        if delta_pct > cfg.benchmark_regression_pct:
            bench.regression_note = (
                f"REGRESSION (+{delta_pct:.1f}% vs {prev:.3f}s baseline)"
            )
        else:
            bench.regression_note = f"{delta_pct:+.1f}% vs {prev:.3f}s baseline"

    if updated:
        try:
            baseline_file.parent.mkdir(parents=True, exist_ok=True)
            baseline_file.write_text(json.dumps(baselines, indent=2), encoding="utf-8")
        except OSError:
            pass


def _local_env(repo_root: Path) -> dict[str, str]:
    """Preserve active Python toolchain and support src/-layout repositories."""
    env = os.environ.copy()
    py_bin_dir = str(Path(sys.executable).parent)
    existing_path = env.get("PATH", "")
    if py_bin_dir not in existing_path.split(os.pathsep):
        env["PATH"] = f"{py_bin_dir}{os.pathsep}{existing_path}" if existing_path else py_bin_dir

    src_dir = repo_root / "src"
    if src_dir.is_dir():
        existing_pp = env.get("PYTHONPATH", "")
        src_str = str(src_dir)
        if src_str not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_str}{os.pathsep}{existing_pp}" if existing_pp else src_str

    return env


def _exec_suite(repo_root: Path, cfg: RunnerConfig, name: str, inner_cmd: str) -> SuiteRunResult:
    start = time.monotonic()
    env: dict[str, str] | None = None

    if cfg.mode == "docker":
        if shutil.which("docker") is None:
            return SuiteRunResult(
                name=name,
                command=inner_cmd,
                passed=False,
                exit_code=127,
                duration_seconds=0.0,
                stderr="Docker runner mode requested, but `docker` binary was not found on PATH.",
            )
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
        cmd.extend([cfg.docker_image, "sh", "-c", inner_cmd])
    else:
        env = _local_env(repo_root)
        cmd = ["sh", "-c", inner_cmd]

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=cfg.timeout_seconds,
            check=False,
        )
        duration = time.monotonic() - start
        return SuiteRunResult(
            name=name,
            command=inner_cmd,
            passed=(proc.returncode == 0),
            exit_code=proc.returncode,
            duration_seconds=round(duration, 3),
            stdout=proc.stdout[-4000:],
            stderr=proc.stderr[-4000:],
        )
    except subprocess.TimeoutExpired as exc:
        duration = time.monotonic() - start
        return SuiteRunResult(
            name=name,
            command=inner_cmd,
            passed=False,
            exit_code=124,
            duration_seconds=round(duration, 3),
            stdout=str(exc.stdout or "")[-2000:],
            stderr=f"Timed out after {cfg.timeout_seconds}s",
        )
