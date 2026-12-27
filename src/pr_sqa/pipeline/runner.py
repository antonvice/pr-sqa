"""Stage 3b: Deterministic containerized (or local) runner with affected-first, parallelism, and baselines."""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pr_sqa.config import RunnerConfig
from pr_sqa.llm.provider import LLMProvider
from pr_sqa.models import DiffBundle, GeneratedArtifact, SuiteRunResult, VerificationResult
from pr_sqa.pipeline.coverage_tracker import measure_diff_line_coverage
from pr_sqa.pipeline.test_synth import repair_synthesized_tests


def _run_ephemeral_synth_suite(
    repo_root: Path,
    cfg: RunnerConfig,
    artifacts: list[GeneratedArtifact],
    rel_dir: str,
    llm: LLMProvider | None,
    repair_broken: bool,
) -> SuiteRunResult:
    dir_arts = [a for a in artifacts if str(Path(a.path).parent) == rel_dir]
    if any(a.path.endswith(".mjs") for a in dir_arts) and shutil.which("node"):
        cmd = "node --test " + " ".join(a.path for a in dir_arts if a.path.endswith(".mjs"))
    else:
        cmd = f"python3 -m unittest discover -s {rel_dir}"
    res = _exec_suite(repo_root, cfg, f"synthesized-tests ({rel_dir})", cmd)
    if not res.passed and repair_broken and llm is not None:
        if repair_synthesized_tests(repo_root, artifacts, res, llm):
            res = _exec_suite(repo_root, cfg, f"synthesized-tests ({rel_dir})", cmd)
    return res


def _run_suites_parallel(
    repo_root: Path,
    cfg: RunnerConfig,
    planned: list[tuple[str, str]],
    ephemeral_dirs: list[str],
    artifacts: list[GeneratedArtifact],
    llm: LLMProvider | None,
    repair_broken: bool,
) -> list[SuiteRunResult]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(_exec_suite, repo_root, cfg, n, c) for n, c in planned]
        synth_futs = [
            pool.submit(_run_ephemeral_synth_suite, repo_root, cfg, artifacts, rel_dir, llm, repair_broken)
            for rel_dir in ephemeral_dirs
        ]
        return [f.result() for f in futs] + [f.result() for f in synth_futs]


def _run_suites_sequential(
    repo_root: Path,
    cfg: RunnerConfig,
    planned: list[tuple[str, str]],
    ephemeral_dirs: list[str],
    artifacts: list[GeneratedArtifact],
    llm: LLMProvider | None,
    repair_broken: bool,
) -> list[SuiteRunResult]:
    results: list[SuiteRunResult] = []
    aborted = False
    for name, cmd in planned:
        if aborted:
            results.append(
                SuiteRunResult(
                    name=name,
                    command=cmd,
                    passed=False,
                    exit_code=1,
                    duration_seconds=0.0,
                    stderr="Skipped due to fail_fast after previous failure.",
                )
            )
            continue
        res = _exec_suite(repo_root, cfg, name, cmd)
        results.append(res)
        if not res.passed and cfg.fail_fast:
            aborted = True

    if not aborted:
        for rel_dir in ephemeral_dirs:
            results.append(
                _run_ephemeral_synth_suite(repo_root, cfg, artifacts, rel_dir, llm, repair_broken)
            )
    return results


def run_verification(
    repo_root: Path,
    cfg: RunnerConfig,
    artifacts: list[GeneratedArtifact],
    diff: DiffBundle | None = None,
    llm: LLMProvider | None = None,
    repair_broken: bool = False,
    affected_test_files: list[str] | None = None,
) -> VerificationResult:
    """Execute affected-first check, full unit/integration suites, synthesized tests, and coverage."""
    mode = "docker" if cfg.mode == "docker" else "local"
    if mode == "docker":
        build_err = _ensure_docker_image(repo_root, cfg)
        if build_err is not None:
            return VerificationResult(mode="docker", suites=[build_err], benchmarks=[], coverage=None)

    suites: list[SuiteRunResult] = []
    should_run_affected = (
        cfg.run_affected_first
        and (cfg.fail_fast or cfg.integration_test_cmd != cfg.unit_test_cmd)
    )
    affected_cmd = _build_affected_test_cmd(cfg, affected_test_files or []) if should_run_affected else None
    if affected_cmd:
        aff_res = _exec_suite(repo_root, cfg, "affected-tests (fast-path)", affected_cmd)
        suites.append(aff_res)
        if not aff_res.passed and cfg.fail_fast:
            return VerificationResult(mode=mode, suites=suites, benchmarks=[], coverage=None)

    planned: list[tuple[str, str]] = [("unit-tests", cfg.unit_test_cmd)]
    if diff is not None and cfg.path_suites:
        changed = [f.path for f in diff.files]
        for rule in cfg.path_suites:
            if any(fnmatch.fnmatch(p, rule.pattern) for p in changed):
                suite_label = f"path-suite ({rule.name or rule.pattern})"
                planned.append((suite_label, rule.command))
    compose_ran = False
    if cfg.integration_test_cmd and cfg.integration_test_cmd != cfg.unit_test_cmd:
        if mode == "docker" and cfg.docker_compose_file and (repo_root / cfg.docker_compose_file).is_file():
            suites.append(_exec_compose_suite(repo_root, cfg, "integration-tests (compose)", cfg.integration_test_cmd))
            compose_ran = True
        else:
            planned.append(("integration-tests", cfg.integration_test_cmd))
    elif mode == "docker" and cfg.docker_compose_file and (repo_root / cfg.docker_compose_file).is_file() and cfg.integration_test_cmd:
        suites.append(_exec_compose_suite(repo_root, cfg, "integration-tests (compose)", cfg.integration_test_cmd))
        compose_ran = True
    _ = compose_ran

    ephemeral_dirs = sorted(
        {
            str(Path(a.path).parent)
            for a in artifacts
            if a.persistence == "ephemeral" and a.kind in {"unit_test", "integration_test"}
        }
    )

    if cfg.parallel_suites and not cfg.fail_fast:
        suites.extend(_run_suites_parallel(repo_root, cfg, planned, ephemeral_dirs, artifacts, llm, repair_broken))
    else:
        suites.extend(_run_suites_sequential(repo_root, cfg, planned, ephemeral_dirs, artifacts, llm, repair_broken))

    benchmarks = [
        _exec_suite(repo_root, cfg, f"benchmark ({art.path})", f"python3 {art.path}")
        for art in artifacts
        if art.kind == "benchmark"
    ]
    if benchmarks:
        _compare_and_update_baselines(repo_root, cfg, benchmarks)

    unit_ok = any(s.name == "unit-tests" and s.passed for s in suites)
    coverage = measure_diff_line_coverage(repo_root, diff, cfg) if (diff is not None and unit_ok) else None
    return VerificationResult(mode=mode, suites=suites, benchmarks=benchmarks, coverage=coverage)


def _build_affected_test_cmd(cfg: RunnerConfig, affected_files: list[str]) -> str | None:
    if not affected_files:
        return None
    py_tests = [f for f in affected_files if f.endswith(".py") and Path(f).name.startswith("test_")]
    if not py_tests:
        return None
    if "pytest" in cfg.unit_test_cmd:
        return "pytest " + " ".join(py_tests[:10])
    if "unittest" in cfg.unit_test_cmd:
        return "python3 -m unittest " + " ".join(py_tests[:10])
    return None


def _ensure_docker_image(repo_root: Path, cfg: RunnerConfig) -> SuiteRunResult | None:
    if shutil.which("docker") is None:
        return SuiteRunResult(
            name="docker-setup",
            command="docker image inspect",
            passed=False,
            exit_code=127,
            duration_seconds=0.0,
            stderr="Docker runner mode requested, but `docker` binary was not found on PATH.",
        )

    inspect = subprocess.run(["docker", "image", "inspect", cfg.docker_image], capture_output=True, text=True, check=False)
    if inspect.returncode == 0:
        return None

    dockerfile_path = repo_root / cfg.dockerfile
    if not (cfg.auto_build_docker and dockerfile_path.is_file()):
        return SuiteRunResult(
            name="docker-setup",
            command=f"docker image inspect {cfg.docker_image}",
            passed=False,
            exit_code=inspect.returncode,
            duration_seconds=0.0,
            stderr=f"Docker image `{cfg.docker_image}` not found locally and Dockerfile `{cfg.dockerfile}` missing.",
        )

    start = time.monotonic()
    build = subprocess.run(
        ["docker", "build", "-t", cfg.docker_image, "-f", str(dockerfile_path), "."],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=cfg.timeout_seconds,
        check=False,
    )
    if build.returncode != 0:
        return SuiteRunResult(
            name="docker-build",
            command=f"docker build -t {cfg.docker_image} -f {cfg.dockerfile} .",
            passed=False,
            exit_code=build.returncode,
            duration_seconds=round(time.monotonic() - start, 3),
            stdout=build.stdout[-2000:],
            stderr=build.stderr[-2000:],
        )
    return None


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
            bench.regression_note = f"REGRESSION (+{delta_pct:.1f}% vs {prev:.3f}s baseline)"
        else:
            bench.regression_note = f"{delta_pct:+.1f}% vs {prev:.3f}s baseline"

    if updated:
        try:
            baseline_file.parent.mkdir(parents=True, exist_ok=True)
            baseline_file.write_text(json.dumps(baselines, indent=2), encoding="utf-8")
        except OSError:
            pass


def _local_env(repo_root: Path) -> dict[str, str]:
    """Preserve repo toolchains (.venv, node_modules/.bin) and isolate PR SQA's LLM overrides."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PR_SQA_LLM_")}
    bin_candidates = [
        repo_root / ".venv" / "bin",
        repo_root / "venv" / "bin",
        repo_root / "node_modules" / ".bin",
        Path(sys.executable).parent,
    ]
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    prepend_bins = [str(d) for d in bin_candidates if d.is_dir() and str(d) not in path_parts]
    if prepend_bins:
        env["PATH"] = os.pathsep.join([*prepend_bins, *path_parts])

    pp_parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    for candidate in (repo_root / "src", repo_root):
        cand_str = str(candidate)
        if candidate.is_dir() and cand_str not in pp_parts:
            pp_parts.insert(0, cand_str)
    if pp_parts:
        env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    return env


def _exec_compose_suite(repo_root: Path, cfg: RunnerConfig, name: str, inner_cmd: str) -> SuiteRunResult:
    """Run integration suite inside a Docker Compose sidecar environment and tear down cleanly."""
    if not inner_cmd.strip():
        return SuiteRunResult(
            name=name,
            command="(none detected)",
            passed=True,
            exit_code=0,
            duration_seconds=0.0,
            stdout="Skipped: no existing test suite detected in repository.",
        )
    if shutil.which("docker") is None:
        return SuiteRunResult(
            name=name,
            command=inner_cmd,
            passed=False,
            exit_code=127,
            duration_seconds=0.0,
            stderr="Docker Compose requested, but `docker` binary was not found on PATH.",
        )

    service = cfg.docker_compose_service or "app"
    compose_file = cfg.docker_compose_file
    start = time.monotonic()
    try:
        proc = subprocess.run(
            ["docker", "compose", "-f", compose_file, "run", "--rm", service, "sh", "-c", inner_cmd],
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
        return SuiteRunResult(
            name=name,
            command=inner_cmd,
            passed=False,
            exit_code=124,
            duration_seconds=round(time.monotonic() - start, 3),
            stdout=str(exc.stdout or "")[-2000:],
            stderr=f"Compose suite timed out after {cfg.timeout_seconds}s",
        )
    finally:
        subprocess.run(
            ["docker", "compose", "-f", compose_file, "down", "--remove-orphans"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )


def _exec_suite(repo_root: Path, cfg: RunnerConfig, name: str, inner_cmd: str) -> SuiteRunResult:
    if not inner_cmd.strip():
        return SuiteRunResult(
            name=name,
            command="(none detected)",
            passed=True,
            exit_code=0,
            duration_seconds=0.0,
            stdout="Skipped: no existing test suite detected in repository.",
        )
    start = time.monotonic()
    env: dict[str, str] | None = None

    if cfg.mode == "docker":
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
