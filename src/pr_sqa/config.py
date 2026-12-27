"""Configuration loader backed by stdlib tomllib + environment variables."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pr_sqa.models import PathRule, PathSuiteRule

DEFAULT_IGNORE_PATHS = [
    "*.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "uv.lock",
    "*.min.js",
    "*.min.css",
    ".pr-sqa/*",
]


@dataclass(slots=True)
class LLMConfig:
    provider: str = "mock"
    model: str = "hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"
    base_url: str = "http://localhost:11434/v1"
    api_key: str = ""
    temperature: float = 0.1
    max_tokens: int = 1600
    timeout_seconds: int = 180
    max_retries: int = 1
    max_tool_steps: int = 3
    enable_cache: bool = True
    cache_path: str = ".pr-sqa/cache/llm_v1.json"
    compact_prompts: bool = False
    fallback_provider: str = ""
    fallback_model: str = ""
    fallback_base_url: str = ""
    fallback_api_key: str = ""
    fallback_on_unreachable: bool = False


@dataclass(slots=True)
class ContextConfig:
    include_call_graph: bool = True
    call_graph_cache: bool = True
    call_graph_max_depth: int = 6
    git_history_commits: int = 10
    docs_paths: list[str] = field(default_factory=lambda: ["README.md", "docs"])
    telemetry_hooks: list[str] = field(default_factory=list)
    ignore_paths: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATHS))
    enable_static_checks: bool = True
    enable_dependency_audit: bool = True
    learnings_path: str = "pr-sqa-learnings.md"
    token_budget_chars: int = 24000
    ticket_text: str = ""


@dataclass(slots=True)
class TestsConfig:
    synthesize_tests: bool = True
    synthesize_benchmarks: bool = True
    repair_broken_synthesized: bool = True
    apply_test_edits: bool = False
    verify_proposed_edits: bool = True
    skip_synth_if_tested: bool = False
    persistence_mode: str = "auto"
    complexity_threshold_lines: int = 80
    ephemeral_dir: str = ".pr-sqa/generated_tests"
    permanent_dir: str = "tests/generated"


@dataclass(slots=True)
class RunnerConfig:
    mode: str = "local"
    docker_image: str = "pr-sqa-runner:latest"
    dockerfile: str = "docker/Dockerfile.runner"
    docker_network: str = "none"
    auto_build_docker: bool = True
    docker_compose_file: str = ""
    docker_compose_service: str = ""
    unit_test_cmd: str = "python3 -m unittest discover -s tests"
    integration_test_cmd: str = "python3 -m unittest discover -s tests"
    cpu_limit: str = "2.0"
    memory_limit: str = "2g"
    timeout_seconds: int = 600
    fail_fast: bool = False
    parallel_suites: bool = False
    run_affected_first: bool = True
    measure_diff_coverage: bool = True
    benchmark_baseline_path: str = ".pr-sqa/baselines/benchmarks.json"
    benchmark_regression_pct: float = 35.0
    path_suites: list[PathSuiteRule] = field(default_factory=list)


@dataclass(slots=True)
class ReviewConfig:
    block_on_test_failure: bool = True
    block_on_synthesized_test_failure: bool = False
    block_on_security_critical: bool = True
    block_on_style_or_optimization: bool = False
    post_inline_comments: bool = False
    post_check_run: bool = False
    mermaid_diagram: bool = True
    walkthrough_table: bool = True
    ignore_rules: list[str] = field(default_factory=list)
    custom_instructions: str = ""
    path_rules: list[PathRule] = field(default_factory=list)


@dataclass(slots=True)
class PRSqaConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    tests: TestsConfig = field(default_factory=TestsConfig)
    runner: RunnerConfig = field(default_factory=RunnerConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)


_PROVIDER_KEY_ENV_MAP: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),
    "openai_compat": ("OPENAI_API_KEY",),
    "together": ("TOGETHER_API_KEY",),
    "togetherai": ("TOGETHER_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "claude": ("ANTHROPIC_API_KEY",),
}

_PROVIDER_DEFAULT_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "together": "https://api.together.xyz/v1",
    "togetherai": "https://api.together.xyz/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "anthropic": "https://api.anthropic.com/v1",
    "claude": "https://api.anthropic.com/v1",
}


def _resolve_api_key(provider: str, explicit_key: str) -> str:
    if explicit_key:
        return explicit_key
    for env_name in _PROVIDER_KEY_ENV_MAP.get(provider.lower(), ()):
        val = os.getenv(env_name, "")
        if val:
            return val
    return ""


def _load_llm_config(llm_raw: dict) -> LLMConfig:
    provider = os.getenv("PR_SQA_LLM_PROVIDER") or llm_raw.get("provider", "mock")
    prov_lower = str(provider).lower()
    raw_url = os.getenv("PR_SQA_LLM_BASE_URL") or llm_raw.get("base_url", "")
    if not raw_url or (raw_url == "http://localhost:11434/v1" and prov_lower in _PROVIDER_DEFAULT_URLS):
        base_url = _PROVIDER_DEFAULT_URLS.get(prov_lower, "http://localhost:11434/v1")
    else:
        base_url = raw_url
    is_local_http = prov_lower != "mock" and ("localhost" in base_url or "127.0.0.1" in base_url)
    compact_default = prov_lower in {"ollama", "lmstudio"} or is_local_http
    max_tokens_env = os.getenv("PR_SQA_LLM_MAX_TOKENS")
    explicit_key = os.getenv("PR_SQA_LLM_API_KEY") or llm_raw.get("api_key", "")
    return LLMConfig(
        provider=provider,
        model=os.getenv("PR_SQA_LLM_MODEL") or llm_raw.get("model", "hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"),
        base_url=base_url,
        api_key=_resolve_api_key(prov_lower, str(explicit_key)),
        temperature=float(llm_raw.get("temperature", 0.1)),
        max_tokens=int(max_tokens_env) if max_tokens_env else int(llm_raw.get("max_tokens", 1600)),
        timeout_seconds=int(llm_raw.get("timeout_seconds", 180)),
        max_retries=int(llm_raw.get("max_retries", 1)),
        max_tool_steps=int(llm_raw.get("max_tool_steps", 3)),
        enable_cache=bool(llm_raw.get("enable_cache", True)),
        cache_path=str(llm_raw.get("cache_path", ".pr-sqa/cache/llm_v1.json")),
        compact_prompts=bool(llm_raw.get("compact_prompts", compact_default)),
        fallback_provider=os.getenv("PR_SQA_LLM_FALLBACK_PROVIDER") or llm_raw.get("fallback_provider", ""),
        fallback_model=os.getenv("PR_SQA_LLM_FALLBACK_MODEL") or llm_raw.get("fallback_model", ""),
        fallback_base_url=os.getenv("PR_SQA_LLM_FALLBACK_BASE_URL") or llm_raw.get("fallback_base_url", ""),
        fallback_api_key=os.getenv("PR_SQA_LLM_FALLBACK_API_KEY") or llm_raw.get("fallback_api_key", ""),
        fallback_on_unreachable=bool(llm_raw.get("fallback_on_unreachable", False)),
    )


from pr_sqa.context.detector import DEFAULT_VENDOR_IGNORES, RepoProfile, detect_repo_profile


def get_global_config_dir() -> Path:
    """Return user-wide config dir (~/.config/pr-sqa, honoring PR_SQA_HOME / XDG_CONFIG_HOME)."""
    pr_sqa_home = os.getenv("PR_SQA_HOME")
    if pr_sqa_home:
        return Path(pr_sqa_home).expanduser()
    xdg = os.getenv("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "pr-sqa"
    return Path.home() / ".config" / "pr-sqa"


def _merge_dicts(base: dict, override: dict) -> dict:
    """Recursively merge TOML section dicts so repo config overrides global config cleanly."""
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _merge_dicts(merged[k], v)
        else:
            merged[k] = v
    return merged


def _infer_llm_from_env(raw: dict) -> dict:
    """Auto-select a configured cloud or URL provider from env if neither TOML nor PR_SQA_LLM_PROVIDER set one."""
    llm_raw = dict(raw.get("llm", {}))
    if os.getenv("PR_SQA_LLM_PROVIDER") or llm_raw.get("provider"):
        return llm_raw
    if os.getenv("PR_SQA_LLM_BASE_URL"):
        llm_raw["provider"] = "openai_compat"
        return llm_raw
    for provider, default_model, env_names in (
        ("gemini", "gemini-2.5-flash", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
        ("openai_compat", "gpt-4.1-mini", ("OPENAI_API_KEY",)),
        ("togetherai", "Qwen/Qwen3-235B-A22B-Instruct-2507-tput", ("TOGETHER_API_KEY",)),
        ("anthropic", "claude-sonnet-4-20250514", ("ANTHROPIC_API_KEY",)),
    ):
        if any(os.getenv(name) for name in env_names):
            llm_raw["provider"] = provider
            llm_raw.setdefault("model", default_model)
            return llm_raw
    return llm_raw


def _load_runner_config(runner_raw: dict, profile: RepoProfile | None = None) -> RunnerConfig:
    raw_suites = runner_raw.get("path_suites", [])
    path_suites = [
        PathSuiteRule(
            pattern=str(s.get("pattern", "*")),
            command=str(s.get("command", "")),
            name=str(s.get("name", "")),
        )
        for s in raw_suites
        if isinstance(s, dict) and s.get("pattern") and s.get("command")
    ]
    if not path_suites and profile is not None:
        path_suites = list(profile.path_suites)
    default_unit = profile.unit_test_cmd if profile is not None else "python3 -m unittest discover -s tests"
    default_integ = profile.integration_test_cmd if profile is not None else "python3 -m unittest discover -s tests"
    default_image = profile.docker_image if profile is not None else "pr-sqa-runner:latest"
    return RunnerConfig(
        mode=os.getenv("PR_SQA_RUNNER_MODE") or str(runner_raw.get("mode", "local")),
        docker_image=str(runner_raw.get("docker_image") or default_image),
        dockerfile=str(runner_raw.get("dockerfile", "docker/Dockerfile.runner")),
        docker_network=os.getenv("PR_SQA_RUNNER_NETWORK") or str(runner_raw.get("docker_network", "none")),
        auto_build_docker=bool(runner_raw.get("auto_build_docker", True)),
        docker_compose_file=str(runner_raw.get("docker_compose_file", "")),
        docker_compose_service=str(runner_raw.get("docker_compose_service", "")),
        unit_test_cmd=str(runner_raw["unit_test_cmd"]) if "unit_test_cmd" in runner_raw else default_unit,
        integration_test_cmd=(
            str(runner_raw["integration_test_cmd"]) if "integration_test_cmd" in runner_raw else default_integ
        ),
        cpu_limit=str(runner_raw.get("cpu_limit", "2.0")),
        memory_limit=str(runner_raw.get("memory_limit", "2g")),
        timeout_seconds=int(runner_raw.get("timeout_seconds", 600)),
        fail_fast=bool(runner_raw.get("fail_fast", False)),
        parallel_suites=bool(runner_raw.get("parallel_suites", False)),
        run_affected_first=bool(runner_raw.get("run_affected_first", True)),
        measure_diff_coverage=bool(runner_raw.get("measure_diff_coverage", True)),
        benchmark_baseline_path=str(
            runner_raw.get("benchmark_baseline_path", ".pr-sqa/baselines/benchmarks.json")
        ),
        benchmark_regression_pct=float(runner_raw.get("benchmark_regression_pct", 35.0)),
        path_suites=path_suites,
    )


def load_dotenv(repo_root: Path) -> None:
    """Load key=value pairs from .pr-sqa/env and .env into os.environ (without overwriting)."""
    for rel in (".pr-sqa/env", ".env"):
        env_file = repo_root / rel
        if not env_file.is_file():
            continue
        for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def save_env_key(repo_root: Path, key: str, value: str, filename: str = ".pr-sqa/env") -> Path:
    """Persist an API key locally inside gitignored .pr-sqa/env (0600 permissions)."""
    target = repo_root / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if target.exists():
        lines = [
            ln
            for ln in target.read_text(encoding="utf-8", errors="ignore").splitlines()
            if not ln.strip().startswith(f"{key}=")
        ]
    lines.append(f"{key}={value}")
    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return target


def save_global_env_key(key: str, value: str) -> Path:
    """Persist an API key in user-wide config dir (~/.config/pr-sqa/env) with 0600 permissions."""
    return save_env_key(get_global_config_dir(), key, value, filename="env")


def save_global_llm_config(provider: str, model: str, base_url: str) -> Path:
    """Create or update [llm] section inside ~/.config/pr-sqa/config.toml."""
    global_dir = get_global_config_dir()
    global_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = global_dir / "config.toml"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    new_block = (
        "[llm]\n"
        f'provider = "{provider}"\n'
        f'model = "{model}"\n'
        f'base_url = "{base_url}"\n'
    )
    if "[llm]" in existing:
        lines = existing.splitlines(keepends=True)
        out: list[str] = []
        in_llm = False
        replaced = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("["):
                in_llm = stripped == "[llm]"
                if in_llm:
                    replaced = True
                    out.append(new_block)
                    continue
            if not in_llm:
                out.append(line)
        cfg_path.write_text("".join(out) if replaced else new_block + "\n" + existing, encoding="utf-8")
    else:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        cfg_path.write_text(new_block + (sep + existing if existing else ""), encoding="utf-8")
    return cfg_path


def _load_env_file(env_file: Path) -> None:
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config(repo_root: Path, config_path: Path | None = None) -> PRSqaConfig:
    """Load repo/global env files, merge global + repo TOML, and auto-detect repo stack defaults."""
    load_dotenv(repo_root)
    _load_env_file(get_global_config_dir() / "env")

    global_cfg = get_global_config_dir() / "config.toml"
    global_raw: dict = tomllib.loads(global_cfg.read_text(encoding="utf-8")) if global_cfg.exists() else {}
    target = config_path or (repo_root / "pr-sqa.toml")
    repo_raw: dict = tomllib.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    raw: dict = _merge_dicts(global_raw, repo_raw)
    raw["llm"] = _infer_llm_from_env(raw)

    profile = detect_repo_profile(repo_root)
    ctx_raw = dict(raw.get("context", {}))
    if "ignore_paths" not in ctx_raw:
        ctx_raw["ignore_paths"] = list(dict.fromkeys([*DEFAULT_IGNORE_PATHS, *DEFAULT_VENDOR_IGNORES]))
    tests_raw = raw.get("tests", {})
    review_raw = raw.get("review", {})

    context = ContextConfig(
        include_call_graph=bool(ctx_raw.get("include_call_graph", True)),
        call_graph_cache=bool(ctx_raw.get("call_graph_cache", True)),
        call_graph_max_depth=int(ctx_raw.get("call_graph_max_depth", 6)),
        git_history_commits=int(ctx_raw.get("git_history_commits", 10)),
        docs_paths=list(ctx_raw.get("docs_paths", ["README.md", "docs"])),
        telemetry_hooks=list(ctx_raw.get("telemetry_hooks", [])),
        ignore_paths=list(ctx_raw.get("ignore_paths", DEFAULT_IGNORE_PATHS)),
        enable_static_checks=bool(ctx_raw.get("enable_static_checks", True)),
        enable_dependency_audit=bool(ctx_raw.get("enable_dependency_audit", True)),
        learnings_path=str(ctx_raw.get("learnings_path", "pr-sqa-learnings.md")),
        token_budget_chars=int(ctx_raw.get("token_budget_chars", 24000)),
        ticket_text=os.getenv("PR_TICKET_TEXT") or str(ctx_raw.get("ticket_text", "")),
    )

    tests = TestsConfig(
        synthesize_tests=bool(tests_raw.get("synthesize_tests", True)),
        synthesize_benchmarks=bool(tests_raw.get("synthesize_benchmarks", True)),
        repair_broken_synthesized=bool(tests_raw.get("repair_broken_synthesized", True)),
        apply_test_edits=bool(tests_raw.get("apply_test_edits", False)),
        verify_proposed_edits=bool(tests_raw.get("verify_proposed_edits", True)),
        skip_synth_if_tested=bool(tests_raw.get("skip_synth_if_tested", False)),
        persistence_mode=str(tests_raw.get("persistence_mode", "auto")),
        complexity_threshold_lines=int(tests_raw.get("complexity_threshold_lines", 80)),
        ephemeral_dir=str(tests_raw.get("ephemeral_dir", ".pr-sqa/generated_tests")),
        permanent_dir=str(tests_raw.get("permanent_dir", "tests/generated")),
    )

    raw_rules = review_raw.get("path_rules", [])
    path_rules = [
        PathRule(
            pattern=str(r.get("pattern", "*")),
            instructions=str(r.get("instructions", "")),
            strictness=str(r.get("strictness", "default")),  # type: ignore[arg-type]
        )
        for r in raw_rules
        if isinstance(r, dict) and r.get("pattern")
    ]
    review = ReviewConfig(
        block_on_test_failure=bool(review_raw.get("block_on_test_failure", True)),
        block_on_synthesized_test_failure=bool(review_raw.get("block_on_synthesized_test_failure", False)),
        block_on_security_critical=bool(review_raw.get("block_on_security_critical", True)),
        block_on_style_or_optimization=bool(review_raw.get("block_on_style_or_optimization", False)),
        post_inline_comments=bool(review_raw.get("post_inline_comments", False)),
        post_check_run=bool(review_raw.get("post_check_run", False)),
        mermaid_diagram=bool(review_raw.get("mermaid_diagram", True)),
        walkthrough_table=bool(review_raw.get("walkthrough_table", True)),
        ignore_rules=list(review_raw.get("ignore_rules", [])),
        custom_instructions=str(review_raw.get("custom_instructions", "")),
        path_rules=path_rules,
    )

    return PRSqaConfig(
        llm=_load_llm_config(raw.get("llm", {})),
        context=context,
        tests=tests,
        runner=_load_runner_config(raw.get("runner", {}), profile=profile),
        review=review,
    )
