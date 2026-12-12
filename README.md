# PR SQA — Open-Source CodeRabbit Alternative

A pragmatic, **deterministic-first CI/CD PR verification system** ("PR SQA") that replaces repetitive manual junior SQA checks with automated call-graph context traversal, AI diff-to-test synthesis, and containerized full-suite verification.

> **New here?** Read the step-by-step **[Installation & Customer Usage Guide](docs/GUIDE.md)** to add PR SQA to any repository or deploy it for a customer team.

## Philosophy

1. **System First, AI Second**: Diff parsing, AST call-graph traversal, git history, documentation lookup, telemetry hooks, container orchestration, and PR reporting are 100% deterministic code. AI is scoped strictly to reviewing the diff with context and converting changes into concrete tests/benchmarks.
2. **Pragmatic, Not Pedantic**: If the code works, passes all tests, and introduces no critical security bugs, the PR **passes**. Conciseness and optimization ideas stay as non-blocking advisory comments.
3. **Full Verification in Isolated Containers**: Runs synthesized PR-specific tests/benchmarks (ephemeral for small PRs, permanent for complex PRs) alongside the full unit and integration suites inside resource-bounded, network-isolated Docker containers (`--network=none`).
4. **Model-Agnostic & Future-Proof**: Swap between self-hosted models (Ollama / vLLM) and cloud APIs (OpenAI, Anthropic, OpenAI-compatible gateways) via `pr-sqa.toml` or env vars with zero code changes.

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
│   ├── context/                   # Deterministic diff, AST call graph, collector
│   ├── llm/                       # Model-agnostic LLM adapter (mock/OpenAI/Ollama/Anthropic)
│   └── pipeline/                  # Analyzer, test synth, container runner, reporter
└── tests/                         # Unit & end-to-end tests
```

## Quickstart

```bash
# Install editable and verify local tooling
pip install -e .
pr-sqa doctor

# Bootstrap PR SQA into any target repository
pr-sqa init --repo /path/to/target-repo

# Run locally against a commit range (or --head WORKING for uncommitted changes)
pr-sqa run --base HEAD~1 --head HEAD
```

Without installing, you can also run directly from source:

```bash
PYTHONPATH=src python3 -m pr_sqa.cli doctor
PYTHONPATH=src python3 -m pr_sqa.cli run --base HEAD~1 --head HEAD
```

## Documentation

- [Installation & Customer Usage Guide](docs/GUIDE.md) — installing into existing repos, GitHub Actions setup, self-hosted vs. cloud LLM deployment, and team workflows.
- [Architecture Overview](docs/ARCHITECTURE.md) — 5-stage pipeline design and model deprecation resilience.

## Roadmap (Template Extension Points)

- [ ] Multi-language call-graph extractors (tree-sitter for TypeScript, Go, Rust)
- [ ] Container layer & test-shard caching for faster full integration sweeps
- [ ] Benchmark baseline comparison (detect latency/memory regressions across commits)
- [ ] Interactive PR reply handler (respond to lead comments on `@pr-sqa`)
