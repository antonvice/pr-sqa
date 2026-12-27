"""Zero-config repository stack, test runner, and monorepo detector."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from pr_sqa.models import PathSuiteRule

_PRUNE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "target",
    "dist",
    "build",
    "vendor",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".pr-sqa",
}

DEFAULT_VENDOR_IGNORES = [
    ".venv/**",
    "venv/**",
    "node_modules/**",
    "target/**",
    "dist/**",
    "build/**",
]


@dataclass
class RepoProfile:
    """Auto-detected runtime, test command, container image, and monorepo rules."""

    stack_name: str
    unit_test_cmd: str
    integration_test_cmd: str
    docker_image: str
    has_tests: bool = True
    default_unit_cmd: str = ""
    languages: list[str] = field(default_factory=list)
    path_suites: list[PathSuiteRule] = field(default_factory=list)
    ignore_paths: list[str] = field(default_factory=list)


def _walk_has_suffix_or_glob(repo_root: Path, suffixes: tuple[str, ...], prefixes: tuple[str, ...] = (), max_depth: int = 4) -> bool:
    """Bounded repo walk skipping vendor/build dirs to check whether test files exist."""
    root_parts = len(repo_root.resolve().parts)
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_DIRS and not d.startswith(".")]
        depth = len(Path(dirpath).resolve().parts) - root_parts
        if depth >= max_depth:
            dirnames[:] = []
        for fname in filenames:
            if any(fname.endswith(s) for s in suffixes):
                if not prefixes or any(fname.startswith(p) or s_match for p in prefixes for s_match in [False]):
                    return True
            if prefixes and any(fname.startswith(p) and fname.endswith(".py") for p in prefixes):
                return True
    return False


def _detect_python(root: Path) -> RepoProfile | None:
    pyproject = root / "pyproject.toml"
    has_py_manifest = any(
        (root / name).exists()
        for name in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "requirements.txt", "Pipfile", "uv.lock", "poetry.lock")
    )
    has_py_files = any(root.glob("*.py")) or (root / "src").is_dir() and any((root / "src").rglob("*.py"))
    if not (has_py_manifest or has_py_files):
        return None

    py_text = pyproject.read_text(encoding="utf-8", errors="ignore") if pyproject.exists() else ""
    req_files = [root / "requirements.txt", root / "requirements-dev.txt", root / "dev-requirements.txt"]
    req_text = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in req_files if p.exists())
    uses_pytest = (
        (root / "pytest.ini").exists()
        or (root / "conftest.py").exists()
        or "pytest" in py_text
        or "pytest" in req_text
    )
    test_dir = "tests" if (root / "tests").is_dir() else ("test" if (root / "test").is_dir() else "")
    has_root_pytests = _walk_has_suffix_or_glob(root, ("_test.py",), prefixes=("test_",), max_depth=3)
    has_tests = bool(test_dir) or has_root_pytests

    if not has_tests:
        return RepoProfile(
            stack_name="python",
            unit_test_cmd="",
            integration_test_cmd="",
            docker_image="python:3.12-slim",
            has_tests=False,
            default_unit_cmd="pytest" if uses_pytest else "python3 -m unittest discover -s tests",
            languages=["python"],
        )

    prefix = ""
    if not ((root / ".venv" / "bin").is_dir() or (root / "venv" / "bin").is_dir()):
        if (root / "uv.lock").exists():
            prefix = "uv run "
        elif (root / "poetry.lock").exists():
            prefix = "poetry run "

    if uses_pytest:
        cmd = f"{prefix}pytest".strip()
    elif test_dir:
        cmd = f"{prefix}python3 -m unittest discover -s {test_dir}".strip()
    else:
        cmd = f"{prefix}python3 -m unittest discover".strip()

    return RepoProfile(
        stack_name="python",
        unit_test_cmd=cmd,
        integration_test_cmd=cmd,
        docker_image="python:3.12-slim",
        has_tests=True,
        languages=["python"],
    )


def _detect_node(root: Path) -> RepoProfile | None:
    pkg_path = root / "package.json"
    if not pkg_path.exists():
        return None
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8", errors="ignore"))
    except json.JSONDecodeError:
        pkg = {}

    pm = "npm"
    if (root / "pnpm-lock.yaml").exists():
        pm = "pnpm"
    elif (root / "yarn.lock").exists():
        pm = "yarn"
    elif (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        pm = "bun"

    scripts = pkg.get("scripts", {}) if isinstance(pkg, dict) else {}
    deps = {}
    if isinstance(pkg, dict):
        for key in ("dependencies", "devDependencies"):
            if isinstance(pkg.get(key), dict):
                deps.update(pkg[key])

    langs = ["typescript"] if ((root / "tsconfig.json").exists() or "typescript" in deps) else ["javascript"]
    test_script = str(scripts.get("test", "")).strip()
    is_placeholder = "no test specified" in test_script
    integ_script = str(scripts.get("test:integration") or scripts.get("test:e2e") or "").strip()

    if test_script and not is_placeholder:
        unit_cmd = "npm test" if pm == "npm" else ("bun test" if pm == "bun" else f"{pm} test")
        has_tests = True
    elif "vitest" in deps:
        unit_cmd = f"{pm} exec vitest run" if pm != "npm" else "npx --no-install vitest run"
        has_tests = True
    elif "jest" in deps:
        unit_cmd = f"{pm} exec jest" if pm != "npm" else "npx --no-install jest"
        has_tests = True
    elif _walk_has_suffix_or_glob(root, (".test.js", ".test.mjs", ".spec.js"), max_depth=3):
        unit_cmd = "node --test"
        has_tests = True
    else:
        unit_cmd = ""
        has_tests = False

    integ_cmd = unit_cmd
    if integ_script:
        integ_cmd = f"{pm} run test:integration" if "test:integration" in scripts else f"{pm} run test:e2e"

    return RepoProfile(
        stack_name="node",
        unit_test_cmd=unit_cmd,
        integration_test_cmd=integ_cmd,
        docker_image="node:22-slim",
        has_tests=has_tests,
        default_unit_cmd="npm test" if pm == "npm" else ("bun test" if pm == "bun" else f"{pm} test"),
        languages=langs,
    )


def _detect_other_single_stack(root: Path) -> RepoProfile | None:
    if (root / "go.mod").exists():
        has_go_tests = _walk_has_suffix_or_glob(root, ("_test.go",), max_depth=4)
        return RepoProfile("go", "go test ./...", "go test ./...", "golang:1.23", has_tests=has_go_tests, languages=["go"])

    if (root / "Cargo.toml").exists():
        return RepoProfile("rust", "cargo test", "cargo test", "rust:1.83-slim", has_tests=True, languages=["rust"])

    if (root / "pom.xml").exists():
        cmd = "./mvnw -q test" if (root / "mvnw").exists() else "mvn -q test"
        return RepoProfile("java", cmd, cmd, "maven:3.9-eclipse-temurin-21", has_tests=True, languages=["java"])

    if (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        cmd = "./gradlew test" if (root / "gradlew").exists() else "gradle test"
        return RepoProfile("java", cmd, cmd, "gradle:8-jdk21", has_tests=True, languages=["java", "kotlin"])

    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        return RepoProfile("dotnet", "dotnet test", "dotnet test", "mcr.microsoft.com/dotnet/sdk:8.0", has_tests=True, languages=["csharp"])

    if (root / "Gemfile").exists():
        if (root / "spec").is_dir():
            return RepoProfile("ruby", "bundle exec rspec", "bundle exec rspec", "ruby:3.3-slim", has_tests=True, languages=["ruby"])
        if (root / "test").is_dir():
            return RepoProfile("ruby", "bundle exec rake test", "bundle exec rake test", "ruby:3.3-slim", has_tests=True, languages=["ruby"])
        return RepoProfile("ruby", "", "", "ruby:3.3-slim", has_tests=False, languages=["ruby"])

    if (root / "composer.json").exists():
        cmd = "./vendor/bin/phpunit" if (root / "vendor" / "bin" / "phpunit").exists() else ""
        return RepoProfile("php", cmd, cmd, "php:8.3-cli", has_tests=bool(cmd), languages=["php"])

    if (root / "CMakeLists.txt").exists() and (root / "build").is_dir():
        return RepoProfile("cpp", "ctest --test-dir build --output-on-failure", "ctest --test-dir build --output-on-failure", "gcc:14", has_tests=True, languages=["cpp"])

    return None


def _detect_single_stack(root: Path) -> RepoProfile | None:
    """Detect primary stack for one directory (Python prioritized after explicit non-Py manifests or vice versa)."""
    for detector in (_detect_node, _detect_other_single_stack, _detect_python):
        profile = detector(root)
        if profile is not None:
            return profile
    return None


def _detect_monorepo_suites(repo_root: Path) -> tuple[list[PathSuiteRule], list[str]]:
    """Scan depth<=2 subprojects for independent manifests to build automatic path_suites."""
    suites: list[PathSuiteRule] = []
    langs: list[str] = []
    seen_commands: set[str] = set()
    skip = _PRUNE_DIRS | {"src", "tests", "test", "docs", "scripts"}

    for depth_one in sorted(repo_root.iterdir()):
        if not depth_one.is_dir() or depth_one.name in skip or depth_one.name.startswith("."):
            continue
        candidates = [depth_one] + [
            sub for sub in sorted(depth_one.iterdir())
            if sub.is_dir() and sub.name not in skip and not sub.name.startswith(".")
        ]
        for cand in candidates:
            if not any((cand / m).exists() for m in ("package.json", "pyproject.toml", "go.mod", "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts")):
                continue
            sub_profile = _detect_single_stack(cand)
            if not sub_profile:
                continue
            for lang in sub_profile.languages:
                if lang not in langs:
                    langs.append(lang)
            if not sub_profile.unit_test_cmd or not sub_profile.has_tests:
                continue
            rel = cand.relative_to(repo_root).as_posix()
            scoped_cmd = f"cd {rel} && {sub_profile.unit_test_cmd}"
            if scoped_cmd in seen_commands:
                continue
            seen_commands.add(scoped_cmd)
            slug = rel.replace("/", "-").replace("_", "-")
            suites.append(PathSuiteRule(pattern=f"{rel}/**", command=scoped_cmd, name=f"sub-{slug}"))
    return suites, langs


def detect_repo_profile(repo_root: Path) -> RepoProfile:
    """Detect runtime stack, test command, container image, and monorepo suites for any repository."""
    root_profile = _detect_single_stack(repo_root)
    sub_suites, sub_langs = _detect_monorepo_suites(repo_root)

    if root_profile is None:
        if sub_suites:
            return RepoProfile(
                stack_name="monorepo",
                unit_test_cmd="",
                integration_test_cmd="",
                docker_image="pr-sqa-runner:latest",
                has_tests=True,
                languages=sub_langs,
                path_suites=sub_suites,
                ignore_paths=list(DEFAULT_VENDOR_IGNORES),
            )
        return RepoProfile(
            stack_name="generic",
            unit_test_cmd="",
            integration_test_cmd="",
            docker_image="pr-sqa-runner:latest",
            has_tests=False,
            languages=sub_langs,
            path_suites=[],
            ignore_paths=list(DEFAULT_VENDOR_IGNORES),
        )

    merged_langs = list(root_profile.languages)
    for lang in sub_langs:
        if lang not in merged_langs:
            merged_langs.append(lang)

    root_profile.languages = merged_langs
    root_profile.path_suites = sub_suites
    root_profile.ignore_paths = list(DEFAULT_VENDOR_IGNORES)
    return root_profile
