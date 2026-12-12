"""Deterministic security, AST hygiene, complexity, and PR risk analysis (zero AI)."""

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

_NON_PY_SINK_PATTERNS: list[tuple[str, str, re.Pattern[str], str, str]] = [
    (
        "SEC-EVAL-EXEC",
        "blocking",
        re.compile(r"\beval\s*\("),
        "Dynamic code execution via eval()",
        "Avoid eval() on untrusted inputs.",
    ),
    (
        "SEC-SQL-INTERPOLATION",
        "blocking",
        re.compile(r"""(?i)\b(?:SELECT|INSERT|UPDATE|DELETE)\b[^"'\n]*\$\{[^}]+\}"""),
        "Possible SQL template interpolation",
        "Use parameterized queries instead of string interpolation.",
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


def _is_suppressed_by_comment(source_lines: list[str], lineno: int | None, rule_id: str) -> bool:
    if not lineno or lineno < 1:
        return False
    check_indices = [lineno - 1]
    if lineno >= 2:
        check_indices.append(lineno - 2)
    for idx in check_indices:
        if 0 <= idx < len(source_lines):
            text = source_lines[idx]
            match = re.search(r"#\s*pr-sqa:\s*ignore(?:\[([^\]]+)\])?", text, re.IGNORECASE)
            if match:
                rules_raw = match.group(1)
                if not rules_raw:
                    return True
                allowed = {r.strip().upper() for r in rules_raw.split(",")}
                if rule_id.upper() in allowed:
                    return True
    return False


def _filter_suppressed(repo_root: Path, findings: list[Finding]) -> list[Finding]:
    line_cache: dict[str, list[str]] = {}
    kept: list[Finding] = []
    for f in findings:
        if f.line is None:
            kept.append(f)
            continue
        if f.file_path not in line_cache:
            target = repo_root / f.file_path
            line_cache[f.file_path] = (
                target.read_text(encoding="utf-8", errors="ignore").splitlines()
                if target.is_file()
                else []
            )
        if not _is_suppressed_by_comment(line_cache[f.file_path], f.line, f.rule_id):
            kept.append(f)
    return kept


def run_static_checks(repo_root: Path, diff: DiffBundle) -> list[Finding]:
    """Run deterministic security, AST hygiene, and complexity checks scoped strictly to changed code."""
    findings: list[Finding] = []
    for fdiff in diff.files:
        if fdiff.status == "deleted":
            continue
        findings.extend(_scan_diff_hunks(fdiff))
        if fdiff.path.endswith(".py"):
            findings.extend(_scan_python_ast(repo_root, fdiff))

    if diff.total_changed_lines > 800:
        findings.append(
            Finding(
                category="conciseness",
                severity="advisory",
                file_path="(pr)",
                summary=f"Large PR ({diff.total_changed_lines} lines changed)",
                explanation="Very large diffs slow down human review and increase merge conflict risk.",
                suggestion="Consider splitting independent changes into smaller PRs when practical.",
                source="static",
                rule_id="PR-LARGE-DIFF",
            )
        )
    return _filter_suppressed(repo_root, findings)


def _scan_diff_hunks(fdiff: FileDiff) -> list[Finding]:
    findings: list[Finding] = []
    is_test_file = Path(fdiff.path).name.startswith("test_") or "/tests/" in f"/{fdiff.path}"
    is_python = fdiff.path.endswith(".py")
    if is_test_file:
        return findings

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
                if pattern.search(added_text):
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

            if is_python:
                continue

            for rule_id, severity, pattern, title, suggestion in _NON_PY_SINK_PATTERNS:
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

    source_lines = source.splitlines()
    changed_lines = set(fdiff.added_line_numbers)
    check_all = fdiff.status == "added" or not changed_lines
    is_test_file = Path(fdiff.path).name.startswith("test_") or "/tests/" in f"/{fdiff.path}"
    findings: list[Finding] = []

    if Path(fdiff.path).name != "__init__.py":
        findings.extend(_check_unused_imports(tree, fdiff.path, changed_lines, check_all, source_lines))

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", None)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_lineno = getattr(node, "end_lineno", lineno) or lineno or 0
            if check_all or any(ln in changed_lines for ln in range(lineno or 0, end_lineno + 1)):
                findings.extend(_check_function_hygiene(node, fdiff.path))

        if not check_all and lineno not in changed_lines:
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
        elif isinstance(node, ast.Call):
            findings.extend(_check_ast_call(node, fdiff.path, is_test_file))
        elif isinstance(node, ast.JoinedStr) and not is_test_file:
            findings.extend(_check_sql_fstring(node, fdiff.path))

    return findings


def _check_function_hygiene(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
) -> list[Finding]:
    findings: list[Finding] = []
    lineno = node.lineno
    end_lineno = getattr(node, "end_lineno", lineno) or lineno

    defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
    if any(isinstance(d, (ast.List, ast.Dict, ast.Set)) for d in defaults):
        findings.append(
            Finding(
                category="validity",
                severity="advisory",
                file_path=rel_path,
                line=lineno,
                summary=f"Mutable default argument in `{node.name}`",
                explanation="Mutable defaults are shared across function calls and cause subtle state bugs.",
                suggestion="Default to `None` and initialize inside the function body.",
                source="static",
                rule_id="PY-MUTABLE-DEFAULT",
            )
        )

    max_depth = _max_nesting_depth(node)
    if max_depth >= 5:
        findings.append(
            Finding(
                category="conciseness",
                severity="advisory",
                file_path=rel_path,
                line=lineno,
                summary=f"Deep nesting ({max_depth} levels) in `{node.name}`",
                explanation="Deeply nested control flow increases cognitive load and edge-case bugs.",
                suggestion="Use early returns or extract small helper functions.",
                source="static",
                rule_id="PY-DEEP-NESTING",
            )
        )

    span = end_lineno - lineno + 1
    if span >= 85:
        findings.append(
            Finding(
                category="conciseness",
                severity="advisory",
                file_path=rel_path,
                line=lineno,
                summary=f"Long function `{node.name}` ({span} lines)",
                explanation="Large single functions are harder to test and maintain cleanly.",
                suggestion="Split cohesive sub-steps into focused helper functions.",
                source="static",
                rule_id="PY-LONG-FUNCTION",
            )
        )
    return findings


_SIMPLE_DANGEROUS_CALLS: dict[str, tuple[str, str, str]] = {
    "os.system": ("SEC-OS-SYSTEM", "Shell invocation via os.system()", "Use subprocess.run([...], shell=False)."),
    "eval": ("SEC-EVAL-EXEC", "Dynamic code execution via eval()", "Replace with ast.literal_eval or explicit dispatch."),
    "exec": ("SEC-EVAL-EXEC", "Dynamic code execution via exec()", "Replace with explicit dispatch."),
    "pickle.load": ("SEC-PICKLE-LOADS", "Unsafe pickle deserialization", "Use JSON or a schema-validated format for untrusted inputs."),
    "pickle.loads": ("SEC-PICKLE-LOADS", "Unsafe pickle deserialization", "Use JSON or a schema-validated format for untrusted inputs."),
    "tempfile.mktemp": ("SEC-INSECURE-TEMPFILE", "Insecure tempfile.mktemp() race condition", "Use tempfile.NamedTemporaryFile() or TemporaryDirectory()."),
}


def _check_ast_call(node: ast.Call, rel_path: str, is_test_file: bool) -> list[Finding]:
    """Inspect real Python AST call expressions (ignores comments and string literals)."""
    fn_name = _call_fq(node.func)
    lineno = node.lineno

    if fn_name in {"breakpoint", "pdb.set_trace"}:
        return [
            Finding(
                category="validity",
                severity="blocking",
                file_path=rel_path,
                line=lineno,
                summary=f"Debugger call `{fn_name}()` left in code",
                explanation="Interactive debugger breakpoints halt non-interactive CI and production runs.",
                suggestion="Remove the debugger call before merging.",
                source="static",
                rule_id="PY-DEBUG-LEFTOVER",
            )
        ]

    if is_test_file:
        return []

    findings: list[Finding] = []
    kw = {k.arg: k.value for k in node.keywords if k.arg}

    if fn_name in _SIMPLE_DANGEROUS_CALLS:
        rule_id, summary, suggestion = _SIMPLE_DANGEROUS_CALLS[fn_name]
        findings.append(_sec_finding(rule_id, rel_path, lineno, summary, suggestion))
    elif fn_name.startswith("subprocess.") and _is_const_bool(kw.get("shell"), True):
        findings.append(_sec_finding("SEC-SHELL-TRUE", rel_path, lineno, "subprocess call with shell=True", "Pass an argument list with shell=False."))
    elif fn_name == "yaml.load" and "Loader" not in kw:
        findings.append(_sec_finding("SEC-YAML-LOAD", rel_path, lineno, "yaml.load() without explicit SafeLoader", "Use yaml.safe_load(...) instead."))
    elif fn_name in {"hashlib.md5", "hashlib.sha1"}:
        findings.append(
            Finding(
                category="security",
                severity="advisory",
                file_path=rel_path,
                line=lineno,
                summary=f"Weak hash algorithm ({fn_name})",
                explanation="MD5/SHA1 are weak for security-sensitive digests.",
                suggestion="Use SHA-256+ for integrity checks or Argon2/bcrypt for passwords.",
                source="static",
                rule_id="SEC-WEAK-HASH",
            )
        )

    if _is_const_bool(kw.get("verify"), False):
        findings.append(_sec_finding("SEC-TLS-VERIFY-FALSE", rel_path, lineno, "TLS certificate verification disabled (verify=False)", "Enable certificate verification or configure a CA bundle."))

    return findings


def _check_sql_fstring(node: ast.JoinedStr, rel_path: str) -> list[Finding]:
    parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    joined = " ".join(parts)
    if re.search(r"(?i)\b(?:SELECT|INSERT|UPDATE|DELETE)\b", joined):
        return [
            _sec_finding(
                "SEC-SQL-INTERPOLATION",
                rel_path,
                node.lineno,
                "Possible SQL string interpolation",
                "Use parameterized SQL queries instead of f-string interpolation.",
            )
        ]
    return []


def _sec_finding(rule_id: str, rel_path: str, lineno: int, summary: str, suggestion: str) -> Finding:
    return Finding(
        category="security",
        severity="blocking",
        file_path=rel_path,
        line=lineno,
        summary=summary,
        explanation="Deterministic AST security rule matched a high-risk call pattern.",
        suggestion=suggestion,
        source="static",
        rule_id=rule_id,
    )


def _is_const_bool(node: ast.AST | None, expected: bool) -> bool:
    return isinstance(node, ast.Constant) and node.value is expected


def _collect_imports_and_uses(tree: ast.Module) -> tuple[list[tuple[str, int]], set[str]]:
    imported: list[tuple[str, int]] = []
    used_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend((a.asname or a.name.split(".")[0], node.lineno) for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            imported.extend(
                (a.asname or a.name, node.lineno) for a in node.names if a.name != "*"
            )
        elif isinstance(node, ast.Name):
            used_names.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            used_names.add(node.value.id)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            used_names.update(re.findall(r"[A-Za-z_]\w*", node.value))

    return imported, used_names


def _check_unused_imports(
    tree: ast.Module,
    rel_path: str,
    changed_lines: set[int],
    check_all: bool,
    source_lines: list[str],
) -> list[Finding]:
    imported, used_names = _collect_imports_and_uses(tree)
    findings: list[Finding] = []

    for name, lineno in imported:
        if not check_all and lineno not in changed_lines:
            continue
        if name in used_names:
            continue
        line_txt = source_lines[lineno - 1] if 0 < lineno <= len(source_lines) else ""
        if "noqa" in line_txt:
            continue
        findings.append(
            Finding(
                category="conciseness",
                severity="advisory",
                file_path=rel_path,
                line=lineno,
                summary=f"Unused import `{name}`",
                explanation="Unused imports add noise and slow module startup.",
                suggestion=f"Remove unused import `{name}`.",
                source="static",
                rule_id="PY-UNUSED-IMPORT",
            )
        )
    return findings


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    nest_types = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try)
    best = depth
    elif_nodes: set[int] = set()
    if isinstance(node, ast.If) and len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
        elif_nodes.add(id(node.orelse[0]))

    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if id(child) in elif_nodes:
            # Keep `elif` chains at the same nesting level as their parent `if`
            best = max(best, _max_nesting_depth(child, depth))
            continue
        next_depth = depth + 1 if isinstance(child, nest_types) else depth
        best = max(best, _max_nesting_depth(child, next_depth))
    return best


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
    dependency_changes: list[str] | None = None,
) -> RiskAssessment:
    """Compute deterministic PR risk profile from blast radius, churn, paths, deps, and tests."""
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

    if dependency_changes:
        score += 15
        reasons.append(f"Modifies build/dependency manifests ({', '.join(dependency_changes[:3])})")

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
