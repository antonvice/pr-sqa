# pr-sqa (OpenCodeRabbit) Installation & Customer Usage Guide

This guide covers two workflows:
1. **[Part 1 — Installing PR SQA in a Repository](#part-1--installing-pr-sqa-in-a-repository)** (for developers & maintainers)
2. **[Part 2 — Deploying & Using PR SQA for Customers](#part-2--deploying--using-pr-sqa-for-customers)** (for teams, tech leads, and customer rollouts)

---

## Part 1 — Installing PR SQA in a Repository

### Prerequisites

- **Python 3.11+**
- **Git**
- **Docker** *(optional, recommended for isolated container test execution)*

### Step 1: Install the `pr-sqa` CLI

Choose whichever installation method fits your workflow:

```bash
# Install from a Git repository (recommended for customer repos)
pip install "git+https://github.com/antonvice/pr-sqa.git"

# Or with uv / pipx as an isolated global CLI tool
uv tool install "git+https://github.com/antonvice/pr-sqa.git"

# Or locally from a cloned copy of pr-sqa
pip install -e /path/to/pr-sqa
```

Verify installation:

```bash
pr-sqa --version
```

### Step 2: Point Once Globally & Run Anywhere (OR Per-Repo Setup)

Want `pr-sqa` to work immediately inside **any** git folder with zero per-repo configuration? Run `pr-sqa point` once:

```bash
# Point at a local Unsloth / llama.cpp / vLLM / LM Studio / Ollama server (auto-queries /v1/models):
pr-sqa point http://localhost:18080/v1

# Or point globally at a cloud preset + key (saved in ~/.config/pr-sqa/ with 0600 env permissions):
pr-sqa point gemini --api-key "AIza..."
pr-sqa use claude --global

# Now cd into ANY git folder (Python, JS/TS, Go, Rust, Java, .NET, monorepo, even 1-commit or 0-test repos):
cd ~/projects/anything
pr-sqa
```

Config layers cleanly as: **auto-detected repo stack -> `~/.config/pr-sqa/config.toml` -> repo `pr-sqa.toml` -> env vars** (`$PR_SQA_HOME` overrides `~/.config/pr-sqa`).

Or, to add repo-level pre-push hooks and CI workflows, run `pr-sqa setup` inside a repository:

```bash
cd /path/to/your-project

# Local Unsloth Qwen + pre-push hook + GitHub PR workflow:
pr-sqa setup --preset unsloth-qwen

# Or cloud API (saves key privately inside gitignored .pr-sqa/env):
pr-sqa setup --preset openai --api-key "sk-..."
```

This sets up everything in one shot:
1. **`pr-sqa.toml`** — auto-detects common test runners (`pytest`, `unittest`, `npm test`, `go test ./...`, `cargo test`) and configures the LLM preset.
2. **`.git/hooks/pre-push`** — automatically verifies the exact commits being pushed (`remote_sha..local_sha` or branch merge-base), saves generated tests/patches to `.pr-sqa/`, and prints a summary (`pr-sqa view --tests --edits` to inspect everything created).
3. **`.github/workflows/pr-sqa.yml`** — post-push GitHub Actions workflow triggered on Pull Requests (`opened`, `synchronize`, `reopened`) and `@pr-sqa` comments, posting the PR report comment and uploading `.pr-sqa/` artifacts.
4. **`.gitignore`** — appends `.pr-sqa/` so generated tests, previews, and `.pr-sqa/env` API keys never get committed.

Need custom init only? You can still run `pr-sqa init` directly:
- `--ci github|gitlab|both|none`: choose GitHub Actions, GitLab CI (`.gitlab-ci.yml`), both, or skip CI files (`--no-ci` is an alias for `--ci none`).
- `--with-hook`: install `.git/hooks/pre-push`.
- `--force`: overwrite existing `pr-sqa.toml`, workflow, and hook files.

### Step 2b (Alternative): 6-Line GitHub Composite Action (`action.yml`)

Instead of maintaining a multi-step workflow file, any repository can use `action.yml` directly:

```yaml
on: [pull_request]
jobs:
  pr-sqa:
    runs-on: ubuntu-latest
    permissions: { contents: read, pull-requests: write }
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: antonvice/pr-sqa@main
        with:
          provider: openai_compat
          model: gpt-4o-mini
          api_key: ${{ secrets.PR_SQA_LLM_API_KEY }}
```

### Step 3: Verify Environment Readiness

Run the diagnostic command inside your repository:

```bash
pr-sqa doctor
```

To also verify live connectivity with your configured LLM endpoint:

```bash
pr-sqa doctor --check-llm
```

### Step 4: Configure `pr-sqa.toml`

Edit `pr-sqa.toml` in your repository root to match your stack and policy:

```toml
[llm]
# Switch presets cleanly with: pr-sqa use gemini | openai | togetherai | claude | unsloth-qwen | unsloth-llama | mock
# Canonical provider env keys (GEMINI_API_KEY, OPENAI_API_KEY, TOGETHER_API_KEY, ANTHROPIC_API_KEY) work automatically.
provider = "ollama"
model = "hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"
base_url = "http://localhost:11434/v1"
temperature = 0.1
timeout_seconds = 180
max_retries = 1
fallback_on_unreachable = true

[context]
include_call_graph = true
call_graph_cache = true
call_graph_max_depth = 3
git_history_commits = 10
docs_paths = ["README.md", "docs"]
# Optional deterministic shell commands returning telemetry/metrics context
telemetry_hooks = []
enable_static_checks = true
token_budget_chars = 24000

[tests]
synthesize_tests = true
synthesize_benchmarks = true
repair_broken_synthesized = true
# "auto" -> ephemeral (.pr-sqa/generated_tests) for small PRs,
#           permanent (tests/generated) when changed lines >= threshold
persistence_mode = "auto"
complexity_threshold_lines = 80
ephemeral_dir = ".pr-sqa/generated_tests"
permanent_dir = "tests/generated"

[runner]
mode = "docker" # "docker" (isolated) or "local"
docker_image = "pr-sqa-runner:latest"
dockerfile = "docker/Dockerfile.runner"
docker_network = "none" # blocks outbound network inside test container
unit_test_cmd = "pytest"
integration_test_cmd = "pytest -m integration"
cpu_limit = "2.0"
memory_limit = "2g"
timeout_seconds = 600
measure_diff_coverage = true
benchmark_baseline_path = ".pr-sqa/baselines/benchmarks.json"
benchmark_regression_pct = 35.0

[review]
block_on_test_failure = true
block_on_security_critical = true
block_on_style_or_optimization = false
post_inline_comments = false
ignore_rules = []
custom_instructions = "Ensure public endpoints enforce auth checks."
```

### Step 5: Configure GitHub Actions Variables & Secrets

In your target repository on GitHub, go to **Settings -> Secrets and variables -> Actions**:

| Kind | Name | Example Value |
| --- | --- | --- |
| Variable | `PR_SQA_PACKAGE_SPEC` | `git+https://github.com/antonvice/pr-sqa.git@v0.1.0` |
| Variable | `PR_SQA_LLM_PROVIDER` | `openai_compat`, `anthropic`, `ollama`, or `mock` |
| Variable | `PR_SQA_LLM_MODEL` | `gpt-4o-mini`, `claude-3-5-sonnet-latest`, or `qwen2.5-coder:14b` |
| Variable | `PR_SQA_LLM_BASE_URL` | `https://api.openai.com/v1` or `http://internal-llm:11434/v1` |
| Variable | `PR_SQA_RUNNER_MODE` | `docker` or `local` |
| Secret | `PR_SQA_LLM_API_KEY` | Your API key (leave empty for local Ollama/vLLM/mock) |

> **Important:** Keep `fetch-depth: 0` in `actions/checkout@v4` so PR SQA can compute merge-base diffs and read recent commit history.

### Step 6: Dead-Simple Local Checks

```bash
# Auto-detect your dirty files, feature branch, or last commit and run PR SQA:
pr-sqa check

# Run offline without starting an LLM server:
pr-sqa check --mock

# Switch LLM presets without editing pr-sqa.toml manually:
pr-sqa use unsloth-qwen   # Local Unsloth Qwen2.5-Coder 7B via Ollama
pr-sqa use openai         # Cloud OpenAI API (uses PR_SQA_LLM_API_KEY)
pr-sqa use anthropic      # Cloud Anthropic API (uses PR_SQA_LLM_API_KEY)

# Inspect the last pre-push / check report, generated tests, and proposed test patches:
pr-sqa view --tests --edits

# Apply verified test edits from the last run to your existing test files:
pr-sqa apply-edits

# Explicit diff range & JSON / SARIF export:
pr-sqa run --base main --head HEAD --format json --output .pr-sqa/report.json
pr-sqa run --base main --head HEAD --format sarif --output .pr-sqa/report.sarif
```

---

## Part 2 — Deploying & Using PR SQA for Customers

### 1. Choosing a Deployment Model

PR SQA separates **deterministic verification** from the **LLM reasoning adapter**, allowing customers to pick the privacy and cost profile they require:

| Deployment Model | How It Runs | Best For |
| --- | --- | --- |
| **Self-Hosted / Air-Gapped** | Ollama or vLLM inside customer VPC + `runner.mode = "docker"` (`docker_network = "none"`) | Proprietary codebases, strict compliance, zero external API dependency |
| **Managed Cloud LLM** | OpenAI, Anthropic, or OpenRouter API + GitHub Actions runners | Fast onboarding with zero GPU infrastructure |
| **Evaluation / Dry-Run** | `provider = "mock"` | Testing CI integration, call-graph extraction, and container runners before enabling AI |

### 2. Customizing the Isolated Test Container

For Docker verification (`mode = "docker"`), build a runner image containing your project's language runtime and dependencies so tests execute offline (`docker_network = "none"`):

1. Copy `docker/Dockerfile.runner` into your repository.
2. Uncomment or add your dependency installation step (`pip install -r requirements.txt`, `npm ci`, etc.).
3. Build once or let CI cache it:

```bash
docker build -t pr-sqa-runner:latest -f docker/Dockerfile.runner .
```

### 3. How Teams Use PR SQA Day-to-Day

When a developer opens or updates a Pull Request:

1. **Deterministic Engine runs first (zero AI):**
   - Extracts changed files, hunks, symbols, and added line numbers from `git diff` (ignoring lockfiles and minified assets).
   - Traverses the cached multi-language call graph (Python, JS/TS, Go) to compute blast radius and impacted signatures.
   - Runs built-in static secret/security-sink and AST hygiene scanners and scores PR risk (`LOW` / `MEDIUM` / `HIGH`).
   - Loads per-file commit history, relevance-ranked docs, and configured telemetry hooks.
2. **Parallel AI Analysis & Test Synthesis:**
   - Analyzes diff validity, conciseness, cross-system impact, and optimization ideas (merging without duplicating static checks).
   - Generates targeted tests (with optional 1-shot setup/import repair) and micro-benchmarks (`ephemeral` vs. `permanent`).
3. **Full Verification & Measurement Sweep:**
   - Executes unit tests, integration tests, synthesized tests, and benchmarks inside the configured runner (`docker` or `local`) with CPU/RAM/timeout bounds.
   - Measures **Diff Line Coverage %** on added Python code and compares benchmark duration against recorded baselines.
4. **One Updatable PR Comment + Optional Inline Annotations:**
   - Re-pushes update the existing `<!-- pr-sqa-report -->` comment in place rather than spamming the PR thread, and optionally export SARIF 2.1.0.

#### Reading the Verdict

- **`PASS`**: All test suites passed, no critical correctness or security flaws were found. **Style, conciseness, and optimization comments never fail a working PR** — they appear under *Non-Blocking Suggestions* so the team stays fast without chasing perfection.
- **`CHANGES_REQUESTED`**: A test suite failed (with collapsible failure output attached) or a blocking correctness/security issue was flagged.
- **Feature Test Suggestions & Existing-Test Patches**: On new features, PR SQA suggests missing edge-case tests; on bugfixes, it checks existing tests touching the changed symbols, proposes surgical patches, shadow-verifies them in an isolated copy, and applies them automatically only if `--apply-test-edits` (or `apply_test_edits = true`) is set.
  - `@pr-sqa rerun` — re-runs the full verification pipeline and updates the report.
  - `@pr-sqa add-test <scenario>` — synthesizes and executes a new targeted test for the requested edge case.
  - `@pr-sqa <question>` — asks PR SQA to explain a diff, blast radius, or finding using full call-graph context.

### 4. Handling Model Deprecation or Provider Switches

If a cloud model is deprecated or you migrate to an internal model server, no pipeline code changes are needed. Update `[llm]` in `pr-sqa.toml` (or repository Actions variables), and optionally configure an automatic fallback model so CI never stalls on an outage or deprecation:

```toml
[llm]
provider = "openai_compat"   # or "ollama", "anthropic"
model = "new-model-name"
base_url = "https://your-endpoint/v1"
fallback_provider = "ollama"
fallback_model = "llama3.1:8b"
fallback_base_url = "http://localhost:11434/v1"
```

### 4b. Suppressing Intentional Patterns & Adding Team Rules

- Suppress a specific line or rule inline in Python: `# pr-sqa: ignore` or `# pr-sqa: ignore[PY-DEEP-NESTING]`
- Suppress project-wide in `pr-sqa.toml`: `ignore_rules = ["PY-LONG-FUNCTION"]`
- Add repo-specific review guidelines in `pr-sqa.toml`: `custom_instructions = "All DB queries must enforce tenant_id filtering."`
- **Benchmark Models (`pr-sqa eval`)**: Run `./pr-sqa eval` (or `./pr-sqa eval --mock`) to measure JSON validity and bug detection across seeded PR fixtures when comparing Unsloth Qwen vs. cloud models.
- **Persistent Team Learnings**: Comment `@pr-sqa remember <rule>` on a PR (or add bullets to `pr-sqa-learnings.md`) and every future review applies them automatically.
- **Path-Scoped Rules**: Configure `[[review.path_rules]]` in `pr-sqa.toml` to enforce strict checks on `src/auth/**` while keeping `scripts/**` advisory.

### 5. Security & Isolation Checklist

- Keep `docker_network = "none"` in `pr-sqa.toml` when running untrusted PR code or LLM-synthesized tests.
- Keep `cpu_limit`, `memory_limit`, and `timeout_seconds` set to prevent runaway tests or benchmarks.
- Scope `GITHUB_TOKEN` strictly to `contents: read` and `pull-requests: write`.
- Review any commands placed in `context.telemetry_hooks` — they run deterministically in the CI environment.

### 6. Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| Empty diff or missing commit history in CI | Shallow git clone | Ensure `actions/checkout@v4` has `fetch-depth: 0` |
| `docker` runner fails immediately | Docker daemon not running or image not built | Run `pr-sqa doctor` and `docker build -t pr-sqa-runner:latest -f docker/Dockerfile.runner .` |
| `tests/generated` not picked up by `unittest` | Missing package marker | `pr-sqa` auto-creates `tests/generated/__init__.py`; ensure `--unit-test-cmd` points to `tests` |
| GitHub PR comment not posted | Missing env vars | Confirm `GITHUB_TOKEN`, `GITHUB_REPOSITORY`, and `PR_NUMBER` are set and `--post-comment` is passed |
| LLM returns malformed JSON | Local model wrapped JSON in prose/fences | `pr-sqa` auto-strips Markdown fences and retries (`max_retries = 1`); lower `temperature` to `0.0`–`0.1` |
