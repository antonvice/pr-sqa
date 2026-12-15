# PR SQA — Open-Source CodeRabbit Alternative

A pragmatic, **deterministic-first CI/CD PR verification system** ("PR SQA") that automates code verification, test generation, and PR reporting—configured out of the box for local **Unsloth Qwen** testing and ready to switch to OpenAI/Anthropic APIs in one command.

## ELI5: What is this, and how does it work?

Imagine a careful robot QA helper that checks every code change before a senior developer has to look at it:

1. **First, the robot uses pure math & code (no AI guessing):**
   - It reads what lines you changed (`git diff`), traces which other files call those functions (call graph), checks for accidental secrets or risky code, and finds which old files usually change together with yours.
2. **Next, it asks a small AI helper (like local Unsloth Qwen or a cloud API) just two questions:**
   - *"Given this diff and call graph, did I miss anything important or can this be cleaner?"*
   - *"Write a test (and benchmark if helpful) specifically for what changed."*
3. **Then, it actually runs the tests:**
   - It runs your existing unit + integration tests + the newly written test (in a safe isolated Docker container or locally) and measures what % of your new lines actually ran during tests!
4. **Finally, it leaves one polite, non-blocking report:**
   - If tests pass and there are no real bugs/security leaks, it says **PASS**! Style and speed tips stay as friendly non-blocking notes so nobody gets stuck over nitpicks.

## Dead-Simple Usage (Inside This Repo)

No `pip install` or `PYTHONPATH` needed—just run `./pr-sqa`:

```bash
# 1. Start local Unsloth Qwen (via Ollama)
ollama pull hf.co/unsloth/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M
ollama serve

# 2. Check your current changes (auto-detects dirty files, branch diff, or last commit!)
./pr-sqa

# Or test the whole pipeline offline right now with no LLM running:
./pr-sqa check --mock

# Ask PR SQA a question about your changes:
./pr-sqa reply "explain the blast radius of my changes" --mock

# Switch providers in 1 command whenever you're ready for cloud APIs:
./pr-sqa use openai       # or: anthropic, unsloth-qwen, unsloth-qwen3, lmstudio-qwen, mock
./pr-sqa doctor --check-llm
```

## Why PR SQA Beats Text-Only PR Reviewers

| Capability | Typical AI Reviewers | PR SQA |
| --- | --- | --- |
| **Execution Verification** | Reads diff text only | Runs full unit + integration + synthesized tests & benchmarks in isolated containers (`--network=none`) |
| **Diff Line Coverage** | None | Measures exact % of executable added Python lines hit by tests (zero external deps via stdlib `trace`) |
| **Static Security & Secrets** | Delegated to LLM (hallucination-prone) | Deterministic regex + AST scanner runs in milliseconds before AI is even called |
| **Blast Radius Context** | File-local snippets | Incremental cached call graph (Python, JS/TS, Go, Rust) + impacted signatures + git co-change coupling + ranked docs |
| **Interactive Lead Loop** | Static comments only | `@pr-sqa rerun`, `@pr-sqa add-test ...`, and `@pr-sqa <question>` replies directly on PRs |
| **CI & Execution Speed** | Sequential prompts, noisy lockfiles | Affected-tests-first fast-path, parallel AI review & test synth, optional `fail_fast` / `parallel_suites`, GitHub + GitLab CI |

## Project Layout

```text
pr-sqa/
├── pr-sqa                         # Zero-install repo CLI launcher (`./pr-sqa`)
├── .github/workflows/pr-sqa.yml   # Self-CI + @pr-sqa reply handler
├── docker/Dockerfile.runner       # Isolated test/benchmark container image
├── docs/
│   ├── ARCHITECTURE.md            # 5-stage pipeline & design details
│   └── GUIDE.md                   # Repository installation & customer operations guide
├── pr-sqa.toml                    # Configuration (pre-configured for local Unsloth Qwen)
├── pyproject.toml                 # Package & CLI (`pr-sqa`)
├── src/pr_sqa/
│   ├── cli.py                     # CLI: `check`, `run`, `use`, `init`, `reply`, `doctor`, `clean`
│   ├── config.py                  # TOML + env config loader
│   ├── models.py                  # Typed stage contracts
│   ├── templates.py               # Embedded GitHub/GitLab CI, TOML & pre-push hook templates
│   ├── context/                   # Diff parser, cached call graph, static/risk engine, co-change collector
│   ├── llm/                       # Model-agnostic LLM adapter (Unsloth/Ollama/LM Studio/OpenAI/Anthropic/mock)
│   └── pipeline/                  # Analyzer, test synth/repair, runner, diff coverage, reply handler, reporter/SARIF
└── tests/                         # Unit & end-to-end tests
```

## Documentation

- [Installation & Customer Usage Guide](docs/GUIDE.md) — installing into other repos, Unsloth Qwen / cloud API presets, GitHub Actions / GitLab CI setup, and team workflows.
- [Architecture Overview](docs/ARCHITECTURE.md) — 5-stage pipeline design, deterministic engines, and model deprecation resilience.
