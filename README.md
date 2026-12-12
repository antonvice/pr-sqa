# PR SQA — Open-Source CodeRabbit Alternative

A pragmatic, **deterministic-first CI/CD PR verification system** ("PR SQA") that replaces repetitive manual junior SQA checks with automated call-graph context traversal, deterministic security/hygiene scanning, AI diff-to-test synthesis, diff-line execution coverage, and containerized full-suite verification.

> **New here?** Read the step-by-step **[Installation & Customer Usage Guide](docs/GUIDE.md)** to add PR SQA to any repository or deploy it for a customer team.

## Why PR SQA Beats Text-Only PR Reviewers

| Capability | Typical AI Reviewers | PR SQA |
| --- | --- | --- |
| **Execution Verification** | Reads diff text only | Runs full unit + integration + synthesized tests & benchmarks in isolated containers (`--network=none`) |
| **Diff Line Coverage** | None | Measures exact % of executable added Python lines hit by tests (zero external deps via stdlib `trace`) |
| **Static Security & Secrets** | Delegated to LLM (hallucination-prone) | Deterministic regex + AST scanner runs in milliseconds before AI is even called |
| **Blast Radius Context** | File-local snippets | Incremental cached call graph (Python, JS/TS, Go) + impacted signatures + per-file git history + ranked docs |
| **Self-Healing Test Synth** | N/A | Generates ephemeral or permanent tests/benchmarks and performs 1-shot repair on import/setup mistakes |
| **Latency & Token Budget** | Sequential prompts, noisy lockfiles | Ignores lockfiles/minified files, caches call graph on disk, runs AI review & test synthesis in parallel |
| **Noise Control** | Blocks or spams nitpicks | Working PRs **PASS**; conciseness/optimization notes stay advisory; single report updates in place; SARIF 2.1.0 export |

## Project Layout

```text
pr-sqa/
├── .github/workflows/pr-sqa.yml   # Self-CI workflow
├── docker/Dockerfile.runner       # Isolated test/benchmark container image
├── docs/
│   ├── ARCHITECTURE.md            # 5-stage pipeline & design details
│   └── GUIDE.md                   # Repository installation & customer operations guide
├── pr-sqa.toml                    # Configuration (LLM, context, runner, policy)
├── pyproject.toml                 # Package & CLI (`pr-sqa`)
├── src/pr_sqa/
│   ├── cli.py                     # CLI: `pr-sqa init`, `pr-sqa run`, `pr-sqa doctor`
│   ├── config.py                  # TOML + env config loader
│   ├── models.py                  # Typed stage contracts
│   ├── templates.py               # Embedded starter templates for `pr-sqa init`
│   ├── context/                   # Diff parser, cached call graph, static/risk engine, parallel collector
│   ├── llm/                       # Model-agnostic LLM adapter (mock/OpenAI/Ollama/Anthropic)
│   └── pipeline/                  # Analyzer, test synth/repair, runner, diff coverage, reporter/SARIF
└── tests/                         # Unit & end-to-end tests
```

## Quickstart

```bash
# Install editable and verify local tooling
pip install -e .
pr-sqa doctor

# Bootstrap PR SQA into any target repository
pr-sqa init --repo /path/to/target-repo

# Run locally against uncommitted work (ephemeral tests) or a branch diff
pr-sqa run --base HEAD --head WORKING --ephemeral
pr-sqa run --base main --head HEAD --format sarif --output .pr-sqa/report.sarif
```

Without installing, run directly from source:

```bash
PYTHONPATH=src python3 -m pr_sqa.cli doctor
PYTHONPATH=src python3 -m pr_sqa.cli run --base HEAD~1 --head HEAD
```

## Documentation

- [Installation & Customer Usage Guide](docs/GUIDE.md) — installing into existing repos, GitHub Actions setup, self-hosted vs. cloud LLM deployment, and team workflows.
- [Architecture Overview](docs/ARCHITECTURE.md) — 5-stage pipeline design, deterministic engines, and model deprecation resilience.
