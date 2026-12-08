# PR SQA — Open-Source CodeRabbit Alternative

A pragmatic, **deterministic-first CI/CD PR verification system** ("PR SQA") that replaces repetitive junior SQA manual checks with automated context traversal, diff-to-test synthesis, and containerized full-suite verification.

## Philosophy

1. **System First, AI Second**: Call-graph traversal, git history, documentation lookup, telemetry hooks, container orchestration, and PR reporting are 100% deterministic code. AI is scoped strictly to understanding the diff and turning it into concrete tests/benchmarks.
2. **Pragmatic, Not Pedantic**: If the code works, passes all tests, and introduces no critical security bugs, the PR **passes**. Conciseness and optimization ideas are posted as non-blocking advisory comments.
3. **Full Verification in Isolated Containers**: Runs both synthesized PR-specific tests/benchmarks (ephemeral for small PRs, permanent for complex PRs) and the full unit + integration test suites with bounded CPU/memory resources.
4. **Model-Agnostic & Future-Proof**: Swap between self-hosted models (Ollama / vLLM) and cloud APIs via `pr-sqa.toml` with zero pipeline changes.

## Project Layout

```text
pr-sqa/
├── .github/workflows/pr-sqa.yml   # GitHub Actions CI template
├── docker/Dockerfile.runner       # Isolated test/benchmark container image
├── docs/ARCHITECTURE.md           # Pipeline & design details
├── pr-sqa.toml                    # Configuration (LLM, context, runner, policy)
├── pyproject.toml                 # Package & CLI (`pr-sqa`)
├── src/pr_sqa/
│   ├── cli.py                     # CLI: `pr-sqa run`, `pr-sqa doctor`
│   ├── config.py                  # TOML + env config loader
│   ├── models.py                  # Typed stage contracts
│   ├── context/                   # Deterministic diff, AST call graph, collector
│   ├── llm/                       # Model-agnostic LLM adapter (mock / OpenAI / Ollama)
│   └── pipeline/                  # Analyzer, test synth, container runner, reporter
└── tests/                         # Unit tests
```

## Quickstart

```bash
# Check local environment readiness
PYTHONPATH=src python3 -m pr_sqa.cli doctor

# Run the pipeline against a git diff range using the built-in mock provider
PYTHONPATH=src python3 -m pr_sqa.cli run --base HEAD~1 --head HEAD

# Or install editable and use the `pr-sqa` CLI directly
pip install -e .
pr-sqa doctor
```

## Roadmap (Template Extension Points)

- [ ] Multi-language call-graph extractors (tree-sitter for TypeScript, Go, Rust)
- [ ] Container layer & test-shard caching for faster full integration sweeps
- [ ] Benchmark baseline comparison (detect latency/memory regressions across commits)
- [ ] Interactive PR reply handler (respond to lead comments on `@pr-sqa`)
