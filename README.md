# pr-sqa (OpenCodeRabbit)

A pragmatic, **deterministic-first open-source CodeRabbit alternative** ("PR SQA") that automates code verification, test generation, and PR reporting—configured out of the box for local **Unsloth Qwen** testing and ready to switch to OpenAI/Anthropic APIs in one command.

## ELI5: What is this, and how does it work?

Imagine a careful robot QA helper that checks every code change before a senior developer has to look at it:

1. **First, the robot uses pure math & code (no AI guessing):**
   - It reads what lines you changed (`git diff`), traces who calls those functions across the whole codebase (call graph), checks for accidental secrets, risky code, or vulnerable dependencies, and loads git history + team learnings.
2. **Next, it asks a small AI helper (like local Unsloth Qwen or a cloud API) two questions (with read-only tools):**
   - *"Given this diff, call graph, rubric, and team rules, are there bugs, broken caller contracts, or cleaner improvements?"*
   - *"Write tests (and benchmarks) for what changed, suggest missing edge cases, and propose patches for existing tests if behavior changed."*
3. **Then, it actually runs the tests:**
   - It runs your existing unit + integration tests + the newly written test (locally or inside a locked-down Docker/Compose container) and measures **what % of your newly written lines were executed**.
4. **Finally, it posts one clean, pragmatic report:**
   - If tests pass and there are no real bugs/security leaks, it says **PASS**! Style and speed tips stay as friendly non-blocking notes so nobody gets stuck over nitpicks.

## Install Once, Point Once, Run Anywhere (Zero Config)

```bash
# 1. Install once globally
pip install -e /path/to/pr-sqa   # or: pip install "git+https://github.com/antonvice/pr-sqa.git"

# 2. Point once at your LLM server or cloud API (auto-queries /v1/models & saves to ~/.config/pr-sqa/)
pr-sqa point http://localhost:18080/v1
# Or point to a preset / API key:
# pr-sqa point gemini --api-key "AIza..."
# pr-sqa point openai --api-key "sk-..."

# 3. `cd` into ANY git repository (or nested subdir) across Python, Node/TS, Go, Rust, Java, .NET, Ruby, PHP, or monorepos — and run:
cd ~/any-project
pr-sqa
```

What happens automatically with zero per-repo files needed:
- **Resolves git root** even if invoked inside a nested subdirectory (`packages/api/`).
- **Auto-detects runtime & test runner** (`.venv/bin`, `uv`, `poetry`, `pytest`, `unittest`, `pnpm`/`yarn`/`bun`/`npm`, `go test ./...`, `cargo test`, Maven/Gradle, `dotnet test`, RSpec/PHPUnit), **monorepo `path_suites`**, and **zero-test repos** (skips gracefully + synthesizes smoke tests).
- **Auto-detects diff scope**: tracked changes + **untracked new files** (`HEAD..WORKING`), **single-commit repos** (`EMPTY_TREE..HEAD`), or feature branch vs `main`.

## Dead-Simple Pre-Push + Post-Push Repo Setup

```bash
# 1. One-command setup (config + pre-push hook + GitHub PR CI)
./pr-sqa setup --preset unsloth-qwen
# Or connect a cloud API key right away (saved privately in .pr-sqa/env):
# ./pr-sqa setup --preset openai --api-key "sk-..."

# 2. Whenever you push (`git push`), the pre-push hook runs automatically:
#    - Checks the exact commits being pushed
#    - Generates targeted tests & shadow-verified patches for existing tests
#    - Blocks only if tests fail or critical bugs/secrets are found

# 3. View everything it created, commented, or proposed after push or check:
./pr-sqa view --tests --edits
./pr-sqa apply-edits          # apply verified patches to existing test files

# 4. Run manually anytime, benchmark models, or ask questions:
./pr-sqa check --mock
./pr-sqa eval --mock          # benchmark Unsloth Qwen vs APIs on seeded PR bugs
./pr-sqa reply "explain the blast radius of my changes" --mock
```

**Post-Push on GitHub & GitLab:**
- **GitHub (`action.yml` or `.github/workflows/pr-sqa.yml`):** runs automatically on PR open/update, posts/updates one PR summary (`<!-- pr-sqa-report -->`), supports native Check Runs + inline ```` ```suggestion ```` blocks, uploads `.pr-sqa/` artifacts, and replies to `@pr-sqa` (`rerun`, `add-test`, `remember <rule>`, `release-notes`, or questions).
- **GitLab (`.gitlab-ci.yml`):** posts/updates MR notes automatically when `GITLAB_TOKEN`/`CI_JOB_TOKEN` + `CI_MERGE_REQUEST_IID` are set.

## CodeRabbit vs. pr-sqa (OpenCodeRabbit)

| Feature | CodeRabbit | pr-sqa (OpenCodeRabbit) |
| --- | --- | --- |
| **Execution Verification** | Static text review only | Runs unit, integration (Docker / Compose), and AI-synthesized tests & benchmarks |
| **Diff Line Coverage %** | Not available | Measures exact added-line coverage (Python `trace`, Go `coverprofile`, JS/TS `lcov`) |
| **Pre-AI Static, Contract & Audit** | LLM + third-party wrappers | Deterministic secret/AST scanner, complexity, `pip-audit`/`npm audit`, & OpenAPI/Protobuf breaking-contract checks |
| **Existing-Test Edits** | Not supported | Proposes & shadow-verifies surgical patches to existing tests (`apply-edits`) |
| **Call-Graph & Mermaid Diagram** | File graph (SaaS) | Cached Python/JS/TS/Go/Rust call graph + deterministic Mermaid `flowchart LR` + Walkthrough |
| **Pre-Push Hook & Local Mode** | Cloud SaaS / IDE ext | Native `.git/hooks/pre-push` (`--interactive` apply) + offline Unsloth Qwen / Ollama / LM Studio + auto static fallback |
| **Multi-Cloud & OSS Providers** | Cloud SaaS only | First-class Gemini (`gemini`), OpenAI (`openai`), TogetherAI (`togetherai`), Claude (`claude`), + local Unsloth/Ollama |
| **Path Rules & Team Learnings** | `path_instructions` + SaaS learnings | `[[review.path_rules]]`, `[[runner.path_suites]]` monorepo tests, + git-tracked `pr-sqa-learnings.md` (`@pr-sqa remember ...`) |
| **Inline Suggestions & Hosts** | Inline ```` ```suggestion ```` + PR comments | Inline ```` ```suggestion ````, Check Runs, SARIF 2.1.0, GitHub/GitLab/Gitea/Bitbucket/Azure DevOps + `#123` issue fetch |
| **Model Eval Harness** | Proprietary | Built-in 10-scenario polyglot `pr-sqa eval` benchmark suite |

## Roadmap (Completed for v0.2.0 & Future Ideas)

- [x] **Issue / Ticket Validation & Auto-Fetch:** manual `--ticket` / `PR_TICKET_TEXT` plus automatic `#123` GitHub issue fetch from commits, branch names, and `PR_BODY`
- [x] **Bitbucket, Gitea & Azure DevOps Publishers + Monorepo Suites:** full multi-host PR adapters alongside GitHub/GitLab, plus `[[runner.path_suites]]`
- [x] **OpenAPI & Protobuf Breaking-Contract Checker:** deterministic `CONTRACT-PROTO-BREAKING` & `CONTRACT-OPENAPI-BREAKING` schema diffing
- [x] **Interactive Pre-Push Test Apply Prompt:** `pr-sqa hook-run --interactive` to accept verified patches interactively on push
- [x] **Optional `tree-sitter` Extra + Cloud API Suite:** `pip install "pr-sqa[polyglot]"` + first-class `gemini`, `openai`, `togetherai`, and `claude` adapters
- [x] **Universal Zero-Config Portability (v0.3.0):** `pr-sqa point <url|preset>`, global `~/.config/pr-sqa/` layering, git root resolution from nested subdirs, polyglot + monorepo stack detection, `.venv`/Node PATH injection, untracked + single-commit diffs, and zero-test repo resilience
- [ ] **Linear / Jira Native API Adapters:** auto-fetch ticket descriptions directly from Linear/Jira REST APIs alongside GitHub Issues

## Project Layout

```text
pr-sqa/
├── action.yml                     # Reusable GitHub Composite Action
├── pr-sqa                         # Zero-install repo CLI launcher (`./pr-sqa`)
├── .github/workflows/pr-sqa.yml   # Self-CI + @pr-sqa reply handler
├── docker/Dockerfile.runner       # Isolated test/benchmark container image
├── docs/
│   ├── ARCHITECTURE.md            # 5-stage pipeline & design details
│   └── GUIDE.md                   # Repository installation & customer operations guide
├── pr-sqa.toml                    # Configuration (pre-configured for local Unsloth Qwen)
├── pyproject.toml                 # Package & CLI (`pr-sqa`)
├── src/pr_sqa/
│   ├── cli.py                     # CLI: `point`, `setup`, `check`, `view`, `apply-edits`, `eval`, `run`, `reply`, `doctor`, `clean`
│   ├── hooks.py                   # Pre-push hook range resolver, artifact viewer, patch applicator
│   ├── config.py                  # Global (~/.config/pr-sqa) + repo .env/TOML config loader
│   ├── models.py                  # Typed stage contracts
│   ├── templates.py               # Embedded GitHub/GitLab CI, TOML & pre-push hook templates
│   ├── context/                   # Diff parser, universal stack detector, cached call graph, static/risk/dependency engine, collector
│   ├── llm/                       # Cached model-agnostic LLM adapter + read-only repo tools
│   └── pipeline/                  # Analyzer, test synth/repair, runner, coverage, evals, responder, reporter/SARIF
└── tests/                         # Unit & end-to-end tests
```

## Documentation

- [Installation & Customer Usage Guide](docs/GUIDE.md) — installing via `action.yml` or `pr-sqa setup`, Unsloth Qwen / cloud API presets, GitHub/GitLab setup, and team workflows.
- [Architecture Overview](docs/ARCHITECTURE.md) — 5-stage pipeline design, deterministic engines, and model deprecation resilience.
