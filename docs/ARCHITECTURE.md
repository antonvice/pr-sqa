# PR SQA Architecture

## Core Design Principle: Deterministic System First, AI Only Where Needed

Most of the pipeline is **pure deterministic code (no AI)**:
- Git diff parsing (merge-base `...`, fallback `..`, and `WORKING` tree diffs) & symbol extraction (`pr_sqa.context.diff_parser`)
- Static AST call-graph indexing & cycle-safe BFS blast-radius traversal (`pr_sqa.context.call_graph`)
- Docs, commit history, and telemetry hook collection (`pr_sqa.context.collector`)
- Ephemeral vs. permanent test persistence decision & Python syntax validation (`pr_sqa.pipeline.test_synth`)
- Isolated Docker execution (`--network=none`, CPU/RAM/timeout bounds) or local test execution (`pr_sqa.pipeline.runner`)
- Non-blocking verdict enforcement, benchmark reporting, failure details, and idempotent GitHub PR comment upserts (`pr_sqa.pipeline.reporter`)

**AI is isolated behind `pr_sqa.llm.provider.LLMProvider`** for exactly two tasks:
1. Analyzing the diff + call-graph + docs + telemetry context for validity, conciseness, necessity, security risks, and optimizations (`analyzer.py`).
2. Converting the diff + impacted symbols into targeted unit/integration tests and micro-benchmarks (`test_synth.py`).

## 5-Stage Pipeline

```text
PR opened / updated
   │
   ▼
[Deterministic] Context Collector
   ├─ git diff --unified=3 (base...head / WORKING)
   ├─ AST Call-Graph traversal (callers & callees up to depth N)
   ├─ Recent git commits & bounded doc snippets
   └─ Optional telemetry hooks
   │
   ▼
[AI - Stage 1 & 2] Diff & Blast-Radius Analyzer
   ├─ Validity, conciseness, necessity
   └─ Cross-system impact, vulnerabilities, optimizations
   │
   ▼
[AI - Stage 3a] Diff-to-Test & Benchmark Synthesizer
   ├─ AST syntax check + filename sanitization
   └─ Small PR -> ephemeral (.pr-sqa/generated_tests)
      Complex PR -> permanent (tests/generated)
   │
   ▼
[Deterministic - Stage 3b] Containerized Test Runner
   ├─ Full unit suite + full integration suite (architecture-agnostic)
   ├─ Synthesized PR tests & micro-benchmarks
   └─ Network-isolated container (`--network=none`) + CPU/RAM/timeout caps
   │
   ▼
[Deterministic - Stage 4 & 5] Pragmatic PR Report -> Lead Decision
   ├─ PASS if valid & tests pass
   ├─ Conciseness / optimization notes stay non-blocking advisory comments
   ├─ Single comment updated in place (`<!-- pr-sqa-report -->`)
   └─ Lead merges or comments back to developer / agent
```

## Model Deprecation Resilience

Because `LLMProvider` speaks a minimal JSON contract (`OpenAICompatLLMProvider`, `AnthropicLLMProvider`, or `MockLLMProvider`), switching from a deprecated cloud model to another API provider or a self-hosted Ollama / vLLM endpoint only requires changing `[llm]` in `pr-sqa.toml` or environment variables.
