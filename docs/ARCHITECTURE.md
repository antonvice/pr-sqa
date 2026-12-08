# PR SQA Architecture

## Core Design Principle: Deterministic System First, AI Only Where Needed

Most of the pipeline is **pure deterministic code (no AI)**:
- Git diff parsing & changed-symbol extraction (`pr_sqa.context.diff_parser`)
- Static AST call-graph indexing & BFS blast-radius traversal (`pr_sqa.context.call_graph`)
- Docs, commit history, and telemetry hook collection (`pr_sqa.context.collector`)
- Ephemeral vs. permanent test persistence decision (`pr_sqa.pipeline.test_synth.choose_persistence`)
- Isolated container execution with CPU/memory/timeout limits (`pr_sqa.pipeline.runner`)
- Non-blocking verdict enforcement & GitHub PR comment formatting (`pr_sqa.pipeline.reporter`)

**AI is isolated behind `pr_sqa.llm.provider.LLMProvider`** for exactly two tasks:
1. Analyzing the diff + call-graph context for validity, conciseness, necessity, security risks, and optimizations (`analyzer.py`).
2. Converting the diff + impacted symbols into targeted unit/integration tests and micro-benchmarks (`test_synth.py`).

## 5-Stage Pipeline

```text
PR opened / updated
   │
   ▼
[Deterministic] Context Collector
   ├─ git diff --unified=3
   ├─ AST Call-Graph traversal (callers & callees up to depth N)
   ├─ Recent git commits & doc snippets
   └─ Optional telemetry hooks
   │
   ▼
[AI - Stage 1 & 2] Diff & Blast-Radius Analyzer
   ├─ Validity, conciseness, necessity
   └─ Cross-system impact, vulnerabilities, optimizations
   │
   ▼
[AI - Stage 3a] Diff-to-Test & Benchmark Synthesizer
   └─ Small PR -> ephemeral (.pr-sqa/generated_tests)
      Complex PR -> permanent (tests/generated)
   │
   ▼
[Deterministic - Stage 3b] Containerized Test Runner
   ├─ Full unit suite + full integration suite (architecture-agnostic)
   ├─ Synthesized PR tests & micro-benchmarks
   └─ Resource limits (CPU, RAM, timeout)
   │
   ▼
[Deterministic - Stage 4 & 5] Pragmatic PR Report -> Lead Decision
   ├─ PASS if valid & tests pass
   ├─ Conciseness / optimization notes stay non-blocking advisory comments
   └─ Lead merges or comments back to developer / agent
```

## Model Deprecation Resilience

Because `LLMProvider` speaks a minimal JSON-over-HTTP contract (`OpenAICompatLLMProvider` or `MockLLMProvider`), switching from a deprecated cloud model to another API provider or a self-hosted Ollama / vLLM endpoint only requires changing `[llm]` in `pr-sqa.toml` or environment variables.
