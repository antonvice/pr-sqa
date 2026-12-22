"""Starter templates embedded in the package for `pr-sqa init`."""

from __future__ import annotations

DEFAULT_CONFIG_TOML = """[llm]
# Model-agnostic adapter: "mock", "openai", "gemini", "togetherai", "claude", "anthropic", "openai_compat", "ollama", or "lmstudio"
# Swap models or self-hosted endpoints with `pr-sqa use <preset>` without touching pipeline code.
provider = "mock"
model = "hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"
base_url = "http://localhost:11434/v1"
temperature = 0.1
timeout_seconds = 180
max_retries = 1
max_tool_steps = 3
enable_cache = true
compact_prompts = false
fallback_on_unreachable = true
# fallback_provider = "ollama"
# fallback_model = "llama3.1:8b"
# fallback_base_url = "http://localhost:11434/v1"

[context]
# Deterministic context gathering (pure code, no AI)
include_call_graph = true
call_graph_cache = true
call_graph_max_depth = 6
git_history_commits = 10
docs_paths = ["README.md", "docs"]
telemetry_hooks = []
enable_static_checks = true
enable_dependency_audit = true
learnings_path = "pr-sqa-learnings.md"
token_budget_chars = 24000

[tests]
# Diff-to-tests & benchmarks synthesis
synthesize_tests = true
synthesize_benchmarks = true
repair_broken_synthesized = true
apply_test_edits = false
verify_proposed_edits = true
skip_synth_if_tested = false
# "auto" decides ephemeral vs permanent based on PR complexity threshold
persistence_mode = "auto"
complexity_threshold_lines = 80
ephemeral_dir = ".pr-sqa/generated_tests"
permanent_dir = "tests/generated"

[runner]
# Isolated container execution ("docker" or "local")
mode = "local"
docker_image = "{docker_image}"
dockerfile = "docker/Dockerfile.runner"
docker_network = "none"
auto_build_docker = true
unit_test_cmd = "{unit_test_cmd}"
integration_test_cmd = "{integration_test_cmd}"
cpu_limit = "2.0"
memory_limit = "2g"
timeout_seconds = 600
fail_fast = false
parallel_suites = false
run_affected_first = true
measure_diff_coverage = true
benchmark_baseline_path = ".pr-sqa/baselines/benchmarks.json"
benchmark_regression_pct = 35.0

[review]
# Pragmatic SQA policy: pass if tests & correctness checks pass;
# conciseness & optimization tips remain non-blocking advisory comments.
block_on_test_failure = true
block_on_synthesized_test_failure = false
block_on_security_critical = true
block_on_style_or_optimization = false
post_inline_comments = false
post_check_run = false
mermaid_diagram = true
walkthrough_table = true
ignore_rules = []
custom_instructions = ""
"""

CUSTOMER_WORKFLOW_YML = """name: PR SQA Verification

on:
  pull_request:
    types: [opened, synchronize, reopened]
  issue_comment:
    types: [created]

permissions:
  contents: read
  pull-requests: write

jobs:
  pr-sqa:
    if: github.event_name == 'pull_request' || (github.event.issue.pull_request != null && contains(github.event.comment.body, '@pr-sqa'))
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install PR SQA
        env:
          PR_SQA_PACKAGE_SPEC: ${{ vars.PR_SQA_PACKAGE_SPEC || 'git+https://github.com/antonvice/pr-sqa.git' }}
        run: pip install --no-cache-dir "$PR_SQA_PACKAGE_SPEC"

      - name: Build custom runner image (optional)
        if: vars.PR_SQA_RUNNER_MODE == 'docker' && hashFiles('docker/Dockerfile.runner') != ''
        run: docker build -t pr-sqa-runner:latest -f docker/Dockerfile.runner .

      - name: Run PR SQA pipeline
        if: github.event_name == 'pull_request'
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          GITHUB_REPOSITORY: ${{ github.repository }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
          PR_BODY: ${{ github.event.pull_request.body }}
          PR_SQA_LLM_PROVIDER: ${{ vars.PR_SQA_LLM_PROVIDER || 'mock' }}
          PR_SQA_LLM_MODEL: ${{ vars.PR_SQA_LLM_MODEL || 'hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M' }}
          PR_SQA_LLM_BASE_URL: ${{ vars.PR_SQA_LLM_BASE_URL || 'http://localhost:11434/v1' }}
          PR_SQA_LLM_API_KEY: ${{ secrets.PR_SQA_LLM_API_KEY }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
          TOGETHER_API_KEY: ${{ secrets.TOGETHER_API_KEY }}
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          PR_SQA_RUNNER_MODE: ${{ vars.PR_SQA_RUNNER_MODE || 'local' }}
        run: |
          pr-sqa run \\
            --base "${{ github.event.pull_request.base.sha }}" \\
            --head "${{ github.event.pull_request.head.sha }}" \\
            --post-comment

      - name: Upload PR SQA artifacts (report, generated tests, proposed edits)
        if: always() && github.event_name == 'pull_request'
        uses: actions/upload-artifact@v4
        with:
          name: pr-sqa-artifacts
          path: .pr-sqa/
          if-no-files-found: ignore

      - name: Handle @pr-sqa reply comment
        if: github.event_name == 'issue_comment'
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          GITHUB_REPOSITORY: ${{ github.repository }}
          PR_NUMBER: ${{ github.event.issue.number }}
          PR_SQA_COMMENT_BODY: ${{ github.event.comment.body }}
          PR_SQA_LLM_PROVIDER: ${{ vars.PR_SQA_LLM_PROVIDER || 'mock' }}
          PR_SQA_LLM_MODEL: ${{ vars.PR_SQA_LLM_MODEL || 'hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M' }}
          PR_SQA_LLM_BASE_URL: ${{ vars.PR_SQA_LLM_BASE_URL || 'http://localhost:11434/v1' }}
          PR_SQA_LLM_API_KEY: ${{ secrets.PR_SQA_LLM_API_KEY }}
          GEMINI_API_KEY: ${{ secrets.GEMINI_API_KEY }}
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
          TOGETHER_API_KEY: ${{ secrets.TOGETHER_API_KEY }}
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          PR_SQA_RUNNER_MODE: ${{ vars.PR_SQA_RUNNER_MODE || 'local' }}
        run: |
          git fetch origin "refs/pull/${{ github.event.issue.number }}/head:pr-head"
          pr-sqa reply \\
            --base "origin/${{ github.event.repository.default_branch }}" \\
            --head "pr-head" \\
            --comment "$PR_SQA_COMMENT_BODY" \\
            --post-comment
"""

GITLAB_CI_YML = """stages:
  - verify

pr_sqa:
  stage: verify
  image: python:3.12-slim
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  variables:
    GIT_DEPTH: "0"
  before_script:
    - apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
    - pip install --no-cache-dir "${PR_SQA_PACKAGE_SPEC:-git+https://github.com/antonvice/pr-sqa.git}"
  script:
    - pr-sqa run --base "origin/${CI_MERGE_REQUEST_TARGET_BRANCH_NAME}" --head "HEAD" --post-comment --format markdown --output .pr-sqa/report.md
  artifacts:
    when: always
    paths:
      - .pr-sqa/report.md
"""

PRE_PUSH_HOOK = """#!/usr/bin/env sh
# Installed by `pr-sqa setup` / `pr-sqa init --with-hook`
set -e
if [ -x "./pr-sqa" ]; then
  exec ./pr-sqa hook-run "$1" "$2"
fi
if command -v pr-sqa >/dev/null 2>&1; then
  exec pr-sqa hook-run "$1" "$2"
fi
echo "[pr-sqa] pr-sqa CLI not found on PATH; skipping pre-push hook."
exit 0
"""
