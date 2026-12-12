"""Deterministic security, hygiene, and PR risk analysis (zero AI)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from pr_sqa.models import CallGraphImpact, DiffBundle, FileDiff, Finding, RiskAssessment

_HUNK_LINE_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("SEC-AWS-KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "Hardcoded AWS access key ID"),
    ("SEC-GH-TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b"), "Hardcoded GitHub token"),
    ("SEC-PRIVATE-KEY", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "Private key literal committed"),
    (
        "SEC-CREDENTIAL-LITERAL",
        re.compile(
            r"""(?i)\b(?:api_key|secret_key|password|passwd|auth_token)\s*=\s*['"][^'"\s]{12,}['"]"""
        ),
        "Possible hardcoded credential literal",
    ),
]

_DANGEROUS_SINK_PATTERNS: list[tuple[str, str, re.Pattern[str], str, str]] = [
    (
        "SEC-SHELL-TRUE",
        "blocking",
        re.compile(r"subprocess\.\w+\([^)]*shell\s*=\s*True"),
        "subprocess call with shell=True",
        "Pass an argument list with shell=False to prevent command injection.",
    ),
    (
        "SEC-EVAL-EXEC",
        "blocking",
        re.compile(r"\b(?:eval|exec)\s*\("),
        "Dynamic code execution via eval/exec",
        "Replace eval/exec with ast.literal_eval or explicit dispatch.",
    ),
    (
        "SEC-PICKLE-LOADS",
        "blocking",
        re.compile(r"\bpickle\.loads?\s*\("),
        "Unsafe pickle deserialization",
        "Use JSON or a schema-validated format for untrusted inputs.",
    ),
    (
        "SEC-YAML-LOAD",
        "blocking",
        re.compile(r"\byaml\.load\s*\((?![^)]*Loader\s*=)"),
        "yaml.load() without explicit SafeLoader",
        "Use yaml.safe_load(...) instead.",
    ),
    (
        "SEC-TLS-VERIFY-FALSE",
        "blocking",
        re.compile(r"\bverify\s*=\s*False\b"),
        "TLS certificate verification disabled (verify=False)",
        "Enable certificate verification or configure a custom CA bundle.",
    ),
    (
        "SEC-SQL-INTERPOLATION",
        "blocking",
        re.compile(r"""(?i)\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^"'\n]*\{[^}]+\}"""),
        "Possible SQL string interpolation",
        "Use parameterized SQL queries instead of f-string interpolation.",
    ),
]

_SENSITIVE_PATH_TOKENS = (
    "auth",
    "security",
    "crypto",
    "token",
    "secret",
    "payment",
    "billing",
    "migration",
    "schema",
    "dockerfile",
    ".github/workflows",
)


def run_static_checks(repo_root: Path, diff: DiffBundle) -> list[Finding]:
    """Run deterministic security & AST hygiene checks scoped strictly to changed code."""
    findings: list[Finding] = []
    for fdiff in diff.files:
        if fdiff.status == "deleted":
            continue
        findings.extend(_scan_diff_hunks(fdiff))
        if fdiff.path.endswith(".py"):
            findings.extend(_scan_python_ast(repo_root, fdiff))
    return findings


def _scan_diff_hunks(fdiff: FileDiff) -> list[Finding]:
    findings: list[Finding] = []
    # Skip scanning static check definitions themselves in test fixtures or check modules
    is_test_file = Path(fdiff.path).name.startswith("test_") or "/tests/" in f"/{fdiff.path}"

    for hunk in fdiff.hunks:
        line_no = 0
        for raw_line in hunk.splitlines():
            hunk_match = _HUNK_LINE_RE.match(raw_line)
            if hunk_match:
                line_no = int(hunk_match.group(1))
                continue
            if not raw_line.startswith("+") or raw_line.startswith("+++"):
                if not raw_line.startswith("-") and not raw_line.startswith("\\"):
                    line_no += 1
                continue

            added_text = raw_line[1:]
            current_line = line_no
            line_no += 1

            for rule_id, pattern, title in _SECRET_PATTERNS:
                if pattern.search(added_text) and not is_test_file:
                    findings.append(
                        Finding(
                            category="security",
                            severity="blocking",
                            file_path=fdiff.path,
                            line=current_line or None,
                            summary=title,
                            explanation="Deterministic secret scanner matched a credential pattern in added lines.",
                            suggestion="Move secrets to environment variables or a secret manager.",
                            source="static",
                            rule_id=rule_id,
                        )
                    )

            if is_test_file:
                continue

            for rule_id, severity, pattern, title, suggestion in _DANGEROUS_SINK_PATTERNS:
                if pattern.search(added_text):
                    findings.append(
                        Finding(
                            category="security",
                            severity=severity,  # type: ignore[arg-type]
                            file_path=fdiff.path,
                            line=current_line or None,
                            summary=title,
                            explanation="Deterministic static rule matched a high-risk execution pattern.",
                            suggestion=suggestion,
                            source="static",
                            rule_id=rule_id,
                        )
                    )

    return findings


def _scan_python_ast(repo_root: Path, fdiff: FileDiff) -> list[Finding]:
    target = repo_root / fdiff.path
    if not target.is_file():
        return []
    try:
        source = target.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=fdiff.path)
    except SyntaxError as exc:
        return [
            Finding(
                category="validity",
                severity="blocking",
                file_path=fdiff.path,
                line=exc.lineno,
                summary="Python syntax error",
                explanation=f"AST parser failed: {exc.msg}",
                suggestion="Fix syntax before running verification.",
                source="static",
                rule_id="PY-SYNTAX-ERROR",
            )
        ]
    except UnicodeDecodeError:
        return []

    changed_lines = set(fdiff.added_line_numbers)
    check_all_lines = fdiff.status == "added" or not changed_lines
    findings: list[Finding] = []

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", None)
        if not check_all_lines and lineno not in changed_lines:
            continue

        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append(
                Finding(
                    category="conciseness",
                    severity="advisory",
                    file_path=fdiff.path,
                    line=lineno,
                    summary="Bare except clause",
                    explanation="Catching all BaseException subclasses can mask KeyboardInterrupt and SystemExit.",
                    suggestion="Catch `Exception` or a specific error type.",
                    source="static",
                    rule_id="PY-BARE-EXCEPT",
                )
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    findings.append(
                        Finding(
                            category="validity",
                            severity="advisory",
                            file_path=fdiff.path,
                            line=lineno,
                            summary=f"Mutable default argument in `{node.name}`",
                            explanation="Mutable defaults are shared across function calls and cause subtle state bugs.",
                            suggestion="Default to `None` and initialize inside the function body.",
                            source="static",
                            rule_id="PY-MUTABLE-DEFAULT",
                        )
                    )
                    break
        elif isinstance(node, ast.Call):
            fn_name = _call_fq(node.func)
            if fn_name in {"breakpoint", "pdb.set_trace"}:
                findings.append(
                    Finding(
                        category="validity",
                        severity="blocking",
                        file_path=fdiff.path,
                        line=lineno,
                        summary=f"Debugger call `{fn_name}()` left in code",
                        explanation="Interactive debugger breakpoints halt non-interactive CI and production runs.",
                        suggestion="Remove the debugger call before merging.",
                        source="static",
                        rule_id="PY-DEBUG-LEFTOVER",
                    )
                )

    return findings


def _call_fq(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return ""


def assess_pr_risk(
    diff: DiffBundle,
    call_graph: CallGraphImpact,
    static_findings: list[Finding],
) -> RiskAssessment:
    """Compute deterministic PR risk profile from blast radius, churn, paths, and test presence."""
    score = 0
    reasons: list[str] = []

    impacted_count = len(call_graph.impacted_files)
    if impacted_count >= 12:
        score += 30
        reasons.append(f"Wide call-graph blast radius ({impacted_count} files)")
    elif impacted_count >= 5:
        score += 15
        reasons.append(f"Moderate call-graph blast radius ({impacted_count} files)")

    lines = diff.total_changed_lines
    if lines >= 400:
        score += 25
        reasons.append(f"Large diff ({lines} lines changed)")
    elif lines >= 120:
        score += 10
        reasons.append(f"Medium diff ({lines} lines changed)")

    sensitive_hits = [
        f.path
        for f in diff.files
        if any(tok in f.path.lower() for tok in _SENSITIVE_PATH_TOKENS)
    ]
    if sensitive_hits:
        score += 25
        reasons.append(f"Touches sensitive paths ({', '.join(sensitive_hits[:3])})")

    has_prod = any(
        not (Path(f.path).name.startswith("test_") or "/tests/" in f"/{f.path}" or f.path.endswith(".md"))
        for f in diff.files
    )
    has_tests = any(
        Path(f.path).name.startswith("test_") or "/tests/" in f"/{f.path}" or "spec." in f.path
        for f in diff.files
    )
    if has_prod and not has_tests:
        score += 15
        reasons.append("Modifies source files without test changes (synthesized tests will compensate)")

    blocking_static = sum(1 for f in static_findings if f.severity == "blocking")
    if blocking_static:
        score += 40
        reasons.append(f"{blocking_static} deterministic security/validity check(s) triggered")

    score = min(100, score)
    level = "HIGH" if score >= 50 else ("MEDIUM" if score >= 25 else "LOW")
    return RiskAssessment(level=level, score=score, reasons=reasons)
