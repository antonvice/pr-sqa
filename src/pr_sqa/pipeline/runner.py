"""Stage 3b: Deterministic containerized (or local) runner for full unit & integration suites."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.models import GeneratedArtifact, SuiteRunResult, VerificationResult


def run_verification(
    repo_root: Path,
    cfg: RunnerConfig,
    artifacts: list[GeneratedArtifact],
) -> VerificationResult:
    """Execute full unit & integration suites plus any synthesized tests/benchmarks."""
    suites: list[SuiteRunResult] = []
    benchmarks: list[SuiteRunResult] = []

    suites.append(_exec_suite(repo_root, cfg, "unit-tests", cfg.unit_test_cmd))
    if cfg.integration_test_cmd and cfg.integration_test_cmd != cfg.unit_test_cmd:
        suites.append(_exec_suite(repo_root, cfg, "integration-tests", cfg.integration_test_cmd))

    # Run ephemeral synthesized unit/integration tests if they live outside standard test dir
    ephemeral_test_dirs = {
        str(Path(a.path).parent)
        for a in artifacts
        if a.persistence == "ephemeral" and a.kind in {"unit_test", "integration_test"}
    }
    for rel_dir in sorted(ephemeral_test_dirs):
        cmd = f"python3 -m unittest discover -s {rel_dir}"
        suites.append(_exec_suite(repo_root, cfg, f"synthesized-tests ({rel_dir})", cmd))

    for art in artifacts:
        if art.kind == "benchmark":
            benchmarks.append(
                _exec_suite(repo_root, cfg, f"benchmark ({art.path})", f"python3 {art.path}")
            )

    mode = "docker" if cfg.mode == "docker" else "local"
    return VerificationResult(mode=mode, suites=suites, benchmarks=benchmarks)


def _exec_suite(repo_root: Path, cfg: RunnerConfig, name: str, inner_cmd: str) -> SuiteRunResult:
    start = time.monotonic()
    if cfg.mode == "docker":
        cmd = [
            "docker",
            "run",
            "--rm",
            f"--cpus={cfg.cpu_limit}",
            f"--memory={cfg.memory_limit}",
            "-v",
            f"{repo_root}:/workspace",
            "-w",
            "/workspace",
            cfg.docker_image,
            "sh",
            "-lc",
            inner_cmd,
        ]
    else:
        cmd = ["sh", "-lc", inner_cmd]

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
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
